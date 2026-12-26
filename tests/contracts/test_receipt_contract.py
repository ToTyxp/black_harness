"""Producer-side UTF-8 framing and submit ticket round trips."""

from dataclasses import asdict
import unittest

from contracts.cli.cli_contract import (
    MCP_OUTPUT_LIMIT_BYTES, MCP_PREVIEW_BYTES, compact_submit_result, encode_cli_receipt, restore_submit_result,
)
from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding
from contracts.primitives.json_strict import StrictJsonError, loads_strict
from vocab import BbxError


class ReceiptTests(unittest.TestCase):
    def mcp(self, payload):
        frame = encode_cli_receipt(payload, "mcp")
        self.assertLessEqual(len(frame), MCP_OUTPUT_LIMIT_BYTES)
        self.assertTrue(frame.endswith(b"\n"))
        return loads_strict(frame)

    def test_partial_controls_survive_reduction_and_failure(self):
        controls = {"partial_out": "稿.partial", "session_id": "resume", "partial_output_bytes": 42, "idle_for_sec": 60.5}
        large = "x" * MCP_OUTPUT_LIMIT_BYTES
        for extra in ({"details": large}, {"raw_text": large},
                      {"verdict": "ISSUES_FOUND", "request_id": large[:-100]}):
            result = self.mcp({"ok": False, **controls, **extra})
            self.assertTrue(result["truncated"])
            self.assertEqual({key: result[key] for key in controls}, controls)

    def test_exact_budget_includes_newline_and_escaping(self):
        payload = {"ok": True, "future_control": '🎫"\n'}
        payload["future_control"] += "a" * (MCP_OUTPUT_LIMIT_BYTES - len(encode_cli_receipt(payload)))
        self.assertEqual(self.mcp(payload), payload)
        payload["future_control"] += "a"
        failure = self.mcp(payload)
        self.assertFalse(failure["ok"])
        self.assertTrue(failure["evidence_incomplete"])
        self.assertEqual(loads_strict(encode_cli_receipt(payload)), payload)

    def test_only_declared_attachments_and_diagnostics_can_shrink(self):
        payload = {"ok": True, "raw_text": "x" * MCP_OUTPUT_LIMIT_BYTES, "out_path": "report.json",
                   "summary": "首" + "三" * MCP_PREVIEW_BYTES + "尾", "parent_after": "abc", "future": {"details": "keep"}}
        result = self.mcp(payload)
        self.assertTrue(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertNotIn("raw_text", result)
        self.assertRegex(result["summary"], r"^首三+\n\[.*elided.*\]\n三+尾$")
        self.assertLessEqual(len(result["summary"].encode()), MCP_PREVIEW_BYTES)
        for key in ("parent_after", "future", "out_path"):
            self.assertEqual(result[key], payload[key])
        self.assertEqual(loads_strict(encode_cli_receipt(payload)), payload)

    def test_exec_without_file_fails_if_only_output_exceeds_budget(self):
        body = "start" + "三\x00" * (MCP_OUTPUT_LIMIT_BYTES // 4) + "end"
        for raw_text, summary in ((body, "short"), ("", body)):
            with self.subTest(source="raw_text" if raw_text else "summary"):
                payload = {"ok": True, "out": None, "raw_text": raw_text, "summary": summary}
                receipt = self.mcp(payload)
                self.assertFalse(receipt["ok"])
                self.assertTrue(receipt["truncated"])
                self.assertTrue(receipt["evidence_incomplete"])
                self.assertIn("--out", receipt["hint"])
                self.assertRegex(receipt["raw_preview"], r"(?s)^start.*elided.*end$")
                self.assertLessEqual(len(receipt["raw_preview"].encode()), MCP_PREVIEW_BYTES)
                self.assertEqual(loads_strict(encode_cli_receipt(payload)), payload)

    def test_exec_without_file_reserves_body_before_summary_preview(self):
        payload = {"ok": True, "out": "", "raw_text": "complete", "summary": "x" * MCP_OUTPUT_LIMIT_BYTES + "end"}
        receipt = self.mcp(payload)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["raw_text"], payload["raw_text"])
        self.assertRegex(receipt["summary"], r"^x+\n\[.*elided.*\]\nx+end$")

    def test_exec_with_written_file_can_omit_body(self):
        payload = {"ok": True, "out": "result.txt", "raw_text": "x" * MCP_OUTPUT_LIMIT_BYTES}
        receipt = self.mcp(payload)
        self.assertTrue(receipt["ok"])
        self.assertTrue(receipt["truncated"])
        self.assertEqual(receipt["out"], payload["out"])
        self.assertNotIn("raw_text", receipt)

    def test_diagnostic_escapes_cannot_displace_control_evidence(self):
        identity = "x" * (MCP_OUTPUT_LIMIT_BYTES - 256)
        receipt = self.mcp({"ok": True, "request_id": identity, "reason": "\x00" * 10000})
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["request_id"], identity)
        self.assertTrue(receipt["reason"])

    def test_issue_evidence_never_silently_dropped(self):
        payload = {"ok": True, "verdict": "ISSUES_FOUND", "out_path": "report.json", "findings": ["blocker"]}
        self.assertEqual(self.mcp(payload), payload)
        payload["findings"].append("x" * MCP_OUTPUT_LIMIT_BYTES)
        failure = self.mcp(payload)
        self.assertFalse(failure["ok"])
        self.assertTrue(failure["evidence_incomplete"])
        self.assertEqual(failure["out_path"], "report.json")
        self.assertEqual(failure["verdict"], "ISSUES_FOUND")

    def test_strict_json(self):
        with self.assertRaises(StrictJsonError):
            self.mcp({"ok": True, "raw_text": float("nan")})

    def submit(self):
        request = "票" * 10000
        tickets = []
        for i in range(100):
            identity = dict(request_id=request, lease_id=f"lease{i}", generation=i + 1, instance_id="instance",
                            run_id="run", slice_id=f"slice{i}", attempt_id=f"attempt{i}")
            binding = TicketBinding(**identity, thread_id=f"thread{i}", pool_instance_id="pool")
            tickets.append(LeaseTicket(**identity, binding=binding, branch="feat/test", state="ACTIVE"))
        return SubmitResult(request, "run", tuple(tickets), True, "warning")

    def test_lossless_submit_projection_preserves_extra_receipt_fields(self):
        result = self.submit()
        self.assertEqual(restore_submit_result(compact_submit_result(result)), result)
        payload = {**asdict(result), "preflight_event_id": "event"}
        receipt = self.mcp(payload)
        self.assertEqual(receipt["preflight_event_id"], "event")
        self.assertEqual(restore_submit_result(receipt), result)
        self.assertLess(len(encode_cli_receipt(result, "mcp")), len(encode_cli_receipt(result)) * .02)
        self.assertIn("request_id", payload["tickets"][0]["binding"])
        receipt["tickets"][0]["binding"]["request_id"] = "conflict"
        with self.assertRaises(ValueError):
            restore_submit_result(receipt)

    def test_inconsistent_identity_cannot_be_compacted(self):
        payload = asdict(self.submit())
        payload["tickets"][0]["binding"]["request_id"] = "conflict"
        with self.assertRaises(BbxError):
            self.mcp(payload)
