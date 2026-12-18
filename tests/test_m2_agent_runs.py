"""M2 AgentRun、工单状态机和受控复测用例的 MySQL/HTTP 集成测试。"""

from __future__ import annotations

import os
import sys
import unittest
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ["DB_NAME"] = "api_portal_test"

from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect, init_db, save_request_failure  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import reset_all_data  # noqa: E402


def fetch_scalar(sql: str, params=()):
    with connect() as connection, connection.cursor() as cursor:
        cursor.execute(sql, params)
        row = cursor.fetchone()
    return next(iter(row.values())) if row else None


class M2AgentRunIntegrationTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def setUp(self):
        reset_all_data()

    def create_over_refund_ticket(self, key: str = "m2-over-key"):
        response = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={
                "order_no": "ORDER-PARTIAL-001",
                "amount_minor": 8000,
                "currency": "CNY",
            },
        )
        self.assertEqual(response.status_code, 422)
        request_id = response.json()["request_id"]

        ticket = self.client.post(
            "/api/tickets",
            json={"request_id": request_id, "description": "M2 超额退款工单"},
        )
        self.assertEqual(ticket.status_code, 201)
        return request_id, ticket.json()["data"]["ticket_id"]

    def start_run(self, ticket_id: str, run_id: str):
        response = self.client.post(
            f"/api/tickets/{ticket_id}/agent-runs",
            json={"run_id": run_id, "task_id": f"task-{run_id}"},
        )
        self.assertIn(response.status_code, (200, 201))
        return response.json()["data"]

    def test_amount_case_uses_isolated_order_and_idempotent_finalize(self):
        request_id, ticket_id = self.create_over_refund_ticket("m2-over-a")
        run_id = uuid.uuid4().hex
        self.start_run(ticket_id, run_id)

        executed = self.client.post(
            "/api/agent/replay-cases/execute",
            json={
                "case_type": "amount_exceeded_corrected",
                "request_id": request_id,
                "run_id": run_id,
            },
        )
        self.assertEqual(executed.status_code, 200)
        result = executed.json()["data"]
        self.assertEqual(result["status"], "replay_passed")
        self.assertTrue(all(item["passed"] for item in result["assertions"]))
        test_order = result["replay_request"]["body"]["order_no"]
        self.assertNotEqual(test_order, "ORDER-PARTIAL-001")

        original_refunded = fetch_scalar(
            "SELECT refunded_amount_minor FROM sandbox_orders WHERE order_no=%s",
            ("ORDER-PARTIAL-001",),
        )
        self.assertEqual(original_refunded, 3000)

        repeated = self.client.post(
            "/api/agent/replay-cases/execute",
            json={"case_type": "amount_exceeded_corrected", "request_id": request_id, "run_id": run_id},
        ).json()["data"]
        self.assertEqual(repeated["status"], "replay_passed")
        self.assertFalse(repeated["replay_response"]["created"])
        self.assertEqual(repeated["replay_response"]["refund"]["refund_id"],
                         result["replay_response"]["refund"]["refund_id"])

        final = self.client.post(
            f"/api/agent/runs/{run_id}/finalize",
            json={
                "status": "replay_passed",
                "diagnosis": "超额退款可按服务端可退金额在隔离订单复测。",
                "action": result["action"],
                "replay_case": result["case_type"],
                "replay_request": result["replay_request"],
                "replay_response": result["replay_response"],
                "assertions": result["assertions"],
            },
        )
        self.assertEqual(final.status_code, 200)
        self.assertTrue(final.json()["ticket_status_changed"])
        self.assertEqual(final.json()["data"]["status"], "replay_passed")

        ticket = self.client.get(f"/api/tickets/{ticket_id}").json()["data"]
        self.assertEqual(ticket["status"], "pending_user_verification")

        # 相同 run 重复回填：不更新、不重复迁移。
        duplicate = self.client.post(
            f"/api/agent/runs/{run_id}/finalize",
            json={"status": "failed", "diagnosis": "迟到的不同结论"},
        )
        self.assertFalse(duplicate.json()["updated"])
        self.assertEqual(duplicate.json()["data"]["status"], "replay_passed")

        confirmed = self.client.post(
            f"/api/tickets/{ticket_id}/verification",
            json={"result": "confirmed"},
        )
        self.assertEqual(confirmed.status_code, 200)
        self.assertEqual(confirmed.json()["data"]["status"], "resolved")

        # 已结案后新 run 的迟到失败回调只保存 run，不重开工单。
        late_run = uuid.uuid4().hex
        self.start_run(ticket_id, late_run)
        late = self.client.post(
            f"/api/agent/runs/{late_run}/finalize",
            json={"status": "failed", "diagnosis": "结案后的迟到失败"},
        )
        self.assertEqual(late.status_code, 200)
        self.assertFalse(late.json()["ticket_status_changed"])
        resolved = self.client.get(f"/api/tickets/{ticket_id}").json()["data"]
        self.assertEqual(resolved["status"], "resolved")

        runs = self.client.get(f"/api/tickets/{ticket_id}/agent-runs")
        self.assertEqual(runs.status_code, 200)
        self.assertEqual(len(runs.json()["data"]), 2)

    def test_idempotency_conflict_is_blocked_without_new_refund(self):
        key = "m2-conflict-key"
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
        request_id = conflict.json()["request_id"]
        ticket = self.client.post(
            "/api/tickets",
            json={"request_id": request_id, "description": "幂等参数冲突"},
        ).json()["data"]

        run_id = uuid.uuid4().hex
        self.start_run(ticket["ticket_id"], run_id)
        executed = self.client.post(
            "/api/agent/replay-cases/execute",
            json={
                "case_type": "idempotency_conflict_query",
                "request_id": request_id,
                "run_id": run_id,
            },
        )
        result = executed.json()["data"]
        self.assertEqual(result["status"], "blocked")
        self.assertIsNone(result["replay_request"])

        final = self.client.post(
            f"/api/agent/runs/{run_id}/finalize",
            json={"status": "blocked", "diagnosis": result["message"]},
        )
        self.assertEqual(final.json()["data"]["status"], "blocked")
        current = self.client.get(f"/api/tickets/{ticket['ticket_id']}").json()["data"]
        self.assertEqual(current["status"], "investigating")
        self.assertEqual(
            fetch_scalar("SELECT COUNT(*) FROM refund_requests WHERE idempotency_key=%s", (key,)),
            1,
        )

    def test_unknown_result_replay_uses_original_refund(self):
        key = "m2-unknown-key"
        refund = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={
                "order_no": "ORDER-PARTIAL-001",
                "amount_minor": 2000,
                "currency": "CNY",
            },
        ).json()["data"]

        request_id = uuid.uuid4().hex
        save_request_failure({
            "request_id": request_id,
            "method": "POST",
            "route": "/api/sandbox/refunds",
            "status_code": 504,
            "error_code": "REFUND_RESULT_UNKNOWN",
            "error_summary": "退款可能已提交，但调用方未收到响应。",
            "field_errors": [],
            "observed_fields": ["order_no", "amount_minor", "currency"],
            "missing_fields": [],
            "business_context": {
                "order_no": "ORDER-PARTIAL-001",
                "requested_amount_minor": 2000,
                "currency": "CNY",
                "idempotency_key": key,
                "existing_refund_id": refund["refund_id"],
            },
        })
        ticket_id = self.client.post(
            "/api/tickets",
            json={"request_id": request_id, "description": "退款响应超时，结果不确定"},
        ).json()["data"]["ticket_id"]

        run_id = uuid.uuid4().hex
        self.start_run(ticket_id, run_id)
        executed = self.client.post(
            "/api/agent/replay-cases/execute",
            json={
                "case_type": "unknown_result_replay",
                "request_id": request_id,
                "run_id": run_id,
            },
        )
        result = executed.json()["data"]
        self.assertEqual(result["status"], "replay_passed")
        self.assertEqual(
            result["replay_response"]["refund"]["refund_id"],
            refund["refund_id"],
        )
        self.assertEqual(
            fetch_scalar("SELECT COUNT(*) FROM refund_requests WHERE idempotency_key=%s", (key,)),
            1,
        )

    def test_duplicate_start_returns_same_run(self):
        request_id, ticket_id = self.create_over_refund_ticket("m2-over-dup")
        run_id = uuid.uuid4().hex
        first = self.start_run(ticket_id, run_id)
        second = self.client.post(
            f"/api/tickets/{ticket_id}/agent-runs",
            json={"run_id": run_id},
        )
        self.assertEqual(second.status_code, 200)
        self.assertFalse(second.json()["created"])
        self.assertEqual(first["run_id"], second.json()["data"]["run_id"])

    def test_replay_rejects_mismatched_run_and_case(self):
        request_id, ticket_id = self.create_over_refund_ticket("m2-bind-first")
        other_request_id, _ = self.create_over_refund_ticket("m2-bind-second")
        run_id = uuid.uuid4().hex
        self.start_run(ticket_id, run_id)
        for case_type, evidence_id, execution_id, expected in (
            ("amount_exceeded_corrected", other_request_id, run_id, 409),
            ("unknown_result_replay", request_id, run_id, 409),
            ("amount_exceeded_corrected", request_id, uuid.uuid4().hex, 404),
        ):
            with self.subTest(case_type=case_type, execution_id=execution_id):
                response = self.client.post(
                    "/api/agent/replay-cases/execute",
                    json={"case_type": case_type, "request_id": evidence_id, "run_id": execution_id},
                )
                self.assertEqual(response.status_code, expected)
        self.assertEqual(fetch_scalar("SELECT COUNT(*) FROM refund_requests"), 0)


if __name__ == "__main__":
    unittest.main()
