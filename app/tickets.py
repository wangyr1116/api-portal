"""工单创建与查询。

数据库唯一约束 uk_tickets_request_id 是幂等的最终兜底：
即使两个并发请求同时通过“先查询”，也只有一个 INSERT 能成功。
"""

from __future__ import annotations

import uuid
from contextlib import closing
from datetime import datetime
from typing import Any

import pymysql

from .db import connect, get_request_failure

DUPLICATE_ENTRY_ERRNO = 1062


def _generate_ticket_id() -> str:
    # 时间前缀方便人工阅读，随机后缀避免并发建单时 ticket_id 主键碰撞。
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    return f"T{timestamp}{uuid.uuid4().hex[:8]}"


def _serialize_ticket(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    for key, value in row.items():
        if isinstance(value, datetime):
            row[key] = value.isoformat()
    return row


def _is_duplicate_request_id_error(exc: pymysql.MySQLError) -> bool:
    if not exc.args or exc.args[0] != DUPLICATE_ENTRY_ERRNO:
        return False
    message = str(exc.args[1]) if len(exc.args) > 1 else str(exc)
    # 主键 ticket_id 冲突理论上也可能是 1062；这里只把 request_id 唯一键冲突视为重复建单。
    return "uk_tickets_request_id" in message or "request_id" in message


def get_ticket_by_request_id(request_id: str) -> dict[str, Any] | None:
    sql = """
        SELECT ticket_id, request_id, ticket_kind, submission_key, order_no, refund_id,
               idempotency_key, description, status, created_at, updated_at
        FROM tickets
        WHERE request_id = %s
    """
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (request_id,))
            return _serialize_ticket(cursor.fetchone())


def get_ticket(ticket_id: str) -> dict[str, Any] | None:
    sql = """
        SELECT ticket_id, request_id, ticket_kind, submission_key, order_no, refund_id,
               idempotency_key, description, status, created_at, updated_at
        FROM tickets
        WHERE ticket_id = %s
    """
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (ticket_id,))
            ticket = _serialize_ticket(cursor.fetchone())
    if ticket is not None:
        ticket["evidence_links"] = list_evidence_links(ticket_id)
        if ticket.get("ticket_kind") == "async_refund":
            ticket["async_refund_evidence"] = async_refund_evidence(ticket["refund_id"])
    return ticket


TICKET_STATUSES = {
    "submitted",
    "investigating",
    "pending_user_verification",
    "resolved",
}


def list_tickets(status: str | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT t.ticket_id, t.request_id, t.ticket_kind, t.submission_key,
               t.order_no, t.refund_id, t.idempotency_key, t.description, t.status,
               t.created_at, t.updated_at,
               f.status_code, f.error_code, f.error_summary
        FROM tickets AS t
        LEFT JOIN request_failures AS f
            ON f.request_id = t.request_id
    """
    params: tuple[Any, ...] = ()
    if status:
        if status not in TICKET_STATUSES:
            raise ValueError(f"非法工单状态: {status}")
        sql += " WHERE t.status = %s"
        params = (status,)
    sql += " ORDER BY t.created_at DESC, t.ticket_id DESC"

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            return [_serialize_ticket(row) for row in cursor.fetchall()]


def verify_ticket(ticket_id: str, result: str) -> tuple[dict[str, Any] | None, bool]:
    """接入方确认结果。返回 (工单, 是否发生状态变化)。"""
    if result not in {"confirmed", "failed"}:
        raise ValueError("result 只能是 confirmed 或 failed")

    target_status = "resolved" if result == "confirmed" else "investigating"
    expected = ("pending_user_verification",)

    with closing(connect()) as connection:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT ticket_id, status, ticket_kind, refund_id FROM tickets WHERE ticket_id=%s FOR UPDATE",
                    (ticket_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    connection.rollback()
                    return None, False

                if row["status"] not in expected:
                    connection.rollback()
                    return get_ticket(ticket_id), False

                if row["ticket_kind"] == "async_refund" and result == "confirmed":
                    cursor.execute("SELECT status FROM m5_refund_requests WHERE refund_id=%s", (row["refund_id"],))
                    refund = cursor.fetchone()
                    if not refund or refund["status"] not in {"succeeded", "failed"}:
                        connection.rollback()
                        return get_ticket(ticket_id), False

                cursor.execute(
                    "UPDATE tickets SET status=%s WHERE ticket_id=%s",
                    (target_status, ticket_id),
                )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    return get_ticket(ticket_id), True


EVIDENCE_TYPES = {"request_failure", "refund", "order", "idempotency_key"}
EVIDENCE_SOURCES = {"initial_failure", "user_provided", "discovered", "controlled_replay"}
DISCOVERED_BY = {"portal", "workflow", "agent", "evaluation", "system"}


def list_evidence_links(ticket_id: str) -> list[dict[str, Any]]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, ticket_id, evidence_type, evidence_ref, source,
                       discovered_by, created_at
                FROM ticket_evidence_links
                WHERE ticket_id=%s
                ORDER BY created_at ASC, id ASC
                """,
                (ticket_id,),
            )
            rows = cursor.fetchall()
    result = []
    for row in rows:
        if isinstance(row.get("created_at"), datetime):
            row["created_at"] = row["created_at"].isoformat()
        result.append(row)
    return result


