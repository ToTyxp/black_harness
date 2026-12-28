"""Worktree OCC contracts for dirty worktrees and retry."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.ports.runner_contract import StopConfirmation, TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccRecoveryExam(OccTestBase):
    def test_interrupted_recovery_retires_physical_binding_before_next_authorization(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "one")
        state = self.repo_state
        run = state.run("batch")
        item = run["slices"]["one"]
        previous, = item["rounds"]
        del previous["dynamic_read_pins"], previous["candidate_delta"]
        item.update(workspace_generation=1, workspace_timing={}, generation=2)
        state.save_run(run)
        with patch.object(engine._rounds, "_authorize", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "one", continue_turn=True, fresh_session=True)
        recovered = state.run("batch")["slices"]["one"]
        self.assertEqual(recovered["rounds"][0]["state"], "finished")
        self.assertIsNone(recovered["workspace_generation"])
        draft = dict(generation=1, base_sha=item["base_sha"], head_sha=item["head_sha"])
        self.assertEqual(recovered["retired_workspace"], draft)
        self.assertTrue(engine.run_slice(self.repo, "batch", "one", continue_turn=True, fresh_session=True)["ok"])
        after = state.run("batch")["slices"]["one"]
        self.assertIsNone(after["workspace_generation"])
        self.assertEqual(after["retired_workspace"], draft)

    def test_lost_round_ends_only_after_stop_confirmation(self):
        engine = WorktreeOccEngine(lambda request: TurnResult(False, 75, start_unknown=True))
        self.init(engine, "lost")
        engine.run_slice(self.repo, "batch", "lost")
        lease, = engine.open_leases(self.repo, "delivery")
        self.assertEqual(lease.state, "UNKNOWN")
        for confirmed in (False, True):
            attempt, = self.repo_state.run("batch")["slices"]["lost"]["rounds"]
            self.assertNotIn("owner_pid", attempt)
            self.assertNotIn("ended_at", attempt)
            result = engine.abort_lease(self.repo, branch="delivery", lease_id=lease.lease_id,
                                        confirm_stopped=lambda _: StopConfirmation(confirmed))
            self.assertEqual(result["state"], "ABORTED" if confirmed else "UNKNOWN")
        stopped, = self.repo_state.run("batch")["slices"]["lost"]["rounds"]
        self.assertGreaterEqual(stopped["ended_at"], attempt["started_at"])

    def test_dirty_paths_fold_ignored_descendants_but_keep_tracked_changes(self):
        build = self.repo / "build"
        build.mkdir()
        (build / "tracked.txt").touch()
        commit_paths(self.repo, "Track a build file", "build/tracked.txt")
        command(self.repo, "rm", "--cached", "build/tracked.txt")
        (build / ".gitignore").write_text("*.tmp\ncache/\n")
        (build / "hidden.tmp").touch()
        (build / "cache").mkdir()
        (build / "cache/output").touch()
        (self.repo / "builder").touch()

        expected = ["build/", "build/tracked.txt", "builder"]
        self.assertEqual(_git.dirty_paths(self.repo, worker=True, limit=2), (expected[:2], len(expected)))
        self.assertEqual(_git.dirty_paths(self.repo, worker=True), (expected, len(expected)))

    def test_retry_checks_interrupted_round_audit_before_resuming(self):
        requests = []

        def worker(request):
            requests.append(request)
            return complete(request, session_id="interrupted-session")

        engine = WorktreeOccEngine(worker)
        self.init(engine, "timeout", run_id="allowed")
        with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                engine.run_slice(self.repo, "allowed", "timeout")
        first, = engine.status(self.repo, "allowed")["run"]["slices"]["timeout"]["rounds"]
        self.assertEqual(first["state"], "started")
        self.assertEqual(first["turn"]["session_id"], "interrupted-session")
        head = first["pinned_oid"]
        self.assertNotEqual(head, self.base)

        result = engine.run_slice(self.repo, "allowed", "timeout", continue_turn=True, expect_round=1)
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "interrupted-session")
        prompt = parsed_prompt(requests[1])
        self.assertEqual(prompt["expected_head_sha"], head)
        self.assertEqual(json.loads(prompt["findings"]), {
            "worker_state": "completed", "summary": "",
            "round_id": "r1", "reason": "ROUND_INTERRUPTED", "head_sha": head,
        })

    def test_retry_blocks_on_recovery_error_until_recast(self):
        for run_id, session_id in (("bound", "interrupted-session"), ("unbound", None)):
            with self.subTest(run_id=run_id):
                requests = []

                def worker(request):
                    requests.append(request)
                    if len(requests) == 1:
                        return complete(request, session_id=session_id)
                    return complete(request)

                engine = WorktreeOccEngine(worker)
                self.init(engine, "timeout", run_id=run_id)
                with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt):
                    with self.assertRaises(KeyboardInterrupt):
                        engine.run_slice(self.repo, run_id, "timeout")
                # Corrupt the round binding after export. Recovery must audit the immutable OID.
                state = self.repo_state
                ledger = state.run(run_id)
                ledger["slices"]["timeout"]["rounds"][0]["candidate_round_id"] = "r99"
                state.save_run(ledger)
                if session_id is None:
                    # A completed receipt can enter audit recovery through reverify without a session.
                    with self.assertRaises(BbxError) as caught:
                        engine.reverify_slice(self.repo, run_id, "timeout")
                    self.assertEqual(caught.exception.code, "NO_COMPLETED_CANDIDATE")

                def assert_denied():
                    with self.assertRaises(BbxError) as denied:
                        engine.run_slice(self.repo, run_id, "timeout", continue_turn=True, expect_round=1)
                    self.assertEqual((denied.exception.phase, denied.exception.code), ("audit", "GIT_FENCE_DENY"))
                    self.assertFalse(denied.exception.to_payload()["fence_ok"])
                    self.assertEqual(len(requests), 1)

                for _ in range(2):
                    assert_denied()
                first, = engine.status(self.repo, run_id)["run"]["slices"]["timeout"]["rounds"]
                self.assertEqual(first["state"], "finished")
                self.assertEqual(first["recovery_error"]["code"], "GIT_FENCE_DENY")

                engine.recast_slice(self.repo, run_id, "timeout")
                rebuilt = engine.run_slice(self.repo, run_id, "timeout", expect_round=1, auto_stage=True)
                self.assertTrue(rebuilt["ok"], rebuilt)
                self.assertEqual(len(requests), 2)
                self.assertIsNone(requests[1].session_id)
                prompt = parsed_prompt(requests[1])
                self.assertEqual((prompt["round_id"], prompt["expected_head_sha"]), ("r2", self.base))
                self.assertEqual(prompt["findings"], "")
                old, new = engine.status(self.repo, run_id)["run"]["slices"]["timeout"]["rounds"]
                self.assertEqual(old, first)
                self.assertEqual(rebuilt["staged_oid"], new["head_sha"])


class OccWorkRetryExam(OccTestBase):
    def test_retry_continues_latest_salvaged_session_and_lands(self):
        requests = []

        def worker(request):
            requests.append(request)
            if parsed_prompt(request)["round_id"] == "r1":
                return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                                  can_retry_salvage=True, summary="Draft saved")
            return complete(request)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "timeout", run_id="retry-timeout")
        first = engine.run_slice(self.repo, "retry-timeout", "timeout")
        self.assertFalse(first["ok"], first)
        result = engine.run_slice(self.repo, "retry-timeout", "timeout", continue_turn=True,
                                  expect_round=1, auto_stage=True)
        self.assertTrue(result["ok"], result)
        engine.land_batch(self.repo, "retry-timeout")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "timeout-session")
        resumed = parsed_prompt(requests[1])
        self.assertEqual(resumed["expected_head_sha"], first["head_sha"])
        self.assertEqual(result["session_id"], "timeout-session")
        self.assertNotEqual(result["staged_oid"], first["head_sha"])
        self.assertEqual(json.loads(resumed["findings"]), {
            "worker_state": None, "summary": "Draft saved",
            "round_id": "r1", "reason": "turn_timeout", "head_sha": first["head_sha"],
        })
        self.assertEqual((Path(run["child_wt"]) / "src/timeout.txt").read_text(), "timeout\n")

    def test_idle_continuation_returns_timeout(self):
        requests = []

        def worker(request):
            requests.append(request)
            return TurnResult(False, 124, reason="turn_timeout", session_id="timeout-session",
                              can_retry_salvage=True)

        engine = WorktreeOccEngine(worker)
        self.init(engine, "timeout")
        first = engine.run_slice(self.repo, "batch", "timeout")
        self.assertEqual(first["delta_commits"], [])
        row = engine.run_slice(self.repo, "batch", "timeout", continue_turn=True, expect_round=1, max_attempts=2)
        self.assertFalse(row["ok"], row)
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[1].session_id, "timeout-session")
        self.assertEqual(row["reason"], "turn_timeout")
        self.assertEqual(row["head_sha"], first["head_sha"])
        self.assertEqual(row["delta_commits"], [])
        self.assertNotIn("auto_healed", row)

    def check_retry_reuses_staged_slices(self, interruption):
        calls = []
        retry = False

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            calls.append(sid)
            if sid == "later":
                if not retry:
                    return TurnResult(False, 75, reason="TURN_INTERRUPTED")
                state = engine.status(self.repo, "retry")["run"]
                self.assertIsNone(state["pending_f3_landing"])
                if interruption != "dirty":
                    self.assertEqual(state["partial_landed"]["slice_heads"]["ready"], first_oid)
            return complete(request, assumptions=(sid,))

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later", run_id="retry")
        child = Path(run["child_wt"])
        ready = self.run_and_stage(engine, "ready", run_id="retry")
        failed = engine.run_slice(self.repo, "retry", "later", auto_stage=True)
        self.assertEqual(failed["reason"], "TURN_INTERRUPTED")
        if interruption == "dirty":
            (child / "base.txt").write_text("local edit\n")
            (child / "src/ready.txt").write_text("untracked work\n")
            with self.assertRaises(BbxError) as caught:
                engine.land_batch(self.repo, "retry", handoff=True)
            self.assertEqual(caught.exception.code, "DIRTY_WORKTREE")
            self.assertEqual(_git.head(child), self.base)
            self.assertEqual((child / "base.txt").read_text(), "local edit\n")
            self.assertEqual((child / "src/ready.txt").read_text(), "untracked work\n")
            command(child, "restore", "base.txt")
            (child / "src/ready.txt").unlink()
        elif interruption == "crash":
            with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
                engine.land_batch(self.repo, "retry", handoff=True)
            journal = engine.status(self.repo, "retry")["run"]
            self.assertIsNone(journal["pending_landing"])
            pending = journal["pending_f3_landing"]
            self.assertTrue(pending["partial"])
            self.assertEqual(_git.head(child), self.base)
            self.assertEqual((child / "src/ready.txt").read_text(), "ready\n")
        if interruption != "dirty":
            partial = engine.land_batch(self.repo, "retry", handoff=True)
            self.assertTrue(partial["partial"])
            self.assertEqual(partial["pending_slices"], ["later"])
            self.assertEqual(_git.head(child), partial["landed_oid"])

        first_oid = engine.status(self.repo, "retry")["run"]["slices"]["ready"]["staged_oid"]
        self.assertIsNotNone(first_oid)
        self.assertEqual(_git.ref_oid(self.repo, _git.staged_ref("retry", "ready")), first_oid)
        retry = True
        later = engine.run_slice(self.repo, "retry", "later", expect_round=1, auto_stage=True)
        self.assertTrue(later["staged"], later)
        result = engine.land_batch(self.repo, "retry", handoff=True)
        self.assertEqual(_git.head(child), result["landed_oid"])
        self.assertEqual(calls, ["ready", "later", "later"])
        self.assertEqual([entry["source_oid"] for entry in result["commit_map"]], [first_oid, later["staged_oid"]])
        self.assertEqual(result["slice_heads"]["later"], result["landed_oid"])
        self.assertEqual([*ready["turn"]["assumptions"], *later["turn"]["assumptions"]], ["ready", "later"])

    def test_retry_reuses_staged_slices(self):
        self.check_retry_reuses_staged_slices(None)

    def test_handoff_preserves_dirty_child_and_retries_staged_landing(self):
        self.check_retry_reuses_staged_slices("dirty")

    def test_handoff_recovers_pending_partial_landing_before_dispatching_remaining_slice(self):
        self.check_retry_reuses_staged_slices("crash")


if __name__ == "__main__":
    unittest.main()
