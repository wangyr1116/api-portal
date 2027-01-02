"""M5 P0C 异步退款、金额预占、Webhook 幂等与主动对账。

资金一致性边界：
- 预占、退款单、状态事件和订单金额变化在同一个 MySQL 事务内提交；
- 调用模拟支付渠道的 HTTP 请求发生在数据库事务提交之后，避免长事务持有行锁；
- 超时只能进入 unknown，不能推断渠道未收到请求，也不能更换幂等键；
- Webhook event_id 唯一约束负责重复投递，event_seq 和终态约束负责乱序/并发保护；
- 主动查询与 Webhook 共用行锁和同一套终态迁移，成功结算/失败释放只能发生一次。

本模块不依赖 Redis/MQ；数据库任务表和恢复扫描先提供可验证的可靠投递语义。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
import uuid
from contextlib import asynccontextmanager, closing
from datetime import datetime, timedelta
from typing import Any, Literal

import pymysql
from fastapi import APIRouter, FastAPI, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .db import connect, split_schema_statements, column_exists
from .channel_delivery import dispatch, enqueue_terminal
from .channel_faults import consume
from .m5_jobs import enqueue_job
from .observability import REQUEST_ID_HEADER, get_request_id, tracing_headers
from .refunds import canonical_request_hash
from .tickets import create_async_refund_ticket
from contextvars import ContextVar

# Only the interactive merchant demo requires explicit escalation.
merchant_escalation = ContextVar("merchant_escalation", default=False)

ACTIVE_STATUSES = {"pending", "processing", "unknown"}
TERMINAL_STATUSES = {"succeeded", "failed"}
WEBHOOK_SECRET = os.getenv("M5_WEBHOOK_SECRET", "m5-local-webhook-secret")
CHANNEL_BASE_URL = os.getenv("M5_CHANNEL_BASE_URL", "http://127.0.0.1:8022")
HTTP_TIMEOUT_SECONDS = float(os.getenv("M5_CHANNEL_TIMEOUT", "2.0"))
RETRY_BACKOFF_SECONDS = int(os.getenv("M5_RETRY_BACKOFF_SECONDS", "5"))

router = APIRouter(prefix="/api/m5", tags=["m5-async-refunds"])
channel_router = APIRouter(prefix="/m5-channel", tags=["m5-mock-payment-channel"])


def settle_channel_batch(delay_seconds: int) -> int:
    """渠道表兼作持久任务队列。领取与结算共用事务，崩溃回滚后可重新领取。"""
    if delay_seconds < 0:
        raise ValueError("channel delay must be non-negative")
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT channel_refund_id, scenario, merchant_refund_id FROM m5_channel_refunds
                WHERE status='processing'
                  AND scenario IN ('success','failure','accept','eventual_success','timeout_then_success','timeout_then_failure')
                  AND created_at <= CURRENT_TIMESTAMP(6) - INTERVAL %s SECOND
                ORDER BY created_at, channel_refund_id
                LIMIT 50 FOR UPDATE SKIP LOCKED
                """, (delay_seconds,),
            )
            rows = cursor.fetchall()
            for row in rows:
                result = "failed" if row["scenario"] in {"failure", "timeout_then_failure"} else "succeeded"
                cursor.execute(
                    "UPDATE m5_channel_refunds SET status=%s WHERE channel_refund_id=%s AND status='processing'",
                    (result, row["channel_refund_id"]),
                )
                if cursor.rowcount and row["merchant_refund_id"]:
                    enqueue_terminal(cursor, row["channel_refund_id"], row["merchant_refund_id"], result)
        connection.commit()
    return len(rows)


def _channel_loop(stop: threading.Event, delay: int) -> None:
    while not stop.is_set():
        try:
            settle_channel_batch(delay)
        except pymysql.MySQLError:
            logging.exception("Channel settlement failed, retrying")
            stop.wait(2)
        stop.wait(0.5)


@asynccontextmanager
async def channel_lifespan(app: FastAPI):
    delay = int(os.getenv("M5_CHANNEL_SETTLE_SECONDS", "3"))
    if delay < 0:
        raise ValueError("M5_CHANNEL_SETTLE_SECONDS must be non-negative")
    stop = threading.Event()
    worker = threading.Thread(target=_channel_loop, args=(stop, delay), daemon=True, name="channel-worker")
    worker.start()
    callback_url = os.getenv("M5_WEBHOOK_URL", "http://127.0.0.1:8010/api/m5/webhooks/payment")
    sender = threading.Thread(target=dispatch, args=(stop, callback_url, WEBHOOK_SECRET),
                              daemon=True, name="channel-webhook")
    if callback_url:
        sender.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=3)
        if sender.is_alive():
            sender.join(timeout=4)


