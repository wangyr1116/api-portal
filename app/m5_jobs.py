"""M5 事务性任务队列 / Outbox、租约消费、退避和死信。

这里没有引入 Celery/RabbitMQ/Redis：MySQL 任务表与退款业务数据在同一事务写入，
worker 通过 FOR UPDATE SKIP LOCKED 领取任务。任务至少投递一次，因此业务 handler
必须使用退款幂等键、状态机和唯一 job_key 保证重复执行安全。
"""

from __future__ import annotations

import json
import os
import uuid
from contextlib import closing
from datetime import datetime, timedelta
from typing import Any, Callable

import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .db import connect, split_schema_statements
from .observability import current_trace_context, normalize_request_id, trace_context

JOB_BACKOFF_BASE_SECONDS = int(os.getenv("M5_JOB_BACKOFF_BASE_SECONDS", "2"))
JOB_BACKOFF_CAP_SECONDS = int(os.getenv("M5_JOB_BACKOFF_CAP_SECONDS", "300"))
JOB_LEASE_SECONDS = int(os.getenv("M5_JOB_LEASE_SECONDS", "60"))

router = APIRouter(prefix="/api/m5/jobs", tags=["m5-job-outbox"])
logger = logging.getLogger("api_portal.m5_jobs")

JobHandler = Callable[[dict[str, Any]], Any]
# job_id 是当前任务自身标识，已存在于 m5_jobs.job_id；trace 快照只保存来源请求和业务关联 ID。
TRACE_FIELDS = {"request_id", "refund_id", "ticket_id", "run_id"}


def _trace_json(value: Any) -> str | None:
    """只持久化白名单关联 ID；request_id 必须符合 Header 字符规则。"""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    if not isinstance(value, dict):
        return None

    clean: dict[str, str] = {}
    for key in TRACE_FIELDS:
        raw = value.get(key)
        if raw is None:
            continue
        text = str(raw).strip()
        if not text:
            continue
        if key == "request_id" and normalize_request_id(text) is None:
            continue
        clean[key] = text[:128]
    return json.dumps(clean, ensure_ascii=False) if clean else None


class JobRetryableError(RuntimeError):
    def __init__(self, message: str, *, retry_after_seconds: int | None = None, code: str = "JOB_RETRYABLE"):
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds


class JobPermanentError(RuntimeError):
    def __init__(self, message: str, *, code: str = "JOB_PERMANENT_FAILURE"):
        super().__init__(message)
        self.code = code


class JobReplayConflict(RuntimeError):
    def __init__(self, message: str, *, code: str = "JOB_REPLAY_CONFLICT"):
        super().__init__(message)
        self.code = code


