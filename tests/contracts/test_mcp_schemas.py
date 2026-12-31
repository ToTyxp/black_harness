"""Delegation schema, bounded receipts and public port handoff."""

from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, create_autospec, patch

import assembly
from contracts.cli.cli_contract import (
    MCP_OUTPUT_LIMIT_BYTES, build_mcp_tool_schemas, mcp_args_to_cli_argv, normalize_host_mcp_tool,
)
from contracts.cli.receipt_contract import encode_cli_receipt
from contracts.ports.guard_contract import BranchWorktreeStatus, GuardVerdict
from contracts.ports.ledger_contract import FactEventInput, LedgerStatsSummary
from contracts.ports.runner_contract import WORKER_RECEIPT_SCHEMA, ProbeSnapshot
from contracts.ports.worktree_contract import WorktreeOccPort
from scripts.checks.check_mcp_schemas import Finding, check_tool_schemas


class RegexSchemaTests(unittest.TestCase):
    def test_regex_compilation_findings_are_field_specific(self):
        for pattern in ("[", "a{999999999999999999999}", "a{1,3}"):
            with self.subTest(pattern=pattern):
                schema = {
                    "type": "object",
                    "properties": {"value": {"type": "string", "pattern": pattern}},
                    "patternProperties": {pattern: {"type": "string"}},
                }
                findings = check_tool_schemas([
                    {"name": "sample", "description": "Regex sample", "inputSchema": schema},
                ])
                if pattern == "a{1,3}":
                    self.assertEqual(findings, [])
                    continue
                self.assertCountEqual([finding.location for finding in findings], [
                    "sample.inputSchema.properties.value.pattern",
                    f"sample.inputSchema.patternProperties[{pattern!r}]",
                ])
                for finding in findings:
                    self.assertIsInstance(finding, Finding)
                    self.assertIn("invalid regular expression", finding.reason)
                    self.assertIn(f"pattern={pattern!r}", finding.reason)
                    self.assertTrue(finding.fix)


class SliceSchemaTests(unittest.TestCase):
    def test_direct_edits_and_context_ranges(self):
        schemas = {tool["name"]: tool["inputSchema"]["properties"] for tool in build_mcp_tool_schemas()}
        submit = schemas["bbx_submit"]
        self.assertIn("path:start-end", submit["context_refs"]["description"])
        worker = WORKER_RECEIPT_SCHEMA["properties"]["edits"]["items"]
        self.assertFalse(worker["additionalProperties"])
        self.assertCountEqual(worker["required"], worker["properties"])
        properties = worker["properties"]
        self.assertEqual(properties["op"]["enum"], ["create", "replace", "edit", "delete", "rename"])
        for name in ("start_line", "end_line"):
            self.assertEqual(properties[name], {"type": ["integer", "null"], "minimum": 1})
        for spec in (submit["slices"]["items"], schemas["bbx_update_spec"]["patch"]):
            edits = spec["properties"]["edits"]
            self.assertEqual((edits["type"], edits["minItems"]), ("array", 1))
            self.assertFalse(edits["items"]["additionalProperties"])
            self.assertEqual(edits["items"]["required"], ["op", "path"])
            self.assertEqual(edits["items"]["properties"], properties)
        spec = {"edits": [
            {"op": "create", "path": "a", "new": "abc"},
            {"op": "edit", "path": "b", "start_line": 1, "end_line": 1, "new": "line"},
            {"op": "replace", "path": "c", "new": "full"},
        ], "context_refs": ["b:1-1"]}
        for command in ("submit", "update-spec"):
            for changes in ({}, {"edits": None}, {"edits": []}, {"context_refs": ["b:4-1"]}):
                value = spec | changes
                if command == "submit":
                    value = [{"slice_id": "s", "scope": {"allowed": ["a", "b", "c"]}, **value}]
                    args = dict(repo="/repo", branch="feat/test", request_id="req", slices=value)
                else:
                    args = dict(repo="/repo", run_id="r", slice_id="s", patch=value)
                with self.subTest(command=command, changes=changes):
                    if changes:
                        with self.assertRaises(ValueError):
                            mcp_args_to_cli_argv(command, args)
                    else:
                        _, payload = mcp_args_to_cli_argv(command, args, stdin_threshold_bytes=0)
                        self.assertEqual(json.loads(payload), value)


