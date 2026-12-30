"""M5 P1A 事务任务队列 / Outbox / 重试死信验收。

使用隔离库 api_portal_m5 和本地模拟支付渠道 8022。
"""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DB_NAME"] = "api_portal_m5_verify_" + __import__("uuid").uuid4().hex[:12]
os.environ.setdefault("DB_PORT", "3307")
os.environ.setdefault("DB_HOST", "127.0.0.1")
os.environ.setdefault("DB_USER", "root")
os.environ.setdefault("DB_PASSWORD", "")
os.environ["M5_CHANNEL_BASE_URL"] = "http://127.0.0.1:8022"
os.environ["M5_JOB_BACKOFF_BASE_SECONDS"] = "1"

import uvicorn  # noqa: E402

from app.channel_faults import configure
from app.db import connect, init_db  # noqa: E402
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
        payments.channel_app, host="127.0.0.1", port=8022,
        log_level="error", lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not wait_port(8022):
        raise RuntimeError("channel failed to start")
    return server


def force_due(job_id: str) -> None:
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE m5_jobs SET available_at=NOW(6), locked_by=NULL, locked_at=NULL WHERE job_id=%s",
                (job_id,),
            )
        connection.commit()


def reset_running_to_pending(job_id: str) -> None:
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE m5_jobs
                SET status='pending', available_at=NOW(6), locked_by=NULL, locked_at=NULL
                WHERE job_id=%s
                """,
                (job_id,),
            )
        connection.commit()


def scalar(sql: str, params=()) -> int:
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            row = cursor.fetchone()
            return int(next(iter(row.values())))


def main() -> int:
    init_db()
    payments.init_m5_schema()
    jobs.init_job_schema()
    jobs.JOB_BACKOFF_BASE_SECONDS = 1
    server = start_channel()
    # 排空此前失败验收运行遗留的到期任务，避免全局 FIFO 队列污染本次断言。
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
    jobs.run_worker(max_jobs=100, worker_id="drain-old-runs")

    run_id = time.strftime("%Y%m%d%H%M%S")
    checks = []

    def record(name: str, ok: bool, detail: dict):
        checks.append({"check": name, "passed": bool(ok), **detail})
        print(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False, default=str)[:700]}")
        if not ok:
            raise AssertionError(name)

    try:
        # 1. Outbox：创建退款同事务产生 submit job，worker 消费后退款失败并释放预占。
        order_fail = f"M5J-FAIL-{run_id}"
        payments.seed_order(order_fail, 5000)
        configure(f"m5j-fail-{run_id}", outcome="reject")
        refund_fail, _ = payments.create_refund(
            order_no=order_fail, amount_minor=2000, currency="CNY",
            idempotency_key=f"m5j-fail-{run_id}",
        )
        job_fail = jobs.get_job_by_key(f"submit:{refund_fail['refund_id']}")
        processed_fail = jobs.process_one(worker_id="verify-worker")
        refund_fail_after = payments.get_refund(refund_fail["refund_id"])
        order_fail_after = payments.get_order(order_fail)
        record("transactional_outbox_job_consumed",
               job_fail is not None and job_fail["status"] == "pending"
               and processed_fail["status"] == "succeeded"
               and refund_fail_after["status"] == "failed"
               and order_fail_after["reserved_amount_minor"] == 0,
               {"job_key": job_fail["job_key"] if job_fail else None,
                "job_status": processed_fail["status"],
                "refund_status": refund_fail_after["status"],
                "reserved": order_fail_after["reserved_amount_minor"]})

        # 2. 超时 unknown 后链式投递延迟查询任务，查询成功结算。
        order_timeout = f"M5J-TIMEOUT-{run_id}"
        payments.seed_order(order_timeout, 8000)
        configure(f"m5j-timeout-{run_id}", response="504")
        refund_timeout, _ = payments.create_refund(
            order_no=order_timeout, amount_minor=3000, currency="CNY",
            idempotency_key=f"m5j-timeout-{run_id}",
        )
        submit_job = jobs.get_job_by_key(f"submit:{refund_timeout['refund_id']}")
        jobs.process_one(worker_id="verify-worker")
        unknown = payments.get_refund(refund_timeout["refund_id"])
        query_job = jobs.get_job_by_key(f"query:{refund_timeout['refund_id']}")
        payments.settle_channel_batch(0)
        force_due(query_job["job_id"])
        jobs.process_one(worker_id="verify-worker")
        succeeded = payments.get_refund(refund_timeout["refund_id"])
        order_timeout_after = payments.get_order(order_timeout)
        record("retryable_unknown_chains_query_job",
               unknown["status"] == "unknown" and query_job is not None
               and succeeded["status"] == "succeeded"
               and order_timeout_after["settled_amount_minor"] == 3000,
               {"unknown": unknown["status"], "final": succeeded["status"],
                "query_attempts": succeeded["query_count"],
                "settled": order_timeout_after["settled_amount_minor"]})

        # 3. 重复消费：同一 submit job 再次执行，渠道和本地退款单仍只有一笔。
        order_dup = f"M5J-DUP-{run_id}"
        payments.seed_order(order_dup, 6000)
        refund_dup, _ = payments.create_refund(
            order_no=order_dup, amount_minor=1500, currency="CNY",
            idempotency_key=f"m5j-dup-{run_id}",
        )
        dup_job = jobs.get_job_by_key(f"submit:{refund_dup['refund_id']}")
        jobs.process_one(worker_id="verify-worker")
        reset_running_to_pending(dup_job["job_id"])
        force_due(dup_job["job_id"])
        jobs.process_one(worker_id="verify-worker")
        local_count = scalar(
            "SELECT COUNT(*) c FROM m5_refund_requests WHERE idempotency_key=%s",
            (f"m5j-dup-{run_id}",),
        )
        channel_count = scalar(
            "SELECT COUNT(*) c FROM m5_channel_refunds WHERE idempotency_key=%s",
            (f"m5j-dup-{run_id}",),
        )
        record("duplicate_job_consumption_is_idempotent",
               local_count == 1 and channel_count == 1,
               {"local_refund_count": local_count, "channel_refund_count": channel_count})

        # 4. 并发领取：两个 worker 同时领取同一可用任务，只有一个成功。
        conc_job = jobs.enqueue_job(
            "reconcile_refunds", f"conc-{run_id}", {"limit": 1},
            job_key=f"conc:{run_id}", max_attempts=2,
        )
        claim_results = []
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait()
            claim_results.append(jobs.claim_job(f"worker-{threading.get_ident()}"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: claim(), range(2)))
        claimed_count = sum(1 for item in claim_results if item is not None)
        jobs.complete_job(next(item for item in claim_results if item is not None))
        record("concurrent_claim_uses_row_lock_skip_locked", claimed_count == 1,
               {"claimed_count": claimed_count})

        # 5. 租约过期恢复：崩溃在 running 的任务可被重新领取，attempts 增加。
        recover_job = jobs.enqueue_job(
            "reconcile_refunds", f"recover-{run_id}", {"limit": 1},
            job_key=f"recover:{run_id}", max_attempts=3,
        )
        first = jobs.claim_job("crashed-worker", lease_seconds=60)
        # 显式回拨心跳/租约时间，模拟原 worker 崩溃且 60 秒租约已过期。
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "UPDATE m5_jobs SET locked_at=DATE_SUB(NOW(6), INTERVAL 120 SECOND) WHERE job_id=%s",
                    (recover_job["job_id"],),
                )
            connection.commit()
        recovered = jobs.claim_job("recovery-worker", lease_seconds=60)
        jobs.complete_job(recovered)
        jobs.retry_or_dead(first, "stale worker")
        assert jobs.get_job(recovered["job_id"])["status"] == "succeeded"
        record("expired_lease_is_reclaimed",
               first["job_id"] == recover_job["job_id"]
               and recovered["job_id"] == recover_job["job_id"]
               and int(recovered["attempts"]) == 2,
               {"attempts": recovered["attempts"], "locked_by": recovered["locked_by"]})

        # 6. 指数退避、最大重试和死信。
        flaky_job = jobs.enqueue_job(
            "flaky_test", f"flaky-{run_id}", {"run_id": run_id},
            job_key=f"flaky:{run_id}", max_attempts=3,
        )
        delays = []
        final_status = None
        for index in range(3):
            force_due(flaky_job["job_id"])
            result = jobs.process_one(
                worker_id="retry-worker",
                handlers={"flaky_test": lambda payload: (_ for _ in ()).throw(
                    jobs.JobRetryableError("simulated transient failure")
                )},
            )
            delays.append(result.get("next_delay_seconds"))
            final_status = result["status"]
        dead_count = scalar(
            "SELECT COUNT(*) c FROM m5_dead_letter_jobs WHERE job_id=%s",
            (flaky_job["job_id"],),
        )
        dead = jobs.list_dead_letters(10)
        record("exponential_backoff_max_attempts_dead_letter",
               final_status == "dead" and dead_count == 1 and delays[:2] == [1, 2],
               {"delays": delays, "final_status": final_status,
                "dead_count": dead_count,
                "dead_reason": dead[0]["last_error_message"] if dead else None})

        # 7. Outbox 回滚反例：超额退款失败时不能留下任务。
        order_over = f"M5J-OVER-{run_id}"
        payments.seed_order(order_over, 1000)
        before_jobs = scalar("SELECT COUNT(*) c FROM m5_jobs")
        try:
            payments.create_refund(
                order_no=order_over, amount_minor=1001, currency="CNY",
                idempotency_key=f"m5j-over-{run_id}",
            )
            over_error = None
        except payments.M5RefundError as exc:
            over_error = exc.error_code
        after_jobs = scalar("SELECT COUNT(*) c FROM m5_jobs")
        record("rolled_back_business_transaction_has_no_job",
               over_error == "REFUND_AMOUNT_EXCEEDED" and before_jobs == after_jobs,
               {"error": over_error, "jobs_before": before_jobs, "jobs_after": after_jobs})

    finally:
        server.should_exit = True

    report = {
        "schema": "m5-job-queue-verification-v1",
        "database": os.environ["DB_NAME"],
        "passed": sum(1 for item in checks if item["passed"]),
        "total": len(checks),
        "checks": checks,
    }
    output = ROOT / "data" / "m5_job_queue_smoke.json"
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"saved: {output}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
