"""退款沙箱 MySQL + HTTP 集成测试。

必须在导入 app 前指定独立测试库：api_portal_test。
运行：
    $env:DB_NAME="api_portal_test"
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_refund_integration -v
"""

from __future__ import annotations

import concurrent.futures
import os
import sys
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DB_NAME"] = "api_portal_test"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect, init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.refunds import RefundError, create_refund  # noqa: E402
from app.seed import reset_all_data, seed_orders  # noqa: E402


def fetch_order(order_no: str) -> dict:
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT order_no, status, total_amount_minor, refunded_amount_minor
            FROM sandbox_orders WHERE order_no=%s
            """,
            (order_no,),
        )
        return cursor.fetchone()


def count_refunds(order_no: str | None = None, idempotency_key: str | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM refund_requests WHERE 1=1"
    params: list = []
    if order_no:
        sql += " AND order_no=%s"
        params.append(order_no)
    if idempotency_key:
        sql += " AND idempotency_key=%s"
        params.append(idempotency_key)
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(sql, params)
        return int(cursor.fetchone()["c"])


class RefundHttpIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def setUp(self):
        reset_all_data()

    def test_order_list_and_detail(self):
        response = self.client.get("/api/sandbox/orders")
        self.assertEqual(response.status_code, 200)
        orders = response.json()["data"]
        self.assertEqual(len(orders), 4)

        detail = self.client.get("/api/sandbox/orders/ORDER-PARTIAL-001")
        self.assertEqual(detail.status_code, 200)
        data = detail.json()["data"]
        self.assertEqual(data["refunded_amount_minor"], 3000)
        self.assertEqual(data["available_refund_amount_minor"], 7000)

    def test_over_refund_evidence_ticket_then_valid_refund(self):
        key = "it-over-001"
        over = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={
                "order_no": "ORDER-PARTIAL-001",
                "amount_minor": 8000,
                "currency": "CNY",
            },
        )
        self.assertEqual(over.status_code, 422)
        body = over.json()
        self.assertEqual(body["error_code"], "REFUND_AMOUNT_EXCEEDED")
        self.assertEqual(body["business_context"]["allowed_refundable_amount_minor"], 7000)
        self.assertRegex(body["request_id"], r"^[0-9a-f]{32}$")

        order = fetch_order("ORDER-PARTIAL-001")
        self.assertEqual(order["refunded_amount_minor"], 3000)
        self.assertEqual(order["status"], "partially_refunded")
        self.assertEqual(count_refunds(order_no="ORDER-PARTIAL-001"), 0)

        ticket = self.client.post(
            "/api/tickets",
            json={"request_id": body["request_id"], "description": "超额退款集成测试工单"},
        )
        self.assertEqual(ticket.status_code, 201)
        self.assertTrue(ticket.json()["created"])

        valid = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": "it-valid-001"},
            json={
                "order_no": "ORDER-PARTIAL-001",
                "amount_minor": 1000,
                "currency": "CNY",
            },
        )
        self.assertEqual(valid.status_code, 201)
        refund = valid.json()["data"]
        self.assertEqual(refund["amount_minor"], 1000)

        order = fetch_order("ORDER-PARTIAL-001")
        self.assertEqual(order["refunded_amount_minor"], 4000)
        self.assertEqual(order["status"], "partially_refunded")

        history = self.client.get(
            "/api/sandbox/orders/ORDER-PARTIAL-001/refunds"
        )
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.json()["data"]), 1)

    def test_full_refund_and_original_idempotent_replay_after_refunded(self):
        first_key = "it-full-first"
        first = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": first_key},
            json={
                "order_no": "ORDER-PAID-001",
                "amount_minor": 10000,
                "currency": "CNY",
            },
        )
        self.assertEqual(first.status_code, 201)
        refund_id = first.json()["data"]["refund_id"]

        order = fetch_order("ORDER-PAID-001")
        self.assertEqual(order["refunded_amount_minor"], 10000)
        self.assertEqual(order["status"], "refunded")

        replay = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": first_key},
            json={
                "order_no": "ORDER-PAID-001",
                "amount_minor": 10000,
                "currency": "CNY",
            },
        )
        self.assertEqual(replay.status_code, 200)
        self.assertFalse(replay.json()["created"])
        self.assertEqual(replay.json()["data"]["refund_id"], refund_id)
        self.assertEqual(count_refunds(idempotency_key=first_key), 1)

    def test_same_key_different_body_conflict(self):
        key = "it-idem-conflict"
        first = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={"order_no": "ORDER-PAID-001", "amount_minor": 1000, "currency": "CNY"},
        )
        self.assertEqual(first.status_code, 201)

        conflict = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={"order_no": "ORDER-PAID-001", "amount_minor": 2000, "currency": "CNY"},
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()["error_code"], "IDEMPOTENCY_KEY_CONFLICT")
        self.assertEqual(count_refunds(idempotency_key=key), 1)

    def test_unknown_order_closed_order_and_invalid_amount(self):
        unknown = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": "it-unknown"},
            json={"order_no": "ORDER-MISSING", "amount_minor": 100, "currency": "CNY"},
        )
        self.assertEqual(unknown.status_code, 404)
        self.assertEqual(unknown.json()["error_code"], "ORDER_NOT_FOUND")

        closed_order = self.client.get("/api/sandbox/orders/ORDER-CLOSED-001")
        self.assertEqual(closed_order.status_code, 200)
        closed_order_data = closed_order.json()["data"]
        self.assertFalse(closed_order_data["refundable"])
        self.assertIn("关闭", closed_order_data["refund_block_reason"])

        closed = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": "it-closed"},
            json={"order_no": "ORDER-CLOSED-001", "amount_minor": 100, "currency": "CNY"},
        )
        self.assertEqual(closed.status_code, 409)
        self.assertEqual(closed.json()["error_code"], "INVALID_ORDER_STATUS")
        self.assertEqual(fetch_order("ORDER-CLOSED-001")["refunded_amount_minor"], 0)

        invalid = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": "it-invalid"},
            json={"order_no": "ORDER-PAID-001", "amount_minor": 10.5, "currency": "CNY"},
        )
        self.assertEqual(invalid.status_code, 422)
        self.assertEqual(invalid.json()["error_code"], "VALIDATION_ERROR")
        self.assertRegex(invalid.json()["request_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(count_refunds(order_no="ORDER-PAID-001"), 0)

    def test_concurrent_same_idempotency_key_creates_one_refund(self):
        def submit(_):
            return create_refund(
                order_no="ORDER-PAID-001",
                amount_minor=1000,
                currency="CNY",
                idempotency_key="it-concurrent-same-key",
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(8)))

        refund_ids = {refund["refund_id"] for refund, _ in results}
        created_flags = [created for _, created in results]
        self.assertEqual(len(refund_ids), 1)
        self.assertEqual(sum(created_flags), 1)
        self.assertEqual(count_refunds(idempotency_key="it-concurrent-same-key"), 1)
        self.assertEqual(fetch_order("ORDER-PAID-001")["refunded_amount_minor"], 1000)

    def test_concurrent_different_refunds_cannot_exceed_balance(self):
        barrier = threading.Barrier(2)

        def submit(amount_and_key):
            amount, key = amount_and_key
            barrier.wait(timeout=10)
            try:
                refund, created = create_refund(
                    order_no="ORDER-PAID-001",
                    amount_minor=amount,
                    currency="CNY",
                    idempotency_key=key,
                )
                return "success", refund["refund_id"], created
            except RefundError as exc:
                return exc.error_code, None, False

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    submit,
                    [(6000, "it-concurrent-a"), (6000, "it-concurrent-b")],
                )
            )

        codes = sorted(item[0] for item in results)
        self.assertIn("REFUND_AMOUNT_EXCEEDED", codes)
        self.assertEqual(count_refunds(order_no="ORDER-PAID-001"), 1)
        order = fetch_order("ORDER-PAID-001")
        self.assertLessEqual(order["refunded_amount_minor"], 10000)
        self.assertEqual(order["refunded_amount_minor"], 6000)

    def test_seed_orders_preserves_existing_refund(self):
        create_refund(
            order_no="ORDER-PAID-001",
            amount_minor=4000,
            currency="CNY",
            idempotency_key="it-seed-preserve",
        )
        seed_orders()

        order = fetch_order("ORDER-PAID-001")
        self.assertEqual(order["refunded_amount_minor"], 4000)
        self.assertEqual(order["status"], "partially_refunded")
        self.assertEqual(count_refunds(idempotency_key="it-seed-preserve"), 1)

    def test_transaction_failure_rolls_back_refund_and_order_update(self):
        with patch("app.refunds._apply_refund_to_order", side_effect=RuntimeError("injected failure")):
            with self.assertRaises(RuntimeError):
                create_refund(
                    order_no="ORDER-PAID-001",
                    amount_minor=1000,
                    currency="CNY",
                    idempotency_key="it-rollback",
                )

        self.assertEqual(count_refunds(idempotency_key="it-rollback"), 0)
        order = fetch_order("ORDER-PAID-001")
        self.assertEqual(order["refunded_amount_minor"], 0)
        self.assertEqual(order["status"], "paid")


if __name__ == "__main__":
    unittest.main()