def _now() -> datetime:
    # 队列可见性时间需要微秒精度；截断到整秒会让同秒内的“立即到期”比较向后偏移。
    return datetime.now()


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _row(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    if "payload_json" in result and isinstance(result["payload_json"], str):
        try:
            result["payload"] = json.loads(result["payload_json"])
        except json.JSONDecodeError:
            result["payload"] = {}
        result.pop("payload_json", None)
    if "trace_context_json" in result:
        raw_trace = result.pop("trace_context_json", None)
        if isinstance(raw_trace, str):
            try:
                result["trace_context"] = json.loads(raw_trace)
            except json.JSONDecodeError:
                result["trace_context"] = {}
        elif isinstance(raw_trace, dict):
            result["trace_context"] = raw_trace
        else:
            result["trace_context"] = {}
    return {key: _iso(value) for key, value in result.items()}


def init_job_schema() -> None:
    from .config import ROOT_DIR

    migration_paths = [
        ROOT_DIR / "sql" / "migrations" / "006_m5_job_outbox.sql",
        ROOT_DIR / "sql" / "migrations" / "007_m5_job_trace_context.sql",
        ROOT_DIR / "sql" / "migrations" / "008_m5_job_replay.sql",
    ]
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            for path in migration_paths:
                if not path.exists():
                    continue
                statements = split_schema_statements(path.read_text(encoding="utf-8"))
                for statement in statements:
                    cursor.execute(statement)
        connection.commit()


def new_job_id() -> str:
    return "M5JOB" + datetime.now().strftime("%Y%m%d%H%M%S%f") + uuid.uuid4().hex[:8]


def enqueue_job(
    job_type: str,
    aggregate_id: str,
    payload: dict[str, Any],
    *,
    job_key: str | None = None,
    aggregate_type: str = "refund",
    max_attempts: int = 8,
    available_at: datetime | None = None,
    trace_context: dict[str, Any] | None = None,
    cursor=None,
) -> dict[str, Any]:
    """插入任务。传入 cursor 时加入调用方事务；否则独立提交。

    job_key 唯一，重复补偿/恢复不会创建重复作业。
    """
    own_connection = cursor is None
    connection = cursor.connection if cursor is not None else connect()
    active_cursor = cursor if cursor is not None else connection.cursor()
    key = job_key or f"{job_type}:{aggregate_id}:{uuid.uuid4().hex[:12]}"
    job_id = new_job_id()
    if trace_context is None:
        trace_context = current_trace_context()
    trace_json = _trace_json(trace_context)
    try:
        active_cursor.execute(
            """
            INSERT IGNORE INTO m5_jobs (
                job_id, job_key, job_type, aggregate_type, aggregate_id,
                payload_json, trace_context_json, status, max_attempts, available_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s)
            """,
            (
                job_id,
                key,
                job_type,
                aggregate_type,
                aggregate_id,
                json.dumps(payload, ensure_ascii=False, default=str),
                trace_json,
                max_attempts,
                available_at or _now(),
            ),
        )
        if own_connection:
            connection.commit()
    finally:
        if own_connection:
            active_cursor.close()
            connection.close()

    if not own_connection:
        active_cursor.execute("SELECT * FROM m5_jobs WHERE job_key=%s", (key,))
        return _row(active_cursor.fetchone())
    return get_job_by_key(key)  # type: ignore[return-value]


def get_job(job_id: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM m5_jobs WHERE job_id=%s", (job_id,))
            return _row(cursor.fetchone())


def get_job_by_key(job_key: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM m5_jobs WHERE job_key=%s", (job_key,))
            return _row(cursor.fetchone())


def list_jobs(limit: int = 50) -> list[dict[str, Any]]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM m5_jobs ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            return [_row(row) for row in cursor.fetchall()]  # type: ignore[list-item]


def list_dead_letters(limit: int = 50) -> list[dict[str, Any]]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM m5_dead_letter_jobs ORDER BY dead_id DESC LIMIT %s",
                (limit,),
            )
            rows = []
            for row in cursor.fetchall():
                item = dict(row)
                if isinstance(item.get("payload_json"), str):
                    item["payload"] = json.loads(item["payload_json"])
                    item.pop("payload_json", None)
                if isinstance(item.get("trace_context_json"), str):
                    try:
                        item["trace_context"] = json.loads(item["trace_context_json"])
                    except json.JSONDecodeError:
                        item["trace_context"] = {}
                    item.pop("trace_context_json", None)
                rows.append({key: _iso(value) for key, value in item.items()})
            return rows


def claim_job(worker_id: str, *, lease_seconds: int = JOB_LEASE_SECONDS, submit_for=None) -> dict[str, Any] | None:
    """领取一个可执行任务；SKIP LOCKED 保证并发 worker 不领同一行。

    运行中但租约过期的任务会被重新领取，用于模拟 worker 崩溃后的恢复。
    """
    now = _now()
    expired_before = now - timedelta(seconds=lease_seconds)
    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT * FROM m5_jobs
                    WHERE ((
                        status IN ('pending', 'retry') AND available_at <= %s
                    ) OR (
                        status = 'running' AND locked_at < %s
                    )
                    ) AND (%s IS NULL OR (aggregate_id=%s AND job_type='submit_refund'))
                    ORDER BY id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """,
                    (now, expired_before, submit_for, submit_for),
                )
                row = cursor.fetchone()
                if row is None:
                    connection.commit()
                    return None

                cursor.execute(
                    """
                    UPDATE m5_jobs
                    SET status='running',
                        attempts=attempts+1,
                        locked_by=%s,
                        locked_at=%s,
                        last_error_code=NULL,
                        last_error_message=NULL
                    WHERE id=%s
                    """,
                    (worker_id, now, row["id"]),
                )
                cursor.execute("SELECT * FROM m5_jobs WHERE id=%s", (row["id"],))
                claimed = _row(cursor.fetchone())
            connection.commit()
            return claimed
        except Exception:
            connection.rollback()
            raise


def complete_job(job: dict[str, Any]) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_jobs
                SET status='succeeded', succeeded_at=%s, available_at=%s,
                    locked_by=NULL, locked_at=NULL
                WHERE job_id=%s AND status='running' AND locked_by=%s AND locked_at=%s
                """,
                (_now(), _now(), job["job_id"], job["locked_by"], job["locked_at"]),
            )
            connection.commit()
    return get_job(job["job_id"])


def _backoff_seconds(attempts: int, explicit: int | None = None) -> int:
    if explicit is not None:
        return max(0, min(int(explicit), JOB_BACKOFF_CAP_SECONDS))
    delay = JOB_BACKOFF_BASE_SECONDS * (2 ** max(attempts - 1, 0))
    return max(0, min(delay, JOB_BACKOFF_CAP_SECONDS))


def retry_or_dead(
    job: dict[str, Any],
    error: BaseException | str,
    *,
    code: str = "JOB_RETRYABLE",
    retry_after_seconds: int | None = None,
) -> dict[str, Any]:
    attempts = int(job["attempts"])
    message = str(error)[:2000]
    now = _now()

    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                if attempts >= int(job["max_attempts"]):
                    cursor.execute(
                        """
                        UPDATE m5_jobs
                        SET status='dead', dead_at=%s, locked_by=NULL, locked_at=NULL,
                            last_error_code=%s, last_error_message=%s
                        WHERE job_id=%s AND status='running' AND locked_by=%s AND locked_at=%s
                        """,
                        (now, code, message, job["job_id"], job["locked_by"], job["locked_at"]),
                    )
                    if cursor.rowcount != 1:
                        connection.rollback()
                        return get_job(job["job_id"])
                    cursor.execute(
                        """
                        INSERT INTO m5_dead_letter_jobs (
                            job_id, job_key, job_type, aggregate_id, payload_json,
                            trace_context_json, attempts, last_error_code, last_error_message
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            payload_json=VALUES(payload_json),
                            trace_context_json=VALUES(trace_context_json),
                            attempts=VALUES(attempts),
                            last_error_code=VALUES(last_error_code),
                            last_error_message=VALUES(last_error_message),
                            dead_at=VALUES(dead_at)
                        """,
                        (
                            job["job_id"], job["job_key"], job["job_type"], job["aggregate_id"],
                            json.dumps(job.get("payload") or {}, ensure_ascii=False, default=str),
                            _trace_json(job.get("trace_context")),
                            attempts, code, message,
                        ),
                    )
                    if job.get("aggregate_type") == "refund":
                        from .tickets import create_async_refund_ticket
                        create_async_refund_ticket(cursor, job["aggregate_id"], f"任务 {job['job_type']} 重试耗尽")
                    status = "dead"
                    available_at = None
                else:
                    delay = _backoff_seconds(attempts, retry_after_seconds)
                    available_at = now + timedelta(seconds=delay)
                    cursor.execute(
                        """
                        UPDATE m5_jobs
                        SET status='retry', available_at=%s, locked_by=NULL, locked_at=NULL,
                            last_error_code=%s, last_error_message=%s
                        WHERE job_id=%s AND status='running' AND locked_by=%s AND locked_at=%s
                        """,
                        (available_at, code, message, job["job_id"], job["locked_by"], job["locked_at"]),
                    )
                    if cursor.rowcount != 1:
                        connection.rollback()
                        return get_job(job["job_id"])
                    status = "retry"
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    updated = get_job(job["job_id"])
    assert updated is not None
    updated["next_delay_seconds"] = (
        int((available_at - now).total_seconds()) if available_at else None
    )
    updated["transition"] = status
    return updated


def replay_dead_letter(dead_id: int, *, operator: str = "api") -> dict[str, Any]:
    """把死信对应的原任务重置为可消费状态；死信归档保留用于审计。

    只允许当前状态为 dead 的任务重放。行锁避免两个请求同时重放同一任务；
    handler 仍必须依赖 job_key、退款状态机和渠道幂等键保证重复执行安全。
    """
    now = _now()
    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM m5_dead_letter_jobs WHERE dead_id=%s FOR UPDATE",
                    (dead_id,),
                )
                dead_row = cursor.fetchone()
                if dead_row is None:
                    raise LookupError(f"dead letter {dead_id} not found")
                dead = _row(dead_row) or {}

                cursor.execute(
                    "SELECT * FROM m5_jobs WHERE job_id=%s FOR UPDATE",
                    (dead["job_id"],),
                )
                job_row = cursor.fetchone()
                if job_row is None:
                    raise JobReplayConflict("死信对应的原任务不存在，不能重放。")
                current = _row(job_row) or {}
                if current.get("status") != "dead":
                    raise JobReplayConflict(
                        f"任务当前状态为 {current.get('status')}，仅 dead 状态可重放。",
                        code="JOB_NOT_REPLAYABLE",
                    )

                cursor.execute(
                    """
                    UPDATE m5_jobs
                    SET status='pending',
                        attempts=0,
                        available_at=%s,
                        locked_by=NULL,
                        locked_at=NULL,
                        last_error_code=NULL,
                        last_error_message=NULL,
                        replay_count=replay_count+1,
                        last_replayed_at=%s
                    WHERE job_id=%s AND status='dead'
                    """,
                    (now, now, dead["job_id"]),
                )
                if cursor.rowcount != 1:
                    raise JobReplayConflict("重放状态更新失败，任务可能已被其他请求处理。")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    replayed = get_job(dead["job_id"])
    assert replayed is not None
    trace = dead.get("trace_context") if isinstance(dead.get("trace_context"), dict) else {}
    request_id = normalize_request_id(trace.get("request_id")) or f"replay:{replayed['job_id']}"
    refund_id = trace.get("refund_id") or (
        replayed.get("aggregate_id") if replayed.get("aggregate_type") == "refund" else None
    )
    with trace_context(
        request_id=request_id,
        job_id=replayed["job_id"],
        refund_id=refund_id,
        ticket_id=trace.get("ticket_id"),
        run_id=trace.get("run_id"),
    ):
        logger.info(
            "dead_letter_replayed",
            extra={
                "event": "dead_letter_replayed",
                "dead_id": dead_id,
                "worker_id": operator[:80],
                "job_type": replayed.get("job_type"),
                "attempt": replayed.get("attempts"),
                "aggregate_id": replayed.get("aggregate_id"),
            },
        )
    return replayed


