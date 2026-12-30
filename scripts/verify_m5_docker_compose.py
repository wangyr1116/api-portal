"""M5 Docker Compose 部署黑盒验收脚本。

仅访问宿主机映射端口和 docker compose exec，不依赖本机 Python 第三方包。
pre：构建启动后执行业务冒烟并写入状态文件。
post：down/up（保留命名卷）后验证 MySQL / SQLite / 知识库持久化与 Redis 缓存恢复。
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_DIR = ROOT / "data" / "m5_docker_acceptance"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
STATE_PATH = OUTPUT_DIR / "docker_smoke_state.json"
COMPOSE_FILE = str(ROOT / "compose.m5.yml")
COMPOSE_CWD = str(ROOT)

RAG = "http://127.0.0.1:18000"
PORTAL = "http://127.0.0.1:18010"
SUPPORT = "http://127.0.0.1:18020"


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def request(
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> tuple[int, Any, dict[str, str]]:
    data = None
    req_headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req_headers["Content-Type"] = "application/json"
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            response_headers = dict(resp.headers.items())
            try:
                parsed: Any = json.loads(raw)
            except json.JSONDecodeError:
                parsed = {"raw_text": raw[:1000]}
            return resp.status, parsed, response_headers
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = {"raw_text": raw[:1000]}
        return exc.code, parsed, dict(exc.headers.items())
    except Exception as exc:  # noqa: BLE001 - 验收脚本需要把连接异常写入报告。
        return 0, {"error_type": type(exc).__name__, "error": str(exc)}, {}


def wait_http(name: str, url: str, timeout: int = 120) -> dict[str, Any]:
    deadline = time.time() + timeout
    last: tuple[int, Any] | None = None
    while time.time() < deadline:
        status, body, _ = request("GET", url, timeout=5)
        last = (status, body)
        if status == 200:
            return {"ok": True, "status": status, "url": url}
        time.sleep(2)
    return {"ok": False, "url": url, "last_status": last[0] if last else None,
            "last_body": last[1] if last else None}


def docker_compose(*args: str, timeout: int = 60) -> tuple[int, str, str]:
    cmd = ["docker", "compose", "-f", COMPOSE_FILE, *args]
    proc = subprocess.run(
        cmd, cwd=COMPOSE_CWD, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )
    return proc.returncode, proc.stdout.strip(), proc.stderr.strip()


def redis_dbsize() -> int | None:
    code, out, err = docker_compose("exec", "-T", "redis", "redis-cli", "DBSIZE")
    if code != 0:
        return None
    for token in out.replace("\n", " ").split():
        if token.isdigit():
            return int(token)
    return None


def mysql_scalar(sql: str) -> str | None:
    code, out, err = docker_compose(
        "exec", "-T", "mysql",
        "mysql", "-N", "-B", "-uroot", "-plocal-only-password",
        "-D", "api_portal_m5", "-e", sql,
        timeout=30,
    )
    if code != 0:
        return None
    return out.strip()


def check_boundaries(rep):
    # Run with each service's actual DB account, never the admin used for assertions.
    for service, own, other in [
        ("portal", "m5_refund_requests", "payment_channel_m5.m5_channel_refunds"),
        ("worker", "m5_jobs", "payment_channel_m5.m5_channel_refunds"),
        ("channel", "m5_channel_refunds", "api_portal_m5.m5_refund_requests"),
    ]:
        probe = f"""
from app.db import connect
import pymysql
with connect() as db, db.cursor() as cur:
    cur.execute('SELECT 1 FROM {own} LIMIT 1')
    try:
        cur.execute('SELECT 1 FROM {other} LIMIT 1')
    except pymysql.err.OperationalError as exc:
        if exc.args[0] != 1142:
            raise
    else:
        raise AssertionError('unexpected cross-schema read')
