"""MySQL 连接、建库建表、迁移和失败证据持久化。

M1/M1.5 不引入 ORM：每条 SQL 都使用参数占位符，方便初学者看清表关系。
"""

from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime
from typing import Any

import pymysql
from pymysql.cursors import DictCursor

from .config import DB_CONFIG, DB_NAME, ROOT_DIR


def connect(*, use_database: bool = True):
    """创建一个 MySQL 连接。

    use_database=False 时只连接 MySQL 服务，用于首次创建数据库。
    """
    return pymysql.connect(
        **DB_CONFIG,
        database=DB_NAME if use_database else None,
        cursorclass=DictCursor,
        autocommit=False,
    )


def split_schema_statements(schema_sql: str) -> list[str]:
    """移除独占整行的 SQL 注释并按分号拆分建表语句。"""
    executable_lines = [
        line for line in schema_sql.splitlines()
        if not line.lstrip().startswith("--")
    ]
    return [
        part.strip()
        for part in "\n".join(executable_lines).split(";")
        if part.strip()
    ]


def column_exists(cursor, table_name: str, column_name: str) -> bool:
    cursor.execute(
        """
        SELECT 1
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
          AND COLUMN_NAME = %s
        LIMIT 1
        """,
        (DB_NAME, table_name, column_name),
    )
    return cursor.fetchone() is not None


def apply_m1_5_migration() -> None:
    """幂等应用 M1.5 迁移。

    新库执行完整 schema 后通常已经有 business_context；旧库则补列并创建退款表。
    """
    migration_path = ROOT_DIR / "sql" / "migrations" / "002_refund_sandbox.sql"
    statements = split_schema_statements(migration_path.read_text(encoding="utf-8"))

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            has_business_context = column_exists(
                cursor, "request_failures", "business_context"
            )
            for statement in statements:
                normalized = " ".join(statement.split()).lower()
                if (
                    normalized.startswith("alter table request_failures")
                    and "add column business_context" in normalized
                    and has_business_context
                ):
                    continue
                cursor.execute(statement)
        connection.commit()


def constraint_exists(cursor, table_name: str, constraint_name: str) -> bool:
    cursor.execute(
        """
        SELECT 1
        FROM information_schema.TABLE_CONSTRAINTS
        WHERE CONSTRAINT_SCHEMA = %s
          AND TABLE_NAME = %s
          AND CONSTRAINT_NAME = %s
        LIMIT 1
        """,
        (DB_NAME, table_name, constraint_name),
    )
    return cursor.fetchone() is not None


def index_exists(cursor, table_name: str, index_name: str) -> bool:
    cursor.execute(
        """
        SELECT 1
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = %s
          AND INDEX_NAME = %s
        LIMIT 1
        """,
        (DB_NAME, table_name, index_name),
    )
    return cursor.fetchone() is not None