def default_handlers() -> dict[str, JobHandler]:
    # 延迟导入，避免 m5_async_refunds 在创建退款时反向依赖本模块形成循环。
    from . import m5_async_refunds as payments

    def submit_refund(payload: dict[str, Any]) -> dict[str, Any]:
        refund_id = payload["refund_id"]
        result = payments.submit_refund(refund_id)
        if result.get("status") in payments.ACTIVE_STATUSES:
            # 渠道已受理但尚未终态：投递延迟查询任务；唯一键保证重复提交不会产生多个查询作业。
            enqueue_job(
                "query_refund",
                refund_id,
                {"refund_id": refund_id},
                job_key=f"query:{refund_id}",
                max_attempts=10,
                available_at=_now() + timedelta(seconds=JOB_BACKOFF_BASE_SECONDS),
            )
        return result

    def query_refund(payload: dict[str, Any]) -> dict[str, Any]:
        current = payments.get_refund(payload["refund_id"])
        if current and not current.get("channel_refund_id") and current.get("status") in payments.ACTIVE_STATUSES:
            result = payments.submit_refund(payload["refund_id"])
        else:
            result = payments.query_refund_with_channel(
                payload["refund_id"], source="job_worker"
            )
        if result.get("status") in payments.ACTIVE_STATUSES:
            raise JobRetryableError(
                f"refund still {result.get('status')}",
                code="REFUND_STILL_ACTIVE",
            )
        return result

    def run_reconciliation(payload: dict[str, Any]) -> dict[str, Any]:
        return payments.run_reconciliation(limit=int(payload.get("limit", 50)))

    return {
        "submit_refund": submit_refund,
        "query_refund": query_refund,
        "reconcile_refunds": run_reconciliation,
    }


