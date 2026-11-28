"""Exercise the retry engine against V9 audit, worker, and ledger records."""

import json
from pathlib import Path
import sys
import unittest

PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "runtime"), str(PLUGIN / "scripts")]

import bbx_retries as retries
from guards.defaults import RETRY_EVIDENCE_EXCERPT_LIMIT

BASE = "a" * 40
TIP = "b" * 40


def audit_failure(*, paths=(), violations=(), reason="FENCE_REJECTED", **fields):
    return dict(
        ok=False, fence_ok=False, phase="audit", reason=reason, pinned_oid=TIP,
        audit={"pinned_oid": TIP, "dirty_paths": list(paths), "violations": list(violations),
               "delta_commits": [TIP]},
        **fields,
    )


def verified(*, ok=True, dispatch="worker", delta=()):
    return dict(
        ok=ok, phase="finished" if ok else "verify", reason="" if ok else "VERIFY_NONZERO_EXIT",
        dispatch_kind=dispatch, pinned_oid=TIP, fence_ok=True, audit={"delta_commits": list(delta)},
    )


class ClassificationTests(unittest.TestCase):
    def test_dirty_path_segments_and_cascade_use_the_most_recent_earlier_round(self):
        stale = audit_failure(violations=["BAD_ROUND_TRAILER: BBX-Round must appear once and match r2"])
        expected = (
            ("packages/frontend/.pnpm-store/v10/cache", "dirty_worktree_cache"),
            ("_build/default/a.cmi", "dirty_worktree_cache"),
            ("pkg/targeted/.pnpm-store-backup/source.py", "dirty_worktree_other"),
        )
        for path, cause in expected:
            with self.subTest(path=path):
                dirty = audit_failure(paths=[path])
                self.assertEqual(retries.classify_retry_transition(dirty, stale)["trigger_cause"], cause)
                result = retries.classify_retry_transition(stale, verified(), earlier_rounds=(dirty,))
                self.assertEqual((result["trigger_cause"], result["cascade_from"]),
                                 ("stale_round_trailer_cascade", cause))
                intervening = audit_failure(violations=["SCOPE_VIOLATION: source.py"])
                result = retries.classify_retry_transition(stale, verified(), earlier_rounds=(dirty, intervening))
                self.assertIsNone(result["cascade_from"])

    def test_failure_precedence(self):
        cases = [
            (audit_failure(violations=["EMPTY_CHAIN: No commits"]), "empty_chain_misdispatch"),
            (audit_failure(reason="NO_STEP_PROGRESS"), "empty_chain_misdispatch"),
            (audit_failure(paths=[".cache/db"], violations=["ASSET_TOO_LARGE: image.png"]),
             "fence_scope_or_asset"),
            (dict(phase="verify", reason="VERIFY_TIMEOUT", verify={"output_tail": "command not found"}),
             "verify_vacuous_or_timeout"),
            (dict(phase="verify", verify={"vacuous": True}), "verify_vacuous_or_timeout"),
            (dict(phase="verify", reason="VERIFY_SETUP_FAILED"), "verify_env_or_sandbox"),
            (dict(phase="verify", verify={"reason": "SEATBELT_UNAVAILABLE"}), "verify_env_or_sandbox"),
            (dict(phase="verify", verify={"output_tail": "ModuleNotFoundError: No module named foo"}),
             "verify_env_or_sandbox"),
            (dict(phase="verify", verify={"output_tail": "AssertionError: 1 != 2"}), "verify_test_or_build_failed"),
            (dict(phase="verify", reason="HOST_CHECK_INTERRUPTED"), "upstream_timeout_or_interrupt"),
            (dict(phase="preflight", reason="proxy_port_unreachable"), "upstream_timeout_or_interrupt"),
            (dict(phase="turn", reason="receipt_invalid"), "upstream_turn_failed"),
            (dict(phase="preflight", reason="backend_unsupported"), "upstream_turn_failed"),
            (dict(phase="unexpected"), "other"),
        ]
        for previous, cause in cases:
            with self.subTest(cause=cause, previous=previous):
                self.assertEqual(retries.classify_retry_transition(previous, verified())["trigger_cause"], cause)

    def test_worker_receipts_spec_diff_and_recast_evidence(self):
        blocked = dict(phase="worker", reason="WORKER_NOT_COMPLETED", spec={"objective": "before", "removed": True})
        current = dict(verified(), spec={"objective": "after", "scope": {"allowed": ["src/"]}})
        changes = [{"spec": {"objective": "before", "intermediate": True}}]
        result = retries.classify_retry_transition(
            blocked, current, spec_events_between=changes,
            recast_between={"reason": "\x1b[31m Restart \x1b[0m" + "r" * 500},
        )
        self.assertEqual(result["spec_changed_keys"], ["intermediate", "objective", "removed", "scope"])
        self.assertEqual(result["trigger_cause"], "worker_blocked_spec_or_scope")
        self.assertTrue(result["recast_between"])
        self.assertEqual(len(result["recast_reason"]), RETRY_EVIDENCE_EXCERPT_LIMIT)
        self.assertTrue(result["recast_reason"].startswith("Restart "))
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, worker_receipt=json.dumps({"state": "blocked", "summary": "pnpm is not installed"})),
            current,
        )["trigger_cause"], "worker_blocked_toolchain")
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, detail="The upstream contract is missing a field"), verified(),
        )["trigger_cause"], "worker_blocked_spec_or_scope")
        self.assertEqual(retries.classify_retry_transition(
            dict(blocked, detail="Could not finish"), verified(),
        )["trigger_cause"], "worker_not_completed_other")

    def test_action_depends_on_fence_pins_delta_and_dispatch(self):
        previous = audit_failure(paths=["_build/a"])
        cases = [
            (verified(), "worker_same_commit_wasted", True),
            (verified(ok=False), "worker_same_commit_wasted", True),
            (verified(dispatch="reverify"), "direct_reverify_pass", True),
            (verified(ok=False, dispatch="reverify"), "direct_reverify_fail", True),
            (dict(verified(ok=False), fence_ok=False), "worker_rework_fail", True),
            (verified(delta=[TIP]), "worker_rework_pass", False),
            (dict(verified(), audit={}), "worker_rework_pass", False),
        ]
        for current, action, same_commit in cases:
            with self.subTest(action=action, current=current):
                result = retries.classify_retry_transition(previous, current)
                self.assertEqual((result["retry_action"], result["same_commit"]), (action, same_commit))
        invalid = dict(verified(), pinned_oid="deadbeef")
        self.assertFalse(retries.classify_retry_transition(invalid, invalid)["same_commit"])

    def test_evidence_is_bounded_and_escapes_are_removed(self):
        previous = audit_failure(
            paths=[f"_build/{n}" for n in range(6)], violations=[f"VIOLATION: {n}" for n in range(4)],
            worker_receipt={"summary": "\x1b]8;;https://example.org\x1b\\summary\x1b]8;;\x07"},
            verify={"output_tail": "\x1b[0mline 1\nline 2 " + "x" * 500},
        )
        current = dict(verified(ok=False), turn={"summary": "new\tresult"})
        evidence = retries.classify_retry_transition(previous, current)["evidence"]
        self.assertEqual(set(evidence), {
            "prev_phase", "prev_reason", "prev_dirty_paths", "prev_dirty_count", "prev_violations",
            "prev_verify_tail", "prev_summary", "curr_summary", "curr_phase", "curr_reason", "curr_ok",
        })
        self.assertEqual((evidence["prev_dirty_count"], len(evidence["prev_dirty_paths"])), (6, 5))
        self.assertEqual(len(evidence["prev_violations"]), 3)
        self.assertEqual(len(evidence["prev_verify_tail"]), RETRY_EVIDENCE_EXCERPT_LIMIT)
        self.assertTrue(evidence["prev_verify_tail"].startswith("line 1 line 2 "))
        self.assertEqual((evidence["prev_summary"], evidence["curr_summary"], evidence["curr_ok"]),
                         ("summary", "new result", False))
