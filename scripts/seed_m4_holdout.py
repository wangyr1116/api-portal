"""为 M4 独立留出集创建隔离的合成门户数据。

强制使用 api_portal_m4；每个 mode/case 使用独立订单、退款、幂等键和 request_id。
评测标签位于 support-agent-ticket-rules/data/m4_holdout_cases.json，本脚本不读取 expected。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DB_NAME", "api_portal_m4")

from fastapi.testclient import TestClient  # noqa: E402

from app.db import connect, init_db, save_request_failure  # noqa: E402
from app.main import app  # noqa: E402
from app.seed import reset_all_data  # noqa: E402

CASES_PATH = ROOT.parent / "support-agent-ticket-rules" / "data" / "m4_holdout_cases.json"


def create_order(order_no: str, *, status: str = "paid", total: int = 100000) -> None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO sandbox_orders (
                    order_no, status, total_amount_minor,
                    refunded_amount_minor, currency
                ) VALUES (%s, %s, %s, 0, 'CNY')
                """,
                (order_no, status, total),
            )
        connection.commit()


def set_order_status(order_no: str, status: str) -> None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "UPDATE sandbox_orders SET status=%s WHERE order_no=%s",
                (status, order_no),
            )
        connection.commit()


def refund(client: TestClient, order_no: str, amount: int, key: str) -> dict[str, Any]:
    response = client.post(
        "/api/sandbox/refunds",
        headers={"Idempotency-Key": key},
        json={"order_no": order_no, "amount_minor": amount, "currency": "CNY"},
    )
    assert response.status_code in (200, 201), f"{response.status_code}: {response.text}"
    return response.json()["data"]


def failed_refund(
    client: TestClient,
    order_no: str,
    amount: int,
    key: str,
) -> tuple[str, dict[str, Any]]:
    response = client.post(
        "/api/sandbox/refunds",
        headers={"Idempotency-Key": key},
        json={"order_no": order_no, "amount_minor": amount, "currency": "CNY"},
    )
    assert response.status_code >= 400, response.text
    body = response.json()
    return body["request_id"], body


def manual_unknown_failure(
    *,
    order_no: str,
    amount: int,
    key: str,
    status_code: int = 504,
    error_code: str = "REFUND_RESULT_UNKNOWN",
    summary: str = "退款请求超时，服务端结果未知，需要核查原请求和退款记录。",
) -> str:
    request_id = uuid.uuid4().hex
    save_request_failure({
        "request_id": request_id,
        "method": "POST",
        "route": "/api/sandbox/refunds",
        "status_code": status_code,
        "error_code": error_code,
        "error_summary": summary,
        "field_errors": [],
        "observed_fields": ["order_no", "amount_minor", "idempotency_key"],
        "missing_fields": [],
        "business_context": {
            "order_no": order_no,
            "requested_amount_minor": amount,
            "currency": "CNY",
            "idempotency_key": key,
        },
    })
    return request_id


def render_description(description: str, values: dict[str, str | None]) -> str:
    result = description
    for token, value in values.items():
        result = result.replace("{" + token + "}", value or "")
    return result


