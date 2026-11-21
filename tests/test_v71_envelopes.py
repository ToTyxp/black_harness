"""Contract checks for BBX dispatch and receipt envelopes."""

import json
import sys
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugin"
if str(PLUGIN_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import bbx_schema

if __package__:
    from .test_v71_prompt_and_schemas import (
        DISPATCH_ID, HEAD_SHA, SESSION_ID, legacy_dispatch, legacy_receipt,
    )
else:
    from test_v71_prompt_and_schemas import (
        DISPATCH_ID, HEAD_SHA, SESSION_ID, legacy_dispatch, legacy_receipt,
    )


class TestV71Envelopes(unittest.TestCase):
    def test_dispatch_normalizes_long_legacy_objective_idempotently(self):
        for objective in ("验" * 501, " " * 501 + "Restore stock"):
            with self.subTest(objective_start=objective[:10]):
                dispatch = {**legacy_dispatch(), "objective": objective}
                normalized = bbx_schema.validate_dispatch_envelope(dispatch)
                self.assertEqual(bbx_schema.validate_dispatch_envelope(normalized), normalized)
                self.assertEqual(normalized["intent"], objective.lstrip()[:500])
                self.assertEqual(normalized["objective"], objective)
                self.assertNotIn("intent", dispatch)

    def test_dispatch_rejects_explicit_intent_over_limit(self):
        with self.assertRaises(bbx_schema.SchemaError) as error:
            bbx_schema.validate_dispatch_envelope({**legacy_dispatch(), "intent": "意" * 501})
        self.assertEqual(error.exception.code, "BAD_INTENT")

    def test_dispatch_accepts_intent_and_preserves_distinct_objective(self):
        dispatch = legacy_dispatch()
        dispatch.pop("objective")
        dispatch.update(
            intent="Restore stock asynchronously",
            verify_cmd="pytest tests/contract/test_order_cancel.py",
            disambiguation="Use the active order state machine",
            tradeoff_bias="Minimal Diff > 抽象重构",
        )
        normalized = bbx_schema.validate_dispatch_envelope(dispatch)
        self.assertEqual(normalized, {**dispatch, "objective": dispatch["intent"]})

        dispatch.update(objective="A detailed long-form objective", disambiguation=None, tradeoff_bias=None)
        self.assertEqual(bbx_schema.validate_dispatch_envelope(dispatch), dispatch)

    def test_dispatch_validates_explicit_fields(self):
        for key, value in (
            ("objective", None),
            ("intent", " "),
            ("verify_cmd", None),
            ("disambiguation", "版" * 501),
            ("tradeoff_bias", "权" * 201),
            ("unknown", ""),
        ):
            with self.subTest(key=key), self.assertRaises(bbx_schema.SchemaError):
                bbx_schema.validate_dispatch_envelope({**legacy_dispatch(), key: value})

        dispatch = legacy_dispatch()
        dispatch.pop("objective")
        with self.assertRaises(bbx_schema.SchemaError):
            bbx_schema.validate_dispatch_envelope(dispatch)

    def test_continuation_requires_bound_uuid_and_allows_empty_findings(self):
        dispatch = {
            **legacy_dispatch(),
            "kind": "continuation",
            "codex_session_id": SESSION_ID,
        }
        normalized = bbx_schema.validate_dispatch_envelope(dispatch, expected_session_id=SESSION_ID)
        self.assertEqual(normalized["findings"], [])

        for invalid_session in (None, "invalid", SESSION_ID + "\n"):
            with self.subTest(session=invalid_session), self.assertRaisesRegex(bbx_schema.SchemaError, "valid UUID"):
                bbx_schema.validate_dispatch_envelope({**dispatch, "codex_session_id": invalid_session})
        with self.assertRaisesRegex(bbx_schema.SchemaError, "does not match bound"):
            bbx_schema.validate_dispatch_envelope(dispatch, expected_session_id=DISPATCH_ID)

        dispatch["kind"] = "review_delta"
        with self.assertRaisesRegex(bbx_schema.SchemaError, "at least 1 finding"):
            bbx_schema.validate_dispatch_envelope(dispatch)
        dispatch["findings"] = [{"id": "cancel", "file": "orders/cancel.py", "expected": "one rollback", "actual": "two"}]
        self.assertEqual(bbx_schema.validate_dispatch_envelope(dispatch)["findings"], dispatch["findings"])

    def test_receipt_defaults_legacy_fields_and_accepts_compact_receipt(self):
        receipt = legacy_receipt()
        compact = {key: value for key, value in receipt.items() if key != "risks"}
        normalized = bbx_schema.validate_receipt_envelope(receipt)
        self.assertEqual(normalized, {**compact, "evidence": "", "assumptions": []})

        compact.update(evidence="验" * 80, assumptions=["假" * 60])
        normalized = bbx_schema.validate_receipt_envelope(
            compact, expected_dispatch=legacy_dispatch(), pinned_tip_oid=HEAD_SHA, actual_new_commits=[HEAD_SHA]
        )
        self.assertEqual(normalized, compact)

    def test_receipt_accepts_extra_passing_checks(self):
        receipt = legacy_receipt()
        receipt["verification"]["checks"] = [
            {"id": "chk_mul", "measured": "product matched", "passed": True},
            {"id": "chk_add", "measured": "sum matched", "passed": True},
        ]
        dispatch = {
            **legacy_dispatch(),
            "acceptance_checks": [{"id": "chk_mul", "criterion": "Check multiplication", "expected": "Product matches"}],
        }
        for expected_dispatch in (None, legacy_dispatch(), dispatch):
            with self.subTest(expected_dispatch=expected_dispatch):
                normalized = bbx_schema.validate_receipt_envelope(receipt, expected_dispatch=expected_dispatch)
                self.assertEqual(normalized["verification"], receipt["verification"])

    def test_receipt_rejects_missing_duplicate_invalid_or_failed_checks(self):
        receipt = legacy_receipt()
        dispatch = {
            **legacy_dispatch(),
            "acceptance_checks": [{"id": "chk_mul", "criterion": "Check multiplication", "expected": "Product matches"}],
        }
        passing = {"measured": "result matched", "passed": True}
        required = {**passing, "id": "chk_mul"}
        extra = {**passing, "id": "chk_add"}
        invalid_ids = {
            "required check omitted": [extra],
            "id omitted": [required, passing],
            "empty id": [required, {**passing, "id": ""}],
            "blank id": [required, {**passing, "id": " "}],
            "non-string id": [required, {**passing, "id": []}],
            "duplicate extra id": [required, extra, extra],
            "non-object check": [required, None],
        }
        for case, checks in invalid_ids.items():
            with self.subTest(case=case):
                receipt["verification"]["checks"] = checks
                with self.assertRaises(bbx_schema.SchemaError) as error:
                    bbx_schema.validate_receipt_envelope(receipt, expected_dispatch=dispatch)
                self.assertEqual((error.exception.code, error.exception.exit_code), ("ACCEPTANCE_ID_MISMATCH", 72))

        for failed_id in (required["id"], extra["id"]):
            with self.subTest(failed_id=failed_id):
                receipt["verification"]["checks"] = [
                    {**item, "passed": item["id"] != failed_id} for item in (required, extra)
                ]
                with self.assertRaises(bbx_schema.SchemaError) as error:
                    bbx_schema.validate_receipt_envelope(receipt, expected_dispatch=dispatch)
                self.assertEqual((error.exception.code, error.exception.exit_code), ("ACCEPTANCE_CHECK_FAILED", 72))

    def test_receipt_rejects_invalid_compact_fields(self):
        for key, value in (
            ("diff_summary", "x" * 801),
            ("evidence", "验" * 81),
            ("evidence", "Check failed\nTraceback (most recent call last):\n..."),
            ("evidence", None),
            ("assumptions", "Assume feature enabled"),
            ("assumptions", ["x" * 61]),
            ("assumptions", [False]),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(bbx_schema.SchemaError, key):
                bbx_schema.validate_receipt_envelope({**legacy_receipt(), key: value})

    def test_structured_receipt_schema_requires_every_property(self):
        schema = json.loads((PLUGIN_ROOT / "schemas" / "receipt.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(schema["properties"]), (legacy_receipt().keys() - {"risks"}) | {"evidence", "assumptions"})

        def assert_strict(node):
            if node["type"] == "object":
                self.assertIs(node["additionalProperties"], False)
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for prop in node["properties"].values():
                    assert_strict(prop)
            elif node["type"] == "array":
                assert_strict(node["items"])
            elif node["type"] == "string":
                self.assertFalse({"minLength", "maxLength", "pattern"} & node.keys())

        assert_strict(schema)


if __name__ == "__main__":
    unittest.main()
