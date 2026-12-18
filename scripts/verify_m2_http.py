r"""M2 跨服务真实 HTTP 验收脚本。

前置条件：
1. 已用测试库启动门户，例如：
   $env:DB_NAME="api_portal_test"
   .\.venv\\Scripts\\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8011
2. 另开一个终端运行本脚本：
   $env:DB_NAME="api_portal_test"
   .\.venv\\Scripts\\python.exe scripts\\verify_m2_http.py --base-url http://127.0.0.1:8011

本脚本会清空测试库，并通过真实 HTTP 调门户；Support Workflow 使用临时 SQLite。
它不是生产级高并发压测，只验证 M2 主链路和关键幂等/阻断行为。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
SUPPORT_ROOT = ROOT.parent / "support-agent-ticket-rules"
sys.path.insert(0, str(SUPPORT_ROOT))

os.environ.setdefault("RAG_BASE_URL", "http://127.0.0.1:9")
os.environ.setdefault(
    "M2_DB_PATH",
    str(Path(tempfile.gettempdir()) / f"support-m2-verify-{uuid.uuid4().hex}.db"),
)

from app.db import save_request_failure  # noqa: E402
from app.seed import reset_all_data  # noqa: E402
from m2_workflow import start_diagnosis  # noqa: E402
from portal_client import PortalClient  # noqa: E402

PASS_COUNT = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT
    if not condition:
        raise AssertionError(f"{name} 失败：{detail}")
    PASS_COUNT += 1
    print(f"PASS {PASS_COUNT:02d} {name}")


def http_request(base_url: str, method: str, path: str, body=None, headers=None):
    data = None
    request_headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(
        f"{base_url}{path}", data=data, headers=request_headers, method=method
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def count_successful_llm_runs() -> int:
    """配置真实 Key 时，从 Support SQLite 轨迹确认模型解释确实被调用。"""
    if not os.getenv("DEEPSEEK_API_KEY"):
        return 0

    import sqlite3

    db_path = os.environ["M2_DB_PATH"]
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT tool_trace_json FROM m2_runs").fetchall()

    count = 0
    for (trace_json,) in rows:
        traces = json.loads(trace_json or "[]")
        if any(item.get("tool") == "llm_diagnosis" and item.get("ok") for item in traces):
            count += 1
    if count < 3:
        raise AssertionError(f"真实 LLM 成功诊断轨迹不足：{count}")
    print(f"LLM  真实模型诊断轨迹 {count} 条成功；写操作仍由确定性策略和门户控制")
    return count


def create_ticket_from_failure(base_url: str, request_id: str, description: str) -> str:
    status, body = http_request(
        base_url,
        "POST",
        "/api/tickets",
        {"request_id": request_id, "description": description},
    )
    assert status == 201, (status, body)
    return body["data"]["ticket_id"]


def scenario_amount(portal: PortalClient, base_url: str) -> None:
    key = f"m2-http-amount-{uuid.uuid4().hex}"
    status, body = http_request(
        base_url,
        "POST",
        "/api/sandbox/refunds",
        {
            "order_no": "ORDER-PARTIAL-001",
            "amount_minor": 8000,
            "currency": "CNY",
        },
        {"Idempotency-Key": key},
    )
    check("A1 超额退款返回 422", status == 422 and body["error_code"] == "REFUND_AMOUNT_EXCEEDED", body)
    request_id = body["request_id"]
    ticket_id = create_ticket_from_failure(base_url, request_id, "M2 HTTP 超额退款")

    run = start_diagnosis(ticket_id, task_id=f"task-a-{uuid.uuid4().hex}", portal=portal)
    check("A2 Support 自动取得 request_id", run["request_id"] == request_id)
    check("A3 隔离复测通过", run["status"] == "replay_passed", run.get("diagnosis"))
    check("A4 结果已回填门户", run["callback_status"] == "synced", run.get("callback_error"))
    check(
        "A5 门户工单进入待用户验证",
        portal.get_ticket(ticket_id)["status"] == "pending_user_verification",
    )

    status, verify_failed = http_request(
        base_url,
        "POST",
        f"/api/tickets/{ticket_id}/verification",
        {"result": "failed"},
    )
    check("A6 接入方验证失败退回 investigating", status == 200 and verify_failed["data"]["status"] == "investigating")

    second = start_diagnosis(ticket_id, task_id=f"task-a2-{uuid.uuid4().hex}", portal=portal)
    check("A7 退回后可再次诊断并回填", second["status"] == "replay_passed" and second["callback_status"] == "synced")

    status, confirmed = http_request(
        base_url,
        "POST",
        f"/api/tickets/{ticket_id}/verification",
        {"result": "confirmed"},
    )
    check("A8 接入方确认后 resolved", status == 200 and confirmed["data"]["status"] == "resolved")

    original = portal.get_order("ORDER-PARTIAL-001")
    check("A9 原工单订单未被复测修改", original["refunded_amount_minor"] == 3000, original)


def scenario_conflict(portal: PortalClient, base_url: str) -> None:
    key = f"m2-http-conflict-{uuid.uuid4().hex}"
    first_status, first = http_request(
        base_url,
        "POST",
        "/api/sandbox/refunds",
        {"order_no": "ORDER-PAID-001", "amount_minor": 1000, "currency": "CNY"},
        {"Idempotency-Key": key},
    )
    check("B1 首次退款成功", first_status == 201, first)

    conflict_status, conflict = http_request(
        base_url,
        "POST",
        "/api/sandbox/refunds",
        {"order_no": "ORDER-PAID-001", "amount_minor": 2000, "currency": "CNY"},
        {"Idempotency-Key": key},
    )
    check("B2 同键不同参数冲突", conflict_status == 409 and conflict["error_code"] == "IDEMPOTENCY_KEY_CONFLICT")
    ticket_id = create_ticket_from_failure(base_url, conflict["request_id"], "M2 HTTP 幂等冲突")

    run = start_diagnosis(ticket_id, task_id=f"task-b-{uuid.uuid4().hex}", portal=portal)
    check("B3 Workflow 阻断写操作", run["status"] == "blocked", run.get("diagnosis"))
    check("B4 未生成退款写请求", run.get("replay", {}).get("replay_request") is None)
    refunds = portal.list_refunds("ORDER-PAID-001")
    check("B5 仍只有一笔退款", len(refunds) == 1, len(refunds))


def scenario_unknown(portal: PortalClient, base_url: str) -> None:
    key = f"m2-http-unknown-{uuid.uuid4().hex}"
    status, refund_body = http_request(
        base_url,
        "POST",
        "/api/sandbox/refunds",
        {"order_no": "ORDER-PARTIAL-001", "amount_minor": 1500, "currency": "CNY"},
        {"Idempotency-Key": key},
    )
    check("C1 构造已成功但响应丢失的退款", status == 201, refund_body)
    refund_id = refund_body["data"]["refund_id"]

    request_id = uuid.uuid4().hex
    save_request_failure({
        "request_id": request_id,
        "method": "POST",
        "route": "/api/sandbox/refunds",
        "status_code": 504,
        "error_code": "REFUND_RESULT_UNKNOWN",
        "error_summary": "模拟数据库已提交但调用方未收到响应。",
        "field_errors": [],
        "observed_fields": ["order_no", "amount_minor", "currency"],
        "missing_fields": [],
        "business_context": {
            "order_no": "ORDER-PARTIAL-001",
            "requested_amount_minor": 1500,
            "currency": "CNY",
            "idempotency_key": key,
            "existing_refund_id": refund_id,
        },
    })
    ticket_id = create_ticket_from_failure(base_url, request_id, "M2 HTTP 结果未知")
    run = start_diagnosis(ticket_id, task_id=f"task-c-{uuid.uuid4().hex}", portal=portal)

    check("C2 原键重放复测通过", run["status"] == "replay_passed", run.get("diagnosis"))
    replayed_id = (run.get("replay", {}).get("replay_response", {})
                   .get("refund", {}).get("refund_id"))
    check("C3 返回原退款单", replayed_id == refund_id, replayed_id)
    refunds = portal.list_refunds("ORDER-PARTIAL-001")
    same_key_count = sum(1 for item in refunds if item.get("idempotency_key") == key)
    check("C4 没有重复退款", same_key_count == 1, same_key_count)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    args = parser.parse_args()

    if os.getenv("DB_NAME") != "api_portal_test":
        print("请先设置 $env:DB_NAME='api_portal_test'，避免清空开发库。")
        return 2

    health_status, health = http_request(args.base_url, "GET", "/api/health")
    if health_status != 200 or not health.get("mysql"):
        print(f"门户未就绪：{health_status} {health}")
        return 2

    reset_all_data()
    portal = PortalClient(base_url=args.base_url, timeout=10)
    scenario_amount(portal, args.base_url)
    scenario_conflict(portal, args.base_url)
    scenario_unknown(portal, args.base_url)
    llm_count = count_successful_llm_runs()
    print(f"\nM2 真实 HTTP/MySQL 跨服务验收全部通过：{PASS_COUNT} 项。")
    if llm_count:
        print(f"其中 {llm_count} 个排障 run 完成真实 DeepSeek 诊断解释；模型不参与金额、幂等键和写操作决策。")
    else:
        print("未配置 DEEPSEEK_API_KEY：未调用真实 LLM，仅验证确定性 Workflow。")
    print("说明：本脚本是隔离测试数据上的功能验收，不是生产级高并发压测。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