channel_app = FastAPI(title="M5 Mock Payment Channel", version="0.6.0", lifespan=channel_lifespan)


class M5RefundError(Exception):
    def __init__(self, status_code: int, error_code: str, message: str, context: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.context = context or {}


def _now() -> datetime:
    return datetime.now().replace(microsecond=0)


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def serialize(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    result.pop("channel_scenario", None)
    for key in ("request_json", "response_json", "detail_json"):
        if key in result:
            result[key] = _json(result[key])
    return {key: _iso(value) for key, value in result.items()}


def init_m5_schema(role: Literal["merchant", "channel", "both"] = "both") -> None:
    from .config import ROOT_DIR

    migration_dir = ROOT_DIR / "sql" / "migrations"
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            for sql_path in sorted(migration_dir.glob("[0-9][0-9][0-9]_m5_*.sql")):
                is_channel = "_m5_channel_" in sql_path.name
                if role != "both" and is_channel != (role == "channel"):
                    continue
                statements = split_schema_statements(sql_path.read_text(encoding="utf-8"))
                for statement in statements:
                    cursor.execute(statement)
            if role == "merchant":
                connection.commit()
                return
            # Persist the one-shot plan across restarts between acceptance and settlement.
            for table in ("m5_channel_faults", "m5_channel_refunds"):
                for name, definition in (
                    ("webhook_mode", "VARCHAR(16) NOT NULL DEFAULT 'normal'"),
                    ("fault_attempts", "TINYINT UNSIGNED NOT NULL DEFAULT 0"),
                    ("webhook_delay_ms", "INT UNSIGNED NOT NULL DEFAULT 0"),
                ):
                    if not column_exists(cursor, table, name):
                        cursor.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")
            if not column_exists(cursor, "m5_channel_refunds", "merchant_refund_id"):
                cursor.execute("ALTER TABLE m5_channel_refunds ADD COLUMN merchant_refund_id VARCHAR(44) NULL")
            cursor.execute("SHOW INDEX FROM m5_channel_refunds WHERE Key_name='idx_channel_due'")
            if not cursor.fetchone():
                cursor.execute("CREATE INDEX idx_channel_due ON m5_channel_refunds(status, created_at, channel_refund_id)")
        connection.commit()


def _new_refund_id() -> str:
    return "M5R" + datetime.now().strftime("%Y%m%d%H%M%S%f") + uuid.uuid4().hex[:8]


def _new_run_id() -> str:
    return "M5REC" + datetime.now().strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:8]


def _add_state_event(
    cursor,
    refund_id: str,
    from_status: str | None,
    to_status: str,
    reason: str,
    source: str,
) -> None:
    cursor.execute(
        """
        INSERT INTO m5_refund_state_events
            (refund_id, from_status, to_status, reason, source)
        VALUES (%s, %s, %s, %s, %s)
        """,
        (refund_id, from_status, to_status, reason[:80], source),
    )


def _record_attempt(
    cursor,
    refund_id: str,
    *,
    direction: str,
    ok: bool,
    http_status: int | None = None,
    request_payload: dict | None = None,
    response_payload: Any = None,
    error_code: str | None = None,
) -> None:
    cursor.execute(
        """
        INSERT INTO m5_refund_attempts
            (refund_id, direction, http_status, ok, request_json, response_json, error_code)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (
            refund_id,
            direction,
            http_status,
            1 if ok else 0,
            json.dumps(request_payload, ensure_ascii=False, default=str) if request_payload is not None else None,
            json.dumps(response_payload, ensure_ascii=False, default=str) if response_payload is not None else None,
            error_code,
        ),
    )


def seed_order(order_no: str, total_amount_minor: int, currency: str = "CNY") -> dict[str, Any]:
    if total_amount_minor <= 0:
        raise M5RefundError(422, "INVALID_AMOUNT", "订单金额必须为正整数。")
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO m5_wallet_orders(order_no, total_amount_minor, currency)
                VALUES (%s, %s, %s)
                ON DUPLICATE KEY UPDATE order_no=VALUES(order_no)
                """,
                (order_no, total_amount_minor, currency),
            )
            connection.commit()
            cursor.execute("SELECT * FROM m5_wallet_orders WHERE order_no=%s", (order_no,))
            return serialize(cursor.fetchone())  # type: ignore[return-value]


def get_order(order_no: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM m5_wallet_orders WHERE order_no=%s", (order_no,))
            return serialize(cursor.fetchone())


def get_refund(refund_id: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT * FROM m5_refund_requests WHERE refund_id=%s", (refund_id,))
            return serialize(cursor.fetchone())


def get_refund_by_idempotency_key(idempotency_key: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM m5_refund_requests WHERE idempotency_key=%s",
                (idempotency_key,),
            )
            return serialize(cursor.fetchone())


def create_refund(
    *,
    order_no: str,
    amount_minor: int,
    currency: str,
    idempotency_key: str,
) -> tuple[dict[str, Any], bool]:
    if amount_minor <= 0:
        raise M5RefundError(422, "INVALID_AMOUNT", "退款金额必须大于 0。")

    request_hash = canonical_request_hash(
        order_no=order_no, amount_minor=amount_minor, currency=currency
    )
    existing = get_refund_by_idempotency_key(idempotency_key)
    if existing is not None:
        if existing["request_hash"] != request_hash:
            raise M5RefundError(
                409,
                "IDEMPOTENCY_KEY_CONFLICT",
                "相同幂等键对应不同退款参数，不能复用该键。",
                {"existing_refund_id": existing["refund_id"]},
            )
        return existing, False

    refund_id = _new_refund_id()
    try:
        with closing(connect()) as connection:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT * FROM m5_wallet_orders WHERE order_no=%s FOR UPDATE",
                        (order_no,),
                    )
                    order = cursor.fetchone()
                    if order is None:
                        raise M5RefundError(404, "ORDER_NOT_FOUND", "订单不存在。")
                    if order["currency"] != currency:
                        raise M5RefundError(422, "CURRENCY_MISMATCH", "币种不一致。")

                    available = (
                        int(order["total_amount_minor"])
                        - int(order["reserved_amount_minor"])
                        - int(order["settled_amount_minor"])
                    )
                    if amount_minor > available:
                        raise M5RefundError(
                            422,
                            "REFUND_AMOUNT_EXCEEDED",
                            "可退余额不足，已考虑处理中预占金额。",
                            {
                                "available_amount_minor": available,
                                "requested_amount_minor": amount_minor,
                                "reserved_amount_minor": int(order["reserved_amount_minor"]),
                                "settled_amount_minor": int(order["settled_amount_minor"]),
                            },
                        )

                    cursor.execute(
                        """
                        INSERT INTO m5_refund_requests (
                            refund_id, order_no, idempotency_key, request_hash,
                            amount_minor, currency, status
                        ) VALUES (%s, %s, %s, %s, %s, %s, 'pending')
                        """,
                        (
                            refund_id, order_no, idempotency_key, request_hash,
                            amount_minor, currency,
                        ),
                    )
                    cursor.execute(
                        """
                        UPDATE m5_wallet_orders
                        SET reserved_amount_minor = reserved_amount_minor + %s,
                            version = version + 1
                        WHERE order_no=%s
                          AND total_amount_minor - reserved_amount_minor - settled_amount_minor >= %s
                        """,
                        (amount_minor, order_no, amount_minor),
                    )
                    if cursor.rowcount != 1:
                        raise M5RefundError(409, "RESERVE_FAILED", "金额预占失败。")
                    _add_state_event(cursor, refund_id, None, "pending", "created_and_reserved", "api")
                    # 与退款预占同事务写入任务 Outbox，避免“退款已提交但异步任务丢失”。
                    enqueue_job(
                        "submit_refund",
                        refund_id,
                        {"refund_id": refund_id},
                        job_key=f"submit:{refund_id}",
                        max_attempts=8,
                        cursor=cursor,
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
    except pymysql.err.IntegrityError as exc:
        if exc.args and exc.args[0] == 1062:
            existing = get_refund_by_idempotency_key(idempotency_key)
            if existing and existing["request_hash"] == request_hash:
                return existing, False
            raise M5RefundError(409, "IDEMPOTENCY_KEY_CONFLICT", "幂等键冲突。") from exc
        raise

    refund = get_refund(refund_id)
    assert refund is not None
    return refund, True


def _channel_request(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    import urllib.error
    import urllib.request

    data = None
    headers = tracing_headers({"Accept": "application/json"})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        CHANNEL_BASE_URL.rstrip("/") + path,
        data=data,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except json.JSONDecodeError:
            body = {"raw_text": raw[:1000]}
        return exc.code, body
    except Exception as exc:  # 超时/连接错误由调用方按 unknown 处理。
        return 0, {"error_code": "CHANNEL_TRANSPORT_ERROR", "error": str(exc)}


def _apply_terminal_locked(
    cursor,
    refund: dict[str, Any],
    target_status: str,
    *,
    source: str,
    reason: str,
    event_seq: int | None = None,
    channel_refund_id: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> tuple[bool, str]:
    """在已锁定退款行上迁移终态并结算/释放预占；返回是否实际发生迁移。"""
    current = refund["status"]
    refund_id = refund["refund_id"]
    amount = int(refund["amount_minor"])
    order_no = refund["order_no"]

    if event_seq is not None and int(event_seq) < int(refund.get("channel_event_seq") or 0):
        return False, "ignored_stale"

    if current in TERMINAL_STATUSES:
        if current == target_status:
            return False, "duplicate_terminal"
        return False, "ignored_terminal_conflict"

    if target_status == "succeeded":
        cursor.execute(
            """
            UPDATE m5_wallet_orders
            SET reserved_amount_minor = reserved_amount_minor - %s,
                settled_amount_minor = settled_amount_minor + %s,
                version = version + 1
            WHERE order_no=%s AND reserved_amount_minor >= %s
            """,
            (amount, amount, order_no, amount),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("成功结算时预占金额不足，已回滚以避免资金状态错误")
        cursor.execute(
            """
            UPDATE m5_refund_requests
            SET status='succeeded', succeeded_at=%s, next_retry_at=NULL,
                last_error_code=NULL, last_error_message=NULL,
                channel_refund_id=COALESCE(%s, channel_refund_id),
                channel_event_seq=GREATEST(channel_event_seq, %s)
            WHERE refund_id=%s
            """,
            (_now(), channel_refund_id, event_seq or 0, refund_id),
        )
    elif target_status == "failed":
        cursor.execute(
            """
            UPDATE m5_wallet_orders
            SET reserved_amount_minor = reserved_amount_minor - %s,
                version = version + 1
            WHERE order_no=%s AND reserved_amount_minor >= %s
            """,
            (amount, order_no, amount),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("失败释放时预占金额不足，已回滚以避免资金状态错误")
        cursor.execute(
            """
            UPDATE m5_refund_requests
            SET status='failed', failed_at=%s, next_retry_at=NULL,
                last_error_code=%s, last_error_message=%s,
                channel_refund_id=COALESCE(%s, channel_refund_id),
                channel_event_seq=GREATEST(channel_event_seq, %s)
            WHERE refund_id=%s
            """,
            (_now(), error_code, (error_message or "")[:1000], channel_refund_id, event_seq or 0, refund_id),
        )
    else:
        # processing/unknown 只更新查询/重试状态，不动金额。
        next_retry = _now() + timedelta(seconds=RETRY_BACKOFF_SECONDS)
        cursor.execute(
            """
            UPDATE m5_refund_requests
            SET status=%s, next_retry_at=%s,
                last_error_code=%s, last_error_message=%s,
                channel_refund_id=COALESCE(%s, channel_refund_id),
                channel_event_seq=GREATEST(channel_event_seq, %s)
            WHERE refund_id=%s
            """,
            (
                target_status, next_retry, error_code, (error_message or "")[:1000],
                channel_refund_id, event_seq or 0, refund_id,
            ),
        )

    _add_state_event(cursor, refund_id, current, target_status, reason, source)
    if target_status == "unknown" and not merchant_escalation.get():
        create_async_refund_ticket(cursor, refund_id, error_code or reason)
    return True, "applied"


def submit_refund(refund_id: str) -> dict[str, Any]:
    refund = get_refund(refund_id)
    if refund is None:
        raise M5RefundError(404, "REFUND_NOT_FOUND", "退款单不存在。")
    if refund["status"] in TERMINAL_STATUSES:
        return refund

    # 事务内只记录尝试次数和下次重试；HTTP 在事务外执行。
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_refund_requests
                SET attempt_count=attempt_count+1,
                    next_retry_at=%s,
                    last_error_code='SUBMIT_IN_FLIGHT'
                WHERE refund_id=%s AND status IN ('pending','unknown','processing')
                """,
                (_now() + timedelta(seconds=RETRY_BACKOFF_SECONDS), refund_id),
            )
            connection.commit()

    payload = {
        "refund_id": refund_id,
        "order_no": refund["order_no"],
        "amount_minor": int(refund["amount_minor"]),
        "currency": refund["currency"],
    }
    status_code, body = _post_with_idempotency(payload, refund["idempotency_key"])
    if merchant_escalation.get() and status_code == 504:
        # The sandbox gateway discards upstream identifiers on timeout.
        body = {"error_code":"GATEWAY_TIMEOUT"}

    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM m5_refund_requests WHERE refund_id=%s FOR UPDATE", (refund_id,))
                locked = cursor.fetchone()
                if locked["status"] in TERMINAL_STATUSES:
                    _record_attempt(
                        cursor, refund_id, direction="submit", ok=True,
                        http_status=status_code, response_payload=body,
                    )
                    connection.commit()
                    return serialize(locked)  # type: ignore[return-value]

                if status_code in {200, 202}:
                    channel_id = body.get("channel_refund_id")
                    changed, outcome = _apply_terminal_locked(
                        cursor, locked, "processing", source="submit",
                        reason="channel_accepted", channel_refund_id=channel_id,
                    )
                    _record_attempt(
                        cursor, refund_id, direction="submit", ok=True,
                        http_status=status_code, response_payload=body,
                    )
                elif status_code in {400, 409, 422} and body.get("final_status") == "failed":
                    _fail_from_response(cursor, locked, body, status_code)
                else:
                    # 504、连接失败、超时均不能证明渠道未受理，进入 unknown 并等待查询/对账。
                    changed, outcome = _apply_terminal_locked(
                        cursor, locked, "unknown", source="submit",
                        reason="transport_timeout_or_5xx",
                        channel_refund_id=body.get("channel_refund_id"),
                        error_code=body.get("error_code", "CHANNEL_UNAVAILABLE"),
                        error_message=body.get("error") or f"http_{status_code}",
                    )
                    _record_attempt(
                        cursor, refund_id, direction="submit", ok=False,
                        http_status=status_code, response_payload=body,
                        error_code="CHANNEL_UNKNOWN",
                    )
                connection.commit()
        except Exception:
            connection.rollback()
            raise

    return get_refund(refund_id)  # type: ignore[return-value]


def _post_with_idempotency(payload: dict, idempotency_key: str) -> tuple[int, dict]:
    # 单独封装以便 urllib header 与通用 JSON 方法分离。
    import urllib.error
    import urllib.request

    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        CHANNEL_BASE_URL.rstrip("/") + "/m5-channel/refunds",
        data=data,
        headers=tracing_headers({
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": idempotency_key,
        }),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"error": raw[:1000]}
    except Exception as exc:
        return 0, {"error_code": "CHANNEL_TRANSPORT_ERROR", "error": str(exc)}


def _fail_from_response(cursor, locked, body: dict, status_code: int):
    result = _apply_terminal_locked(
        cursor,
        locked,
        "failed",
        source="submit",
        reason="channel_rejected",
        error_code=body.get("error_code", "CHANNEL_REJECTED"),
        error_message=body.get("error"),
    )
    _record_attempt(
        cursor,
        locked["refund_id"],
        direction="submit",
        ok=False,
        http_status=status_code,
        response_payload=body,
        error_code=body.get("error_code", "CHANNEL_REJECTED"),
    )
    return result


def query_refund_with_channel(refund_id: str, *, source: str = "query") -> dict[str, Any]:
    refund = get_refund(refund_id)
    if refund is None:
        raise M5RefundError(404, "REFUND_NOT_FOUND", "退款单不存在。")
    if refund["status"] in TERMINAL_STATUSES:
        return refund
    channel_id = refund.get("channel_refund_id")
    if not channel_id and refund["status"] != "unknown":
        return refund
    endpoint = (f"/m5-channel/refunds/{channel_id}" if channel_id else
                f"/m5-channel/by-merchant-refund/{refund['refund_id']}")
    status_code, body = _channel_request("GET", endpoint)
    if status_code == 200 and (
        not body.get("channel_refund_id")
        or (channel_id and channel_id != body["channel_refund_id"])
        or body.get("merchant_refund_id") != refund["refund_id"]
        or body.get("order_no") != refund["order_no"]
        or body.get("amount_minor") != refund["amount_minor"]
        or body.get("currency") != refund["currency"]
    ):
        raise M5RefundError(409,"REFUND_BINDING_UNVERIFIED","查单归属或金额不一致，请人工核实。")
    remote_status = body.get("status") if status_code == 200 else "unknown"

    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT * FROM m5_refund_requests WHERE refund_id=%s FOR UPDATE", (refund_id,))
                locked = cursor.fetchone()
                cursor.execute(
                    "UPDATE m5_refund_requests SET query_count=query_count+1 WHERE refund_id=%s",
                    (refund_id,),
                )
                if status_code == 200:
                    if locked.get("channel_refund_id") not in (None, body["channel_refund_id"]):
                        raise M5RefundError(409,"REFUND_BINDING_UNVERIFIED","渠道退款编号已变化")
                    cursor.execute("UPDATE m5_refund_requests SET channel_refund_id=%s WHERE refund_id=%s",
                                   (body["channel_refund_id"],refund_id))
                if remote_status == "succeeded":
                    _apply_terminal_locked(
                        cursor, locked, "succeeded", source=source,
                        reason="channel_query_succeeded",
                    )
                elif remote_status == "failed":
                    _apply_terminal_locked(
                        cursor, locked, "failed", source=source,
                        reason="channel_query_failed",
                        error_code=body.get("error_code"),
                        error_message=body.get("error"),
                    )
                else:
                    _apply_terminal_locked(
                        cursor, locked, "processing" if remote_status == "processing" else "unknown",
                        source=source, reason="channel_query_active",
                    )
                _record_attempt(
                    cursor, refund_id, direction="query",
                    ok=status_code == 200, http_status=status_code, response_payload=body,
                )
                connection.commit()
        except Exception:
            connection.rollback()
            raise
    return get_refund(refund_id)  # type: ignore[return-value]


def verify_webhook_signature(raw_body: bytes, signature: str | None) -> bool:
    if not signature:
        return False
    expected = "sha256=" + hmac.new(
        WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


def handle_webhook(raw_body: bytes, signature: str | None) -> tuple[int, dict[str, Any]]:
    if not verify_webhook_signature(raw_body, signature):
        return 401, {"ok": False, "error_code": "INVALID_SIGNATURE"}

    try:
        event = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, {"ok": False, "error_code": "INVALID_JSON"}

    if not isinstance(event, dict) or type(event.get("event_seq")) is not int or not 0 <= event["event_seq"] < 2**63:
        return 400, {"ok": False, "error_code": "INVALID_EVENT"}
    event_id = str(event.get("event_id") or "")
    refund_id = str(event.get("refund_id") or "")
    event_type = str(event.get("event_type") or "")
    event_seq = int(event.get("event_seq") or 0)
    if not event_id or not refund_id or event_type not in {"refund.succeeded", "refund.failed", "refund.processing"}:
        return 400, {"ok": False, "error_code": "INVALID_EVENT"}

    payload_hash = hashlib.sha256(raw_body).hexdigest()
    target_status = {
        "refund.succeeded": "succeeded",
        "refund.failed": "failed",
        "refund.processing": "processing",
    }[event_type]

    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO m5_webhook_events (
                        event_id, refund_id, event_type, event_seq, payload_hash,
                        signature_valid, process_status, response_code
                    ) VALUES (%s, %s, %s, %s, %s, 1, 'received', 200)
                    """,
                    (event_id, refund_id, event_type, event_seq, payload_hash),
                )
        except pymysql.err.IntegrityError as exc:
            connection.rollback()
            if exc.args and exc.args[0] == 1062:
                with closing(connect()) as query_conn:
                    with query_conn.cursor() as query_cursor:
                        query_cursor.execute(
                            "SELECT * FROM m5_webhook_events WHERE event_id=%s", (event_id,)
                        )
                        row = query_cursor.fetchone()
                if not row or row["payload_hash"] != payload_hash:
                    return 409, {"ok": False, "error_code": "EVENT_PAYLOAD_CONFLICT"}
                return 200, {"ok": True, "duplicate": True, "process_status": row["process_status"]}
            raise

        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT * FROM m5_refund_requests WHERE refund_id=%s FOR UPDATE",
                    (refund_id,),
                )
                refund = cursor.fetchone()
                if refund is None:
                    connection.rollback()
                    return 404, {"ok": False, "error_code": "REFUND_NOT_FOUND"}

                # The signature authenticates the sender, not the refund association.
                # Roll back the event receipt so early delivery can be retried after binding.
                if (refund["refund_id"] != refund_id or not refund.get("channel_refund_id")
                        or event.get("channel_refund_id") != refund["channel_refund_id"]):
                    connection.rollback()
                    return 409, {"ok": False, "error_code": "REFUND_BINDING_UNVERIFIED"}
                if event_seq < int(refund.get("channel_event_seq") or 0):
                    outcome = "ignored_stale"
                elif refund["status"] in TERMINAL_STATUSES:
                    outcome = "ignored_terminal"
                else:
                    _, outcome = _apply_terminal_locked(
                        cursor,
                        refund,
                        target_status,
                        source="webhook",
                        reason=event_type,
                        event_seq=event_seq,
                        channel_refund_id=event.get("channel_refund_id"),
                        error_code=(event.get("error_code") if target_status == "failed" else None),
                        error_message=(event.get("error_message") if target_status == "failed" else None),
                    )

                cursor.execute(
                    """
                    UPDATE m5_webhook_events
                    SET process_status=%s, response_code=200, processed_at=%s
                    WHERE event_id=%s
                    """,
                    (outcome, _now(), event_id),
                )
                _record_attempt(
                    cursor, refund_id, direction="webhook", ok=True,
                    response_payload={"event_id": event_id, "outcome": outcome},
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    return 200, {"ok": True, "duplicate": False, "process_status": outcome}


def recover_and_query_active(*, limit: int = 20) -> dict[str, Any]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT refund_id FROM m5_refund_requests
                WHERE status IN ('pending','processing','unknown')
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY updated_at ASC
                LIMIT %s
                """,
                (_now(), limit),
            )
            ids = [row["refund_id"] for row in cursor.fetchall()]

    results = []
    for refund_id in ids:
        current = get_refund(refund_id)
        if not current:
            continue
        if current["status"] == "pending" or not current.get("channel_refund_id"):
            results.append(submit_refund(refund_id))
        else:
            results.append(query_refund_with_channel(refund_id, source="recovery"))
    return {"selected": len(ids), "refunds": results}


def run_reconciliation(*, limit: int = 50) -> dict[str, Any]:
    run_id = _new_run_id()
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO m5_reconciliation_runs(run_id, status)
                VALUES (%s, 'running')
                """,
                (run_id,),
            )
        connection.commit()

    active = []
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT refund_id FROM m5_refund_requests
                WHERE status IN ('processing','unknown')
                ORDER BY updated_at ASC LIMIT %s
                """,
                (limit,),
            )
            active = [row["refund_id"] for row in cursor.fetchall()]

    details = []
    counts = {"succeeded": 0, "failed": 0, "unknown": 0, "conflict": 0}
    for refund_id in active:
        before = get_refund(refund_id)
        try:
            after = query_refund_with_channel(refund_id, source="reconcile")
        except Exception as exc:  # noqa: BLE001 - 单条失败不能中断整批对账。
            counts["unknown"] += 1
            details.append({"refund_id": refund_id, "error": str(exc)})
            continue
        status = after["status"]
        if status == "succeeded":
            counts["succeeded"] += 1
        elif status == "failed":
            counts["failed"] += 1
        elif status in ACTIVE_STATUSES:
            counts["unknown"] += 1
        if before and before["status"] in TERMINAL_STATUSES and status != before["status"]:
            counts["conflict"] += 1
        details.append({"refund_id": refund_id, "before": before["status"], "after": status})

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_reconciliation_runs
                SET status='completed', checked_count=%s,
                    succeeded_count=%s, failed_count=%s, unknown_count=%s,
                    conflict_count=%s, detail_json=%s, finished_at=%s
                WHERE run_id=%s
                """,
                (
                    len(active), counts["succeeded"], counts["failed"], counts["unknown"],
                    counts["conflict"], json.dumps(details, ensure_ascii=False, default=str),
                    _now(), run_id,
                ),
            )
        connection.commit()

    return {"run_id": run_id, "checked": len(active), **counts, "details": details}


# ---------- HTTP 入口 ----------

class OrderRequest(BaseModel):
    order_no: str = Field(min_length=1, max_length=40)
    total_amount_minor: int
    currency: str = "CNY"


class RefundRequest(BaseModel, extra="forbid"):
    order_no: str = Field(min_length=1, max_length=40)
    amount_minor: int
    currency: Literal["CNY"] = "CNY"


@router.post("/orders")
def api_seed_order(payload: OrderRequest):
    try:
        return {"ok": True, "data": seed_order(payload.order_no, payload.total_amount_minor, payload.currency)}
    except M5RefundError as exc:
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error_code": exc.error_code, "error": exc.message, "context": exc.context})


@router.post("/refunds")
def api_create_refund(payload: RefundRequest, idempotency_key: str = Header(..., alias="Idempotency-Key")):
    try:
        refund, created = create_refund(
            order_no=payload.order_no,
            amount_minor=payload.amount_minor,
            currency=payload.currency,
            idempotency_key=idempotency_key,
        )
        return {"ok": True, "created": created, "data": refund}
    except M5RefundError as exc:
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error_code": exc.error_code, "error": exc.message, "context": exc.context})


@router.post("/refunds/{refund_id}/submit")
def api_submit(refund_id: str):
    try:
        return {"ok": True, "data": submit_refund(refund_id)}
    except M5RefundError as exc:
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error_code": exc.error_code, "error": exc.message})


@router.post("/refunds/{refund_id}/query")
def api_query(refund_id: str):
    try:
        return {"ok": True, "data": query_refund_with_channel(refund_id)}
    except M5RefundError as exc:
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error_code": exc.error_code, "error": exc.message})


@router.post("/recovery/run")
def api_recover():
    return {"ok": True, "data": recover_and_query_active()}


@router.post("/reconciliation/run")
def api_reconcile():
    return {"ok": True, "data": run_reconciliation()}


@router.get("/refunds/{refund_id}")
def api_get_refund(refund_id: str):
    refund = get_refund(refund_id)
    if refund is None:
        return JSONResponse(status_code=404, content={"ok": False, "error_code": "NOT_FOUND"})
    return {"ok": True, "data": refund}


@router.post("/webhooks/payment")
async def api_webhook(request: Request, x_m5_signature: str | None = Header(default=None)):
    raw = await request.body()
    status_code, body = handle_webhook(raw, x_m5_signature)
    return JSONResponse(status_code=status_code, content=body)


# ---------- 模拟支付渠道 ----------

class ChannelRefundRequest(BaseModel, extra="forbid"):
    refund_id: str
    order_no: str
    amount_minor: int
    currency: str


@channel_router.post("/refunds")
def channel_create(payload: ChannelRefundRequest, idempotency_key: str = Header(..., alias="Idempotency-Key")):
    channel_id = "CH" + hashlib.sha1(idempotency_key.encode()).hexdigest()[:20]
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM m5_channel_refunds WHERE idempotency_key=%s FOR UPDATE",
                (idempotency_key,),
            )
            existing = cursor.fetchone()
            if existing:
                if (existing["merchant_refund_id"] != payload.refund_id or existing["order_no"] != payload.order_no
                        or existing["amount_minor"] != payload.amount_minor or existing["currency"] != payload.currency):
                    return JSONResponse(status_code=409, content={"error_code":"IDEMPOTENCY_CONFLICT"})
                connection.commit()
                status_code = 422 if existing["status"] == "failed" else 202
                return JSONResponse(status_code=status_code, content={
                    "channel_refund_id": existing["channel_refund_id"],
                    "status": existing["status"],
                    "idempotent_replay": True,
                    **({"final_status": "failed", "error_code": "CHANNEL_BUSINESS_REJECTED"} if existing["status"] == "failed" else {}),
                })

            plan = consume(cursor, idempotency_key)
            initial_status = "failed" if plan["outcome"] == "reject" else "processing"
            cursor.execute(
                """
                INSERT INTO m5_channel_refunds (
                    channel_refund_id, idempotency_key, order_no, amount_minor,
                    currency, scenario, status, merchant_refund_id,
                    webhook_mode, fault_attempts, webhook_delay_ms
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    channel_id, idempotency_key, payload.order_no, payload.amount_minor,
                    payload.currency, plan["outcome"], initial_status, payload.refund_id,
                    plan["webhook_mode"], plan["fault_attempts"], plan["webhook_delay_ms"],
                ),
            )
            if initial_status == "failed":
                enqueue_terminal(cursor, channel_id, payload.refund_id, initial_status)
        connection.commit()

    # 仅延迟已提交的首个响应，不占用数据库连接或行锁。
    if plan["delay_ms"]:
        time.sleep(plan["delay_ms"] / 1000)
    if initial_status == "failed":
        return JSONResponse(status_code=422, content={
            "channel_refund_id": channel_id,
            "status": "failed",
            "final_status": "failed",
            "error_code": "CHANNEL_BUSINESS_REJECTED",
            "error": "模拟渠道明确拒绝该退款请求。",
        })
    if plan["response_mode"] == "504":
        # 记录已落库但向调用方返回 504，模拟“渠道可能已受理、响应丢失”。
        return JSONResponse(status_code=504, content={
            "channel_refund_id": channel_id,
            "status": "processing",
            "error_code": "GATEWAY_TIMEOUT",
            "error": "模拟渠道网关超时；请求可能已经受理。",
        })
    return JSONResponse(status_code=202, content={"channel_refund_id": channel_id, "status": "processing"})


@channel_router.get("/refunds/{channel_refund_id}")
def channel_query(channel_refund_id: str):
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT channel_refund_id,merchant_refund_id,order_no,amount_minor,currency,status FROM m5_channel_refunds WHERE channel_refund_id=%s",
                (channel_refund_id,),
            )
            row = cursor.fetchone()
            if row is None:
                connection.rollback()
                return JSONResponse(status_code=404, content={"error_code": "CHANNEL_REFUND_NOT_FOUND"})

    return row


@channel_router.get("/by-merchant-refund/{merchant_refund_id}")
def query_by_merchant_refund(merchant_refund_id: str):
    with closing(connect()) as db, db.cursor() as c:
        c.execute("""SELECT channel_refund_id,merchant_refund_id,order_no,amount_minor,currency,status
                     FROM m5_channel_refunds WHERE merchant_refund_id=%s LIMIT 2""",(merchant_refund_id,))
        rows = c.fetchall()
        if len(rows)!=1:
            return JSONResponse(status_code=409 if rows else 404,content={"error_code":"NO_UNIQUE_MATCH"})
        return rows[0]


channel_app.include_router(channel_router)
