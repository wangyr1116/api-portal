"""本地/测试库的固定退款沙箱数据。

所有订单和金额均为合成数据，不对应真实支付。
"""

from __future__ import annotations

from contextlib import closing

from .db import connect

DEMO_ORDERS = [
    {
        "order_no": "ORDER-PAID-001",
        "status": "paid",
        "total_amount_minor": 10000,
        "refunded_amount_minor": 0,
        "currency": "CNY",
    },
    {
        "order_no": "ORDER-PARTIAL-001",
        "status": "partially_refunded",
        "total_amount_minor": 10000,
        "refunded_amount_minor": 3000,
        "currency": "CNY",
    },
    {
        "order_no": "ORDER-REFUNDED-001",
        "status": "refunded",
        "total_amount_minor": 10000,
        "refunded_amount_minor": 10000,
        "currency": "CNY",
    },
    {
        "order_no": "ORDER-CLOSED-001",
        "status": "closed",
        "total_amount_minor": 10000,
        "refunded_amount_minor": 0,
        "currency": "CNY",
    },
]


def reset_refund_data() -> None:
    """只清空退款业务表并重建固定订单，保留 M1 工单和失败证据。"""
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
            cursor.execute("TRUNCATE TABLE refund_requests")
            cursor.execute("TRUNCATE TABLE sandbox_orders")
            cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
            _seed_orders(cursor)
        connection.commit()


def reset_all_data() -> None:
    """清空工单、失败证据和退款数据，再重建订单；仅供测试库或明确的本地重置使用。"""
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
            cursor.execute("TRUNCATE TABLE ticket_evidence_links")
            cursor.execute("TRUNCATE TABLE ticket_agent_runs")
            cursor.execute("TRUNCATE TABLE refund_requests")
            cursor.execute("TRUNCATE TABLE tickets")
            cursor.execute("TRUNCATE TABLE request_failures")
            cursor.execute("TRUNCATE TABLE sandbox_orders")
            cursor.execute("SET FOREIGN_KEY_CHECKS = 1")
            _seed_orders(cursor)
        connection.commit()


def seed_orders() -> None:
    """仅补充缺失的固定订单，保留已有订单状态和退款记录。"""
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            _seed_orders(cursor)
        connection.commit()


def _seed_orders(cursor) -> None:
    for order in DEMO_ORDERS:
        cursor.execute(
            """
            INSERT INTO sandbox_orders (
                order_no, status, total_amount_minor,
                refunded_amount_minor, currency
            ) VALUES (
                %(order_no)s, %(status)s, %(total_amount_minor)s,
                %(refunded_amount_minor)s, %(currency)s
            )
            ON DUPLICATE KEY UPDATE
                order_no = sandbox_orders.order_no
            """,
            order,
        )
