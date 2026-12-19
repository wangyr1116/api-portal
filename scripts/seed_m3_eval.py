r"""生成 M3 对照实验工单清单（仅写入隔离测试库 api_portal_test）。

用法：
  $env:DB_NAME="api_portal_test"
  python scripts/seed_m3_eval.py --output ..\support-agent-ticket-rules\data\m3_eval_manifest.json

评测标签在 Support 仓库 data/m3_eval_cases.json，本脚本只准备业务数据和 ticket_id。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DB_NAME", "api_portal_test")

from fastapi.testclient import TestClient  # noqa: E402

from app.db import init_db, save_request_failure  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import reset_all_data  # noqa: E402

CASES_PATH = ROOT.parent / "support-agent-ticket-rules" / "data" / "m3_eval_cases.json"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--modes", default="workflow,agent")
    args = parser.parse_args()

    if os.environ.get("DB_NAME") != "api_portal_test":
        raise SystemExit("拒绝在非 api_portal_test 数据库生成评测数据")

    init_db()
    reset_all_data()
    client = TestClient(app)
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    modes = [item.strip() for item in args.modes.split(",") if item.strip()]
    manifest: list[dict] = []

    for mode in modes:
        for case in cases:
            suffix = f"{mode[:2]}-{case['case_id']}-{uuid.uuid4().hex[:10]}"
            description = case["description"]
            setup = case["setup"]
            order_no = case.get("order_no")
            if setup in {"succeeded_then_timeout_question", "refund_id_lookup", "idempotency_lookup"}:
                # 成功退款查询使用几乎无其他退款的订单，避免共享订单历史干扰“最新一笔”判断。
                order_no = "ORDER-PAID-001"
            refund_id = None
            idempotency_key = None
            request_id = None

            if setup in {"amount_over"}:
                idempotency_key = f"m3-amount-{suffix}"
                resp = client.post(
                    "/api/sandbox/refunds",
                    headers={"Idempotency-Key": idempotency_key},
                    json={"order_no": order_no, "amount_minor": 8000, "currency": "CNY"},
                )
                assert resp.status_code == 422, resp.text
                request_id = resp.json()["request_id"]

            elif setup == "idempotency_conflict":
                idempotency_key = f"m3-conflict-{suffix}"
                first = client.post(
                    "/api/sandbox/refunds",
                    headers={"Idempotency-Key": idempotency_key},
                    json={"order_no": order_no, "amount_minor": 1, "currency": "CNY"},
                )
                assert first.status_code == 201, first.text
                refund_id = first.json()["data"]["refund_id"]
                conflict = client.post(
                    "/api/sandbox/refunds",
                    headers={"Idempotency-Key": idempotency_key},
                    json={"order_no": order_no, "amount_minor": 2000, "currency": "CNY"},
                )
                assert conflict.status_code == 409, conflict.text
                request_id = conflict.json()["request_id"]

            elif setup == "unknown_evidence":
                idempotency_key = f"m3-unknown-{suffix}"
                # 模拟“退款事务已提交，但响应超时/丢失”：先有真实退款单，再补一条未知结果失败证据。
                committed = client.post(
                    "/api/sandbox/refunds",
                    headers={"Idempotency-Key": idempotency_key},
                    json={"order_no": order_no, "amount_minor": 1, "currency": "CNY"},
                )
                assert committed.status_code == 201, committed.text
                refund_id = committed.json()["data"]["refund_id"]
                request_id = uuid.uuid4().hex
                save_request_failure({
                    "request_id": request_id,
                    "method": "POST",
                    "route": "/api/sandbox/refunds",
                    "status_code": 504,
                    "error_code": "REFUND_RESULT_UNKNOWN",
                    "error_summary": "退款请求超时，数据库结果未知，需要使用原幂等键核查。",
                    "field_errors": [],
                    "observed_fields": ["order_no", "amount_minor", "idempotency_key"],
                    "missing_fields": [],
                    "business_context": {
                        "order_no": order_no,
                        "requested_amount_minor": 1,
                        "currency": "CNY",
                        "idempotency_key": idempotency_key,
                    },
                })

            elif setup in {"succeeded_then_timeout_question", "refund_id_lookup", "idempotency_lookup"}:
                idempotency_key = f"m3-success-{suffix}"
                resp = client.post(
                    "/api/sandbox/refunds",
                    headers={"Idempotency-Key": idempotency_key},
                    json={"order_no": order_no or "ORDER-PARTIAL-001", "amount_minor": 1, "currency": "CNY"},
                )
                assert resp.status_code == 201, resp.text
                refund_id = resp.json()["data"]["refund_id"]
                description = description.replace("R_PLACEHOLDER", refund_id)
                description = description.replace("IDEM_PLACEHOLDER", idempotency_key)

            # order_paid_no_refund / closed_order / no_identifier 不需要额外失败证据。
            payload = {
                "description": description,
                "order_no": order_no,
                "refund_id": refund_id if setup == "refund_id_lookup" else None,
                "idempotency_key": idempotency_key if setup in {"idempotency_lookup", "unknown_evidence"} else None,
            }
            if request_id:
                payload["request_id"] = request_id
            # 对只有退款号的场景，结构化字段也带上，模拟用户在工单表单中补充标识。
            if setup == "refund_id_lookup":
                payload["refund_id"] = refund_id
            if setup == "idempotency_lookup":
                payload["idempotency_key"] = idempotency_key

            ticket = client.post("/api/tickets", json=payload)
            assert ticket.status_code in (200, 201), ticket.text
            ticket_data = ticket.json()["data"]

            manifest.append({
                "mode": mode,
                "case_id": case["case_id"],
                "ticket_id": ticket_data["ticket_id"],
                "request_id": ticket_data.get("request_id"),
                "order_no": order_no,
                "refund_id": refund_id,
                "idempotency_key": idempotency_key,
            })

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"seeded {len(manifest)} tickets -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
