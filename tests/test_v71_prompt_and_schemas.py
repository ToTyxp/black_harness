"""Contract checks for BBX V7.1 prompts and worker envelopes."""

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import bbx_schema


DISPATCH_ID = "12345678-1234-5678-1234-567812345678"
SESSION_ID = "87654321-4321-8765-4321-876543218765"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


def legacy_dispatch():
    return {
        "schema": "bbx.dispatch.v1",
        "dispatch_id": DISPATCH_ID,
        "task_id": "order-cancel",
        "codex_session_id": None,
        "mode": "agile",
        "kind": "initial",
        "module_id": "orders",
        "base_sha": BASE_SHA,
        "expected_head_sha": BASE_SHA,
        "scope": {"allowed": ["orders/**"], "protected": []},
        "context_refs": [],
        "objective": "Roll back stock after an order is cancelled",
        "acceptance_checks": [],
        "findings": [],
    }


def legacy_receipt():
    return {
        "schema": "bbx.receipt.v1",
        "dispatch_id": DISPATCH_ID,
        "module_id": "orders",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "state": "completed",
        "reason_code": "NONE",
        "commits": [{"sha": HEAD_SHA, "role": "worker", "summary": "Restore stock"}],
        "regression_tests": [],
        "verification": {"executed": True, "command": "pytest", "exit_code": 0, "checks": []},
        "risks": [],
    }


