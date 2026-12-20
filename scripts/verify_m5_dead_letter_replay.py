"""M5 P1A：死信受控重放 API 验收（真实 MySQL + FastAPI TestClient）。"""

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
TRACE_ID = f"m5-replay-trace-{RUN_ID}"
REFUND_ID = f"M5RREPLAY{RUN_ID}"
LOG_FILE = ROOT / "data" / f"m5_dead_letter_replay_{RUN_ID}.jsonl"
os.environ["M5_LOG_FILE"] = str(LOG_FILE)
os.environ["M5_LOG_LEVEL"] = "INFO"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app import m5_async_refunds as payments  # noqa: E402
from app import m5_jobs as jobs  # noqa: E402
from app.observability import setup_logging, trace_context  # noqa: E402


def isolate_existing_jobs() -> None:
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_jobs
                SET available_at=DATE_ADD(NOW(6), INTERVAL 1 DAY), locked_at=NOW(6)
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
        result = jobs.process_one(worker_id="verify-replay-worker", handlers=handlers)
        if result is None:
            return None
        if result.get("job_id") == job_id:
            return result
    raise AssertionError(f"target job {job_id} not claimed")


def replay_logs() -> list[dict]:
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

    first_failure_seen: set[str] = set()

    def flaky_then_success(payload: dict) -> dict:
        refund_id = payload["refund_id"]
        if refund_id not in first_failure_seen:
            first_failure_seen.add(refund_id)
            raise jobs.JobPermanentError("first attempt permanently failed", code="REPLAY_PROBE_FAILED")
        return {"ok": True, "refund_id": refund_id}

    handlers = {"replay_probe": flaky_then_success}

    with trace_context(request_id=TRACE_ID, refund_id=REFUND_ID):
        job = jobs.enqueue_job(
            "replay_probe",
            REFUND_ID,
            {"refund_id": REFUND_ID},
            job_key=f"replay-probe:{RUN_ID}",
            max_attempts=1,
        )

    force_due(job["job_id"])
    dead_result = process_target(job["job_id"], handlers)
    dead_letters = [row for row in jobs.list_dead_letters(limit=50) if row.get("job_id") == job["job_id"]]
    dead_row = dead_letters[0] if dead_letters else None
    record("job_enters_dead_letter_before_replay",
           dead_result and dead_result.get("status") == "dead" and dead_row is not None,
           {"job_status": dead_result and dead_result.get("status"),
            "dead_id": dead_row and dead_row.get("dead_id")})

    client = TestClient(app)
    response = client.post(
        f"/api/m5/jobs/dead-letters/{dead_row['dead_id']}/replay?operator=verify-script"
    )
    body = response.json()
    replayed = body.get("data") or {}
    record("replay_api_resets_dead_job",
           response.status_code == 200
           and body.get("ok") is True
           and replayed.get("status") == "pending"
           and replayed.get("attempts") == 0
           and replayed.get("replay_count") == 1
           and (replayed.get("trace_context") or {}).get("request_id") == TRACE_ID,
           {"status_code": response.status_code,
            "job_status": replayed.get("status"),
            "attempts": replayed.get("attempts"),
            "replay_count": replayed.get("replay_count"),
            "trace": replayed.get("trace_context")})

    duplicate = client.post(
        f"/api/m5/jobs/dead-letters/{dead_row['dead_id']}/replay?operator=verify-script"
    )
    record("duplicate_replay_conflicts_after_reset",
           duplicate.status_code == 409
           and duplicate.json().get("error_code") == "JOB_NOT_REPLAYABLE",
           {"status_code": duplicate.status_code, "body": duplicate.json()})

    force_due(job["job_id"])
    replay_result = process_target(job["job_id"], handlers)
    record("replayed_job_consumed_successfully",
           replay_result is not None and replay_result.get("status") == "succeeded",
           {"result": replay_result and replay_result.get("status"),
            "attempts": replay_result and replay_result.get("attempts")})

    archive_after = [row for row in jobs.list_dead_letters(limit=50) if row.get("dead_id") == dead_row["dead_id"]]
    record("dead_letter_archive_retained",
           len(archive_after) == 1 and archive_after[0].get("job_id") == job["job_id"],
           {"dead_id": dead_row["dead_id"], "archive_count": len(archive_after)})

    missing = client.post("/api/m5/jobs/dead-letters/999999999/replay")
    record("missing_dead_letter_returns_404",
           missing.status_code == 404
           and missing.json().get("error_code") == "DEAD_LETTER_NOT_FOUND",
           {"status_code": missing.status_code})

    logs = replay_logs()
    replay_events = [row for row in logs if row.get("message") == "dead_letter_replayed"]
    record("replay_structured_log_contains_trace_and_operator",
           any(row.get("request_id") == TRACE_ID and row.get("dead_id") == dead_row["dead_id"]
               and row.get("worker_id") == "verify-script" for row in replay_events),
           {"log_file": str(LOG_FILE), "events": replay_events})

    report = {
        "schema": "m5-dead-letter-replay-v1",
        "trace_id": TRACE_ID,
        "job_id": job["job_id"],
        "dead_id": dead_row["dead_id"],
        "passed": sum(1 for item in checks if item["passed"]),
        "total": len(checks),
        "checks": checks,
    }
    output = ROOT / "data" / "m5_dead_letter_replay_smoke.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"saved: {output}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
