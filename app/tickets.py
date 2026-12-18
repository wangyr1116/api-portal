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
        SELECT ticket_id, request_id, description, status, created_at, updated_at
        FROM tickets
        WHERE request_id = %s
    """
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (request_id,))
            return _serialize_ticket(cursor.fetchone())


def get_ticket(ticket_id: str) -> dict[str, Any] | None:
    sql = """
        SELECT ticket_id, request_id, description, status, created_at, updated_at
        FROM tickets
        WHERE ticket_id = %s
    """
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (ticket_id,))
            return _serialize_ticket(cursor.fetchone())


TICKET_STATUSES = {
    "submitted",
    "investigating",
    "pending_user_verification",
    "resolved",
}


def list_tickets(status: str | None = None) -> list[dict[str, Any]]:
    sql = """
        SELECT t.ticket_id, t.request_id, t.description, t.status,
               t.created_at, t.updated_at,
               f.status_code, f.error_code, f.error_summary
        FROM tickets AS t
        INNER JOIN request_failures AS f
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
                    "SELECT ticket_id, status FROM tickets WHERE ticket_id=%s FOR UPDATE",
                    (ticket_id,),
                )
                row = cursor.fetchone()
                if row is None:
                    connection.rollback()
                    return None, False

                if row["status"] not in expected:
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


def create_ticket(request_id: str, description: str) -> tuple[dict[str, Any], bool]:
    """返回 (工单, 是否本次新建)。

    request_id 不存在时抛出 LookupError；
    同一 request_id 已建单时返回原工单和 created=False。
    """
    failure = get_request_failure(request_id)
    if failure is None:
        raise LookupError(request_id)

    ticket_id = _generate_ticket_id()
    sql = """
        INSERT INTO tickets (ticket_id, request_id, description, status)
        VALUES (%s, %s, %s, 'submitted')
    """

    try:
        with closing(connect()) as connection:
            with connection.cursor() as cursor:
                cursor.execute(sql, (ticket_id, request_id, description))
            connection.commit()
    except pymysql.MySQLError as exc:
        if _is_duplicate_request_id_error(exc):
            existing = get_ticket_by_request_id(request_id)
            if existing is not None:
                return existing, False
        raise

    created = get_ticket(ticket_id)
    if created is None:  # 正常不会发生；保留防御性错误。
        raise RuntimeError("工单插入成功但查询失败")
    return created, True