class TestV71PromptZones(unittest.TestCase):
    def test_bridge_inline_python_compiles(self):
        bridge = PLUGIN_ROOT / "runtime" / "codex-bridge.sh"
        source = bridge.read_text(encoding="utf-8")
        blocks = re.findall(r"<<'PY'\n(.*?)^PY$|python3 -c '\n(.*?)^'", source, re.MULTILINE | re.DOTALL)
        self.assertTrue(blocks)
        for index, (heredoc, inline) in enumerate(blocks, start=1):
            with self.subTest(block=index):
                compile(heredoc or inline, f"{bridge.name}:block-{index}", "exec")

    def test_main_rules_worker_and_reviewer_use_separate_paths(self):
        rules = PLUGIN_ROOT / "rules"
        self.assertEqual({path.name for path in rules.iterdir()}, {"GEMINI.md", "WORKFLOWS.md"})
        for rule in sorted(rules.iterdir()):
            with self.subTest(rule=rule.name):
                text = rule.read_text(encoding="utf-8")
                for term in ("Chief Architect", "`invoke_subagent`", "`self`", "`bbx-squad-lead`"):
                    self.assertIn(term, text)
                self.assertNotIn("resume-worker", text)
                self.assertNotIn("bbx-step-git", text)

        runtime = PLUGIN_ROOT / "runtime"
        prompts = runtime / "prompts"
        self.assertEqual({path.name for path in prompts.iterdir()}, {"WORKER_AGENTS.md", "REVIEWER_PROMPT.md"})
        schemas = PLUGIN_ROOT / "schemas"
        self.assertEqual({path.name for path in schemas.iterdir()}, {"dispatch.schema.json", "receipt.schema.json"})
        worker = (prompts / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        reviewer = (prompts / "REVIEWER_PROMPT.md").read_text(encoding="utf-8")
        self.assertIn("bbx-step-git", worker)
        self.assertIn("P0/P1", reviewer)
        self.assertNotIn("bbx-step-git", reviewer)
        bridge = (runtime / "codex-bridge.sh").read_text(encoding="utf-8")
        self.assertIn('PLUGIN_AGENTS_RULE="$PLUGIN_ROOT/runtime/prompts/WORKER_AGENTS.md"', bridge)
        self.assertIn('PLUGIN_REVIEWER_PROMPT="$PLUGIN_ROOT/runtime/prompts/REVIEWER_PROMPT.md"', bridge)

    def test_bridge_prepends_reviewer_rules_only_on_start_and_streams_worker_output(self):
        runtime = PLUGIN_ROOT / "runtime"
        bridge = runtime / "codex-bridge.sh"
        case_start = '\ncase "$MODE" in\n'
        setup, cases = bridge.read_text(encoding="utf-8").split(case_start, 1)
        harness = setup + """
prepare_gateway_and_codex_home() { FORCE_FILE_AUTH=0; }
resolve_verified_wt_meta() { printf '%s\\n' "$TEST_WT_META"; }
""" + case_start + cases
        with tempfile.TemporaryDirectory() as tmp:
            scratch = Path(tmp).resolve()
            target = scratch / "target"
            target.mkdir()
            codex = scratch / "fake-codex"
            codex.write_text(
                "#!/bin/sh\n"
                'case "$*" in *--help*) exit 0;; esac\n'
                "echo 'live diagnostic' >&2\n"
                "cat\n"
                "exit 79\n",
                encoding="utf-8",
            )
            codex.chmod(0o700)
            env = dict(
                os.environ,
                CODEX_BIN=str(codex),
                CODEX_HOME=str(scratch / "client"),
                TMPDIR_HOST=str(scratch),
                CODEX_BLACKBOX_CONFIG_DIR=str(scratch / "config"),
                TEST_WT_META=json.dumps({"common_git": str(scratch), "module_id": "orders", "k_sha": BASE_SHA}),
            )

            def bridge_run(*args):
                result = subprocess.run(
                    ["sh", "-c", harness, str(bridge), *map(str, args)], env=env, capture_output=True, text=True
                )
                self.assertEqual(result.returncode, 79, result.stderr)
                self.assertIn("live diagnostic", result.stderr)
                return result.stdout

            review_task = scratch / "request.md"
            review_task.write_text("Audit the contract.", encoding="utf-8")
            reviewer = (runtime / "prompts" / "REVIEWER_PROMPT.md").read_text(encoding="utf-8")
            self.assertEqual(
                bridge_run("run-reviewer", target, review_task), reviewer + "\n\n---\n\nAudit the contract."
            )
            self.assertEqual(bridge_run("resume-reviewer", SESSION_ID, target, review_task), "Audit the contract.")

            worker_task = scratch / "dispatch.json"
            worker_task.write_text(json.dumps(legacy_dispatch()), encoding="utf-8")
            self.assertIn("bbx.dispatch.v1", bridge_run("run-worker", "sol", target, worker_task))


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
        normalized = bbx_schema.validate_receipt_envelope(receipt)
        self.assertEqual(normalized, {**receipt, "diff_summary": "", "evidence": "", "assumptions": []})

        receipt.update(diff_summary="修" * 800, evidence="验" * 600, assumptions=["假" * 300])
        normalized = bbx_schema.validate_receipt_envelope(
            receipt, expected_dispatch=legacy_dispatch(), pinned_tip_oid=HEAD_SHA, actual_new_commits=[HEAD_SHA]
        )
        self.assertEqual(normalized, receipt)

    def test_receipt_rejects_invalid_compact_fields(self):
        for key, value in (
            ("diff_summary", "x" * 801),
            ("evidence", "验" * 601),
            ("evidence", "Check failed\nTraceback (most recent call last):\n..."),
            ("evidence", None),
            ("assumptions", "Assume feature enabled"),
            ("assumptions", ["x" * 301]),
            ("assumptions", [False]),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(bbx_schema.SchemaError, key):
                bbx_schema.validate_receipt_envelope({**legacy_receipt(), key: value})

    def test_structured_receipt_schema_requires_every_property(self):
        schema = json.loads((PLUGIN_ROOT / "schemas" / "receipt.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(schema["properties"]), {*legacy_receipt(), "diff_summary", "evidence", "assumptions"})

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


class TestV71Audit(unittest.TestCase):
    def test_auditor_can_scan_its_source_and_still_reports_residual_markers(self):
        schema_path = "plugin/scripts/bbx_schema.py"
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            target = repo / schema_path
            target.parent.mkdir(parents=True)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", tmp, "-c", "user.name=BBX Test", "-c", "user.email=test@bbx.local", *args],
                    text=True,
                ).strip()

            def commit():
                git("add", schema_path)
                git("commit", "--quiet", "-m", "Audit fixture")
                return git("rev-parse", "HEAD")

            git("init", "--quiet")
            source = (PLUGIN_ROOT.parent / schema_path).read_text(encoding="utf-8")
            target.write_text(source, encoding="utf-8")
            base = commit()
            target.write_text(f"{source}\n# Candidate change\n", encoding="utf-8")
            tip = commit()
            clean = bbx_schema.audit_commit_chain(tmp, base, tip, [schema_path], [], fail_on_smells=True)
            self.assertFalse(clean["violations"], clean["violations"])

            todo = "TODO" + "(codex)"
            debt = "@coupling" + "-debt"
            target.write_text(f"{source}\n# Candidate change\n# {todo}\n# {debt}\n", encoding="utf-8")
            report = bbx_schema.audit_commit_chain(tmp, tip, commit(), [schema_path], [], fail_on_smells=True)
            self.assertEqual([item.split(":", 1)[0] for item in report["violations"]], ["RESIDUAL_TODO", "RESIDUAL_DEBT"])


if __name__ == "__main__":
    unittest.main()
