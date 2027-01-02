"""M5 P0C 异步退款真实 MySQL + HTTP 模拟渠道验收脚本。

运行前自动使用：
- DB_NAME=api_portal_m5
- DB_PORT=3307
- M5_CHANNEL_BASE_URL=http://127.0.0.1:8022

不操作 api_portal / api_portal_test / api_portal_m4。
"""

from __future__ import annotations

import json
import os
import socket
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
os.environ["M5_WEBHOOK_SECRET"] = "m5-verify-secret"

import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.channel_faults import configure
from app.db import init_db  # noqa: E402
from app.main import app as portal_app  # noqa: E402
from app import m5_async_refunds as m5  # noqa: E402


def wait_port(port: int, timeout: float = 20.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        with socket.socket() as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.2)
    return False


def start_channel() -> tuple[uvicorn.Server, threading.Thread]:
    config = uvicorn.Config(
        m5.channel_app,
        host="127.0.0.1",
        port=8022,
        log_level="error",
        lifespan="off",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    if not wait_port(8022):
        raise RuntimeError("mock payment channel did not start")
    return server, thread


def webhook_headers(event: dict) -> dict:
    raw = json.dumps(event, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    signature = "sha256=" + __import__("hmac").new(
        os.environ["M5_WEBHOOK_SECRET"].encode(), raw, __import__("hashlib").sha256
    ).hexdigest()
    return {
        "content": raw,
        "headers": {"X-M5-Signature": signature, "Content-Type": "application/json"},
    }


def order_amounts(order_no: str) -> dict:
    order = m5.get_order(order_no)
    assert order is not None
    return {
        "reserved": int(order["reserved_amount_minor"]),
        "settled": int(order["settled_amount_minor"]),
        "total": int(order["total_amount_minor"]),
    }


def state_transitions(refund_id: str) -> list[dict]:
    with m5.closing(m5.connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT from_status,to_status,reason,source FROM m5_refund_state_events "
                "WHERE refund_id=%s ORDER BY event_id",
                (refund_id,),
            )
            return [dict(row) for row in cursor.fetchall()]


def main() -> int:
    init_db()
    m5.init_m5_schema()
    server, _ = start_channel()
    client = TestClient(portal_app)
    run_id = time.strftime("%Y%m%d%H%M%S")
    results: list[dict] = []

    def record(name: str, ok: bool, detail: dict):
        results.append({"check": name, "passed": bool(ok), **detail})
        print(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False)[:500]}")
        if not ok:
            raise AssertionError(name)

    try:
        # 1. 金额预占与超额拒绝
        order1 = f"M5O-RES-{run_id}"
        m5.seed_order(order1, 10000)
        r1, created1 = m5.create_refund(
            order_no=order1, amount_minor=6000, currency="CNY",
            idempotency_key=f"m5-res-{run_id}",
        )
        amounts = order_amounts(order1)
        try:
            m5.create_refund(
                order_no=order1, amount_minor=4001, currency="CNY",
                idempotency_key=f"m5-over-{run_id}",
            )
            raise AssertionError("超额退款未被拒绝")
        except m5.M5RefundError as exc:
            over_error = exc.error_code
        record("amount_reservation_and_overdraft", created1 and amounts == {
            "reserved": 6000, "settled": 0, "total": 10000
        } and over_error == "REFUND_AMOUNT_EXCEEDED", {
            "refund_id": r1["refund_id"], "amounts": amounts, "over_error": over_error,
        })

        # 2. 幂等重放与同键不同参数冲突
        r1_replay, created_replay = m5.create_refund(
            order_no=order1, amount_minor=6000, currency="CNY",
            idempotency_key=f"m5-res-{run_id}",
        )
        try:
            m5.create_refund(
                order_no=order1, amount_minor=5999, currency="CNY",
                idempotency_key=f"m5-res-{run_id}",
            )
            conflict = None
        except m5.M5RefundError as exc:
            conflict = exc.error_code
        record("idempotent_replay_and_param_conflict",
               r1_replay["refund_id"] == r1["refund_id"] and created_replay is False
               and conflict == "IDEMPOTENCY_KEY_CONFLICT",
               {"same_refund": r1_replay["refund_id"] == r1["refund_id"], "conflict": conflict})

        # 3. 渠道明确失败：释放预占
        order2 = f"M5O-FAIL-{run_id}"
        m5.seed_order(order2, 5000)
        configure(f"m5-fail-{run_id}", outcome="reject")
        fail_refund, _ = m5.create_refund(
            order_no=order2, amount_minor=2000, currency="CNY",
            idempotency_key=f"m5-fail-{run_id}",
        )
        failed = m5.submit_refund(fail_refund["refund_id"])
        fail_amounts = order_amounts(order2)
        record("explicit_failure_releases_reservation",
               failed["status"] == "failed" and fail_amounts["reserved"] == 0
               and fail_amounts["settled"] == 0,
               {"status": failed["status"], "amounts": fail_amounts,
                "error": failed.get("last_error_code")})

        # 4. 超时 unknown，主动查询后成功结算
        order3 = f"M5O-TIMEOUT-{run_id}"
        m5.seed_order(order3, 8000)
        configure(f"m5-timeout-{run_id}", response="504")
        timeout_refund, _ = m5.create_refund(
            order_no=order3, amount_minor=3000, currency="CNY",
            idempotency_key=f"m5-timeout-{run_id}",
        )
        unknown = m5.submit_refund(timeout_refund["refund_id"])
        # 此脚本关闭 lifespan，手动推进渠道时钟，避免依赖调度速度。
        assert m5.channel_query(unknown["channel_refund_id"])["status"] == "processing"
        m5.settle_channel_batch(0)
        queried = m5.query_refund_with_channel(timeout_refund["refund_id"])
        timeout_amounts = order_amounts(order3)
        record("timeout_unknown_then_query_settles",
               unknown["status"] == "unknown" and queried["status"] == "succeeded"
               and timeout_amounts == {"reserved": 0, "settled": 3000, "total": 8000},
               {"unknown": unknown["status"], "final": queried["status"], "amounts": timeout_amounts})

        # 5. Webhook 签名、重复投递和乱序保护
        order4 = f"M5O-WEBHOOK-{run_id}"
        m5.seed_order(order4, 9000)
        webhook_refund, _ = m5.create_refund(
            order_no=order4, amount_minor=2500, currency="CNY",
            idempotency_key=f"m5-webhook-{run_id}",
        )
        webhook_refund = m5.submit_refund(webhook_refund["refund_id"])
        event_id = f"evt-success-{run_id}"
        success_event = {
            "event_id": event_id,
            "refund_id": webhook_refund["refund_id"],
            "event_type": "refund.succeeded",
            "event_seq": 2,
            "channel_refund_id": webhook_refund.get("channel_refund_id"),
        }
        first = client.post("/api/m5/webhooks/payment", **webhook_headers(success_event))
        duplicate = client.post("/api/m5/webhooks/payment", **webhook_headers(success_event))
        stale_event = {
            **success_event,
            "event_id": f"evt-stale-{run_id}",
            "event_seq": 1,
            "event_type": "refund.processing",
        }
        stale = client.post("/api/m5/webhooks/payment", **webhook_headers(stale_event))
        bad_sig = client.post(
            "/api/m5/webhooks/payment",
            content=json.dumps(success_event).encode(),
            headers={"X-M5-Signature": "sha256=bad"},
        )
        webhook_amounts = order_amounts(order4)
        webhook_final = m5.get_refund(webhook_refund["refund_id"])
        record("webhook_idempotency_ordering_signature",
               first.status_code == 200 and first.json()["process_status"] == "applied"
               and duplicate.json().get("duplicate") is True
               and stale.json()["process_status"] in {"ignored_stale", "ignored_terminal"}
               and bad_sig.status_code == 401
               and webhook_final["status"] == "succeeded"
               and webhook_amounts == {"reserved": 0, "settled": 2500, "total": 9000},
               {"first": first.json(), "duplicate": duplicate.json(), "stale": stale.json(),
                "bad_signature": bad_sig.status_code, "amounts": webhook_amounts})

        # 6. Webhook 与主动查询并发，只能结算一次
        order5 = f"M5O-CONC-{run_id}"
        m5.seed_order(order5, 7000)
        conc_refund, _ = m5.create_refund(
            order_no=order5, amount_minor=1800, currency="CNY",
            idempotency_key=f"m5-conc-{run_id}",
        )
        conc_refund = m5.submit_refund(conc_refund["refund_id"])
        m5.settle_channel_batch(0)
        conc_event = {
            "event_id": f"evt-conc-{run_id}",
            "refund_id": conc_refund["refund_id"],
            "channel_refund_id": conc_refund["channel_refund_id"],
            "event_type": "refund.succeeded",
            "event_seq": 1,
        }

        def webhook_call():
            return m5.handle_webhook(
                json.dumps(conc_event, separators=(",", ":")).encode(),
                webhook_headers(conc_event)["headers"]["X-M5-Signature"],
            )

        def query_call():
            time.sleep(0.02)
            return m5.query_refund_with_channel(conc_refund["refund_id"], source="reconcile")

        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(webhook_call)
            f2 = pool.submit(query_call)
            concurrent_outcomes = [f1.result(), f2.result()]
        conc_amounts = order_amounts(order5)
        transitions = state_transitions(conc_refund["refund_id"])
        success_transitions = [x for x in transitions if x["to_status"] == "succeeded"]
        record("concurrent_webhook_and_query_single_settlement",
               conc_amounts == {"reserved": 0, "settled": 1800, "total": 7000}
               and len(success_transitions) == 1,
               {"outcomes": concurrent_outcomes, "amounts": conc_amounts,
                "success_transition_count": len(success_transitions)})

        # 7. 崩溃恢复：pending 未提交任务可被扫描并提交
        order6 = f"M5O-RECOVER-{run_id}"
        m5.seed_order(order6, 4000)
        recover_refund, _ = m5.create_refund(
            order_no=order6, amount_minor=1200, currency="CNY",
            idempotency_key=f"m5-recover-{run_id}",
        )
        recovered = m5.recover_and_query_active()
        recovered_final = m5.get_refund(recover_refund["refund_id"])
        record("pending_recovery_submits_to_channel",
               recovered["selected"] >= 1 and recovered_final["status"] == "processing"
               and recovered_final["attempt_count"] >= 1,
               {"selected": recovered["selected"], "status": recovered_final["status"],
                "attempts": recovered_final["attempt_count"]})

        # 8. 对账任务可运行并返回统计
        reconciliation = m5.run_reconciliation(limit=50)
        record("reconciliation_run_completed",
               reconciliation["run_id"].startswith("M5REC") and "checked" in reconciliation,
               reconciliation)

    finally:
        server.should_exit = True

    report = {
        "schema": "m5-async-refund-verification-v1",
        "database": os.environ["DB_NAME"],
        "port": os.environ["DB_PORT"],
        "channel": os.environ["M5_CHANNEL_BASE_URL"],
        "run_id": run_id,
        "passed": sum(1 for x in results if x["passed"]),
        "total": len(results),
        "checks": results,
    }
    output = ROOT / "data" / "m5_async_refund_smoke.json"
    output.parent.mkdir(exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    print(f"saved: {output}")
    return 0 if report["passed"] == report["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
