"""Producer-side UTF-8 framing and submit ticket round trips."""

from dataclasses import asdict
import unittest

from contracts.cli.cli_contract import (
    MCP_OUTPUT_LIMIT_BYTES, MCP_PREVIEW_BYTES, compact_submit_result, encode_cli_receipt, restore_submit_result,
)
from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding, VerifyResult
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
        receipt = self.mcp({"ok": True, "request_id": identity, "reason": "LANDED", "code": "OK",
                            "detail": "\x00" * 10000})
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["request_id"], identity)
        self.assertEqual((receipt["reason"], receipt["code"]), ("LANDED", "OK"))
        self.assertTrue(receipt["detail"])

    def test_blocking_reviews_keep_identity_and_archive_evidence(self):
        for verdict, aligned in (("ISSUES_FOUND", True), ("PASS", False)):
            controls = dict(verdict=verdict, intent_aligned=aligned, reviewed_sha="a" * 40, instance_id="i",
                            round=2, out_path="/archive", out="/copy", reason="BLOCKED", code="REVIEW",
                            preflight_gate_ms=37, review_llm_ms=0)
            for large in ("findings", "future_control"):
                receipt = self.mcp({"ok": True, **controls, large: ["x" * MCP_OUTPUT_LIMIT_BYTES]})
                self.assertFalse(receipt["ok"])
                self.assertTrue(receipt["evidence_incomplete"])
                self.assertEqual({key: receipt[key] for key in controls}, controls)

    def test_large_gate_and_candidate_paths_preserve_attribution(self):
        paths = ("x" * MCP_OUTPUT_LIMIT_BYTES,)
        gate = VerifyResult(False, 1, "check", "failed", "FAILED", False, paths)
        candidate = {"child_ref": "feat/a", "match_count": 1, "matched_paths": paths}
        receipt = self.mcp({"ok": False, "reason": "REVIEW_GATE_FAILED", "gate_result": gate,
                            "child_attribution": {"status": "exact", "candidates": [candidate]}})
        self.assertEqual(set(receipt["omitted_fields"]),
                         {"gate_result.matched_repo_paths", "child_attribution.candidates[*].matched_paths"})
        self.assertEqual(receipt["child_attribution"],
                         {"status": "exact", "candidates": [{"child_ref": "feat/a", "match_count": 1}]})
        self.assertEqual(receipt["gate_result"]["reason"], "FAILED")
        self.assertEqual(receipt["reason"], "REVIEW_GATE_FAILED")
        self.assertEqual(gate.matched_repo_paths, paths)
        self.assertEqual(candidate["matched_paths"], paths)

    def test_both_verification_phases_keep_results_when_paths_overflow(self):
        large = ["x" * MCP_OUTPUT_LIMIT_BYTES]
        receipt = self.mcp({"ok": False, "local_verify": {"ok": True, "matched_repo_paths": large},
                            "join_verify": {"ok": False, "reason": "FAILED", "matched_repo_paths": large}})
        self.assertEqual(receipt["local_verify"], {"ok": True})
        self.assertEqual(receipt["join_verify"], {"ok": False, "reason": "FAILED"})
        self.assertEqual(set(receipt["omitted_fields"]),
                         {"local_verify.matched_repo_paths", "join_verify.matched_repo_paths"})

    def test_commit_evidence_survives_nested_and_unknown_oversize_fields(self):
        large = ["x" * MCP_OUTPUT_LIMIT_BYTES]
        for key, extra, path in (
            ("landed_oid", {"verify": {"matched_repo_paths": large}}, "verify.matched_repo_paths"),
            ("verified_sha", {"merged_child": {"changed_files": large, "parent_after": "p"}},
             "merged_child.changed_files"),
            ("parent_after", {"turn": {"deliverables": large}}, "turn.deliverables"),
            ("landed_oid", {"future": large}, None),
        ):
            receipt = self.mcp({"ok": True, key: "a" * 40, **extra})
            self.assertTrue(receipt["ok"])
            self.assertEqual(receipt[key], "a" * 40)
            if path:
                self.assertEqual(receipt["omitted_fields"], [path])
            else:
                self.assertTrue(receipt["evidence_incomplete"])
            if key == "verified_sha":
                self.assertEqual(receipt["merged_child"], {"parent_after": "p"})

    def test_small_collections_survive_removal_of_larger_evidence(self):
        for key in ("violations", "conflict_markers"):
            receipt = self.mcp({"ok": False, "verify": {"matched_repo_paths": ["keep"]},
                                key: ["x" * MCP_OUTPUT_LIMIT_BYTES]})
            self.assertEqual(receipt["omitted_fields"], [key])
            self.assertNotIn(key, receipt)
            self.assertEqual(receipt["verify"]["matched_repo_paths"], ["keep"])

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