class DelegateSchemaTests(unittest.TestCase):
    def test_schema_rejects_drift(self):
        tools = build_mcp_tool_schemas()
        self.assertEqual(check_tool_schemas(tools), [])
        tool = next(item for item in tools if item["name"] == "bbx_delegate")
        self.assertTrue(check_tool_schemas([item for item in tools if item != tool]))
        schema = tool["inputSchema"]
        variants = {v["properties"]["action"]["enum"][0]: v for v in schema["allOf"][0]["oneOf"]}
        self.assertEqual(set(variants), {"open", "shrink", "escalate", "takeover", "abort"})
        variants["shrink"]["properties"]["gate"] = {}
        self.assertTrue(check_tool_schemas(tools))
        del variants["shrink"]["properties"]["gate"]
        variants["takeover"]["required"].remove("draft_sha")
        self.assertTrue(check_tool_schemas(tools))

    def test_status_schema_exposes_branch_and_history(self):
        tool = next(item for item in build_mcp_tool_schemas() if item["name"] == "bbx_status")
        schema = tool["inputSchema"]
        for name, kind in (("branch", "string"), ("history", "boolean")):
            field = schema["properties"][name]
            self.assertEqual(field["type"], kind)
            self.assertTrue(field["description"].strip())
            self.assertNotIn(name, schema.get("required", ()))

    def test_large_receipt_preserves_delegation_evidence(self):
        evidence = dict(ok=True, delegation_id="d1", generation=2, state="ESCALATED",
                        child_branch="feat/a--dep-b", lock_header="role=deputy",
                        frozen_draft_sha="a" * 40, takeover_oid="b" * 40)
        output = encode_cli_receipt({"details": "x" * MCP_OUTPUT_LIMIT_BYTES, "merged_oid": None, **evidence},
                                    "mcp", command="delegate")
        self.assertLessEqual(len(output), MCP_OUTPUT_LIMIT_BYTES)
        self.assertEqual(json.loads(output), evidence)


class DelegateHandoffTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # Exercise assembly dispatch with only the public OCC port installed.
        occ = Mock(WorktreeOccEngine=WorktreeOccPort)
        with patch.dict("sys.modules", {"boxes.worktree_occ": occ}), patch.dict(vars(assembly)):
            from assembly import bbx_cli, runtime_hook
            from assembly.container import RuntimeContainer

        cls.cli = bbx_cli
        cls.hook = runtime_hook
        cls.container = RuntimeContainer

    def setUp(self):
        guard = Mock()
        guard.validate_bbx_paths.return_value = None
        guard.validate_verify_command.return_value = None
        ledger = Mock()
        ledger.append_event.return_value = "event-id"
        self.repo = Path.cwd()
        self.rt = self.container(guard, ledger, Mock(), create_autospec(WorktreeOccPort, instance=True),
                                 self.repo, self.repo, Mock(), Mock())

    def invoke(self, action, **options):
        branch = "feat/a" if action == "open" else "feat/a--dep-b"
        argv, stdin = mcp_args_to_cli_argv("delegate", dict(repo=str(self.repo), branch=branch,
                                                           action=action, **options))
        self.assertIsNone(stdin)
        with redirect_stdout(StringIO()) as output:
            code = self.cli.main(argv, container=self.rt)
        return code, json.loads(output.getvalue())

    def test_output_profile_is_consumed_before_dispatch_and_applies_once(self):
        details = "三" * MCP_OUTPUT_LIMIT_BYTES

        def status(*args, branch, include_history):
            self.assertNotIn("BBX_OUTPUT_PROFILE", os.environ)
            self.assertIsNone(branch)
            return {"branches": [], "details": details, "future_control": "keep"}

        self.rt.occ.status.side_effect = status
        with patch.dict(os.environ, BBX_OUTPUT_PROFILE="mcp"):
            for bounded in (True, False):
                with redirect_stdout(StringIO()) as output:
                    self.assertEqual(self.cli.main(["status", str(self.repo)], container=self.rt), 0)
                frame = output.getvalue()
                payload = json.loads(frame)
                self.assertEqual(payload["branches"], [])
                self.assertEqual(self.rt.occ.status.call_args.kwargs,
                                 {"branch": None, "include_history": not bounded})
                if bounded:
                    self.assertLessEqual(len(frame.encode()), MCP_OUTPUT_LIMIT_BYTES)
                    self.assertTrue({"truncated", "details", "future_control"}.isdisjoint(payload))
                else:
                    self.assertEqual(payload["future_control"], "keep")
                    self.assertEqual(payload["details"], details)

    def test_mcp_status_forwards_branch_and_explicit_history(self):
        self.rt.occ.status.return_value = {"branches": [{"branch": "feat/a"}]}
        for history in (False, True):
            argv, stdin = mcp_args_to_cli_argv("status", dict(repo=str(self.repo), branch="feat/a", history=history))
            self.assertIsNone(stdin)
            with patch.dict(os.environ, BBX_OUTPUT_PROFILE="mcp"), redirect_stdout(StringIO()) as output:
                self.assertEqual(self.cli.main(argv, container=self.rt), 0)
            self.assertEqual(self.rt.occ.status.call_args.kwargs, {"branch": "feat/a", "include_history": history})
            self.assertEqual(json.loads(output.getvalue())["branches"], [{"branch": "feat/a"}])

    def test_status_stats_forwards_ledger_limit(self):
        self.rt.runner.probe.return_value = ProbeSnapshot(ok=True, proxy_ok=True)
        summarize = self.rt.ledger.summarize_recent
        summarize.return_value = LedgerStatsSummary(total_events=0, anomaly_count=0)
        cases = (
            ("mcp", [], 5),
            ("mcp", ["--history"], 50),
            ("cli", [], 50),
        )
        for profile, flags, limit in cases:
            with self.subTest(profile=profile, flags=flags), patch.dict(os.environ):
                if profile == "mcp":
                    os.environ["BBX_OUTPUT_PROFILE"] = "mcp"
                else:
                    os.environ.pop("BBX_OUTPUT_PROFILE", None)
                summarize.reset_mock()
                with redirect_stdout(StringIO()):
                    self.assertEqual(self.cli.main(["status", "--stats", *flags], container=self.rt), 0)
                summarize.assert_called_once_with(limit=limit)

    def test_action_dispatch_and_redacted_event(self):
        cases = {
            "open": dict(deputy_id="b", allow=["private/**"], goal="private goal", gate="true",
                         protect=["private/file"], read_pins=["private/pin"], max_attempts=2,
                         max_parallel=1, deadline_ts=123.5, max_effort="low"),
            "shrink": dict(allow=["private/sub/**"]),
            "escalate": dict(reason="private reason"),
            "takeover": dict(draft_sha="a" * 40),
            "abort": dict(reason="private reason"),
        }
        for action, options in cases.items():
            with self.subTest(action=action):
                method = getattr(self.rt.occ, action + "_delegation")
                method.return_value = {"ok": action != "abort", "delegation_id": "d1", "lock_header": "private"}
                code, payload = self.invoke(action, **options)
                self.assertEqual(code, int(action == "abort"), payload)
                expected_payload = {**method.return_value, "preflight_event_id": "event-id"}
                if code:
                    expected_payload["exit_code"] = code
                self.assertEqual(payload, expected_payload)
                expected = {key: tuple(v) if isinstance(v, list) else v for key, v in options.items()}
                if action in ("escalate", "abort"):
                    expected["confirm_stopped"] = self.rt.confirm_stopped
                branch = "feat/a" if action == "open" else "feat/a--dep-b"
                method.assert_called_once_with(self.repo, branch=branch, **expected)
                event, = self.rt.ledger.append_event.call_args.args
                self.assertEqual(event, FactEventInput(
                    "worktree_occ", "delegate_" + action, code, correlation_id="d1",
                    workspace=str(self.repo), repo=str(self.repo), duration_ms=event.duration_ms,
                    is_anomaly=bool(code), anomaly_type="TOOL_EXEC_ERROR" if code else "NONE",
                ))
        self.rt.guard.validate_verify_command.assert_called_once_with("true", str(self.repo))

    def test_gate_denial_precedes_open(self):
        self.rt.guard.validate_verify_command.return_value = "denied"
        code, payload = self.invoke("open", deputy_id="b", allow=["src/**"], goal="work", gate="false")
        self.assertEqual((code, payload["code"], payload["exit_code"]), (2, "VERIFY_CMD_DISALLOWED", 2))
        self.rt.occ.open_delegation.assert_not_called()

    def test_hook_forwards_complete_occ_snapshot(self):
        snapshot = BranchWorktreeStatus(
            self.repo, True, delegation_id="d1", delegation_generation=2, delegation_state="ACTIVE",
            delegation_parent_ref="refs/heads/feat/a", allowed_scope=("a/**",),
            active_delegation_scopes=(("b/**",), ("c/**",)),
        )
        self.rt.occ.resolve_child_worktree.return_value = snapshot
        self.rt.guard.evaluate_host_tool.return_value = GuardVerdict("allow")
        self.hook.handle_pre_tool_use('{"toolCall":{"name":"bbx_delegate"}}', self.rt)
        binding = self.rt.guard.evaluate_host_tool.call_args.kwargs["branch_binding"]
        self.assertIs(binding.resolve_child_worktree(self.repo, "feat/a--dep-b"), snapshot)


class HostMcpMetaTests(unittest.TestCase):
    def test_strips_valid_tool_summary_and_rejects_invalid_meta_or_unknown(self):
        self.assertEqual(
            normalize_host_mcp_tool("mcp_bbx_bbx_status", {"repo": "/repo", "toolSummary": "Check status"}),
            ("status", {"repo": "/repo"}),
        )
        self.assertEqual(
            mcp_args_to_cli_argv("status", {"repo": "/repo", "toolSummary": "Check status"}),
            (["status", "--", "/repo"], None),
        )
        with self.assertRaises(ValueError):
            normalize_host_mcp_tool("mcp_bbx_bbx_status", {"repo": "/repo", "toolSummary": 123})
        with self.assertRaises(ValueError):
            mcp_args_to_cli_argv("status", {"repo": "/repo", "toolSummary": 123})
        with self.assertRaises(ValueError):
            mcp_args_to_cli_argv("status", {"repo": "/repo", "bogus": True})
