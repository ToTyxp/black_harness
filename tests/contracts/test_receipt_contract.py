"""Producer-side UTF-8 framing and submit ticket round trips."""

from dataclasses import asdict
from inspect import Parameter, signature
import unittest

from contracts.cli.cli_contract import (
    BBX_SUBCOMMANDS, CONSULT_INLINE_TEXT_BYTES, MCP_OUTPUT_LIMIT_BYTES, MCP_PREVIEW_BYTES,
    OUTPUT_FAMILIES, RECEIPT_SPECS, compact_submit_result, encode_cli_receipt, restore_submit_result,
)
from contracts.ports.runner_contract import PoolLiveSnapshot
from contracts.ports.worktree_contract import LeaseTicket, SubmitResult, TicketBinding, VerifyResult
from contracts.primitives.json_strict import StrictJsonError, loads_strict


class ReceiptTests(unittest.TestCase):
    def mcp(self, command, payload):
        frame = encode_cli_receipt(payload, "mcp", command=command)
        self.assertLessEqual(len(frame), MCP_OUTPUT_LIMIT_BYTES)
        self.assertTrue(frame.endswith(b"\n"))
        self.assertEqual(frame.count(b"\n"), 1)
        return loads_strict(frame)

    def test_closed_receipt_families_and_required_command(self):
        self.assertEqual(OUTPUT_FAMILIES, ("observe", "control", "delivery", "turn", "error"))
        self.assertEqual(set(RECEIPT_SPECS), set(BBX_SUBCOMMANDS) | {"error"})
        self.assertEqual({name for name, spec in RECEIPT_SPECS.items() if spec.cli_only},
                         {"gc", "recast", "lead"})
        for family, names in (
            ("observe", "status gc"),
            ("control", "branch delegate submit abort update-spec recast"),
            ("delivery", "wait run reverify land-batch merge-branch merge-main"),
            ("turn", "review exec consult lead"),
            ("error", "error"),
        ):
            self.assertEqual({name for name, spec in RECEIPT_SPECS.items() if spec.family == family},
                             set(names.split()))
        command = signature(encode_cli_receipt).parameters["command"]
        self.assertEqual(command.kind, Parameter.KEYWORD_ONLY)
        self.assertIs(command.default, Parameter.empty)
        for profile in ("cli", "mcp"):
            with self.assertRaises(ValueError):
                encode_cli_receipt({}, profile, command="unknown")
        self.assertEqual(MCP_OUTPUT_LIMIT_BYTES, 1_048_576)
        self.assertEqual(MCP_PREVIEW_BYTES, 16_384)

    def test_projection_skips_unselected_subtrees_before_serialization(self):
        class Unreadable(dict):
            def items(self):
                raise AssertionError("Unselected subtree was copied")

        hidden = Unreadable(private=True)
        payload = {"ok": True, "metrics": hidden, "branches": [{
            "branch": "feat/a", "reviews": hidden, "latest_review": {
                "round": 2, "verdict": "ISSUES_FOUND", "intent_aligned": False,
                "out_path": "/archive", "metrics": hidden,
            }, "open_leases": [{"state": "UNKNOWN", "thread_id": "t", "turn_id": "u",
                                "pool_instance_id": "p", "binding": hidden}],
        }]}
        result = self.mcp("status", payload)
        self.assertEqual(next(iter(result)), "branches")
        self.assertEqual(result, {"ok": True, "branches": [{
            "branch": "feat/a", "latest_review": {"round": 2, "verdict": "ISSUES_FOUND",
                                                 "intent_aligned": False, "out_path": "/archive"},
            "open_leases": [{"state": "UNKNOWN", "thread_id": "t", "turn_id": "u", "pool_instance_id": "p"}],
        }]})
        self.assertEqual(self.mcp("status", {"proxy_ok": False, "pool": {"running": False}}),
                         {"proxy_ok": False, "pool": {"running": False}})

    def test_pool_live_turn_identity_survives_status_projection(self):
        turn = {"session_id": "session-1", "turn_id": "turn-1", "step_count": 3}
        snapshot = PoolLiveSnapshot(running=True, active_turns=1, pool_instance_id="private",
                                    live_turns=({**turn, "thread_id": "private"},))
        pool = snapshot.to_public()
        for value in (pool, asdict(pool)):
            with self.subTest(record=type(value).__name__):
                receipt = self.mcp("status", {"pool": value})
                self.assertEqual(receipt["pool"], {"running": True, "active_turns": 1, "live_turns": [turn]})

    def test_lease_bindings_are_only_visible_for_unknown_state(self):
        binding = {"pool_instance_id": "pool", "thread_id": "thread", "turn_id": "turn"}
        for state in ("ACTIVE", "UNKNOWN"):
            lease = {"lease_id": "lease", "state": state, **binding}
            expected = lease if state == "UNKNOWN" else {"lease_id": "lease", "state": state}
            status = self.mcp("status", {"branches": [{"open_leases": [lease]}]})
            self.assertEqual(status["branches"][0]["open_leases"], [expected])
            for command in ("wait", "abort"):
                with self.subTest(command=command, state=state):
                    self.assertEqual(self.mcp(command, {"ok": False, **lease}), {"ok": False, **expected})

    def test_dynamic_slice_identifiers_and_nested_verification(self):
        heads = {name: "a" * 40 for name in ("metrics", "verify", "out_path")}
        slices = {name: {"head_sha": sha, "metrics": 42} for name, sha in heads.items()}
        landing = {"slice_heads": heads, "partial": False, "advanced": False}
        run = {"slices": slices, "landed": landing, "partial_landed": landing}
        result = self.mcp("status", {"run": run})
        self.assertEqual(result, {"run": {**run, "slices": {
            name: {"head_sha": sha} for name, sha in heads.items()}}})
        self.assertEqual(self.mcp("land-batch", landing), landing)
        verify = {"ok": False, "output_tail": "failed", "matched_repo_paths": ["a.py"], "vacuous": False}
        failure = {"ok": False, "state": "ESCALATED", "local_verify": verify, "join_verify": verify,
                   "failure_attribution": {"probe_failure": {"verify": verify}}}
        for command in ("wait", "run", "reverify"):
            with self.subTest(command=command):
                self.assertEqual(self.mcp(command, {**failure, "verify": verify, "metrics": 42}), failure)

    def test_partial_controls_survive_reduction_and_failure(self):
        controls = {"partial_out": "稿.partial", "session_id": "resume", "partial_output_bytes": 42, "idle_for_sec": 60.5}
        large = "x" * MCP_OUTPUT_LIMIT_BYTES
        for extra in ({"detail": large}, {"raw_text": large}, {"request_id": large}):
            result = self.mcp("exec", {"ok": False, **controls, **extra})
            self.assertTrue(result["truncated"])
            self.assertEqual({key: result[key] for key in controls}, controls)

    def test_exact_budget_includes_newline_and_escaping(self):
        payload = {"ok": True, "raw_text": '🎫"\n'}
        payload["raw_text"] += "a" * (MCP_OUTPUT_LIMIT_BYTES - len(encode_cli_receipt(payload, command="exec")))
        self.assertEqual(len(encode_cli_receipt(payload, "mcp", command="exec")), MCP_OUTPUT_LIMIT_BYTES)
        self.assertEqual(self.mcp("exec", payload), payload)
        payload["raw_text"] += "a"
        failure = self.mcp("exec", payload)
        self.assertFalse(failure["ok"])
        self.assertTrue(failure["evidence_incomplete"])
        self.assertEqual(loads_strict(encode_cli_receipt(payload, command="exec")), payload)

    def test_review_summary_preview_preserves_public_controls(self):
        payload = {"ok": True, "verdict": "PASS", "out": "report.json", "out_path": "/archive",
                   "summary": "首" + "三" * MCP_OUTPUT_LIMIT_BYTES + "尾", "main_base_sha": "abc",
                   "hotspot_advisories": ["check scope"], "future": {"details": "private"}}
        result = self.mcp("review", payload)
        self.assertTrue(result["ok"])
        self.assertTrue(result["truncated"])
        self.assertRegex(result["summary"], r"^首三+\n\[.*elided.*\]\n三+尾$")
        self.assertLessEqual(len(result["summary"].encode()), MCP_PREVIEW_BYTES)
        self.assertEqual(result["out"], payload["out"])
        self.assertEqual(result["hotspot_advisories"], payload["hotspot_advisories"])
        self.assertTrue({"out_path", "main_base_sha", "future"}.isdisjoint(result))
        self.assertEqual(loads_strict(encode_cli_receipt(payload, command="review")), payload)

    def test_consult_inline_budget_and_exec_duplicate_summary(self):
        body = "首" + "三" * CONSULT_INLINE_TEXT_BYTES + "尾"
        result = self.mcp("consult", {"ok": True, "out": "archive", "raw_text": body})
        self.assertEqual(result["out"], "archive")
        self.assertLessEqual(len(result["raw_text"].encode()), CONSULT_INLINE_TEXT_BYTES)
        self.assertRegex(result["raw_text"], r"(?s)^首.*elided.*尾$")
        self.assertNotIn("truncated", result)
        self.assertEqual(self.mcp("exec", {"ok": True, "raw_text": body, "summary": body}),
                         {"ok": True, "raw_text": body})

    def test_exec_without_file_fails_if_only_output_exceeds_budget(self):
        body = "start" + "三\x00" * (MCP_OUTPUT_LIMIT_BYTES // 4) + "end"
        for raw_text, summary in ((body, "short"), ("", body)):
            with self.subTest(source="raw_text" if raw_text else "summary"):
                payload = {"ok": True, "out": None, "raw_text": raw_text, "summary": summary}
                receipt = self.mcp("exec", payload)
                self.assertFalse(receipt["ok"])
                self.assertTrue(receipt["truncated"])
                self.assertTrue(receipt["evidence_incomplete"])
                self.assertIn("--out", receipt["hint"])
                self.assertRegex(receipt["raw_preview"], r"(?s)^start.*elided.*end$")
                self.assertLessEqual(len(receipt["raw_preview"].encode()), MCP_PREVIEW_BYTES)
                self.assertEqual(loads_strict(encode_cli_receipt(payload, command="exec")), payload)

    def test_exec_without_file_reserves_body_before_summary_preview(self):
        payload = {"ok": True, "out": "", "raw_text": "complete", "summary": "x" * MCP_OUTPUT_LIMIT_BYTES + "end"}
        receipt = self.mcp("exec", payload)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["raw_text"], payload["raw_text"])
        self.assertRegex(receipt["summary"], r"^x+\n\[.*elided.*\]\nx+end$")

    def test_exec_with_written_file_can_omit_body(self):
        payload = {"ok": True, "out": "result.txt", "raw_text": "x" * MCP_OUTPUT_LIMIT_BYTES,
                   "summary": "also saved"}
        self.assertEqual(self.mcp("exec", payload), {"ok": True, "out": "result.txt"})

    def test_diagnostic_escapes_cannot_displace_control_evidence(self):
        identity = "x" * (MCP_OUTPUT_LIMIT_BYTES - 256)
        receipt = self.mcp("exec", {"ok": False, "request_id": identity, "reason": "FAILED", "code": "EXEC",
                                    "detail": "\x00" * 10000})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["request_id"], identity)
        self.assertEqual((receipt["reason"], receipt["code"]), ("FAILED", "EXEC"))
        self.assertTrue(receipt["detail"])

    def test_blocking_reviews_keep_identity_and_public_evidence(self):
        for verdict, aligned in (("ISSUES_FOUND", True), ("PASS", False)):
            controls = dict(verdict=verdict, intent_aligned=aligned, reviewed_sha="a" * 40, instance_id="i",
                            round=2, out="/copy", contract_version=3, preflight_event_id="event")
            for large in ("summary", "diff_stat"):
                with self.subTest(verdict=verdict, large=large):
                    receipt = self.mcp("review", {"ok": True, **controls, large: "x" * MCP_OUTPUT_LIMIT_BYTES})
                    self.assertFalse(receipt["ok"])
                    self.assertTrue(receipt["truncated"])
                    self.assertTrue(receipt["evidence_incomplete"])
                    self.assertEqual({key: receipt[key] for key in controls}, controls)

    def test_large_gate_and_candidate_paths_preserve_attribution(self):
        paths = ("x" * MCP_OUTPUT_LIMIT_BYTES,)
        gate = VerifyResult(False, 1, "check", "failed", "FAILED", False, paths)
        candidate = {"child_ref": "feat/a", "match_count": 1, "matched_paths": paths}
        receipt = self.mcp("review", {"ok": False, "reason": "REVIEW_GATE_FAILED", "gate_result": gate,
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
        receipt = self.mcp("wait", {"ok": False, "local_verify": {"ok": True, "matched_repo_paths": large},
                            "join_verify": {"ok": False, "reason": "FAILED", "matched_repo_paths": large}})
        self.assertEqual(receipt["local_verify"], {"ok": True})
        self.assertEqual(receipt["join_verify"], {"ok": False, "reason": "FAILED"})
        self.assertEqual(set(receipt["omitted_fields"]),
                         {"local_verify.matched_repo_paths", "join_verify.matched_repo_paths"})

    def test_commit_evidence_survives_oversize_public_fields(self):
        large = ["x" * MCP_OUTPUT_LIMIT_BYTES]
        for command, key, extra in (
            ("wait", "landed_oid", {"group_lease_ids": large}),
            ("merge-main", "verified_sha", {"run_ids": large}),
            ("merge-branch", "parent_after", {"hotspot_advisories": large}),
        ):
            with self.subTest(command=command):
                receipt = self.mcp(command, {"ok": True, key: "a" * 40, **extra})
                self.assertTrue(receipt["ok"])
                self.assertEqual(receipt[key], "a" * 40)
                self.assertTrue(receipt["truncated"])
                self.assertTrue(receipt["evidence_incomplete"])
        receipt = self.mcp("merge-branch", {"ok": True, "verified_sha": "a" * 40, "future": large,
                                            "merged_child": {"changed_files": large, "parent_after": "p"}})
        self.assertEqual(receipt, {"ok": True, "verified_sha": "a" * 40, "merged_child": {"parent_after": "p"}})

    def test_small_collections_survive_removal_of_larger_evidence(self):
        for key in ("violations", "conflict_markers", "whitespace_warnings"):
            receipt = self.mcp("review", {"ok": False, "gate_result": {"matched_repo_paths": ["keep"]},
                                          key: ["x" * MCP_OUTPUT_LIMIT_BYTES]})
            self.assertEqual(receipt["omitted_fields"], [key])
            self.assertNotIn(key, receipt)
            self.assertEqual(receipt["gate_result"]["matched_repo_paths"], ["keep"])

    def test_error_envelope_and_command_specific_identity(self):
        bridge = {"ok": False, "error": "invalid JSON", "exit_code": 0, "request_id": "request"}
        self.assertEqual(self.mcp("error", bridge), bridge)
        failure = {"ok": False, "code": "OPEN_CHILD_LEASES", "delegation_id": "d",
                   "parent_instance_id": "p", "child_instance_id": "c", "generation": 2,
                   "open_child_leases": [{"lease_id": "lease", "state": "ACTIVE"}]}
        self.assertEqual(self.mcp("delegate", failure), failure)
        ticket = dict(lease_id="lease", request_id="request", run_id="run", slice_id="slice",
                      branch="feat/test", instance_id="i", generation=1, state="ACTIVE")
        failed = {"ok": False, "code": "JOB_HOST_START_FAILED", "tickets": [ticket]}
        self.assertEqual(self.mcp("submit", failed), failed)

    def test_strict_json(self):
        for profile in ("cli", "mcp"):
            with self.assertRaises(StrictJsonError):
                encode_cli_receipt({"ok": True, "raw_text": float("nan")}, profile, command="exec")

    def submit(self):
        request = "票" * 10000
        tickets = []
        for i in range(100):
            identity = dict(request_id=request, lease_id=f"lease{i}", generation=i + 1, instance_id="instance",
                            run_id="run", slice_id=f"slice{i}", attempt_id=f"attempt{i}")
            binding = TicketBinding(**identity, thread_id=f"thread{i}", pool_instance_id="pool")
            tickets.append(LeaseTicket(**identity, binding=binding, branch="feat/test", state="ACTIVE"))
        return SubmitResult(request, "run", tuple(tickets), True, "warning")

    def test_submit_public_projection_is_independent_of_lossless_ipc(self):
        result = self.submit()
        payload = {**asdict(result), "preflight_event_id": "event"}
        receipt = self.mcp("submit", payload)
        self.assertEqual(receipt["preflight_event_id"], "event")
        self.assertNotIn("ticket_defaults", receipt)
        self.assertNotIn("truncated", receipt)
        expected = [{key: getattr(ticket, key) for key in ("lease_id", "slice_id", "branch", "instance_id", "state")}
                    for ticket in result.tickets]
        self.assertEqual(receipt["tickets"], expected)
        self.assertEqual(self.mcp("submit", result)["tickets"], expected)
        self.assertLess(len(encode_cli_receipt(result, "mcp", command="submit")),
                        len(encode_cli_receipt(result, command="submit")) * .02)
        self.assertIn("request_id", payload["tickets"][0]["binding"])

    def test_ticket_ipc_round_trip_and_duplicate_identity_rejection(self):
        result = self.submit()
        compact = compact_submit_result(result)
        self.assertEqual(compact["ticket_defaults"], {"branch": "feat/test", "instance_id": "instance"})
        ticket = compact["tickets"][0]
        self.assertTrue({"request_id", "run_id", "branch", "instance_id"}.isdisjoint(ticket))
        self.assertNotIn("request_id", ticket["binding"])
        wire = loads_strict(encode_cli_receipt(compact, command="submit"))
        self.assertEqual(restore_submit_result(wire), result)
        for owner in (wire["tickets"][0], wire["tickets"][0]["binding"]):
            owner["request_id"] = "conflict"
            with self.assertRaises(ValueError):
                restore_submit_result(wire)
            del owner["request_id"]
        wire["ticket_defaults"]["generation"] = 1
        with self.assertRaises(ValueError):
            restore_submit_result(wire)
