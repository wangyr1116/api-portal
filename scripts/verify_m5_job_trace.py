"""M5 P1B：Outbox 异步任务 trace 上下文持久化与恢复验收。

使用本地 MySQL 127.0.0.1:3307 / api_portal_m5。
不启动支付渠道：使用内存 probe handler，只验证任务上下文传播。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ["DB_NAME"] = "api_portal_m5_verify_" + __import__("uuid").uuid4().hex[:12]
os.environ.setdefault("DB_PORT", "3307")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_USER", "root")
os.environ.setdefault("DB_PASSWORD", "")

RUN_ID = time.strftime("%Y%m%d%H%M%S")
TRACE_ID = f"m5-job-trace-{RUN_ID}"
TICKET_ID = f"T-M5TRACE-{RUN_ID}"
REFUND_ID = f"M5RTRACE{RUN_ID}"
LOG_FILE = ROOT / "data" / f"m5_job_trace_smoke_{RUN_ID}.jsonl"
os.environ["M5_LOG_FILE"] = str(LOG_FILE)
os.environ["M5_LOG_LEVEL"] = "INFO"

from app.db import connect, init_db  # noqa: E402
from app import m5_async_refunds as payments  # noqa: E402
from app import m5_jobs as jobs  # noqa: E402
from app.observability import (  # noqa: E402
    current_trace_context,
    setup_logging,
    trace_context,
)


def isolate_existing_jobs() -> None:
    """把历史未完成任务延后，避免全局队列表的 FIFO 顺序干扰本次定向验收。"""
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_jobs
                SET available_at=DATE_ADD(NOW(6), INTERVAL 1 DAY),
                    locked_at=NOW(6)
                WHERE status IN ('pending', 'retry', 'running')
                """
            )
        connection.commit()


