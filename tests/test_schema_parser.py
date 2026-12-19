import unittest
from pathlib import Path

from app.db import split_schema_statements


class SchemaParserTest(unittest.TestCase):
    def test_leading_comments_do_not_hide_create_table(self):
        sql = """
-- 第一张表的说明。
-- 第二行注释。
CREATE TABLE request_failures (
    request_id CHAR(32) NOT NULL
);

-- 第二张表。
CREATE TABLE tickets (
    request_id CHAR(32) NOT NULL
);
"""
        statements = split_schema_statements(sql)

        self.assertEqual(len(statements), 2)
        self.assertTrue(statements[0].startswith("CREATE TABLE request_failures"))
        self.assertTrue(statements[1].startswith("CREATE TABLE tickets"))

    def test_real_schema_contains_parent_table_before_foreign_key(self):
        schema_path = Path(__file__).resolve().parent.parent / "sql" / "schema.sql"
        statements = split_schema_statements(schema_path.read_text(encoding="utf-8"))

        self.assertEqual(len(statements), 6)
        self.assertIn("CREATE TABLE IF NOT EXISTS request_failures", statements[0])
        self.assertIn("CREATE TABLE IF NOT EXISTS tickets", statements[1])
        self.assertIn("fk_tickets_request_failure", statements[1])
        self.assertIn("CREATE TABLE IF NOT EXISTS ticket_evidence_links", statements[2])
        self.assertIn("fk_ticket_evidence_ticket", statements[2])
        self.assertIn("CREATE TABLE IF NOT EXISTS sandbox_orders", statements[3])
        self.assertIn("CREATE TABLE IF NOT EXISTS refund_requests", statements[4])
        self.assertIn("fk_refund_requests_order", statements[4])
        self.assertIn("CREATE TABLE IF NOT EXISTS ticket_agent_runs", statements[5])
        self.assertIn("fk_agent_runs_ticket", statements[5])


if __name__ == "__main__":
    unittest.main()
