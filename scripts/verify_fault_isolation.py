"""同样的客户端超时，两种渠道事实。只在验证端读取真值。"""
import argparse
import json
import socket
import uuid
from pathlib import Path
from contextlib import closing
from unittest.mock import patch

from verify_channel_delivery import app, init_db, payments, serve, sql
from app.channel_faults import configure
from app.tickets import async_refund_evidence
from fastapi.testclient import TestClient


def main(export=None):
    init_db()
    payments.init_m5_schema()
    client = TestClient(app)
    payments.seed_order("ORDER-PROBE", 10000)
    payload = {"order_no": "ORDER-PROBE", "amount_minor": 3000}
    headers = {"Idempotency-Key": "probe"}
    invalid = client.post("/api/m5/refunds", headers=headers, json={**payload, "scenario": "reject"})
    assert invalid.status_code == 422
    configure("probe", outcome="reject")
    sql("UPDATE m5_channel_faults SET expires_at=NOW(6) WHERE idempotency_key='probe'")
    probe = client.post("/api/m5/refunds", headers=headers, json=payload).json()["data"]
    assert "channel_scenario" not in probe
    print("PASS business API rejects scenario and omits channel_scenario")

    # 关闭自动结算和回调，固定观察时刻。模拟网络黑洞的监听端口不向渠道转发。
    with serve(payments.channel_app) as channel, closing(socket.socket()) as sink:
        sink.bind(("127.0.0.1", 0))
        sink.listen(1)
        payments.CHANNEL_BASE_URL = channel
        assert payments.submit_refund(probe["refund_id"])["status"] == "processing"
        print("PASS expired plan ignored")
        observations = []
        cases = []
        for accepted in (True, False):
            key = uuid.uuid4().hex
            order = f"ORDER-{uuid.uuid4().hex[:12]}"
            payments.seed_order(order, 10000)
            if accepted:
                configure(key, delay_ms=1500)
            refund, _ = payments.create_refund(order_no=order, amount_minor=7000,
                                               currency="CNY", idempotency_key=key)
            rid = refund["refund_id"]
            url = channel if accepted else f"http://127.0.0.1:{sink.getsockname()[1]}"
            with patch.object(payments, "CHANNEL_BASE_URL", url), patch.object(payments, "HTTP_TIMEOUT_SECONDS", 0.5):
                result = payments.submit_refund(rid)
            assert "timed out" in result["last_error_message"].lower(), result
            evidence = async_refund_evidence(rid)
            view = (result["status"], result["channel_refund_id"], evidence["order"]["reserved_amount_minor"],
                    evidence["attempts"][0]["http_status"], evidence["attempts"][0]["error_code"])
            assert view[:3] == ("unknown", None, 7000)
            observations.append(view)
            count = "SELECT COUNT(*) AS n FROM m5_channel_refunds WHERE idempotency_key=%s"
            assert sql(count, (key,))["n"] == int(accepted)
            assert not sql("SELECT 1 FROM m5_channel_faults WHERE idempotency_key=%s", (key,))
            print("PASS observed", view, "channel rows", int(accepted))
            ticket_id = sql("SELECT ticket_id FROM tickets WHERE refund_id=%s", (rid,))["ticket_id"]
            def snapshot():
                response = client.get(f"/api/tickets/{ticket_id}")
                response.raise_for_status()
                return response.json()["data"]

            before = snapshot()
            # 恢复网络后使用同一笔原退款、同一幂等键。
            payments.submit_refund(rid)
            payments.settle_channel_batch(0)
            assert payments.query_refund_with_channel(rid)["status"] == "succeeded"
            assert sql(count, (key,))["n"] == 1
            wallet = payments.get_order(order)
            assert (wallet["reserved_amount_minor"], wallet["settled_amount_minor"]) == (0, 7000)
            cases.append({"before": before, "after": snapshot(), "accepted_before_retry": accepted})
        assert observations[0] == observations[1]
        print("PASS identical selected evidence, one refund and one settlement after recovery")
        if export:
            export.mkdir(parents=True, exist_ok=True)
            # Oracle remains outside the ticket inputs. Random IDs avoid encoding fault labels.
            tickets, oracle = {}, {}
            for case in cases:
                for phase in ("before", "after"):
                    sample = uuid.uuid4().hex
                    tickets[sample] = case[phase]
                    oracle[sample] = {"phase": phase, "accepted_before_retry": case["accepted_before_retry"]}
            for name, data in (("tickets", tickets), ("oracle", oracle)):
                (export / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", type=Path)
    main(parser.parse_args().export)
