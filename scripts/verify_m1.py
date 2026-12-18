"""M1 真实 HTTP + MySQL 验收脚本。

前置：
1. MySQL 已启动且 python init_db.py 成功；
2. API 已在 APP_PORT（默认 8010）启动。

运行：python scripts/verify_m1.py
"""

from __future__ import annotations

import concurrent.futures
import os
import sys
from pathlib import Path

import httpx
import pymysql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import DB_CONFIG, DB_NAME  # noqa: E402

BASE_URL = os.getenv("PORTAL_BASE_URL", "http://127.0.0.1:8010")
EMAIL_VALUE = "demo@example.test"


def db_connection():
    return pymysql.connect(
        **DB_CONFIG,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def count_tickets(request_id: str) -> int:
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) AS c FROM tickets WHERE request_id=%s", (request_id,))
        return int(cur.fetchone()["c"])


def main() -> int:
    failures = []

    def check(name: str, condition: bool, detail=""):
        mark = "PASS" if condition else "FAIL"
        print(f"[{mark}] {name} {detail}")
        if not condition:
            failures.append(name)

    with httpx.Client(base_url=BASE_URL, timeout=10) as client:
        health = client.get("/api/health")
        check("健康检查与 MySQL 连接", health.status_code == 200 and health.json().get("mysql") is True)

        before_failure_count = None
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM request_failures")
            before_failure_count = int(cur.fetchone()["c"])

        bad_response = client.post(
            "/api/sandbox/registrations",
            json={"email_address": EMAIL_VALUE},
        )
        bad_body = bad_response.json()
        request_id = bad_body.get("request_id", "")
        check("错误字段返回 422", bad_response.status_code == 422)
        check("响应包含 request_id", len(request_id) == 32, request_id)
        check("响应不回显邮箱明文", EMAIL_VALUE not in bad_response.text)

        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT request_id, status_code, error_summary, field_errors,
                       observed_fields, missing_fields
                FROM request_failures WHERE request_id=%s
                """,
                (request_id,),
            )
            row = cur.fetchone()
        check("MySQL 能查到失败证据", row is not None and row["status_code"] == 422)
        if row:
            all_text = " ".join(str(value) for value in row.values())
            check("数据库证据不含原始邮箱", EMAIL_VALUE not in all_text)
            check("记录了实际字段 email_address", "email_address" in str(row["observed_fields"]))
            check("记录了缺失字段 email", "email" in str(row["missing_fields"]))

        description = "验收脚本：接入方误用 email_address 字段。"
        ticket_response = client.post(
            "/api/tickets",
            json={"request_id": request_id, "description": description},
        )
        ticket_body = ticket_response.json()
        ticket_id = ticket_body.get("data", {}).get("ticket_id", "")
        check("首次建单返回 201", ticket_response.status_code == 201 and ticket_body.get("created") is True, ticket_id)

        duplicate = client.post(
            "/api/tickets",
            json={"request_id": request_id, "description": description},
        )
        check("连续重复建单返回 200 原工单", duplicate.status_code == 200 and duplicate.json()["data"]["ticket_id"] == ticket_id)

        def parallel_create(_):
            with httpx.Client(base_url=BASE_URL, timeout=10) as local_client:
                response = local_client.post(
                    "/api/tickets",
                    json={"request_id": request_id, "description": description},
                )
                return response.status_code, response.json()["data"]["ticket_id"]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            parallel_results = list(pool.map(parallel_create, range(8)))
        parallel_ids = {item[1] for item in parallel_results}
        check("8 个并行请求只返回同一个 ticket_id", parallel_ids == {ticket_id}, str(parallel_ids))
        check("数据库中同一 request_id 只有一张工单", count_tickets(request_id) == 1)

        unknown_count_before = count_tickets("unknown-request-id")
        unknown_response = client.post(
            "/api/tickets",
            json={"request_id": "unknown-request-id", "description": "不应创建"},
        )
        check("未知 request_id 建单返回 404", unknown_response.status_code == 404)
        check("未知 request_id 没有新增工单", count_tickets("unknown-request-id") == unknown_count_before)

        valid_response = client.post(
            "/api/sandbox/registrations",
            json={"email": "demo@example.test"},
        )
        check("合法请求返回成功", valid_response.status_code == 200 and valid_response.json().get("accepted") is True)
        with db_connection() as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) AS c FROM request_failures")
            after_success_count = int(cur.fetchone()["c"])
        check("成功请求不写失败记录表", after_success_count == before_failure_count + 1)

        list_response = client.get("/api/tickets")
        detail_response = client.get(f"/api/tickets/{ticket_id}")
        failure_response = client.get(f"/api/tickets/{ticket_id}/failure")
        check("工单列表可查询", list_response.status_code == 200 and any(t["ticket_id"] == ticket_id for t in list_response.json()["data"]))
        check("工单详情包含 request_id", detail_response.status_code == 200 and detail_response.json()["data"]["request_id"] == request_id)
        check("工单证据接口可查询", failure_response.status_code == 200 and failure_response.json()["data"]["request_id"] == request_id)

    print("\n手工 SQL：")
    print(
        "SELECT t.ticket_id, t.request_id, t.status, f.status_code, "
        "f.error_summary, f.observed_fields, f.missing_fields, f.created_at "
        f"FROM tickets t JOIN request_failures f ON f.request_id=t.request_id "
        f"WHERE t.ticket_id='{ticket_id}';"
    )
    print(f"\nticket_id={ticket_id}\nrequest_id={request_id}")

    if failures:
        print(f"\n验收失败：{failures}")
        return 1
    print("\nM1 全部验收通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
