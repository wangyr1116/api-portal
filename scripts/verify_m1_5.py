"""M1.5 退款沙箱真实 HTTP + MySQL 验收脚本。

推荐使用独立测试库和独立端口：

    # 终端 A：启动测试服务
    $env:DB_NAME="api_portal_test"
    .\\.venv\\Scripts\\python.exe -m uvicorn app.main:app --port 8011

    # 终端 B：运行验收
    $env:DB_NAME="api_portal_test"
    .\\.venv\\Scripts\\python.exe scripts\\verify_m1_5.py --base-url http://127.0.0.1:8011

脚本会清空目标库中的退款、工单和失败证据，因此默认只允许 DB_NAME=api_portal_test。
"""

from __future__ import annotations

import argparse
import concurrent.futures
import os
import sys
import threading
import time
from pathlib import Path

import httpx
import pymysql

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import DB_CONFIG, DB_NAME  # noqa: E402
from app.seed import reset_all_data  # noqa: E402


def db_connection():
    return pymysql.connect(
        **DB_CONFIG,
        database=DB_NAME,
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=True,
    )


def fetch_order(order_no: str) -> dict:
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT order_no, status, total_amount_minor, refunded_amount_minor
            FROM sandbox_orders WHERE order_no=%s
            """,
            (order_no,),
        )
        return cur.fetchone()


def count_refunds(order_no: str | None = None, idempotency_key: str | None = None) -> int:
    sql = "SELECT COUNT(*) AS c FROM refund_requests WHERE 1=1"
    params = []
    if order_no:
        sql += " AND order_no=%s"
        params.append(order_no)
    if idempotency_key:
        sql += " AND idempotency_key=%s"
        params.append(idempotency_key)
    with db_connection() as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return int(cur.fetchone()["c"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=os.getenv("PORTAL_BASE_URL", "http://127.0.0.1:8011"))
    parser.add_argument("--allow-dev-reset", action="store_true")
    args = parser.parse_args()

    if DB_NAME != "api_portal_test" and not args.allow_dev_reset:
        print(f"当前 DB_NAME={DB_NAME}。为避免污染演示库，验收脚本默认只允许 api_portal_test。")
        print("如确认要清空当前库，请追加 --allow-dev-reset。")
        return 2

    reset_all_data()
    failures: list[str] = []
    ticket_id = ""
    request_id = ""
    stamp = time.strftime("%Y%m%d%H%M%S")

    def check(name: str, condition: bool, detail=""):
        mark = "PASS" if condition else "FAIL"
        print(f"[{mark}] {name} {detail}")
        if not condition:
            failures.append(name)

    def refund(client: httpx.Client, key: str, body: dict):
        return client.post(
            "/api/sandbox/refunds",
            headers={"Idempotency-Key": key},
            json=body,
        )

    with httpx.Client(base_url=args.base_url, timeout=10) as client:
        health = client.get("/api/health")
        check("健康检查与 MySQL", health.status_code == 200 and health.json().get("mysql") is True)

        orders = client.get("/api/sandbox/orders")
        check("订单列表返回 4 条种子数据", orders.status_code == 200 and len(orders.json()["data"]) == 4)

        # 1. 超额失败、证据、工单。
        over_key = f"verify-over-{stamp}"
        over = refund(
            client,
            over_key,
            {"order_no": "ORDER-PARTIAL-001", "amount_minor": 8000, "currency": "CNY"},
        )
        over_body = over.json()
        request_id = over_body.get("request_id", "")
        check("超额退款返回 422", over.status_code == 422 and over_body.get("error_code") == "REFUND_AMOUNT_EXCEEDED")
        check("响应包含 request_id", len(request_id) == 32, request_id)
        check(
            "响应包含服务端计算的可退金额 7000",
            over_body.get("business_context", {}).get("allowed_refundable_amount_minor") == 7000,
        )
        check("超额失败不写退款单", count_refunds(order_no="ORDER-PARTIAL-001") == 0)
        check("超额失败不改变订单金额", fetch_order("ORDER-PARTIAL-001")["refunded_amount_minor"] == 3000)

        with db_connection() as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT business_context FROM request_failures WHERE request_id=%s",
                (request_id,),
            )
            evidence_row = cur.fetchone()
        context = evidence_row["business_context"] if evidence_row else None
        if isinstance(context, str):
            import json
            context = json.loads(context)
        check("MySQL business_context 保存金额快照", bool(context) and context.get("allowed_refundable_amount_minor") == 7000)

        ticket = client.post(
            "/api/tickets",
            json={"request_id": request_id, "description": "M1.5 验收：超额退款失败建单。"},
        )
        ticket_body = ticket.json()
        ticket_id = ticket_body.get("data", {}).get("ticket_id", "")
        check("退款失败证据可创建工单", ticket.status_code == 201 and ticket_body.get("created") is True, ticket_id)

        # 2. 合法部分退款和幂等重放。
        valid_key = f"verify-partial-{stamp}"
        valid = refund(
            client,
            valid_key,
            {"order_no": "ORDER-PARTIAL-001", "amount_minor": 1000, "currency": "CNY"},
        )
        valid_body = valid.json()
        refund_id = valid_body.get("data", {}).get("refund_id", "")
        check("部分退款返回 201", valid.status_code == 201 and valid_body.get("created") is True, refund_id)
        order = fetch_order("ORDER-PARTIAL-001")
        check("累计退款金额更新为 4000", order["refunded_amount_minor"] == 4000 and order["status"] == "partially_refunded")

        replay = refund(
            client,
            valid_key,
            {"order_no": "ORDER-PARTIAL-001", "amount_minor": 1000, "currency": "CNY"},
        )
        check("相同幂等键重放返回 200 原退款单", replay.status_code == 200 and replay.json()["data"]["refund_id"] == refund_id)
        check("数据库仍只有一张退款单", count_refunds(idempotency_key=valid_key) == 1)

        # 3. 全额退款后，原幂等键仍返回原结果。
        remaining_key = f"verify-remaining-{stamp}"
        remaining = refund(
            client,
            remaining_key,
            {"order_no": "ORDER-PARTIAL-001", "amount_minor": 6000, "currency": "CNY"},
        )
        check("剩余金额全额退款成功", remaining.status_code == 201)
        order = fetch_order("ORDER-PARTIAL-001")
        check("订单状态变为 refunded", order["refunded_amount_minor"] == 10000 and order["status"] == "refunded")

        replay_after_refunded = refund(
            client,
            valid_key,
            {"order_no": "ORDER-PARTIAL-001", "amount_minor": 1000, "currency": "CNY"},
        )
        check(
            "订单已全额退款后原幂等请求仍返回原退款单",
            replay_after_refunded.status_code == 200
            and replay_after_refunded.json()["data"]["refund_id"] == refund_id,
        )

        conflict = refund(
            client,
            valid_key,
            {"order_no": "ORDER-PARTIAL-001", "amount_minor": 1001, "currency": "CNY"},
        )
        check("相同键不同参数返回 409", conflict.status_code == 409 and conflict.json()["error_code"] == "IDEMPOTENCY_KEY_CONFLICT")

        # 4. 其他业务错误。
        unknown = refund(client, f"verify-unknown-{stamp}", {"order_no": "NO-SUCH", "amount_minor": 100, "currency": "CNY"})
        closed = refund(client, f"verify-closed-{stamp}", {"order_no": "ORDER-CLOSED-001", "amount_minor": 100, "currency": "CNY"})
        invalid = refund(
            client,
            f"verify-invalid-{stamp}",
            {"order_no": "ORDER-PAID-001", "amount_minor": 10.5, "currency": "CNY"},
        )
        check("未知订单 404", unknown.status_code == 404 and unknown.json()["error_code"] == "ORDER_NOT_FOUND")
        check("关闭订单 409", closed.status_code == 409 and closed.json()["error_code"] == "INVALID_ORDER_STATUS")
        check("浮点金额 422", invalid.status_code == 422 and invalid.json()["error_code"] == "VALIDATION_ERROR")

    # 5. 并发：同一幂等键。重置后使用独立订单。
    reset_all_data()
    same_key = f"verify-concurrent-same-{stamp}"
    barrier = threading.Barrier(8)

    def same_key_request(_):
        barrier.wait(timeout=10)
        with httpx.Client(base_url=args.base_url, timeout=10) as local:
            response = refund(
                local,
                same_key,
                {"order_no": "ORDER-PAID-001", "amount_minor": 1000, "currency": "CNY"},
            )
            return response.status_code, response.json()["data"]["refund_id"]

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        same_results = list(pool.map(same_key_request, range(8)))
    same_ids = {item[1] for item in same_results}
    check("8 个相同幂等键并发请求只返回一个退款 ID", len(same_ids) == 1, str(same_ids))
    check("相同幂等键数据库只有一张退款单", count_refunds(idempotency_key=same_key) == 1)

    # 6. 并发：两笔不同退款竞争同一可退余额。
    reset_all_data()
    barrier = threading.Barrier(2)

    def competing_request(item):
        amount, key = item
        barrier.wait(timeout=10)
        with httpx.Client(base_url=args.base_url, timeout=10) as local:
            response = refund(
                local,
                key,
                {"order_no": "ORDER-PAID-001", "amount_minor": amount, "currency": "CNY"},
            )
            return response.status_code, response.json().get("error_code")

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        competing = list(
            pool.map(
                competing_request,
                [(6000, f"verify-race-a-{stamp}"), (6000, f"verify-race-b-{stamp}")],
            )
        )
    statuses = sorted(item[0] for item in competing)
    order = fetch_order("ORDER-PAID-001")
    check("两笔竞争退款为一笔成功一笔业务失败", statuses == [201, 422], str(competing))
    check("并发后累计退款没有超过总额", order["refunded_amount_minor"] == 6000, str(order))
    check("竞争成功只产生一张退款单", count_refunds(order_no="ORDER-PAID-001") == 1)

    print("\n手工关联 SQL（替换 ticket_id）：")
    print(
        "SELECT t.ticket_id, t.request_id, t.status, f.status_code, f.error_code, "
        "f.business_context FROM tickets t "
        "JOIN request_failures f ON f.request_id=t.request_id "
        f"WHERE t.ticket_id='{ticket_id}';"
    )
    print(f"\nticket_id={ticket_id}\nrequest_id={request_id}")

    if failures:
        print(f"\nM1.5 验收失败：{failures}")
        return 1
    print("\nM1.5 HTTP + MySQL 验收通过。")
    print("说明：并发测试仅覆盖本机两个/八个请求的一致性，不是生产级高并发压测。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
