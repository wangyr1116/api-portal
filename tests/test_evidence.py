import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.evidence import build_validation_evidence, parse_request_fields


class EvidenceSanitizerTest(unittest.TestCase):
    def test_detects_wrong_field_name_without_value(self):
        raw_body = json.dumps({"email_address": "demo@example.test"})
        errors = [
            {
                "loc": ("body", "email"),
                "msg": "Field required",
                "type": "missing",
                "input": {"email_address": "demo@example.test"},
            }
        ]

        evidence = build_validation_evidence(raw_body=raw_body, errors=errors)

        self.assertEqual(["email_address"], evidence["observed_fields"])
        self.assertEqual(["email"], evidence["missing_fields"])
        self.assertEqual("field_name_mismatch_or_missing", evidence["error_code"])
        serialized = json.dumps(evidence, ensure_ascii=False)
        self.assertNotIn("demo@example.test", serialized)
        self.assertNotIn("input", serialized)

    def test_invalid_email_keeps_only_error_type(self):
        raw_body = json.dumps({"email": "not-an-email"})
        errors = [
            {
                "loc": ("body", "email"),
                "msg": "String should match pattern",
                "type": "string_pattern_mismatch",
                "input": "not-an-email",
            }
        ]

        evidence = build_validation_evidence(raw_body=raw_body, errors=errors)

        self.assertEqual(["email"], evidence["observed_fields"])
        self.assertEqual("invalid_field_value", evidence["error_code"])
        self.assertEqual("string_pattern_mismatch", evidence["field_errors"][0]["error_type"])
        self.assertNotIn("not-an-email", json.dumps(evidence, ensure_ascii=False))

    def test_parse_invalid_json_returns_empty_fields(self):
        self.assertEqual([], parse_request_fields(b"not-json"))


if __name__ == "__main__":
    unittest.main()
