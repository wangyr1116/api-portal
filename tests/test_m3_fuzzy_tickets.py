"""M3 模糊工单、可空证据和只读诊断查询的集成测试。"""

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

from app.db import init_db  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import reset_all_data  # noqa: E402


class M3FuzzyTicketTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        cls.client = TestClient(app)

    def setUp(self):
        reset_all_data()

    def test_run_id_cannot_be_reused_for_another_ticket(self):
        first = self.client.post("/api/tickets", json={"description": "first"}).json()["data"]
        second = self.client.post("/api/tickets", json={"description": "second"}).json()["data"]
        run_id = uuid.uuid4().hex
        self.assertEqual(self.client.post(f"/api/tickets/{first['ticket_id']}/agent-runs",
                                          json={"run_id": run_id}).status_code, 201)
        self.assertEqual(self.client.post(f"/api/tickets/{second['ticket_id']}/agent-runs",
                                          json={"run_id": run_id}).status_code, 409)

    def test_fuzzy_ticket_without_request_id_can_start_and_block_run(self):
        payload = {
            "description": "退款接口超时，不确定是否成功，目前只有订单号 ORDER-PAID-001。",
            "order_no": "ORDER-PAID-001",
            "submission_key": "m3-submission-test-1",
        }
        created = self.client.post("/api/tickets", json=payload)
        self.assertEqual(created.status_code, 201, created.text)
        ticket = created.json()["data"]
        self.assertIsNone(ticket["request_id"])
        self.assertEqual(ticket["ticket_kind"], "user_report")
        self.assertTrue(
            any(link["evidence_type"] == "order" and link["evidence_ref"] == "ORDER-PAID-001"
                for link in ticket["evidence_links"])
        )

        repeated = self.client.post("/api/tickets", json=payload)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.json()["data"]["ticket_id"], ticket["ticket_id"])

        failure = self.client.get(f"/api/tickets/{ticket['ticket_id']}/failure")
        self.assertEqual(failure.status_code, 200)
        self.assertIsNone(failure.json()["data"])

        link = self.client.post(
            f"/api/tickets/{ticket['ticket_id']}/evidence-links",
            json={
                "evidence_type": "idempotency_key",
                "evidence_ref": "idem-discovered-1",
                "source": "discovered",
                "discovered_by": "workflow",
            },
        )
        self.assertEqual(link.status_code, 200, link.text)
        links = self.client.get(f"/api/tickets/{ticket['ticket_id']}/evidence-links")
        self.assertEqual(links.status_code, 200)
        self.assertTrue(
            any(item["evidence_ref"] == "idem-discovered-1" for item in links.json()["data"])
        )

        run_id = uuid.uuid4().hex
        started = self.client.post(
            f"/api/tickets/{ticket['ticket_id']}/agent-runs",
            json={"run_id": run_id, "task_id": f"task-{run_id}", "action": "m3_workflow"},
        )
        self.assertIn(started.status_code, (200, 201), started.text)

        finalized = self.client.post(
            f"/api/agent/runs/{run_id}/finalize",
            json={
                "status": "blocked",
                "diagnosis": "证据不足，需要补充请求编号或幂等键。",
                "action": "m3_workflow_request_more_info",
                "assertions": [],
            },
        )
        self.assertEqual(finalized.status_code, 200, finalized.text)
        detail = self.client.get(f"/api/tickets/{ticket['ticket_id']}").json()["data"]
        self.assertEqual(detail["status"], "investigating")

    def test_report_page_keeps_submission_key_during_retry(self):
        html = (ROOT / "static" / "report.html").read_text(encoding="utf-8")
        self.assertIn("draftSubmissionKey", html)
        self.assertIn("submittingReport", html)
        self.assertNotIn("submission_key: crypto.randomUUID()", html)

    def test_idempotency_failure_and_refund_lookup(self):
        key = f"m3-idem-{uuid.uuid4().hex}"
        first = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={"order_no": "ORDER-PARTIAL-001", "amount_minor": 1000, "currency": "CNY"},
        )
        self.assertEqual(first.status_code, 201, first.text)
        refund_id = first.json()["data"]["refund_id"]

        conflict = self.client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json={"order_no": "ORDER-PARTIAL-001", "amount_minor": 2000, "currency": "CNY"},
        )
        self.assertEqual(conflict.status_code, 409)
        request_id = conflict.json()["request_id"]

        by_key = self.client.get(f"/api/sandbox/refunds/by-idempotency-key/{key}")
        self.assertEqual(by_key.status_code, 200)
        self.assertEqual(by_key.json()["data"]["refund_id"], refund_id)

        failure_by_key = self.client.get(f"/api/request-failures/by-idempotency-key/{key}")
        self.assertEqual(failure_by_key.status_code, 200)
        self.assertEqual(failure_by_key.json()["data"]["request_id"], request_id)

        by_refund_id = self.client.get(f"/api/sandbox/refunds/{refund_id}")
        self.assertEqual(by_refund_id.status_code, 200)
        self.assertEqual(by_refund_id.json()["data"]["idempotency_key"], key)


if __name__ == "__main__":
    unittest.main()
