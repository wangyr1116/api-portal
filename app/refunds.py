"""退款沙箱领域服务。

核心一致性规则：
1. 退款记录插入、订单累计金额更新、订单状态更新在同一个事务中提交；
2. 新退款先对 sandbox_orders 对应订单加行锁，再按数据库当前值计算可退金额；
3. idempotency_key 唯一约束是并发重复提交的最终兜底；
4. 只持久化成功退款，业务校验失败不占用幂等键。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import closing
from datetime import datetime
from typing import Any

import pymysql

from .db import connect

DUPLICATE_ENTRY_ERRNO = 1062
LOCK_WAIT_TIMEOUT_ERRNO = 1205
DEADLOCK_ERRNO = 1213

REFUNDABLE_STATUSES = {"paid", "partially_refunded"}


class RefundError(Exception):
    """可展示给调用方并可保存为失败证据的退款业务异常。"""

    def __init__(
        self,
        *,
        status_code: int,
        error_code: str,
        message: str,
        context: dict[str, Any] | None = None,
        field: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.message = message
        self.context = context or {}
        self.field = field


class RefundPersistenceError(Exception):
    """数据库事务、死锁或锁等待异常；此时不能向调用方报告退款成功。"""


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def serialize_order(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    result = dict(row)
    total = int(result["total_amount_minor"])
    refunded = int(result["refunded_amount_minor"])
    available = max(total - refunded, 0)
    status = str(result.get("status") or "")
    result["available_refund_amount_minor"] = available
    result["refundable"] = status in REFUNDABLE_STATUSES and available > 0
    if status == "closed":
        block_reason = "订单已关闭，不允许发起新退款。"
    elif status == "refunded" or available == 0:
        block_reason = "订单已全额退款，剩余可退金额为 0。"
    elif status not in REFUNDABLE_STATUSES:
        block_reason = f"订单状态 {status} 不允许发起退款。"
    else:
        block_reason = None
    result["refund_block_reason"] = block_reason
    return {key: _iso(value) for key, value in result.items()}


def serialize_refund(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {key: _iso(value) for key, value in dict(row).items()}


def canonical_request_hash(
    *, order_no: str, amount_minor: int, currency: str
) -> str:
    """对真正影响退款结果的参数做规范化哈希。"""
    payload = {
        "order_no": order_no,
        "amount_minor": amount_minor,
        "currency": currency,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _generate_refund_id() -> str:
    timestamp = datetime.now().strftime("%Y%m%d%H%M%S%f")
    return f"R{timestamp}{uuid.uuid4().hex[:8]}"


def _find_idempotent_refund(
    cursor, idempotency_key: str, *, for_update: bool = False
) -> dict[str, Any] | None:
    suffix = " FOR UPDATE" if for_update else ""
    cursor.execute(
        f"""
        SELECT refund_id, order_no, idempotency_key, request_hash,
               amount_minor, currency, status, source_request_id,
               created_at, updated_at
        FROM refund_requests
        WHERE idempotency_key = %s
        {suffix}
        """,
        (idempotency_key,),
    )
    return serialize_refund(cursor.fetchone())


def _get_order(cursor, order_no: str, *, for_update: bool = False):
    suffix = " FOR UPDATE" if for_update else ""
    cursor.execute(
        f"""
        SELECT order_no, status, total_amount_minor, refunded_amount_minor,
               currency, created_at, updated_at
        FROM sandbox_orders
        WHERE order_no = %s
        {suffix}
        """,
        (order_no,),
    )
    return cursor.fetchone()


def _list_refunds(cursor, order_no: str | None = None) -> list[dict[str, Any]]:
    if order_no is None:
        cursor.execute(
            """
            SELECT refund_id, order_no, idempotency_key, request_hash,
                   amount_minor, currency, status, source_request_id,
                   created_at, updated_at
            FROM refund_requests
            ORDER BY created_at DESC, refund_id DESC
            """
        )
    else:
        cursor.execute(
            """
            SELECT refund_id, order_no, idempotency_key, request_hash,
                   amount_minor, currency, status, source_request_id,
                   created_at, updated_at
            FROM refund_requests
            WHERE order_no = %s
            ORDER BY created_at DESC, refund_id DESC
            """,
            (order_no,),
        )
    return [serialize_refund(row) for row in cursor.fetchall()]


def list_orders() -> list[dict[str, Any]]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT order_no, status, total_amount_minor, refunded_amount_minor,
                       currency, created_at, updated_at
                FROM sandbox_orders
                ORDER BY order_no
                """
            )
            return [serialize_order(row) for row in cursor.fetchall()]