def process_one(
    *,
    worker_id: str = "worker-local",
    handlers: dict[str, JobHandler] | None = None,
    lease_seconds: int = JOB_LEASE_SECONDS,
    submit_for: str | None = None,
) -> dict[str, Any] | None:
    job = claim_job(worker_id, lease_seconds=lease_seconds, submit_for=submit_for)
    if job is None:
        return None

    payload = job.get("payload") or {}
    stored_trace = job.get("trace_context") if isinstance(job.get("trace_context"), dict) else {}
    refund_id = (
        stored_trace.get("refund_id")
        or (payload.get("refund_id") if isinstance(payload, dict) else None)
        or (job.get("aggregate_id") if job.get("aggregate_type") == "refund" else None)
    )
    request_id = normalize_request_id(stored_trace.get("request_id")) or f"job:{job['job_id']}"
    with trace_context(
        request_id=request_id,
        job_id=job["job_id"],
        refund_id=refund_id,
        ticket_id=stored_trace.get("ticket_id"),
        run_id=stored_trace.get("run_id"),
    ):
        logger.info(
            "job_claimed",
            extra={
                "event": "job_claimed",
                "worker_id": worker_id,
                "job_type": job["job_type"],
                "attempt": job["attempts"],
                "aggregate_id": job.get("aggregate_id"),
            },
        )

        handlers = handlers or default_handlers()
        handler = handlers.get(job["job_type"])
        if handler is None:
            result = retry_or_dead(
                job,
                f"no handler for job_type={job['job_type']}",
                code="UNKNOWN_JOB_TYPE",
            )
        else:
            try:
                handler(payload)
                result = complete_job(job)
            except JobPermanentError as exc:
                # 永久错误也进入死信，但不做无意义退避重试。
                job["max_attempts"] = int(job["attempts"])
                result = retry_or_dead(job, exc, code=exc.code)
            except JobRetryableError as exc:
                result = retry_or_dead(
                    job,
                    exc,
                    code=exc.code,
                    retry_after_seconds=exc.retry_after_seconds,
                )
            except Exception as exc:  # noqa: BLE001 - worker 需要把未知异常落入重试/死信而不是吞掉进程。
                result = retry_or_dead(job, exc, code="JOB_HANDLER_EXCEPTION")

        status = result.get("status") if result else None
        log_extra = {
            "event": "job_finished",
            "worker_id": worker_id,
            "job_type": job["job_type"],
            "attempt": job["attempts"],
            "job_status": status,
            "error_code": result.get("last_error_code") if result else None,
        }
        if status == "succeeded":
            logger.info("job_succeeded", extra=log_extra)
        elif status == "dead":
            logger.error("job_dead_lettered", extra=log_extra)
        else:
            logger.warning("job_scheduled_retry", extra=log_extra)
        return result