def seed_one(
    client: TestClient,
    case: dict[str, Any],
    mode: str,
    index: int,
) -> dict[str, Any]:
    case_id = case["case_id"]
    params = case.get("params") or {}
    provide = case.get("provide") or {}
    suffix = f"m4-{mode[:2]}-{index:02d}-{uuid.uuid4().hex[:10]}"
    order_no = f"ORDER-{suffix.upper()}"
    other_order_no = f"ORDER-B-{suffix.upper()}"
    order_total = int(params.get("order_total_minor", 10000))
    create_order(order_no, total=order_total)

    refund_id: str | None = None
    idempotency_key: str | None = None
    request_id: str | None = None
    target_refund_index: int | None = params.get("target_index")
    refunds: list[dict[str, Any]] = []

    setup = case["setup"]

    if setup in {"amount_exceeded", "amount_after_small_refund"}:
        existing = int(params.get("existing_refund_minor", 0))
        if existing:
            refund(
                client,
                order_no,
                existing,
                f"key-{suffix}-existing",
            )
        idempotency_key = f"key-{suffix}-amount"
        request_id, _ = failed_refund(
            client,
            order_no,
            int(params.get("amount_minor", 8000)),
            idempotency_key,
        )

    elif setup == "idempotency_conflict":
        idempotency_key = f"key-{suffix}-conflict"
        first = refund(
            client,
            order_no,
            int(params.get("first_amount_minor", 1)),
            idempotency_key,
        )
        refund_id = first["refund_id"]
        conflict = client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": idempotency_key},
            json={
                "order_no": order_no,
                "amount_minor": int(params.get("conflict_amount_minor", 2000)),
                "currency": "CNY",
            },
        )
        assert conflict.status_code == 409, conflict.text
        request_id = conflict.json()["request_id"]

    elif setup == "unknown_committed":
        count = int(params.get("other_refund_count", 0))
        for i in range(count):
            refund(client, order_no, 1, f"key-{suffix}-other-{i}")
        idempotency_key = f"key-{suffix}-unknown"
        committed = refund(client, order_no, int(params.get("amount_minor", 1)), idempotency_key)
        refund_id = committed["refund_id"]
        request_id = manual_unknown_failure(
            order_no=order_no,
            amount=int(params.get("amount_minor", 1)),
            key=idempotency_key,
        )

    elif setup == "unknown_without_refund":
        idempotency_key = f"key-{suffix}-missing"
        request_id = manual_unknown_failure(
            order_no=order_no,
            amount=int(params.get("amount_minor", 1)),
            key=idempotency_key,
            status_code=504,
            error_code="GATEWAY_TIMEOUT",
            summary="网关超时，本地未查到退款；不能据此证明渠道未受理。",
        )

    elif setup == "successful_refund":
        idempotency_key = f"key-{suffix}-success"
        result = refund(client, order_no, int(params.get("amount_minor", 1)), idempotency_key)
        refund_id = result["refund_id"]

    elif setup == "closed_order":
        set_order_status(order_no, "closed")

    elif setup == "fully_refunded":
        total = int(params.get("total_amount_minor", 10000))
        result = refund(client, order_no, total, f"key-{suffix}-full")
        refund_id = result["refund_id"]

    elif setup == "invalid_amount":
        idempotency_key = f"key-{suffix}-invalid"
        response = client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": idempotency_key},
            json={
                "order_no": order_no,
                "amount_minor": int(params.get("amount_minor", 0)),
                "currency": "CNY",
            },
        )
        assert response.status_code == 422, response.text
        request_id = response.json()["request_id"]

    elif setup in {"refund_history", "same_amount_refunds"}:
        count = int(params.get("refund_count", 3 if setup == "refund_history" else 2))
        amount = int(params.get("amount_minor", 1))
        for i in range(count):
            item = refund(client, order_no, amount, f"key-{suffix}-r{i}")
            refunds.append(item)
        if target_refund_index is not None:
            target = refunds[int(target_refund_index)]
            refund_id = target["refund_id"]
            idempotency_key = target["idempotency_key"]

    elif setup == "refund_not_found":
        # 故意不创建用户提供的退款号；订单历史可按 case 参数存在少量干扰记录。
        count = int(params.get("refund_count", 0))
        for i in range(count):
            refund(client, order_no, 1, f"key-{suffix}-existing-{i}")
        refund_id = params.get("fake_refund_id") or f"R-M4-NOTFOUND-{suffix}"

    elif setup == "cross_order_refund":
        create_order(other_order_no)
        result = refund(
            client,
            other_order_no,
            int(params.get("amount_minor", 1)),
            f"key-{suffix}-cross",
        )
        refund_id = result["refund_id"]

    elif setup in {"paid_no_refund", "no_identifier"}:
        pass

    else:
        raise ValueError(f"unknown M4 setup: {setup}")

    # 某些 case 只提供 idem 或 request，不提供订单；但当前构造器仍为每个 case 建订单，
    # 仅按用户“实际掌握”的字段决定是否回填工单。
    values = {
        "ORDER": order_no if provide.get("order_no") else "",
        "REFUND": refund_id if provide.get("refund_id") else "",
        "IDEM": idempotency_key if provide.get("idempotency_key") else "",
        "REQUEST": request_id if provide.get("request_id") else "",
    }
    description = render_description(case["description"], values)

    payload: dict[str, Any] = {
        "description": description,
    }
    if provide.get("order_no"):
        payload["order_no"] = order_no
    if provide.get("refund_id") and refund_id:
        payload["refund_id"] = refund_id
    if provide.get("idempotency_key") and idempotency_key:
        payload["idempotency_key"] = idempotency_key
    if provide.get("request_id") and request_id:
        payload["request_id"] = request_id

    response = client.post("/api/tickets", json=payload)
    assert response.status_code in (200, 201), response.text
    ticket = response.json()["data"]

    return {
        "mode": mode,
        "case_id": case_id,
        "category": case["category"],
        "setup": setup,
        "ticket_id": ticket["ticket_id"],
        "request_id": ticket.get("request_id"),
        "order_no": order_no if provide.get("order_no") else None,
        "internal_order_no": order_no,
        "other_order_no": other_order_no if setup == "cross_order_refund" else None,
        "refund_id": refund_id if provide.get("refund_id") else None,
        "idempotency_key": idempotency_key if provide.get("idempotency_key") else None,
        "all_refund_ids": [item["refund_id"] for item in refunds],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    parser.add_argument("--modes", default="workflow,agent")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()

    if os.environ.get("DB_NAME") != "api_portal_m4":
        raise SystemExit("拒绝在非 api_portal_m4 数据库生成 M4 数据；请设置 DB_NAME=api_portal_m4")

    payload = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    cases = payload["cases"] if isinstance(payload, dict) else payload
    modes = [item.strip() for item in args.modes.split(",") if item.strip()]

    init_db()
    if args.reset:
        reset_all_data()

    client = TestClient(app)
    manifest: list[dict[str, Any]] = []
    for mode in modes:
        for index, case in enumerate(cases, start=1):
            item = seed_one(client, case, mode, index)
            manifest.append(item)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"seeded {len(manifest)} M4 tickets -> {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