def add_evidence_link(
    ticket_id: str,
    evidence_type: str,
    evidence_ref: str,
    *,
    source: str = "discovered",
    discovered_by: str = "system",
) -> dict[str, Any]:
    if evidence_type not in EVIDENCE_TYPES:
        raise ValueError(f"非法证据类型: {evidence_type}")
    if source not in EVIDENCE_SOURCES:
        raise ValueError(f"非法证据来源: {source}")
    if discovered_by not in DISCOVERED_BY:
        raise ValueError(f"非法发现方: {discovered_by}")
    evidence_ref = (evidence_ref or "").strip()
    if not evidence_ref:
        raise ValueError("evidence_ref 不能为空")

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT IGNORE INTO ticket_evidence_links
                    (ticket_id, evidence_type, evidence_ref, source, discovered_by)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (ticket_id, evidence_type, evidence_ref[:128], source, discovered_by),
            )
        connection.commit()
    links = list_evidence_links(ticket_id)
    for link in links:
        if link["evidence_type"] == evidence_type and link["evidence_ref"] == evidence_ref[:128]:
            return link
    raise RuntimeError("证据关联写入后查询失败")


def _add_identifier_links(
    cursor,
    ticket_id: str,
    *,
    request_id: str | None = None,
    order_no: str | None = None,
    refund_id: str | None = None,
    idempotency_key: str | None = None,
    source: str = "user_provided",
    discovered_by: str = "portal",
) -> None:
    items = [
        ("request_failure", request_id),
        ("order", order_no),
        ("refund", refund_id),
        ("idempotency_key", idempotency_key),
    ]
    for evidence_type, value in items:
        if value:
            cursor.execute(
                """
                INSERT IGNORE INTO ticket_evidence_links
                    (ticket_id, evidence_type, evidence_ref, source, discovered_by)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (ticket_id, evidence_type, str(value)[:128], source, discovered_by),
            )


def create_async_refund_ticket(cursor, refund_id: str, reason: str) -> str | None:
    """Create one incident per M5 refund inside the caller's transaction."""
    cursor.execute("SELECT refund_id, order_no FROM m5_refund_requests WHERE refund_id=%s", (refund_id,))
    refund = cursor.fetchone()
    if refund is None:
        return None
    key = f"m5-incident:{refund_id}"
    ticket_id = _generate_ticket_id()
    cursor.execute(
        """INSERT INTO tickets (ticket_id, ticket_kind, submission_key, order_no, refund_id, description, status)
           VALUES (%s, 'async_refund', %s, %s, %s, %s, 'submitted')
           ON DUPLICATE KEY UPDATE ticket_id=ticket_id""",
        (ticket_id, key, refund["order_no"], refund_id, f"异步退款异常：{reason}。请核对渠道结果、任务及金额状态。"),
    )
    cursor.execute("SELECT ticket_id, ticket_kind, refund_id FROM tickets WHERE submission_key=%s", (key,))
    ticket = cursor.fetchone()
    if not ticket or ticket["ticket_kind"] != "async_refund" or ticket["refund_id"] != refund_id:
        raise RuntimeError("异步退款工单关联冲突")
    _add_identifier_links(cursor, ticket["ticket_id"], order_no=refund["order_no"], refund_id=refund_id,
                          source="discovered", discovered_by="system")
    return ticket["ticket_id"]


def async_refund_evidence(refund_id: str) -> dict | None:
    """Read only the linked refund, order and compact operational evidence."""
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT refund_id,order_no,amount_minor,currency,status,channel_refund_id,last_error_code,attempt_count,query_count FROM m5_refund_requests WHERE refund_id=%s", (refund_id,))
            refund = cursor.fetchone()
            if not refund:
                return None
            cursor.execute("SELECT order_no,total_amount_minor,reserved_amount_minor,settled_amount_minor FROM m5_wallet_orders WHERE order_no=%s", (refund["order_no"],))
            order = cursor.fetchone()
            cursor.execute("SELECT direction,http_status,ok,error_code,created_at FROM m5_refund_attempts WHERE refund_id=%s ORDER BY attempt_id DESC LIMIT 8", (refund_id,))
            attempts = [_serialize_ticket(row) for row in cursor.fetchall()]
            cursor.execute("SELECT job_id,job_type,status,attempts,last_error_code FROM m5_jobs WHERE aggregate_type='refund' AND aggregate_id=%s ORDER BY id DESC LIMIT 8", (refund_id,))
            jobs = list(cursor.fetchall())
    return {"refund": refund, "order": order, "attempts": attempts, "jobs": jobs}


def get_ticket_by_submission_key(submission_key: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT ticket_id, request_id, ticket_kind, submission_key, order_no,
                       refund_id, idempotency_key, description, status, created_at, updated_at
                FROM tickets WHERE submission_key=%s
                """,
                (submission_key,),
            )
            ticket = _serialize_ticket(cursor.fetchone())
    if ticket is not None:
        ticket["evidence_links"] = list_evidence_links(ticket["ticket_id"])
    return ticket


def create_ticket(request_id: str, description: str) -> tuple[dict[str, Any], bool]:
    """返回 (工单, 是否本次新建)。同一 request_id 重复建单保持幂等。"""
    failure = get_request_failure(request_id)
    if failure is None:
        raise LookupError(request_id)

    ticket_id = _generate_ticket_id()
    context = failure.get("business_context") or {}
    sql = """
        INSERT INTO tickets (
            ticket_id, request_id, ticket_kind, order_no, refund_id,
            idempotency_key, description, status
        ) VALUES (%s, %s, 'reported_failure', %s, %s, %s, %s, 'submitted')
    """

    try:
        with closing(connect()) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql,
                    (
                        ticket_id,
                        request_id,
                        context.get("order_no"),
                        context.get("refund_id"),
                        context.get("idempotency_key"),
                        description,
                    ),
                )
                _add_identifier_links(
                    cursor,
                    ticket_id,
                    request_id=request_id,
                    order_no=context.get("order_no"),
                    refund_id=context.get("refund_id"),
                    idempotency_key=context.get("idempotency_key"),
                    source="initial_failure",
                )
            connection.commit()
    except pymysql.MySQLError as exc:
        if _is_duplicate_request_id_error(exc):
            existing = get_ticket_by_request_id(request_id)
            if existing is not None:
                return existing, False
        raise

    created = get_ticket(ticket_id)
    if created is None:
        raise RuntimeError("工单插入成功但查询失败")
    return created, True


def create_user_report(
    description: str,
    *,
    submission_key: str | None = None,
    order_no: str | None = None,
    refund_id: str | None = None,
    idempotency_key: str | None = None,
    request_id: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """接入方主动报障；submission_key 相同的重复提交返回原工单。"""
    if request_id:
        failure = get_request_failure(request_id)
        if failure is None:
            raise LookupError(request_id)
        # 若该失败记录已经建单，仍由 request_id 唯一约束保证幂等。
        existing = get_ticket_by_request_id(request_id)
        if existing is not None:
            return existing, False

    if submission_key and submission_key.startswith("m5-incident:"):
        raise ValueError("该提交键前缀由系统保留")
    if submission_key:
        existing = get_ticket_by_submission_key(submission_key)
        if existing is not None:
            return existing, False

    ticket_id = _generate_ticket_id()
    sql = """
        INSERT INTO tickets (
            ticket_id, request_id, ticket_kind, submission_key, order_no, refund_id,
            idempotency_key, description, status
        ) VALUES (%s, %s, 'user_report', %s, %s, %s, %s, %s, 'submitted')
    """
    try:
        with closing(connect()) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    sql,
                    (
                        ticket_id,
                        request_id,
                        submission_key,
                        order_no,
                        refund_id,
                        idempotency_key,
                        description,
                    ),
                )
                _add_identifier_links(
                    cursor,
                    ticket_id,
                    request_id=request_id,
                    order_no=order_no,
                    refund_id=refund_id,
                    idempotency_key=idempotency_key,
                    source="user_provided",
                )
            connection.commit()
    except pymysql.MySQLError as exc:
        if exc.args and exc.args[0] == DUPLICATE_ENTRY_ERRNO and submission_key:
            existing = get_ticket_by_submission_key(submission_key)
            if existing is not None:
                return existing, False
        raise

    created = get_ticket(ticket_id)
    if created is None:
        raise RuntimeError("主动报障工单插入成功但查询失败")
    return created, True


# 兼容早期 M3 命名。
def create_fuzzy_ticket(*args, **kwargs):
    return create_user_report(*args, **kwargs)
