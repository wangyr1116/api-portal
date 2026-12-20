"""M4 数据库与门户边界检查（仅 api_portal_m4）。

检查：
- tickets.request_id 可空、来源类型/幂等键/业务标识字段存在；
- 模糊主动报障可用同一 submission_key 幂等重复提交；
- 证据关联可写入并重新查询；
- 播种集中存在无 request_id 工单。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.db import connect  # noqa: E402


def http(method: str, url: str, payload: dict | None = None) -> dict:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def scalar(row) -> Any:
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def column(cursor, table: str, name: str) -> dict:
    cursor.execute(
        """
        SELECT COLUMN_NAME, IS_NULLABLE, COLUMN_TYPE, COLUMN_KEY
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s AND COLUMN_NAME=%s
        """,
        (os.environ["DB_NAME"], table, name),
    )
    row = cursor.fetchone()
    if not row:
        raise AssertionError(f"missing column {table}.{name}")
    values = list(row.values()) if isinstance(row, dict) else row
    return {
        "name": values[0],
        "nullable": values[1] == "YES",
        "type": values[2],
        "key": values[3],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--portal-url", default="http://127.0.0.1:8014")
    parser.add_argument("--output", required=True)
    args = parser.parse_args()

    if os.environ.get("DB_NAME") != "api_portal_m4":
        raise SystemExit("DB_NAME must be api_portal_m4")

    checks: list[dict] = []

    def record(name: str, ok: bool, detail: dict) -> None:
        checks.append({"name": name, "ok": ok, "detail": detail})
        if not ok:
            raise AssertionError(f"{name}: {detail}")

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            request_col = column(cursor, "tickets", "request_id")
            kind_col = column(cursor, "tickets", "ticket_kind")
            submission_col = column(cursor, "tickets", "submission_key")
            order_col = column(cursor, "tickets", "order_no")
            refund_col = column(cursor, "tickets", "refund_id")
            idem_col = column(cursor, "tickets", "idempotency_key")

            cursor.execute("SHOW TABLES LIKE 'ticket_evidence_links'")
            evidence_table = cursor.fetchone() is not None
            cursor.execute("SHOW TABLES LIKE 'ticket_agent_runs'")
            runs_table = cursor.fetchone() is not None

            cursor.execute(
                """
                SELECT COUNT(*) FROM tickets
                WHERE ticket_kind='user_report' AND request_id IS NULL
                """
            )
            fuzzy_count = int(scalar(cursor.fetchone()))

            cursor.execute(
                """
                SELECT COUNT(*) FROM tickets t
                JOIN request_failures f ON f.request_id=t.request_id
                WHERE t.ticket_kind='reported_failure'
                """
            )
            failure_bound_count = int(scalar(cursor.fetchone()))

    record("schema_columns", True, {
        "request_id": request_col,
        "ticket_kind": kind_col,
        "submission_key": submission_col,
        "order_no": order_col,
        "refund_id": refund_col,
        "idempotency_key": idem_col,
        "evidence_table": evidence_table,
        "agent_runs_table": runs_table,
    })
    record("nullable_request_id", request_col["nullable"], request_col)
    record("evidence_and_run_tables", evidence_table and runs_table, {
        "ticket_evidence_links": evidence_table,
        "ticket_agent_runs": runs_table,
    })
    record("seeded_fuzzy_tickets", fuzzy_count > 0, {
        "user_report_without_request_id": fuzzy_count,
        "reported_failure_bound": failure_bound_count,
    })

    key = f"m4-boundary-{uuid.uuid4().hex[:24]}"
    payload = {
        "description": "M4 边界检查：退款状态不明确，暂时没有失败请求编号。",
        "order_no": "ORDER-M4-BOUNDARY",
        "submission_key": key,
    }
    first = http("POST", f"{args.portal_url}/api/tickets", payload)
    second = http("POST", f"{args.portal_url}/api/tickets", payload)
    ticket1 = first["data"]
    ticket2 = second["data"]
    idempotent = (
        first.get("created") is True
        and second.get("created") is False
        and ticket1["ticket_id"] == ticket2["ticket_id"]
        and ticket1["request_id"] is None
        and ticket1["ticket_kind"] == "user_report"
    )
    record("fuzzy_submission_idempotency", idempotent, {
        "first_created": first.get("created"),
        "second_created": second.get("created"),
        "ticket_id": ticket1["ticket_id"],
        "request_id": ticket1.get("request_id"),
        "ticket_kind": ticket1.get("ticket_kind"),
    })

    link_payload = {
        "evidence_type": "order",
        "evidence_ref": "ORDER-M4-BOUNDARY",
        "source": "user_provided",
        "discovered_by": "evaluation",
    }
    link = http(
        "POST",
        f"{args.portal_url}/api/tickets/{ticket1['ticket_id']}/evidence-links",
        link_payload,
    )
    links = http(
        "GET",
        f"{args.portal_url}/api/tickets/{ticket1['ticket_id']}/evidence-links",
    )
    restored = any(
        item.get("evidence_ref") == "ORDER-M4-BOUNDARY"
        and item.get("source") == "user_provided"
        for item in links.get("data", [])
    )
    record("evidence_link_restore", link.get("ok") and restored, {
        "created": link.get("data"),
        "link_count": len(links.get("data", [])),
    })

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    result = {
        "ok": all(item["ok"] for item in checks),
        "portal_url": args.portal_url,
        "database": os.environ["DB_NAME"],
        "checks": checks,
    }
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
