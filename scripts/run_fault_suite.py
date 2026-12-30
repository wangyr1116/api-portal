"""Local deterministic HTTP/MySQL fault suite. Only export inputs/ to a diagnostic runner."""
import argparse
import json
import random
import time
import uuid
from pathlib import Path

from verify_channel_delivery import app, check, configure, deliver_one, payments, serve, sql
from verify_fault_isolation import main as timeout_pair
from fastapi.testclient import TestClient

CASES = {
    "delay_then_query": {"webhook_delay_ms": 1500},
    "unavailable_once": {"webhook": "fail", "attempts": 1},
    "lost_ack_once": {"webhook": "lost_ack", "attempts": 1},
    "failed_refund": {"outcome": "failure"},
    "still_processing": {"outcome": "hold"},
}


def run_case(name, plan, url, client, tickets, labels):
    key, order = uuid.uuid4().hex, uuid.uuid4().hex
    payments.seed_order(order, 10000)
    configure(key, response="504", **plan)
    refund, _ = payments.create_refund(order_no=order, amount_minor=7000, currency="CNY", idempotency_key=key)
    rid = refund["refund_id"]
    assert payments.submit_refund(rid)["status"] == "unknown"
    tid = sql("SELECT ticket_id FROM tickets WHERE refund_id=%s", (rid,))["ticket_id"]

    def snapshot(phase, status):
        ticket = client.get(f"/api/tickets/{tid}").json()["data"]
        actual = ticket["async_refund_evidence"]["refund"]["status"]
        assert actual == status, (actual, status)
        assert not any(field in json.dumps(ticket) for field in
                       ("webhook_mode", "fault_attempts", "webhook_delay_ms", "lost_ack", "sandbox:"))
        sample = uuid.uuid4().hex
        tickets[sample] = ticket
        labels[sample] = dict(case=name, phase=phase, status=status)

    def event():
        return sql("SELECT * FROM m5_channel_outbox WHERE refund_id=%s", (rid,))

    def send():
        return deliver_one(url, payments.WEBHOOK_SECRET)

    snapshot("before", "unknown")
    payments.settle_channel_batch(0)
    if name == "still_processing":
        assert not event()
        status = payments.query_refund_with_channel(rid)["status"]
        assert status in ("processing", "unknown")
        assert payments.get_order(order)["reserved_amount_minor"] == 7000
        snapshot("after", status)
        return
    if name == "delay_then_query":
        assert not send() and event()["attempts"] == 0
        assert payments.query_refund_with_channel(rid)["status"] == "succeeded"
    elif plan.get("attempts"):
        assert send() and event()["status"] == "pending"
        observed = "succeeded" if name == "lost_ack_once" else "unknown"
        snapshot("retry_pending", observed)
        received = sql("SELECT COUNT(*) AS n FROM m5_webhook_events WHERE refund_id=%s", (rid,))
        assert received["n"] == int(name == "lost_ack_once")
    deadline = time.monotonic() + 6
    while not send():
        assert time.monotonic() < deadline
        time.sleep(0.1)
    assert event()["attempts"] == 1 + plan.get("attempts", 0)
    expected = "failed" if name == "failed_refund" else "succeeded"
    check(order, rid, expected)
    snapshot("after", expected)


def run(root):
    if not __debug__:
        raise RuntimeError("Assertions required")
    root.mkdir(parents=True, exist_ok=False)
    private = root / "private"
    pair = private / "pair"
    timeout_pair(pair)
    tickets = json.loads((pair / "tickets.json").read_text(encoding="utf8"))
    labels = json.loads((pair / "oracle.json").read_text(encoding="utf8"))
    for label in labels.values():
        label["case"] = "response_timeout" if label["accepted_before_retry"] else "not_forwarded"
        label["status"] = "unknown" if label["phase"] == "before" else "succeeded"
    # The pair deliberately leaves undelivered events. Drain these before measuring claim order.
    client = TestClient(app)
    with serve(app) as portal, serve(payments.channel_app) as channel:
        payments.CHANNEL_BASE_URL = channel
        url = portal + "/api/m5/webhooks/payment"
        while deliver_one(url, payments.WEBHOOK_SECRET):
            pass
        assert not sql("SELECT 1 FROM m5_channel_outbox WHERE status <> 'sent'")
        for name, plan in CASES.items():
            run_case(name, plan, url, client, tickets, labels)
            print("PASS", name)
    inputs = root / "inputs"
    inputs.mkdir()
    # Random IDs and shuffled order keep the fault names and case sequence out of the input.
    samples = list(tickets)
    random.SystemRandom().shuffle(samples)
    (private / "oracle.json").write_text(json.dumps(labels, indent=2), encoding="utf8")
    (inputs / "tickets.json").write_text(json.dumps({k: tickets[k] for k in samples}, ensure_ascii=False), encoding="utf8")
    print("PASS", len(set(item["case"] for item in labels.values())), "cases,", len(samples), "snapshots")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path, help="new directory outside the service repositories")
    run(parser.parse_args().output)