"""
        code, _, err = docker_compose("exec", "-T", service, "python", "-c", probe)
        rep.check(f"{service}_db_boundary", code == 0, {"error": err[-300:]})


def check_delivery(rep, refund_id):
    if not refund_id or not refund_id.isalnum():
        raise ValueError("Invalid refund ID")
    deadline = time.monotonic() + 15
    while True:
        count = mysql_scalar(
            "SELECT COUNT(*) FROM payment_channel_m5.m5_channel_outbox o "
            "JOIN m5_webhook_events e ON CAST(e.event_id AS BINARY)=CAST(o.event_id AS BINARY) "
            "AND CAST(e.refund_id AS BINARY)=CAST(o.refund_id AS BINARY) "
            f"WHERE o.refund_id='{refund_id}' AND o.status='sent' AND o.attempts>=2 AND e.signature_valid=1"
        )
        if count == "1" or time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    rep.check("signed_redelivery_across_schemas", count == "1", {"matched": count})


class Report:
    def __init__(self, phase: str):
        self.phase = phase
        self.report_path = OUTPUT_DIR / f"docker_compose_smoke_{phase}.json"
        self.started_at = now()
        self.checks: list[dict[str, Any]] = []
        self.total = 0

    def check(self, name: str, ok: bool, detail: dict[str, Any]) -> bool:
        item = {"name": name, "passed": bool(ok), "checked_at": now(), **detail}
        self.checks.append(item)
        print(f"{'PASS' if ok else 'FAIL'} {name}: {json.dumps(detail, ensure_ascii=False)[:700]}")
        return bool(ok)

    def passed_count(self) -> int:
        return sum(1 for x in self.checks if x["passed"])

    def save(self, state: dict[str, Any]) -> None:
        passed = self.passed_count()
        self.total = len(self.checks)
        payload = {
            "schema": "m5-docker-compose-smoke-v1",
            "phase": self.phase,
            "started_at": self.started_at,
            "finished_at": now(),
            "passed": passed,
            "total": len(self.checks),
            "state": state,
            "checks": self.checks,
        }
        self.report_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"saved: {self.report_path}")


def load_state() -> dict[str, Any]:
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def find_ticket(refund_id: str) -> dict[str, Any] | None:
    status, body, _ = request("GET", f"{PORTAL}/api/tickets", timeout=15)
    if status != 200 or not body.get("ok"):
        return None
    for ticket in body.get("data", []):
        if ticket.get("refund_id") == refund_id:
            return ticket
    return None


def preflight(rep: Report, state: dict[str, Any]) -> dict[str, Any]:
    run_id = datetime.now().strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:8]
    marker = f"DOCKER-M5-{uuid.uuid4().hex[:10].upper()}"
    state.update({"run_id": run_id, "marker": marker, "phase": "pre"})

    health = {
        "rag": wait_http("rag", f"{RAG}/health"),
        "portal": wait_http("portal", f"{PORTAL}/api/health"),
        "support": wait_http("support", f"{SUPPORT}/docs"),
    }
    rep.check("container_http_health", all(x["ok"] for x in health.values()), health)

    # 1. RAG 动态知识库写入 + 检索 + Redis 缓存。
    doc_source = f"docker-smoke-{run_id}.md"
    doc_body = {
        "source": doc_source,
        "title": "Docker 部署恢复验收知识条目",
        "content": (
            f"唯一验收标记 {marker}。异步退款超时或渠道结果未知时，"
            "不得更换幂等键；应保留原退款单，通过主动查询、Webhook 或对账确认终态，"
            "并由原 Worker 与对账补偿任务恢复。Agent 只读取证据，不直接执行退款写操作。"
        ),
        "version": "docker-smoke-v1",
        "domain": "refund",
        "source_type": "docker_acceptance",
        "force": True,
    }
    status, created_doc, _ = request("POST", f"{RAG}/knowledge/documents", doc_body, timeout=120)
    doc_id = (created_doc.get("doc_id") or (created_doc.get("data") or {}).get("doc_id")
              if isinstance(created_doc, dict) else None)
    state["rag_doc_id"] = doc_id
    rep.check("rag_dynamic_document_ingest", status == 200 and bool(doc_id), {
        "http_status": status, "doc_id": doc_id, "response": created_doc,
    })

    question = f"{marker} 退款超时后应该如何恢复？"
    search1_status, search1, _ = request("POST", f"{RAG}/search", {
        "question": question, "top_k": 5,
    }, timeout=120)
    search_text_1 = json.dumps(search1, ensure_ascii=False)
    marker_hit_1 = marker in search_text_1
    state["rag_question"] = question
    rep.check("rag_search_new_document", search1_status == 200 and marker_hit_1, {
        "http_status": search1_status,
        "returned_count": search1.get("returned_count") if isinstance(search1, dict) else None,
        "marker_hit": marker_hit_1,
    })

    request("POST", f"{RAG}/search", {"question": question, "top_k": 5}, timeout=120)
    time.sleep(1)
    keys = redis_dbsize()
    state["redis_keys_after_search"] = keys
    rep.check("redis_retrieval_cache_used", keys is not None and keys > 0, {
        "redis_dbsize": keys,
    })

    # 2. Portal 下单、退款、Worker 异步提交、unknown 自动建单、查询恢复。
    order_no = f"D{run_id.replace('-', '')}"[:40]
    idem = f"docker-idem-{run_id}"
    state.update({"order_no": order_no, "idempotency_key": idem})

    status, order_resp, _ = request("POST", f"{PORTAL}/api/m5/orders", {
        "order_no": order_no, "total_amount_minor": 8000, "currency": "CNY",
    })
    rep.check("portal_seed_order", status == 200 and order_resp.get("ok") is True, {
        "http_status": status, "response": order_resp,
    })

    code, _, err = docker_compose("exec", "-T", "channel", "python", "-m", "app.channel_faults", idem, "--response", "504",
                                  "--webhook", "lost_ack", "--attempts", "1")
    if code:
        raise RuntimeError(err)
    status, refund_resp, _ = request(
        "POST", f"{PORTAL}/api/m5/refunds",
        {
            "order_no": order_no, "amount_minor": 3000, "currency": "CNY",
        },
        headers={"Idempotency-Key": idem},
    )
    refund = refund_resp.get("data") if isinstance(refund_resp, dict) else None
    refund_id = (refund or {}).get("refund_id")
    state["refund_id"] = refund_id
    rep.check("portal_create_refund", status == 200 and bool(refund_id), {
        "http_status": status, "refund_id": refund_id, "response": refund_resp,
    })

    unknown_seen = False
    final_before_query = None
    deadline = time.time() + 50
    while refund_id and time.time() < deadline:
        status, body, _ = request("GET", f"{PORTAL}/api/m5/refunds/{refund_id}", timeout=15)
        final_before_query = body.get("data") if isinstance(body, dict) else None
        if final_before_query and final_before_query.get("status") == "unknown":
            unknown_seen = True
            break
        time.sleep(2)
    rep.check("worker_submit_timeout_enters_unknown", unknown_seen, {
        "last_refund": final_before_query,
    })

    ticket = None
    deadline = time.time() + 20
    while refund_id and time.time() < deadline:
        ticket = find_ticket(refund_id)
        if ticket:
            break
        time.sleep(2)
    ticket_id = (ticket or {}).get("ticket_id")
    state["ticket_id"] = ticket_id
    rep.check("unknown_refund_creates_deduplicated_ticket", bool(ticket_id), {
        "ticket": ticket,
    })

    status, query_resp, _ = request(
        "POST", f"{PORTAL}/api/m5/refunds/{refund_id}/query", timeout=30,
    ) if refund_id else (0, {}, {})
    queried_refund = query_resp.get("data") if isinstance(query_resp, dict) else None
    deadline = time.monotonic() + 15
    while queried_refund and queried_refund.get("status") in {"processing", "unknown"} and time.monotonic() < deadline:
        time.sleep(0.5)
        status, query_resp, _ = request("POST", f"{PORTAL}/api/m5/refunds/{refund_id}/query", timeout=10)
        queried_refund = query_resp.get("data")
    query_settled = bool(queried_refund and queried_refund.get("status") == "succeeded")
    rep.check("query_observes_original_refund_terminal", status == 200 and query_settled, {
        "http_status": status, "refund": queried_refund,
    })

    time.sleep(1)
    reserved = mysql_scalar(
        f"SELECT reserved_amount_minor FROM m5_wallet_orders WHERE order_no='{order_no}'"
    )
    settled = mysql_scalar(
        f"SELECT settled_amount_minor FROM m5_wallet_orders WHERE order_no='{order_no}'"
    )
    rep.check("mysql_amount_reservation_released_and_settled",
              reserved == "0" and settled == "3000", {
                  "reserved_amount_minor": reserved,
                  "settled_amount_minor": settled,
              })

    check_delivery(rep, refund_id)
    # 3. Support 容器经 Docker 网络访问 Portal，并执行确定性 Workflow + RAG 证据查询。
    status, support_tickets, _ = request("GET", f"{SUPPORT}/api/m2/tickets", timeout=20)
    support_sees_ticket = False
    if status == 200 and support_tickets.get("ok"):
        support_sees_ticket = any(
            x.get("ticket_id") == ticket_id
            for x in support_tickets.get("data", [])
        )
    rep.check("support_to_portal_docker_network", status == 200 and support_sees_ticket, {
        "http_status": status, "ticket_id": ticket_id,
    })

    run_id_support = None
    workflow_ok = False
    callback_synced = False
    trace_has_rag = False
    workflow_run: dict[str, Any] | None = None
    if ticket_id:
        status, run_resp, _ = request(
            "POST", f"{SUPPORT}/api/m3/tickets/{ticket_id}/runs",
            {"mode": "workflow", "execute_replay": False}, timeout=90,
        )
        workflow_run = run_resp.get("data") if isinstance(run_resp, dict) else None
        run_id_support = (workflow_run or {}).get("run_id")
        workflow_plan = (workflow_run or {}).get("plan") or {}
        workflow_diagnosis = workflow_plan.get("diagnosis") or {}
        workflow_trace = (
            (workflow_run or {}).get("tool_trace")
            or (workflow_run or {}).get("trace")
            or workflow_plan.get("tool_trace")
            or []
        )
        rag_calls = [
            item for item in workflow_trace
            if isinstance(item, dict)
            and item.get("tool") == "search_refund_knowledge"
            and item.get("ok") is True
        ]
        citations = workflow_diagnosis.get("citations") or []
        citation_sources = [str(item.get("source", "")) for item in citations if isinstance(item, dict)]
        # The diagnostic query does not contain the unique smoke marker. Repeated
        # runs may rank older, equally relevant documents ahead of the new one.
        retrieved_sources = {
            str(candidate.get("source"))
            for call in rag_calls
            for candidate in ((call.get("result") or {}).get("data") or {}).get("results", [])
            if isinstance(candidate, dict) and candidate.get("source")
        }
        rag_evidence = bool(retrieved_sources.intersection(citation_sources))
        workflow_ok = status == 200 and bool(run_id_support)
        callback_synced = (workflow_run or {}).get("callback_status") == "synced"
        state["support_run_id"] = run_id_support
        rep.check("support_workflow_queries_portal_and_rag",
                  workflow_ok and callback_synced and rag_evidence, {
                      "http_status": status,
                      "run_id": run_id_support,
                      "callback_status": (workflow_run or {}).get("callback_status"),
                      "rag_tool_calls": len(rag_calls),
                      "citation_sources": citation_sources,
                      "status": (workflow_run or {}).get("status"),
                  })

    # 4. 退款终态 + Workflow query-only 回填后，工单只能进入待接入方确认。
    ticket_after = None
    pending = False
    deadline = time.time() + 20
    while ticket_id and time.time() < deadline:
        status, body, _ = request("GET", f"{PORTAL}/api/tickets/{ticket_id}", timeout=15)
        ticket_after = body.get("data") if isinstance(body, dict) else None
        if ticket_after and ticket_after.get("status") == "pending_user_verification":
            pending = True
            break
        time.sleep(2)
    rep.check("terminal_refund_moves_ticket_to_pending_confirmation", pending, {
        "ticket": ticket_after,
    })

    confirmed = False
    verify_body = None
    if pending and ticket_id:
        status, verify_resp, _ = request(
            "POST", f"{PORTAL}/api/tickets/{ticket_id}/verification",
            {"result": "confirmed"}, timeout=20,
        )
        verify_body = verify_resp.get("data") if isinstance(verify_resp, dict) else None
        confirmed = status == 200 and verify_body and verify_body.get("status") == "resolved"
    rep.check("partner_confirmation_resolves_ticket", confirmed, {
        "ticket": verify_body,
    })

    state["pre_completed_at"] = now()
    return state


def postflight(rep: Report, state: dict[str, Any]) -> dict[str, Any]:
    run_id = state.get("run_id")
    marker = state.get("marker")
    doc_id = state.get("rag_doc_id")
    refund_id = state.get("refund_id")
    ticket_id = state.get("ticket_id")
    support_run_id = state.get("support_run_id")
    question = state.get("rag_question")

    health = {
        "rag": wait_http("rag", f"{RAG}/health", timeout=150),
        "portal": wait_http("portal", f"{PORTAL}/api/health", timeout=150),
        "support": wait_http("support", f"{SUPPORT}/docs", timeout=150),
    }
    rep.check("restart_container_http_health", all(x["ok"] for x in health.values()), health)

    status, docs, _ = request("GET", f"{RAG}/knowledge/documents", timeout=30)
    doc_list = ((docs or {}).get("documents") if isinstance(docs, dict) else None) or []
    doc_persisted = any(x.get("doc_id") == doc_id for x in doc_list)
    rep.check("rag_sqlite_document_volume_persisted", status == 200 and doc_persisted, {
        "http_status": status, "doc_id": doc_id, "document_count": len(doc_list),
    })

    search_hit = False
    search_status = None
    if question:
        search_status, search, _ = request("POST", f"{RAG}/search", {
            "question": question, "top_k": 5,
        }, timeout=120)
        search_hit = marker in json.dumps(search, ensure_ascii=False)
    rep.check("rag_index_searchable_after_restart", search_status == 200 and search_hit, {
        "http_status": search_status, "marker_hit": search_hit,
    })

    request("POST", f"{RAG}/search", {"question": question, "top_k": 5}, timeout=120)
    time.sleep(1)
    keys = redis_dbsize()
    rep.check("redis_cache_repopulated_after_restart", keys is not None and keys > 0, {
        "redis_dbsize": keys,
    })

    refund = None
    if refund_id:
        status, body, _ = request("GET", f"{PORTAL}/api/m5/refunds/{refund_id}", timeout=20)
        refund = body.get("data") if isinstance(body, dict) else None
    rep.check("mysql_refund_terminal_state_persisted",
              bool(refund and refund.get("status") == "succeeded"), {
                  "refund_id": refund_id, "refund": refund,
              })

    ticket = None
    if ticket_id:
        status, body, _ = request("GET", f"{PORTAL}/api/tickets/{ticket_id}", timeout=20)
        ticket = body.get("data") if isinstance(body, dict) else None
    rep.check("mysql_ticket_resolved_state_persisted",
              bool(ticket and ticket.get("status") == "resolved"), {
                  "ticket_id": ticket_id, "ticket": ticket,
              })

    support_run = None
    if support_run_id:
        status, body, _ = request("GET", f"{SUPPORT}/api/m3/runs/{support_run_id}", timeout=20)
        support_run = body.get("data") if isinstance(body, dict) else None
    rep.check("support_sqlite_diagnosis_run_persisted",
              bool(support_run and support_run.get("run_id") == support_run_id), {
                  "http_status": status if support_run_id else None,
                  "run_id": support_run_id,
                  "callback_status": (support_run or {}).get("callback_status"),
              })

    state["post_completed_at"] = now()
    return state


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=["pre", "post"])
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR, help="独立验收输出目录")
    args = parser.parse_args()
    global STATE_PATH
    STATE_PATH = args.output_dir.resolve() / "docker_smoke_state.json"
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)

    state = load_state()
    rep = Report(args.phase)
    rep.report_path = STATE_PATH.parent / f"docker_compose_smoke_{args.phase}.json"
    try:
        check_boundaries(rep)
        if args.phase == "pre":
            state = preflight(rep, state)
        else:
            state = postflight(rep, state)
            check_delivery(rep, state["refund_id"])
    except Exception as exc:  # noqa: BLE001
        rep.check("unexpected_script_error", False, {
            "error_type": type(exc).__name__, "error": str(exc),
        })
    finally:
        save_state(state)
        rep.save(state)
    return 0 if rep.total > 0 and rep.passed_count() == rep.total else 1


if __name__ == "__main__":
    raise SystemExit(main())