def get_order(order_no: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            return serialize_order(_get_order(cursor, order_no))


def get_refund(refund_id: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT refund_id, order_no, idempotency_key, request_hash,
                       amount_minor, currency, status, source_request_id,
                       created_at, updated_at
                FROM refund_requests
                WHERE refund_id = %s
                """,
                (refund_id,),
            )
            return serialize_refund(cursor.fetchone())


def get_refund_by_idempotency_key(idempotency_key: str) -> dict[str, Any] | None:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            return _find_idempotent_refund(cursor, idempotency_key)


def list_order_refunds(order_no: str) -> list[dict[str, Any]]:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            if _get_order(cursor, order_no) is None:
                raise LookupError(order_no)
            return _list_refunds(cursor, order_no)


def _idempotency_conflict(
    idempotency_key: str,
    request_hash: str,
    existing: dict[str, Any],
    *,
    order_no: str,
    amount_minor: int,
    currency: str,
) -> RefundError:
    return RefundError(
        status_code=409,
        error_code="IDEMPOTENCY_KEY_CONFLICT",
        message="相同 Idempotency-Key 对应了不同的退款参数；请使用新的幂等键发起新请求。",
        context={
            "order_no": order_no,
            "requested_amount_minor": amount_minor,
            "currency": currency,
            "idempotency_key": idempotency_key,
            "existing_refund_id": existing.get("refund_id"),
            "existing_order_no": existing.get("order_no"),
            "same_key_existing_request_hash": existing.get("request_hash") != request_hash,
        },
        field="idempotency_key",
    )


def _replay_or_conflict(
    existing: dict[str, Any],
    *,
    request_hash: str,
    idempotency_key: str,
    order_no: str,
    amount_minor: int,
    currency: str,
) -> tuple[dict[str, Any], bool]:
    if existing["request_hash"] == request_hash:
        return existing, False
    raise _idempotency_conflict(
        idempotency_key,
        request_hash,
        existing,
        order_no=order_no,
        amount_minor=amount_minor,
        currency=currency,
    )


def _insert_refund(
    cursor,
    *,
    refund_id: str,
    order_no: str,
    idempotency_key: str,
    request_hash: str,
    amount_minor: int,
    currency: str,
) -> None:
    cursor.execute(
        """
        INSERT INTO refund_requests (
            refund_id, order_no, idempotency_key, request_hash,
            amount_minor, currency, status
        ) VALUES (%s, %s, %s, %s, %s, %s, 'succeeded')
        """,
        (
            refund_id,
            order_no,
            idempotency_key,
            request_hash,
            amount_minor,
            currency,
        ),
    )


def _apply_refund_to_order(
    cursor,
    *,
    order_no: str,
    current_status: str,
    total_amount_minor: int,
    refunded_amount_minor: int,
    amount_minor: int,
) -> tuple[int, str]:
    """更新累计金额和状态。独立成函数也便于测试注入中途异常。"""
    new_refunded_amount = refunded_amount_minor + amount_minor
    if new_refunded_amount == total_amount_minor:
        new_status = "refunded"
    elif new_refunded_amount > 0:
        new_status = "partially_refunded"
    else:
        new_status = current_status

    cursor.execute(
        """
        UPDATE sandbox_orders
        SET refunded_amount_minor = %s,
            status = %s
        WHERE order_no = %s
        """,
        (new_refunded_amount, new_status, order_no),
    )
    return new_refunded_amount, new_status


def _is_idempotency_unique_conflict(exc: pymysql.MySQLError) -> bool:
    if not exc.args or exc.args[0] != DUPLICATE_ENTRY_ERRNO:
        return False
    message = str(exc.args[1]) if len(exc.args) > 1 else str(exc)
    return (
        "uk_refund_requests_idempotency_key" in message
        or "idempotency_key" in message
    )


def create_refund(
    *,
    order_no: str,
    amount_minor: int,
    currency: str,
    idempotency_key: str,
) -> tuple[dict[str, Any], bool]:
    """创建退款。

    返回 (退款记录, 是否本次新建)。相同幂等键和相同参数重放时 created=False。
    业务错误抛 RefundError；数据库事务错误抛 RefundPersistenceError。
    """
    request_hash = canonical_request_hash(
        order_no=order_no,
        amount_minor=amount_minor,
        currency=currency,
    )

    # 快速路径：响应丢失后的常见重试不需要先锁订单。
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            existing = _find_idempotent_refund(cursor, idempotency_key)
    if existing is not None:
        return _replay_or_conflict(
            existing,
            request_hash=request_hash,
            idempotency_key=idempotency_key,
            order_no=order_no,
            amount_minor=amount_minor,
            currency=currency,
        )

    try:
        with closing(connect()) as connection:
            try:
                with connection.cursor() as cursor:
                    order = _get_order(cursor, order_no, for_update=True)
                    if order is None:
                        raise RefundError(
                            status_code=404,
                            error_code="ORDER_NOT_FOUND",
                            message="订单不存在，无法退款。",
                            context={
                                "order_no": order_no,
                                "requested_amount_minor": amount_minor,
                                "currency": currency,
                                "idempotency_key": idempotency_key,
                            },
                            field="order_no",
                        )

                    # 等待订单行锁期间，前一个事务可能已经完成同幂等键退款。
                    existing = _find_idempotent_refund(
                        cursor, idempotency_key, for_update=True
                    )
                    if existing is not None:
                        return _replay_or_conflict(
                            existing,
                            request_hash=request_hash,
                            idempotency_key=idempotency_key,
                            order_no=order_no,
                            amount_minor=amount_minor,
                            currency=currency,
                        )

                    status = order["status"]
                    total = int(order["total_amount_minor"])
                    refunded = int(order["refunded_amount_minor"])
                    available = max(total - refunded, 0)
                    base_context = {
                        "order_no": order_no,
                        "order_status": status,
                        "total_amount_minor": total,
                        "refunded_amount_minor": refunded,
                        "allowed_refundable_amount_minor": available,
                        "requested_amount_minor": amount_minor,
                        "currency": currency,
                        "idempotency_key": idempotency_key,
                    }

                    if currency != order["currency"]:
                        raise RefundError(
                            status_code=422,
                            error_code="CURRENCY_MISMATCH",
                            message="退款币种与订单币种不一致。",
                            context=base_context,
                            field="currency",
                        )

                    if status not in REFUNDABLE_STATUSES:
                        raise RefundError(
                            status_code=409,
                            error_code="INVALID_ORDER_STATUS",
                            message=(
                                "订单已全额退款或已关闭，当前状态不允许发起新退款；"
                                "重复退款请使用原幂等键查询/重放。"
                            ),
                            context=base_context,
                            field="status",
                        )

                    if amount_minor > available:
                        raise RefundError(
                            status_code=422,
                            error_code="REFUND_AMOUNT_EXCEEDED",
                            message="本次退款金额超过当前剩余可退金额。",
                            context=base_context,
                            field="amount_minor",
                        )

                    refund_id = _generate_refund_id()
                    _insert_refund(
                        cursor,
                        refund_id=refund_id,
                        order_no=order_no,
                        idempotency_key=idempotency_key,
                        request_hash=request_hash,
                        amount_minor=amount_minor,
                        currency=currency,
                    )
                    _apply_refund_to_order(
                        cursor,
                        order_no=order_no,
                        current_status=status,
                        total_amount_minor=total,
                        refunded_amount_minor=refunded,
                        amount_minor=amount_minor,
                    )
                connection.commit()
            except RefundError:
                connection.rollback()
                raise
            except pymysql.MySQLError:
                connection.rollback()
                raise
            except Exception:
                # 例如测试注入的更新失败：必须显式回滚插入，不能留下部分退款。
                connection.rollback()
                raise
    except RefundError:
        raise
    except pymysql.MySQLError as exc:
        if exc.args and exc.args[0] in {LOCK_WAIT_TIMEOUT_ERRNO, DEADLOCK_ERRNO}:
            raise RefundPersistenceError(
                "退款事务遇到锁等待超时或死锁，已回滚；请使用相同幂等键和相同参数重试。"
            ) from exc

        if _is_idempotency_unique_conflict(exc):
            with closing(connect()) as query_connection:
                with query_connection.cursor() as cursor:
                    existing = _find_idempotent_refund(cursor, idempotency_key)
            if existing is not None:
                return _replay_or_conflict(
                    existing,
                    request_hash=request_hash,
                    idempotency_key=idempotency_key,
                    order_no=order_no,
                    amount_minor=amount_minor,
                    currency=currency,
                )

        raise RefundPersistenceError("退款事务提交失败，数据库已回滚。") from exc

    refund = get_refund(refund_id)
    if refund is None:
        raise RefundPersistenceError("退款事务已提交但查询退款单失败。")
    return refund, True
