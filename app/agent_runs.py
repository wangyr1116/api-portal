"""Support Agent 诊断/复测运行记录与门户工单状态机。

门户是工单状态的唯一所有者；Support Agent 只通过稳定 run_id 回填结果。
同一 run_id 的重复终态回填不会重复写记录或反复迁移工单。
"""

from __future__ import annotations

import json
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any

import pymysql

from .db import connect

DUPLICATE_ENTRY_ERRNO = 1062

RUN_STATUSES = {
    "running",
    "replay_passed",
    "replay_failed",
    "blocked",
    "failed",
}

TERMINAL_RUN_STATUSES = {
    "replay_passed",
    "replay_failed",
    "blocked",
    "failed",
}

# Agent 结果到工单状态的映射。resolved 只能由接入方显式确认，不能由 Agent 自动结案。
TICKET_TRANSITIONS = {
    "replay_passed": "pending_user_verification",
    "replay_failed": "investigating",
    "blocked": "investigating",
    "failed": "investigating",
}


def generate_run_id() -> str:
    return f"R{datetime.now().strftime('%Y%m%d%H%M%S%f')}{uuid.uuid4().hex[:10]}"


def _json_value(value: Any) -> str | None:
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _normalize(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    for key in ("replay_request", "replay_response", "assertions"):
        value = row.get(key)
        if isinstance(value, str):
            try:
                row[key] = json.loads(value)
            except json.JSONDecodeError:
                pass
    for key, value in list(row.items()):
        if isinstance(value, datetime):
            row[key] = value.isoformat()
    return row


def get_run(run_id: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT run_id, ticket_id, request_id, task_id, status, diagnosis,
                       error_code, action, replay_case, replay_request,
                       replay_response, assertions, error_message,
                       created_at, updated_at
                FROM ticket_agent_runs
                WHERE run_id = %s
                """,
                (run_id,),
            )
            return _normalize(cursor.fetchone())


def list_runs(ticket_id: str) -> list[dict[str, Any]]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT run_id, ticket_id, request_id, task_id, status, diagnosis,
                       error_code, action, replay_case, replay_request,
                       replay_response, assertions, error_message,
                       created_at, updated_at
                FROM ticket_agent_runs
                WHERE ticket_id = %s
                ORDER BY created_at ASC, run_id ASC
                """,
                (ticket_id,),
            )
            return [_normalize(row) for row in cursor.fetchall()]


def _get_ticket(cursor, ticket_id: str, *, for_update: bool = False):
    suffix = " FOR UPDATE" if for_update else ""
    cursor.execute(
        f"SELECT ticket_id, request_id, status, ticket_kind, refund_id FROM tickets WHERE ticket_id=%s{suffix}",
        (ticket_id,),
    )
    return cursor.fetchone()


def start_run(
    *,
    ticket_id: str,
    run_id: str,
    task_id: str | None = None,
    action: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """创建 running 记录，并把 submitted 工单推进到 investigating。

    重复 run_id 返回原记录和 created=False，不覆盖已有诊断结果。
    """
    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                ticket = _get_ticket(cursor, ticket_id, for_update=True)
                if ticket is None:
                    connection.rollback()
                    raise LookupError(ticket_id)

                existing = get_run(run_id)
                if existing is not None:
                    connection.rollback()
                    if existing["ticket_id"] != ticket_id:
                        raise ValueError("run_id 已关联其他工单")
                    return existing, False

                cursor.execute(
                    """
                    INSERT INTO ticket_agent_runs (
                        run_id, ticket_id, request_id, task_id, status, action
                    ) VALUES (%s, %s, %s, %s, 'running', %s)
                    """,
                    (
                        run_id,
                        ticket_id,
                        ticket["request_id"],
                        task_id,
                        action,
                    ),
                )

                # 已结案工单不允许被迟到的启动动作重新打开。
                if ticket["status"] == "submitted":
                    cursor.execute(
                        "UPDATE tickets SET status='investigating' WHERE ticket_id=%s",
                        (ticket_id,),
                    )
            connection.commit()
        except pymysql.MySQLError as exc:
            connection.rollback()
            if exc.args and exc.args[0] == DUPLICATE_ENTRY_ERRNO:
                existing = get_run(run_id)
                if existing is not None:
                    if existing["ticket_id"] != ticket_id:
                        raise ValueError("run_id 已关联其他工单")
                    return existing, False
            raise

    created = get_run(run_id)
    if created is None:
        raise RuntimeError("AgentRun 插入成功但查询失败")
    return created, True


def finalize_run(
    run_id: str,
    *,
    status: str,
    diagnosis: str | None = None,
    error_code: str | None = None,
    action: str | None = None,
    replay_case: str | None = None,
    replay_request: dict[str, Any] | None = None,
    replay_response: dict[str, Any] | None = None,
    assertions: list[dict[str, Any]] | None = None,
    error_message: str | None = None,
) -> tuple[dict[str, Any], bool, bool]:
    """终态回填。

    返回 (run, run_was_updated, ticket_status_changed)。
    已终态 run 不覆盖；resolved 工单不被迟到回调重开。
    """
    if status not in TERMINAL_RUN_STATUSES:
        raise ValueError("finalize_run 只接受终态状态")

    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT ticket_id, status FROM ticket_agent_runs WHERE run_id=%s FOR UPDATE",
                    (run_id,),
                )
                run_row = cursor.fetchone()
                if run_row is None:
                    connection.rollback()
                    raise LookupError(run_id)

                if run_row["status"] in TERMINAL_RUN_STATUSES:
                    connection.rollback()
                    return get_run(run_id), False, False

                cursor.execute(
                    """
                    UPDATE ticket_agent_runs
                    SET status=%s,
                        diagnosis=%s,
                        error_code=%s,
                        action=COALESCE(%s, action),
                        replay_case=%s,
                        replay_request=%s,
                        replay_response=%s,
                        assertions=%s,
                        error_message=%s
                    WHERE run_id=%s
                    """,
                    (
                        status,
                        diagnosis,
                        error_code,
                        action,
                        replay_case,
                        _json_value(replay_request),
                        _json_value(replay_response),
                        _json_value(assertions or []),
                        error_message,
                        run_id,
                    ),
                )

                ticket_changed = False
                target_status = TICKET_TRANSITIONS[status]
                ticket = _get_ticket(cursor, run_row["ticket_id"], for_update=True)
                if ticket is not None and ticket["ticket_kind"] == "async_refund":
                    # Confirm only against the portal-owned terminal refund state; no replay required.
                    cursor.execute("SELECT status FROM m5_refund_requests WHERE refund_id=%s", (ticket["refund_id"],))
                    refund = cursor.fetchone()
                    target_status = ("pending_user_verification" if refund and refund["status"] in {"succeeded", "failed"} and status == "blocked" and (action or "").endswith("_query_only") else "investigating")
                if ticket is not None and ticket["status"] != "resolved":
                    # pending_user_verification 收到新的失败/阻断时回到 investigating；
                    # 相同通过结果重复到达时保持 pending，不产生无意义更新。
                    if ticket["status"] != target_status:
                        cursor.execute(
                            "UPDATE tickets SET status=%s WHERE ticket_id=%s",
                            (target_status, ticket["ticket_id"]),
                        )
                        ticket_changed = cursor.rowcount == 1

            connection.commit()
        except Exception:
            connection.rollback()
            raise

    return get_run(run_id), True, ticket_changed
