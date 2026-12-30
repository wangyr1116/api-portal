"""用隔离 MySQL、两个本机 HTTP 服务验证渠道通知及查单兜底。"""
import os
import socket
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DB_NAME"] = "delivery_check_" + uuid.uuid4().hex[:12]
os.environ.setdefault("DB_PORT", "3307")
os.environ["M5_CHANNEL_SETTLE_SECONDS"] = "1"

from app import m5_async_refunds as payments
from app.channel_delivery import MAX_ATTEMPTS, claim, deliver_one
from app.channel_faults import configure
from app.db import connect, init_db
from app.main import app


@contextmanager
def serve(application, lifespan="off"):
    with closing(socket.socket()) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(application, lifespan=lifespan, log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started:
                assert thread.is_alive() and time.monotonic() < deadline
                time.sleep(0.02)
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(8)


def sql(statement, args=()):
    with closing(connect()) as db, db.cursor() as cursor:
        cursor.execute(statement, args)
        row = cursor.fetchone() if cursor.description else None
        db.commit()
        return row


def submit(order, outcome="success"):
    configure(order, outcome, response="504")
    payments.seed_order(order, 10000)
    refund, _ = payments.create_refund(order_no=order, amount_minor=7000,
                                       currency="CNY", idempotency_key=order)
    return payments.submit_refund(refund["refund_id"])["refund_id"]


def check(order, refund_id, expected):
    refund = payments.get_refund(refund_id)
    wallet = payments.get_order(order)
    assert refund["status"] == expected and wallet["reserved_amount_minor"] == 0
    assert wallet["settled_amount_minor"] == (7000 if expected == "succeeded" else 0)
    event = sql("SELECT * FROM m5_channel_outbox WHERE refund_id=%s", (refund_id,))
    assert event["status"] == "sent", event
    received = sql("SELECT COUNT(*) AS n FROM m5_webhook_events WHERE refund_id=%s", (refund_id,))
    assert received["n"] == 1


def due():
    sql("UPDATE m5_channel_outbox SET available_at=NOW(6) WHERE status IN ('pending','sending')")


def main():
    init_db()
    payments.init_m5_schema()
    payments.init_m5_schema()
    secret = payments.WEBHOOK_SECRET
    with serve(app) as portal:
        url = portal + "/api/m5/webhooks/payment"
        os.environ["M5_WEBHOOK_URL"] = url
        with serve(payments.channel_app, "on") as channel:
            payments.CHANNEL_BASE_URL = channel
            refund = submit("ORDER-AUTO")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if sql("SELECT status FROM m5_channel_outbox WHERE refund_id=%s", (refund,)) == {"status": "sent"}:
                    break
                time.sleep(0.1)
            check("ORDER-AUTO", refund, "succeeded")
            assert payments.get_refund(refund)["query_count"] == 0
            print("PASS autonomous webhook without merchant query")

        # 停掉后台线程，精确控制每次投递和故障发生的顺序。
        with serve(payments.channel_app) as channel:
            payments.CHANNEL_BASE_URL = channel
            refund = submit("ORDER-FAIL", "failure")
            with patch.object(payments, "enqueue_terminal", side_effect=RuntimeError("outbox fault")):
                try:
                    payments.settle_channel_batch(0)
                except RuntimeError:
                    pass
            assert sql("SELECT status FROM m5_channel_refunds WHERE merchant_refund_id=%s", (refund,))["status"] == "processing"
            assert not sql("SELECT * FROM m5_channel_outbox WHERE refund_id=%s", (refund,))
            payments.settle_channel_batch(0)
            print("PASS rollback of channel result on outbox failure")
            with closing(socket.socket()) as unavailable:
                unavailable.bind(("127.0.0.1", 0))
                deliver_one(f"http://127.0.0.1:{unavailable.getsockname()[1]}/", secret)
            assert sql("SELECT status FROM m5_channel_outbox WHERE refund_id=%s", (refund,))["status"] == "pending"
            due()
            assert claim()["refund_id"] == refund
            assert claim() is None
            due()
            deliver_one(url, secret)
            check("ORDER-FAIL", refund, "failed")
            print("PASS merchant outage, expired lease, failed refund released")

            refund = submit("ORDER-LOST")
            payments.settle_channel_batch(0)
            with patch("app.channel_delivery.json.load", side_effect=TimeoutError("lost ACK")):
                deliver_one(url, secret)
            assert payments.get_refund(refund)["status"] == "succeeded"
            due()
            deliver_one(url, secret)
            check("ORDER-LOST", refund, "succeeded")
            print("PASS lost acknowledgement and duplicate delivery")

            refund = submit("ORDER-RACE")
            payments.settle_channel_batch(0)
            with ThreadPoolExecutor(max_workers=2) as pool:
                delivery = pool.submit(deliver_one, url, secret)
                query = pool.submit(payments.query_refund_with_channel, refund)
                delivery.result()
                query.result()
            check("ORDER-RACE", refund, "succeeded")
            print("PASS concurrent query and webhook single settlement")

            refund = submit("ORDER-DEAD")
            payments.settle_channel_batch(0)
            for _ in range(MAX_ATTEMPTS):
                due()
                assert deliver_one(url, secret + "-invalid")
            dead = sql("SELECT status, attempts FROM m5_channel_outbox WHERE refund_id=%s", (refund,))
            assert dead == {"status": "dead", "attempts": MAX_ATTEMPTS}
            assert claim() is None
            assert payments.get_refund(refund)["status"] == "unknown"
            assert payments.query_refund_with_channel(refund)["status"] == "succeeded"
            assert payments.get_order("ORDER-DEAD")["settled_amount_minor"] == 7000
            print("PASS failed signature retries, dead notification, merchant query recovery")


if __name__ == "__main__":
    main()