def force_due(job_id: str) -> None:
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_jobs
                SET available_at=NOW(6), locked_by=NULL, locked_at=NULL
                WHERE job_id=%s
                """,
                (job_id,),
            )
        connection.commit()


def process_target(job_id: str, handlers: dict, max_jobs: int = 10):
    for _ in range(max_jobs):
        result = jobs.process_one(worker_id="verify-trace-worker", handlers=handlers)
        if result is None:
            return None
        if result.get("job_id") == job_id:
            return result
    raise AssertionError(f"target job {job_id} was not claimed within {max_jobs} jobs")


def read_trace_logs() -> list[dict]:
    if not LOG_FILE.exists():
        return []
    rows = []
    for line in LOG_FILE.read_text(encoding="utf-8").splitlines():
        if TRACE_ID in line:
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return rows


def main() -> int:
    setup_logging()
    init_db()
    payments.init_m5_schema()
    jobs.init_job_schema()
    isolate_existing_jobs()

    checks = []

    def record(name: str, ok: bool, detail: dict):
        checks.append({"check": name, "passed": bool(ok), **detail})
        print(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False, default=str)[:900]}")
        if not ok:
            raise AssertionError(name)

    sanitized = jobs._trace_json({
        "request_id": "bad request id with spaces",
        "ticket_id": TICKET_ID,
        "job_id": "should-not-persist-current-job-field",
    })
    sanitized_dict = json.loads(sanitized) if sanitized else {}
    record("invalid_trace_fields_are_filtered",
           sanitized_dict == {"ticket_id": TICKET_ID},
           {"stored": sanitized_dict})

    observed: dict[str, dict] = {}
    child_key = f"trace-child:{RUN_ID}"

    def parent_handler(payload: dict) -> dict:
        observed["parent"] = current_trace_context()
        # 子任务在 worker 上下文内入队；不显式传 trace，验证自动继承。
        jobs.enqueue_job(
            "trace_child_probe",
            REFUND_ID,
            {"refund_id": REFUND_ID, "child": True},
            job_key=child_key,
            max_attempts=3,
        )
        return {"ok": True}

    def child_handler(payload: dict) -> dict:
        observed["child"] = current_trace_context()
        return {"ok": True}

    def permanent_handler(payload: dict) -> dict:
        observed["dead"] = current_trace_context()
        raise jobs.JobPermanentError("trace dead letter probe", code="TRACE_PROBE_PERMANENT")

    handlers = {
        "trace_parent_probe": parent_handler,
        "trace_child_probe": child_handler,
        "trace_dead_probe": permanent_handler,
    }

    with trace_context(
        request_id=TRACE_ID,
        ticket_id=TICKET_ID,
        refund_id=REFUND_ID,
    ):
        parent = jobs.enqueue_job(
            "trace_parent_probe",
            REFUND_ID,
            {"refund_id": REFUND_ID},
            job_key=f"trace-parent:{RUN_ID}",
            max_attempts=3,
        )

    parent_stored = parent.get("trace_context") or {}
    record("enqueue_persists_request_and_business_ids",
           parent_stored.get("request_id") == TRACE_ID
           and parent_stored.get("ticket_id") == TICKET_ID
           and parent_stored.get("refund_id") == REFUND_ID,
           {"job_id": parent["job_id"], "trace_context": parent_stored})

    force_due(parent["job_id"])
    parent_result = process_target(parent["job_id"], handlers)
    record("worker_restores_parent_trace_context",
           parent_result is not None and parent_result.get("status") == "succeeded"
           and observed.get("parent", {}).get("request_id") == TRACE_ID
           and observed["parent"].get("ticket_id") == TICKET_ID
           and observed["parent"].get("refund_id") == REFUND_ID,
           {"result_status": parent_result and parent_result.get("status"),
            "observed": observed.get("parent")})

    child = jobs.get_job_by_key(child_key)
    record("chained_job_inherits_trace_in_outbox",
           child is not None
           and (child.get("trace_context") or {}).get("request_id") == TRACE_ID
           and child["trace_context"].get("refund_id") == REFUND_ID,
           {"child_job_id": child and child["job_id"],
            "trace_context": child and child.get("trace_context")})

    force_due(child["job_id"])
    child_result = process_target(child["job_id"], handlers)
    record("chained_worker_restores_same_request_id",
           child_result is not None and child_result.get("status") == "succeeded"
           and observed.get("child", {}).get("request_id") == TRACE_ID,
           {"result_status": child_result and child_result.get("status"),
            "observed": observed.get("child")})

    dead_key = f"trace-dead:{RUN_ID}"
    with trace_context(request_id=TRACE_ID, ticket_id=TICKET_ID, refund_id=REFUND_ID):
        dead_job = jobs.enqueue_job(
            "trace_dead_probe",
            REFUND_ID,
            {"refund_id": REFUND_ID},
            job_key=dead_key,
            max_attempts=1,
        )
    force_due(dead_job["job_id"])
    dead_result = process_target(dead_job["job_id"], handlers)
    dead_rows = [row for row in jobs.list_dead_letters(limit=20) if row.get("job_id") == dead_job["job_id"]]
    dead_trace = dead_rows[0].get("trace_context") if dead_rows else None
    record("dead_letter_preserves_trace_context",
           dead_result is not None and dead_result.get("status") == "dead"
           and dead_trace and dead_trace.get("request_id") == TRACE_ID
           and observed.get("dead", {}).get("request_id") == TRACE_ID,
           {"result_status": dead_result and dead_result.get("status"),
            "dead_trace": dead_trace,
            "observed": observed.get("dead")})

    logs = read_trace_logs()
    succeeded_events = [
        row for row in logs
        if row.get("message") == "job_succeeded"
        and row.get("request_id") == TRACE_ID
        and row.get("job_id") in {parent["job_id"], child["job_id"]}
    ]
    dead_events = [
        row for row in logs
        if row.get("message") == "job_dead_lettered" and row.get("request_id") == TRACE_ID
    ]
    record("json_logs_correlate_request_and_job_ids",
           len({row.get("job_id") for row in succeeded_events}) >= 2
           and len(dead_events) >= 1,
           {"log_file": str(LOG_FILE),
            "succeeded_jobs": sorted({row.get("job_id") for row in succeeded_events}),
            "dead_events": len(dead_events)})

    report = {
        "schema": "m5-job-trace-v1",
        "trace_id": TRACE_ID,
        "ticket_id": TICKET_ID,
        "refund_id": REFUND_ID,
        "log_file": str(LOG_FILE),
        "passed": sum(1 for item in checks if item["passed"]),
        "total": len(checks),
        "checks": checks,
    }
    output = ROOT / "data" / "m5_job_trace_smoke.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"saved: {output}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