def apply_m3_migration() -> None:
    """应用模糊工单字段迁移；按列/索引逐个判断，支持重复执行。"""
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            if not column_exists(cursor, "tickets", "ticket_kind"):
                cursor.execute(
                    "ALTER TABLE tickets ADD COLUMN ticket_kind VARCHAR(32) NOT NULL "
                    "DEFAULT 'failure' COMMENT 'failure/fuzzy' AFTER request_id"
                )
            if not column_exists(cursor, "tickets", "submission_key"):
                cursor.execute(
                    "ALTER TABLE tickets ADD COLUMN submission_key VARCHAR(80) NULL "
                    "COMMENT '接入方同一次主动报障幂等键' AFTER ticket_kind"
                )
            for column, ddl in (
                ("order_no", "ALTER TABLE tickets ADD COLUMN order_no VARCHAR(40) NULL AFTER submission_key"),
                ("refund_id", "ALTER TABLE tickets ADD COLUMN refund_id VARCHAR(40) NULL AFTER order_no"),
                ("idempotency_key", "ALTER TABLE tickets ADD COLUMN idempotency_key VARCHAR(80) NULL AFTER refund_id"),
            ):
                if not column_exists(cursor, "tickets", column):
                    cursor.execute(ddl)
            if not index_exists(cursor, "tickets", "uk_tickets_submission_key"):
                cursor.execute("ALTER TABLE tickets ADD UNIQUE KEY uk_tickets_submission_key (submission_key)")
            if not index_exists(cursor, "tickets", "idx_tickets_order_no"):
                cursor.execute("ALTER TABLE tickets ADD KEY idx_tickets_order_no (order_no)")
            if not index_exists(cursor, "tickets", "idx_tickets_refund_id"):
                cursor.execute("ALTER TABLE tickets ADD KEY idx_tickets_refund_id (refund_id)")
            cursor.execute(
                "UPDATE tickets SET ticket_kind='reported_failure' WHERE ticket_kind='failure'"
            )
            cursor.execute(
                "UPDATE tickets SET ticket_kind='user_report' WHERE ticket_kind='fuzzy'"
            )
            cursor.execute(
                "ALTER TABLE tickets MODIFY COLUMN ticket_kind VARCHAR(32) NOT NULL "
                "DEFAULT 'reported_failure'"
            )
            cursor.execute(
                "ALTER TABLE tickets MODIFY COLUMN request_id CHAR(32) NULL "
                "COMMENT '关联失败请求；主动报障可为空'"
            )
            cursor.execute(
                "ALTER TABLE ticket_agent_runs MODIFY COLUMN request_id CHAR(32) NULL "
                "COMMENT '主动报障证据不足时可为空'"
            )
            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS ticket_evidence_links (
                    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                    ticket_id VARCHAR(40) NOT NULL,
                    evidence_type VARCHAR(32) NOT NULL,
                    evidence_ref VARCHAR(128) NOT NULL,
                    source VARCHAR(32) NOT NULL DEFAULT 'user_provided',
                    discovered_by VARCHAR(32) NOT NULL DEFAULT 'system',
                    created_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6),
                    PRIMARY KEY (id),
                    UNIQUE KEY uk_ticket_evidence_ref (ticket_id, evidence_type, evidence_ref),
                    KEY idx_evidence_type_ref (evidence_type, evidence_ref),
                    CONSTRAINT fk_ticket_evidence_ticket
                        FOREIGN KEY (ticket_id) REFERENCES tickets(ticket_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                """
            )
        connection.commit()


def apply_m2_migration() -> None:
    """应用 M2 工单状态和 AgentRun 表迁移；可重复执行。"""
    migration_path = ROOT_DIR / "sql" / "migrations" / "003_agent_runs.sql"
    statements = split_schema_statements(migration_path.read_text(encoding="utf-8"))

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)

            if not constraint_exists(cursor, "tickets", "chk_tickets_status"):
                cursor.execute(
                    """
                    ALTER TABLE tickets
                    ADD CONSTRAINT chk_tickets_status
                    CHECK (status IN (
                        'submitted',
                        'investigating',
                        'pending_user_verification',
                        'resolved'
                    ))
                    """
                )
        connection.commit()


def init_db() -> None:
    """创建数据库、M1/M1.5/M2 表，并对已有库执行增量迁移。重复执行不删除数据。"""
    with closing(connect(use_database=False)) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"CREATE DATABASE IF NOT EXISTS `{DB_NAME}` "
                "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
            )
        connection.commit()

    schema_sql = (ROOT_DIR / "sql" / "schema.sql").read_text(encoding="utf-8")
    statements = split_schema_statements(schema_sql)

    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
        connection.commit()

    apply_m1_5_migration()
    apply_m2_migration()
    apply_m3_migration()


def ping() -> bool:
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            return cursor.fetchone() is not None


def _json_field(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def normalize_failure(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    for key in ("field_errors", "observed_fields", "missing_fields", "business_context"):
        if key in row:
            row[key] = _json_field(row[key])
    for key, value in list(row.items()):
        if isinstance(value, datetime):
            row[key] = value.isoformat()
    return row


def save_request_failure(record: dict[str, Any]) -> None:
    """插入一条脱敏失败证据。request_id 唯一，重复插入会抛数据库异常。"""
    sql = """
        INSERT INTO request_failures (
            request_id, method, route, status_code, error_code,
            error_summary, field_errors, observed_fields, missing_fields,
            business_context
        ) VALUES (
            %(request_id)s, %(method)s, %(route)s, %(status_code)s, %(error_code)s,
            %(error_summary)s, %(field_errors)s, %(observed_fields)s, %(missing_fields)s,
            %(business_context)s
        )
    """
    params = {
        **record,
        "field_errors": json.dumps(record.get("field_errors", []), ensure_ascii=False),
        "observed_fields": json.dumps(record.get("observed_fields", []), ensure_ascii=False),
        "missing_fields": json.dumps(record.get("missing_fields", []), ensure_ascii=False),
        "business_context": (
            json.dumps(record["business_context"], ensure_ascii=False)
            if record.get("business_context") is not None
            else None
        ),
    }
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
        connection.commit()


def get_request_failure(request_id: str) -> dict[str, Any] | None:
    sql = """
        SELECT request_id, method, route, status_code, error_code,
               error_summary, field_errors, observed_fields, missing_fields,
               business_context, created_at
        FROM request_failures
        WHERE request_id = %s
    """
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (request_id,))
            return normalize_failure(cursor.fetchone())


def find_failure_by_idempotency_key(idempotency_key: str) -> dict[str, Any] | None:
    """从脱敏 business_context 中按幂等键反查最近一次失败证据。"""
    sql = """
        SELECT request_id, method, route, status_code, error_code,
               error_summary, field_errors, observed_fields, missing_fields,
               business_context, created_at
        FROM request_failures
        WHERE JSON_UNQUOTE(JSON_EXTRACT(business_context, '$.idempotency_key')) = %s
        ORDER BY created_at DESC, id DESC
        LIMIT 1
    """
    with closing(connect()) as connection:
        with connection.cursor() as cursor:
            cursor.execute(sql, (idempotency_key,))
            return normalize_failure(cursor.fetchone())
