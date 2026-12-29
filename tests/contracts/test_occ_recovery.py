"""Worktree OCC contracts for dirty worktrees and retry."""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _rounds
from contracts.ports.runner_contract import StopConfirmation, TurnResult
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import TURN_TIMEOUT_EXIT_CODE, BbxError


class CampRecoveryTests(LeaseKernelBase):
    def test_released_launch_failure_allows_spec_recovery_on_both_sides_of_handoff(self):
        for handed_off in (False, True):
            with self.subTest(handed_off=handed_off):
                sid = "after" if handed_off else "before"
                receipt = self.submit(sid, spec(sid))
                if handed_off:
                    self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
                self.engine.handoff_camp(self.repo, receipt, failure="JOB_HOST_START_FAILED")
                failed = self.repo_state.run(receipt.run_id)
                item = failed["slices"][sid]
                self.assertTrue(item["host_released"])
                self.assertEqual((item["rounds"], item["attempts_used"]), ([], 0))
                self.assertEqual((item["lease"]["state"], item["lease"]["detail"]),
                                 ("ESCALATED", "JOB_HOST_START_FAILED"))
                result = self.engine.update_spec(self.repo, receipt.run_id, sid, patch={"intent": "Retry manually"})
                self.assertEqual((result["spec_version"], result["spec"]["intent"]), (2, "Retry manually"))
                recovered = self.repo_state.run(receipt.run_id)
                self.assertEqual(recovered["request"], failed["request"])
                current = recovered["slices"][sid]
                self.assertEqual(current["recovery"], item["lease"])
                self.assertNotIn("reservation", current)
                self.assertNotIn("lease", current)
                self.assertEqual((current["rounds"], current["attempts_used"]), ([], 0))

    def test_active_reservation_only_allows_scope_edits_before_handoff(self):
        receipt = self.submit("reserved", spec("one"))
        args = self.repo, receipt.run_id, "one"
        self.check_error("LEASE_REQUIRED", self.engine.update_spec, *args, patch={"intent": "Take over"})
        scope = {"allowed": ["src/other.txt"]}
        self.engine.update_spec(*args, patch={"scope": scope})
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual(lease.write_scope, ("src/other.txt",))
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        before = self.repo_state.run(receipt.run_id)
        for change in ({"intent": "Take over"}, {"scope": {"allowed": ["src/one.txt"]}}):
            with self.subTest(change=change):
                self.check_error("LEASE_REQUIRED", self.engine.update_spec, *args, patch=change)
                self.assertEqual(self.repo_state.run(receipt.run_id), before)