def run_worker(
    *,
    max_jobs: int = 20,
    worker_id: str = "worker-local",
    handlers: dict[str, JobHandler] | None = None,
) -> dict[str, Any]:
    processed = []
    for _ in range(max_jobs):
        result = process_one(worker_id=worker_id, handlers=handlers)
        if result is None:
            break
        processed.append({
            "job_id": result.get("job_id"),
            "job_type": result.get("job_type"),
            "status": result.get("status"),
            "attempts": result.get("attempts"),
        })
    return {"worker_id": worker_id, "processed_count": len(processed), "jobs": processed}


class EnqueueJobRequest(BaseModel):
    job_type: str = Field(min_length=1, max_length=48)
    aggregate_id: str = Field(min_length=1, max_length=80)
    payload: dict[str, Any] = Field(default_factory=dict)
    job_key: str | None = Field(default=None, max_length=160)
    max_attempts: int = Field(default=8, ge=1, le=100)


@router.post("/enqueue")
def api_enqueue(payload: EnqueueJobRequest):
    job = enqueue_job(
        payload.job_type,
        payload.aggregate_id,
        payload.payload,
        job_key=payload.job_key,
        max_attempts=payload.max_attempts,
    )
    return {"ok": True, "data": job}


@router.post("/run-once")
def api_run_once():
    return {"ok": True, "data": process_one()}


@router.post("/run-batch")
def api_run_batch(max_jobs: int = 20):
    return {"ok": True, "data": run_worker(max_jobs=max_jobs)}


@router.get("")
def api_list_jobs(limit: int = 50):
    return {"ok": True, "data": list_jobs(limit)}


@router.get("/dead-letters")
def api_dead_letters(limit: int = 50):
    return {"ok": True, "data": list_dead_letters(limit)}


@router.post("/dead-letters/{dead_id}/replay")
def api_replay_dead_letter(dead_id: int, operator: str = "api"):
    try:
        job = replay_dead_letter(dead_id, operator=operator)
    except LookupError as exc:
        return JSONResponse(
            status_code=404,
            content={"ok": False, "error_code": "DEAD_LETTER_NOT_FOUND", "error": str(exc)},
        )
    except JobReplayConflict as exc:
        return JSONResponse(
            status_code=409,
            content={"ok": False, "error_code": exc.code, "error": str(exc)},
        )
    return {"ok": True, "data": job}
