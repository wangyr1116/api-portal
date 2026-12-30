"""在隔离 MySQL 库验证渠道停启、只读查询与无人查单时的结算。"""
import os
import sys
import time
import uuid
from contextlib import closing
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ["DB_NAME"] = "channel_check_" + uuid.uuid4().hex[:12]
os.environ.setdefault("DB_PORT", "3307")
os.environ["M5_CHANNEL_SETTLE_SECONDS"] = "30"
os.environ["M5_WEBHOOK_URL"] = ""

from app.db import connect, init_db
from app.channel_faults import configure
from app.m5_async_refunds import channel_app, init_m5_schema


def statuses():
    with closing(connect()) as db, db.cursor() as cursor:
        cursor.execute("SELECT idempotency_key, status FROM m5_channel_refunds")
        return {row["idempotency_key"]: row["status"] for row in cursor.fetchall()}


def main():
    init_db()
    init_m5_schema()
    expected = {
        "timeout_then_success": "succeeded", "timeout_then_failure": "failed",
        "gateway_timeout": "processing", "accept": "succeeded",
    }
    with TestClient(channel_app) as client:
        for case in expected:
            if case != "accept":
                outcome = {"gateway_timeout":"hold", "timeout_then_failure":"failure"}.get(case, "success")
                configure(case, outcome, "504")
            response = client.post(
                "/m5-channel/refunds", headers={"Idempotency-Key": case},
                json={"order_no": "ORDER-1", "refund_id": case, "amount_minor": 7000,
                      "currency": "CNY"},
            )
            assert response.status_code == (202 if case == "accept" else 504)
            key = response.json()["channel_refund_id"]
            assert client.get(f"/m5-channel/refunds/{key}").json()["status"] == "processing"
    assert statuses() == dict.fromkeys(expected, "processing")
    print("PASS read-only GET and pending rows after shutdown")
    os.environ["M5_CHANNEL_SETTLE_SECONDS"] = "1"
    with TestClient(channel_app):
        deadline = time.monotonic() + 8
        while statuses() != expected and time.monotonic() < deadline:
            time.sleep(0.2)
        assert statuses() == expected, statuses()
        print("PASS restart without channel API calls", statuses())


if __name__ == "__main__":
    main()
