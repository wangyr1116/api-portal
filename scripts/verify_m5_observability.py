"""M5 P1B 结构化日志与关联 ID 验收。

使用 TestClient 调门户，门户通过真实 HTTP 调用本机模拟支付渠道；
日志写入 data/m5_observability_smoke.jsonl，逐行校验 JSON 和关联字段。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

LOG_FILE = ROOT / "data" / "m5_observability_smoke.jsonl"
if LOG_FILE.exists():
    LOG_FILE.unlink()

os.environ["DB_NAME"] = "api_portal_m5_verify_" + __import__("uuid").uuid4().hex[:12]
os.environ.setdefault("DB_PORT", "3307")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_USER", "root")
os.environ.setdefault("DB_PASSWORD", "")
os.environ["M5_CHANNEL_BASE_URL"] = "http://127.0.0.1:8023"
os.environ["M5_LOG_FILE"] = str(LOG_FILE)
os.environ["M5_LOG_LEVEL"] = "INFO"
os.environ["M5_WEBHOOK_SECRET"] = "m5-observability-secret"

import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app import m5_async_refunds as payments  # noqa: E402
from app import m5_jobs as jobs  # noqa: E402


def wait_port(port: int, timeout: float = 20.0) -> bool:
    import socket

    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def start_channel():
    config = uvicorn.Config(
        payments.channel_app, host="127.0.0.1", port=8023,
        log_level="error", lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not wait_port(8023):
        raise RuntimeError("channel failed to start")
    return server


def read_logs() -> list[dict]:
    rows = []
    for line in LOG_FILE.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def main() -> int:
    init_db()
    payments.init_m5_schema()
    jobs.init_job_schema()
    server = start_channel()
    # 排空历史验收遗留任务，确保后面的 worker 日志断言命中本次探针。
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_jobs
                SET available_at=NOW(6), locked_by=NULL, locked_at=NULL
                WHERE status IN ('pending', 'retry')
                """
            )
        connection.commit()
    jobs.run_worker(max_jobs=100, worker_id="observability-drain")

    run_id = time.strftime("%Y%m%d%H%M%S")
    trace_id = f"m5-obs-{run_id}"
    checks = []

    def record(name: str, ok: bool, detail: dict):
        checks.append({"check": name, "passed": bool(ok), **detail})
        print(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False, default=str)[:900]}")
        if not ok:
            raise AssertionError(name)

    try:
        with TestClient(app) as client:
            order_no = f"M5O-OBS-{run_id}"
            payments.seed_order(order_no, 9000)

            create_resp = client.post(
                "/api/m5/refunds",
                headers={
                    "Idempotency-Key": f"m5-obs-create-{run_id}",
                    "X-Request-ID": trace_id,
                },
                json={
                    "order_no": order_no,
                    "amount_minor": 1200,
                    "currency": "CNY",
                    "scenario": "accept",
                },
            )
            assert create_resp.status_code == 200, create_resp.text
            refund_id = create_resp.json()["data"]["refund_id"]

            submit_resp = client.post(
                f"/api/m5/refunds/{refund_id}/submit",
                headers={"X-Request-ID": trace_id},
            )
            assert submit_resp.status_code == 200, submit_resp.text
            assert submit_resp.headers.get("X-Request-ID") == trace_id

            health_resp = client.get("/api/health")
            generated_id = health_resp.headers.get("X-Request-ID")

            bad_resp = client.get("/api/health", headers={"X-Request-ID": "bad id with spaces"})
            sanitized_id = bad_resp.headers.get("X-Request-ID")

        # Worker 链路：自定义成功 handler，避免依赖渠道状态；验证 job/refund 字段。
        probe_key = f"obs-job-{run_id}"
        probe_job = jobs.enqueue_job(
            "observability_probe",
            refund_id,
            {"refund_id": refund_id},
            job_key=probe_key,
            max_attempts=1,
        )
        worker_handlers = jobs.default_handlers()
        worker_handlers["observability_probe"] = lambda payload: {"ok": True}
        probe_result = None
        for _ in range(20):
            probe_result = jobs.process_one(
                worker_id="obs-verifier",
                handlers=worker_handlers,
            )
            if probe_result and probe_result.get("job_id") == probe_job["job_id"]:
                break
        assert probe_result and probe_result.get("job_id") == probe_job["job_id"], probe_result

        logs = read_logs()
        portal_submit = [
            row for row in logs
            if row.get("request_id") == trace_id
            and row.get("service") == "api-portal"
            and row.get("event") == "http_request"
            and f"/api/m5/refunds/{refund_id}/submit" in row.get("path", "")
        ]
        channel_received = [
            row for row in logs
            if row.get("request_id") == trace_id
            and row.get("service") == "m5-mock-channel"
            and row.get("path") == "/m5-channel/refunds"
        ]
        worker_finished = [
            row for row in logs
            if row.get("job_id") == probe_job["job_id"]
            and row.get("event") == "job_finished"
            and row.get("job_status") == "succeeded"
            and row.get("refund_id") == refund_id
        ]
        generated_logs = [
            row for row in logs
            if row.get("request_id") == generated_id and row.get("event") == "http_request"
        ]

        record("http_request_id_and_business_path_logged",
               len(portal_submit) == 1
               and portal_submit[0].get("refund_id") == refund_id
               and portal_submit[0].get("status_code") == 200
               and isinstance(portal_submit[0].get("duration_ms"), (int, float)),
               {"refund_id": refund_id, "log": portal_submit[-1] if portal_submit else None})

        record("request_id_propagates_across_http_to_channel",
               len(channel_received) >= 1
               and channel_received[0].get("method") == "POST",
               {"trace_id": trace_id, "channel_log": channel_received[-1] if channel_received else None})

        record("worker_logs_correlate_job_and_refund",
               len(worker_finished) == 1,
               {"job_id": probe_job["job_id"], "log": worker_finished[-1] if worker_finished else None})

        record("missing_request_id_is_generated_and_returned",
               bool(generated_id) and generated_id.startswith("req-") and len(generated_logs) >= 1,
               {"generated_id": generated_id})

        record("invalid_incoming_request_id_is_replaced",
               bool(sanitized_id) and sanitized_id != "bad id with spaces"
               and sanitized_id.startswith("req-"),
               {"sanitized_id": sanitized_id})

        raw = LOG_FILE.read_text(encoding="utf-8")
        record("secrets_are_not_written_to_log_file",
               "m5-observability-secret" not in raw,
               {"log_file": str(LOG_FILE), "bytes": LOG_FILE.stat().st_size})

    finally:
        server.should_exit = True

    report = {
        "schema": "m5-observability-verification-v1",
        "database": os.environ["DB_NAME"],
        "log_file": str(LOG_FILE),
        "passed": sum(1 for item in checks if item["passed"]),
        "total": len(checks),
        "checks": checks,
    }
    output = ROOT / "data" / "m5_observability_smoke.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"saved: {output}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
