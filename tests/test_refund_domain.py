import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.evidence import build_refund_validation_evidence, safe_refund_context
from app.main import RefundCreateRequest
from app.refunds import canonical_request_hash
from pydantic import ValidationError


class RefundDomainTest(unittest.TestCase):
    def test_request_hash_is_stable_and_detects_amount_change(self):
        first = canonical_request_hash(
            order_no="ORDER-PAID-001", amount_minor=1000, currency="CNY"
        )
        second = canonical_request_hash(
            order_no="ORDER-PAID-001", amount_minor=1000, currency="CNY"
        )
        changed = canonical_request_hash(
            order_no="ORDER-PAID-001", amount_minor=1001, currency="CNY"
        )

        self.assertEqual(first, second)
        self.assertNotEqual(first, changed)
        self.assertEqual(len(first), 64)

    def test_amount_rejects_float_bool_string_and_zero(self):
        invalid_values = [10.5, True, "1000", 0, -1]
        for value in invalid_values:
            with self.subTest(value=value):
                with self.assertRaises(ValidationError):
                    RefundCreateRequest(
                        order_no="ORDER-PAID-001",
                        amount_minor=value,
                        currency="CNY",
                    )

    def test_valid_integer_amount_accepted(self):
        payload = RefundCreateRequest(
            order_no="ORDER-PAID-001", amount_minor=1000, currency="CNY"
        )
        self.assertEqual(payload.amount_minor, 1000)

    def test_safe_context_does_not_keep_invalid_float_or_bool_amount(self):
        raw_body = json.dumps(
            {"order_no": "ORDER-PAID-001", "amount_minor": 80.5, "currency": "CNY"}
        )
        context = safe_refund_context(raw_body, idempotency_key="demo-key")

        self.assertEqual(context["order_no"], "ORDER-PAID-001")
        self.assertEqual(context["currency"], "CNY")
        self.assertEqual(context["idempotency_key"], "demo-key")
        self.assertNotIn("requested_amount_minor", context)

    def test_refund_validation_evidence_is_structured(self):
        raw_body = json.dumps({"order_no": "ORDER-PARTIAL-001", "amount_minor": True})
        errors = [
            {
                "loc": ("body", "amount_minor"),
                "type": "value_error",
                "msg": "bad input",
                "input": True,
            }
        ]
        evidence = build_refund_validation_evidence(
            raw_body=raw_body,
            errors=errors,
            idempotency_key="demo-key",
        )

        self.assertEqual(evidence["error_code"], "VALIDATION_ERROR")
        self.assertIn("amount_minor", evidence["observed_fields"])
        serialized = json.dumps(evidence, ensure_ascii=False)
        self.assertNotIn("True", serialized)
        self.assertNotIn('"input"', serialized)


if __name__ == "__main__":
    unittest.main()