class OccRecoveryExam(OccTestBase):
    def interrupted_legacy_import(self, *, replacement=False, pinned=True):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        state = self.repo_state
        run = state.run("batch")
        run["slices"]["one"].update(workspace_generation=1, workspace_timing={}, generation=2)
        state.save_run(run)
        args = self.repo, "batch", "one"
        if replacement:
            engine.run_slice(*args)
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(*args)
        run = state.run("batch")
        item = run["slices"]["one"]
        draft = Path(item["wt_real"]) / "draft"
        draft.parent.mkdir(parents=True)
        draft.write_bytes(b"uncommitted work")

        # Stable exports omit the format line and null manifest fields.
        head = self.base
        for row in item["rounds"]:
            raw = _git.output(self.repo, "cat-file", "commit", row["pinned_oid"])
            oid = _git.line(self.repo, "hash-object", "-w", "-t", "commit", "--stdin",
                            input=raw.replace(b"Format: f3-pure-git\n", b""))
            del row["dynamic_read_pins"], row["candidate_delta"], row["context_attempt_states"]
            del row["turn"]["deliverables"][0]["from_path"]
            row.update(pinned_oid=oid, expected_head_sha=head)
            if row["state"] == "finished":
                row.update(full_commits=[oid], delta_commits=[oid])
                head = oid
            row["head_sha"] = head
        item["head_sha"] = head
        if not pinned:
            del row["pinned_oid"], row["candidate_round_id"]
        ref = _git.imported_ref("batch", "one")
        _git.publish_ref(self.repo, ref, oid)
        state.save_run(run)
        return engine, args, item, ref, oid, draft

    def check_first_dispatch_after_reset(self, engine, args, run, ref, oid, draft):
        item = run["slices"]["one"]
        self.repo_state.save_run(run)
        self.assertEqual(_git.ref_oid(self.repo, ref), oid)
        result = engine.run_slice(*args, expect_round=len(item["rounds"]), auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["expected_head_sha"], item["base_sha"])
        self.assertNotEqual(result["staged_oid"], oid)
        self.assertEqual(_git.ref_oid(self.repo, ref), result["staged_oid"])
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["retired_imports"], [oid])
        self.assertEqual(after["rounds"][:-1], item["rounds"])
        self.assertEqual(after["attempts_used"], item["attempts_used"] + 1)
        self.assertEqual(after["generation"], item["generation"])
        self.assertEqual(after["retired_workspace"], dict(generation=item["workspace_generation"],
                                                         base_sha=item["base_sha"], head_sha=item["head_sha"]))
        for key in ("rebases", "recasts"):
            self.assertEqual(after.get(key), item.get(key))
        self.assertEqual(draft.read_bytes(), b"uncommitted work")

    def test_first_dispatch_after_legacy_rebase_and_worker_timeout(self):
        engine, args, _, ref, _, draft = self.interrupted_legacy_import(replacement=True, pinned=False)
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        # The interrupted replacement has a manifest but the ref still names the first export.
        oid = item["head_sha"]
        _git.publish_ref(self.repo, ref, oid)
        item["rounds"][-1].update(state="finished", reason="SLICE_REBASED")
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
        target = _git.head(run["child_wt"])
        journal = dict(old_base_sha=self.base, old_head_sha=oid, target_tip=target, patch_exported=True,
                       session_id=item["session_id"], archive=str(draft.parent.parent / ".recast-one-g2"))
        item.update(generation=3, workspace_generation=3, base_sha=target, head_sha=target, rebases=[journal])
        # A stable timeout can pass the draft fence without publishing any candidate.
        turn = _rounds._turn_data(TurnResult(False, TURN_TIMEOUT_EXIT_CODE, reason="turn_timeout"))
        item["rounds"].append(dict(round_id="r3", state="finished", ended_at="stopped", generation=3,
                                   spec=item["spec"], spec_version=item["spec_version"], dispatch_kind="worker",
                                   head_sha=target, expected_head_sha=target, base_sha=target, fence_ok=True,
                                   ok=False, staged=False, turn=turn, reason=turn["reason"], delta_commits=[]))
        item["attempts_used"] += 1
        for record, change in ((journal, dict(old_head_sha=self.base)), (journal, dict(target_tip=self.base)),
                               (item["rounds"][-1], dict(pinned_oid=target, candidate_round_id="r3"))):
            with self.subTest(change=change), patch.dict(record, change):
                self.repo_state.save_run(run)
                with self.assertRaises(BbxError):
                    engine.run_slice(*args)
                self.assertEqual(self.repo_state.run("batch"), run)
                self.assertEqual(_git.ref_oid(self.repo, ref), oid)
        self.check_first_dispatch_after_reset(engine, args, run, ref, oid, draft)

    def test_first_dispatch_after_legacy_recast_during_verification(self):
        engine, args, _, ref, oid, draft = self.interrupted_legacy_import(replacement=True)
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        item["rounds"][-1].update(state="finished", reason="SLICE_RECAST")
        journal = dict(previous_head_sha=item["head_sha"], previous_head_source="ledger")
        item.update(generation=3, workspace_generation=3, head_sha=self.base, session_id=None,
                    recast_after_round_id="r2", recasts=[journal])
        self.check_first_dispatch_after_reset(engine, args, run, ref, oid, draft)

    def test_interrupted_recovery_retires_physical_binding_before_next_authorization(self):
        engine, args, item, ref, oid, draft = self.interrupted_legacy_import()
        with patch.object(engine._rounds, "_authorize", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(*args, continue_turn=True, fresh_session=True)
        recovered = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(recovered["rounds"][0]["state"], "finished")
        self.assertIsNone(recovered["workspace_generation"])
        binding = dict(generation=1, base_sha=item["base_sha"], head_sha=item["head_sha"])
        self.assertEqual(recovered["retired_workspace"], binding)
        self.assertEqual(recovered["retired_imports"], [oid])
        self.assertEqual(_git.ref_oid(self.repo, ref), oid)
        self.assertTrue(engine.run_slice(*args, continue_turn=True, fresh_session=True)["ok"])
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertIsNone(after["workspace_generation"])
        self.assertEqual(after["retired_workspace"], binding)
        self.assertEqual(draft.read_bytes(), b"uncommitted work")

    def check_legacy_retry(self, *, replacement, pinned, recast):
        engine, args, before, ref, oid, draft = self.interrupted_legacy_import(replacement=replacement, pinned=pinned)
        failure = TurnResult(False, 75, reason="TURN_INTERRUPTED", metrics={"turn_started": True})
        with patch.object(engine._rounds, "worker_turn", return_value=failure):
            failed = engine.run_slice(*args, continue_turn=True, fresh_session=True)
        self.assertEqual(failed["reason"], failure.reason)
        self.assertNotIn("pinned_oid", failed)
        item = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(item["retired_imports"], [oid])
        self.assertEqual(_git.ref_oid(self.repo, ref), before["head_sha"] if replacement else oid)
        self.assertEqual(item["rounds"][:-2], before["rounds"][:-1])
        self.assertEqual(item["rounds"][-2]["turn"], before["rounds"][-1]["turn"])
        self.assertEqual(item["rounds"][-2]["reason"], "ROUND_INTERRUPTED")
        self.assertEqual("pinned_oid" in item["rounds"][-2], pinned)
        self.assertEqual(item["attempts_used"], before["attempts_used"] + 1)
        if recast:
            engine.recast_slice(*args)
            reset = self.repo_state.run("batch")["slices"]["one"]
            self.assertEqual(reset["rounds"], item["rounds"])
            self.assertEqual(reset["attempts_used"], item["attempts_used"])
        result = engine.run_slice(*args, expect_round=len(item["rounds"]), auto_stage=True)
        self.assertTrue(result["staged"], result)
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"][:-1], item["rounds"])
        self.assertEqual(after["attempts_used"], item["attempts_used"] + 1)
        self.assertEqual(after["retired_imports"], [oid])
        self.assertEqual(after["retired_workspace"], item["retired_workspace"])
        self.assertEqual(draft.read_bytes(), b"uncommitted work")

    def test_failed_first_dispatch_after_legacy_replacement_can_retry(self):
        self.check_legacy_retry(replacement=True, pinned=True, recast=False)

    def test_failed_first_dispatch_after_unpinned_legacy_import_can_recast(self):
        self.check_legacy_retry(replacement=False, pinned=False, recast=True)

    def test_recast_repairs_a_legacy_import_left_before_a_failed_dispatch(self):
        engine, args, before, ref, oid, draft = self.interrupted_legacy_import(replacement=True)
        with patch.object(engine._rounds, "worker_turn", return_value=TurnResult(False, 75)):
            engine.run_slice(*args, continue_turn=True, fresh_session=True)
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        # Reproduce a mixed history saved without an import retirement record.
        del item["retired_imports"]
        _git.publish_ref(self.repo, ref, oid)
        self.repo_state.save_run(run)
        reset = engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_imported_oid"], oid)
        self.assertEqual(reset["previous_head_sha"], before["head_sha"])
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"], item["rounds"])
        self.assertEqual(after["attempts_used"], item["attempts_used"])
        self.assertEqual(draft.read_bytes(), b"uncommitted work")

    def test_unpinned_legacy_import_requires_matching_origin_and_manifest(self):
        engine, args, before, ref, oid, draft = self.interrupted_legacy_import(pinned=False)
        raw = _git.output(self.repo, "cat-file", "commit", oid)
        for commit in (raw.replace(b"BBX-Round: r1", b"BBX-Round: r2"),
                       raw.replace(b"\n\nBBX-Run:", b"\nFormat: f3-pure-git\n\nBBX-Run:")):
            foreign = _git.line(self.repo, "hash-object", "-w", "-t", "commit", "--stdin", input=commit)
            _git.publish_ref(self.repo, ref, foreign)
            with self.assertRaises(BbxError) as denied:
                engine.run_slice(*args, continue_turn=True, fresh_session=True)
            self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
            self.assertEqual(self.repo_state.run("batch")["slices"]["one"], before)
            self.assertEqual(_git.ref_oid(self.repo, ref), foreign)
        _git.publish_ref(self.repo, ref, oid)
        run = self.repo_state.run("batch")
        row, = run["slices"]["one"]["rounds"]
        row["turn"]["deliverables"][0]["path"] = "src/other"
        self.repo_state.save_run(run)
        with self.assertRaises(BbxError) as denied:
            engine.recast_slice(*args)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertEqual(self.repo_state.run("batch"), run)
        self.assertEqual(_git.ref_oid(self.repo, ref), oid)
        self.assertEqual(draft.read_bytes(), b"uncommitted work")

    def test_inline_spec_reset_accounts_for_interrupted_legacy_import(self):
        engine, args, before, ref, oid, draft = self.interrupted_legacy_import()
        engine.update_spec(*args, patch={"edits": [dict(op="create", path="src/one.txt", new="rebuilt")]})
        item = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(item["recasts"][-1]["abandoned_imported_oid"], oid)
        self.assertEqual(item["attempts_used"], before["attempts_used"])
        self.assertEqual(_git.ref_oid(self.repo, ref), oid)
        self.assertTrue(engine.run_slice(*args)["ok"])
        self.assertEqual(draft.read_bytes(), b"uncommitted work")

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
