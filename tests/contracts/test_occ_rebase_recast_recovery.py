"""Worktree OCC contracts for rebase, recast and join recovery."""

from pathlib import Path
from time import time
import unittest
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _rounds, _verify
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_rebase_base import OccRebaseBase
from tests.contracts._occ_test_base import (
    DEFAULT_VERIFY_CMD, command, commit_paths, complete, interrupt_at_staged_ref, parsed_prompt,
)
from vocab import BbxError


class OccRebaseExam(OccRebaseBase):
    def test_recast_withdraws_publishable_stage_without_replay(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "one")
        staged = self.run_and_stage(engine, "one")
        before = self.repo_state.run("batch")["slices"]["one"]
        with self.verifier(side_effect=AssertionError("unexpected verification")):
            reset = engine.recast_slice(self.repo, "batch", "one", reason="Replace approach")
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, staged["staged_ref"]))
        after = self.repo_state.run("batch")["slices"]["one"]
        for field in ("rounds", "attempts_used"):
            self.assertEqual(after[field], before[field])
        self.assertEqual(after["head_sha"], self.base)
        self.assertEqual(after["generation"], before["generation"] + 1)

    def test_failed_shared_command_runs_once_per_landing(self):
        check = "! grep -qx second src/shared"
        engine, run, staged = self.shared_handoff(first_command=check)
        target = _git.head(run["child_wt"])
        for handoff in (False, True):
            with self.subTest(handoff=handoff), self.verifier(return_value=1) as verify:
                if handoff:
                    isolated = engine.land_batch(self.repo, "batch", handoff=True)
                    self.assertFalse(isolated["advanced"])
                    self.assertEqual(isolated["conflict_diagnostics"]["second"]["verify"]["command"], check)
                else:
                    with self.assertRaises(BbxError) as failed:
                        engine.land_batch(self.repo, "batch")
                    self.assertEqual(failed.exception.code, "SHARED_MERGE_VERIFY_FAILED")
                self.assertCountEqual([call.args[2] for call in verify.call_args_list], [check, DEFAULT_VERIFY_CMD])
            self.assertEqual(_git.head(run["child_wt"]), target)
            self.assertEqual(_git.ref_oid(self.repo, staged["staged_ref"]), staged["staged_oid"])

    def test_landed_command_failure_spares_independent_rebased_candidate(self):
        check = "! grep -qx second src/shared"
        engine, run, _ = self.shared_handoff("third", first_command=check)
        child = Path(run["child_wt"])
        self.run_and_stage(engine, "third")
        third = engine.run_slice(self.repo, "batch", "third", rebase_target=True, auto_stage=True)
        self.assertTrue(third["staged"], third)
        self.assertEqual(third["base_sha"], _git.head(child))
        with self.verifier(return_value=1) as verify, self.assertRaises(BbxError) as failed:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(failed.exception.code, "SHARED_MERGE_VERIFY_FAILED")
        self.assertCountEqual([call.args[2] for call in verify.call_args_list], [check, DEFAULT_VERIFY_CMD])
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(landed["conflicted_slices"], ["second"])
        self.assertEqual(landed["slice_heads"]["third"], third["staged_oid"])
        self.assertEqual((child / "src/third.txt").read_text(), "third\n")
        self.assertNotIn("second", (child / "src/shared").read_text())

    def test_finished_import_failure_recovers_last_paid_resolution(self):
        engine, child, first, worker = self.mixed_conflict()
        args = self.repo, "batch", "one"
        ref = _git.imported_ref("batch", "one")
        with patch.object(_git, "publish_ref", side_effect=BbxError("git", "GIT_FAILED", "locked")) as publish:
            failed = engine.run_slice(*args, rebase_target=True, auto_stage=True)
        self.assertEqual((failed["state"], failed["reason"]), ("finished", "GIT_FAILED"))
        publish.assert_called_once_with(self.repo, ref, failed["pinned_oid"])
        self.assertEqual(_git.ref_oid(self.repo, ref), first["staged_oid"])
        self.assertTrue(failed["dynamic_read_pins"])
        recovered = WorktreeOccEngine(self.unexpected_worker)
        state = self.repo_state
        snapshot = state.run("batch")
        row = snapshot["slices"]["one"]["rounds"][-1]
        for changes, code in ((dict(generation=3), "CANDIDATE_MISMATCH"),
                              (dict(base_sha=self.base), "CANDIDATE_MISMATCH"),
                              (dict(spec_version=0), "CANDIDATE_MISMATCH"),
                              (dict(candidate_round_id="r1"), "CANDIDATE_MISMATCH"),
                              (dict(candidate_delta={}), "GIT_FENCE_DENY")):
            with self.subTest(changes=changes), patch.dict(row, changes):
                state.save_run(snapshot)
                with self.assertRaises(BbxError) as denied:
                    recovered.run_slice(*args, rebase_target=True)
                self.assertEqual(denied.exception.code, code)
                self.assertEqual(_git.ref_oid(self.repo, ref), first["staged_oid"])
        state.save_run(snapshot)
        result = recovered.run_slice(*args, continue_turn=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["dynamic_read_pins"], failed["dynamic_read_pins"])
        item = state.run("batch")["slices"]["one"]
        self.assertEqual(item["attempts_used"], 2)
        self.assertTrue(item["rounds"][1]["fence_ok"])
        self.assertEqual(worker.call_count, 2)
        recovered.land_batch(self.repo, "batch")
        self.assertEqual((child / "base.txt").read_text(), "both")
        self.assertEqual((child / "src/clean").read_text(), "keep")
        recovered.settle_context_leases(self.unexpected_worker)

    def test_rebase_recovers_persisted_mixed_resolution_without_redispatch(self):
        engine, child, _, resolved = self.interrupted_mixed_resolution()
        result = engine.run_slice(self.repo, "batch", "one", continue_turn=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(result["dynamic_read_pins"], resolved["dynamic_read_pins"])
        self.assertEqual(self.repo_state.run("batch")["slices"]["one"]["attempts_used"], 2)
        engine.land_batch(self.repo, "batch")
        self.assertEqual((child / "base.txt").read_text(), "both")
        self.assertEqual((child / "src/clean").read_text(), "keep")
        engine.settle_context_leases(self.unexpected_worker)

    def test_recast_checks_imported_export_across_repeated_interruptions(self):
        engine, child, first, resolved = self.interrupted_mixed_resolution()
        state = self.repo_state
        run = state.run("batch")
        original = run["slices"]["one"]["rounds"][1]
        for changes in (dict(generation=3), dict(base_sha=self.base), dict(candidate_round_id="r1"),
                        dict(spec_version=0), dict(spec=dict(original["spec"], intent="different"))):
            with self.subTest(changes=changes), patch.dict(original, changes):
                state.save_run(run)
                with self.assertRaises(BbxError) as denied:
                    engine.recast_slice(self.repo, "batch", "one")
                self.assertEqual(denied.exception.code, "STAGED_CHAIN_MISMATCH")
                self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), first["staged_oid"])
        state.save_run(run)
        reset = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(reset["abandoned_rebase"]["target_tip"], _git.head(child))
        self.assertEqual(reset["abandoned_imported_oid"], resolved["pinned_oid"])
        self.assertEqual(reset["old_staged_oid"], first["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), resolved["pinned_oid"])
        self.assertEqual(state.run("batch")["slices"]["one"]["attempts_used"], 2)
        engine.settle_context_leases(self.unexpected_worker)

    def test_stable_recast_advances_generation_without_authorizing_reuse(self):
        worker = Mock(side_effect=self.edit_worker)
        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "one")
        args = self.repo, "batch", "one"
        first = engine.run_slice(*args)
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
        with patch.object(_verify, "verify", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(*args, rebase_target=True)
        state = self.repo_state
        snapshot = state.run("batch")
        item = snapshot["slices"]["one"]
        exported = item["rounds"][-1]
        pending = item["pending_f3_rebase"]
        # The stable writer closes the round and resets HEAD, preserving the unknown journal.
        exported.update(state="finished", ok=False, reason="SLICE_RECAST")
        item.update(generation=item["generation"] + 1, head_sha=item["base_sha"], session_id=None,
                    recast_after_round_id=exported["round_id"],
                    recasts=[dict(previous_head_sha=first["pinned_oid"], previous_head_source="ledger")])
        state.save_run(snapshot)
        with self.assertRaises(BbxError) as stale:
            engine.run_slice(*args, rebase_target=True)
        self.assertEqual(stale.exception.code, "REBASE_INTERRUPTED")
        for record, change, code in (
                (item["recasts"][0], dict(previous_head_sha=self.base), "REBASE_INTERRUPTED"),
                (exported, dict(candidate_delta={}), "GIT_FENCE_DENY")):
            with patch.dict(record, change):
                state.save_run(snapshot)
                with self.assertRaises(BbxError) as denied:
                    engine.recast_slice(*args)
                self.assertEqual(denied.exception.code, code)
                self.assertEqual(state.run("batch"), snapshot)
        state.save_run(snapshot)
        reset = engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_rebase"], pending)
        self.assertEqual(reset["abandoned_imported_oid"], exported["pinned_oid"])
        after = state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"], item["rounds"])
        self.assertEqual(after["attempts_used"], 1)
        worker.assert_called_once()

    def test_unready_escalation_requires_release_and_fence(self):
        fence = Mock()
        engine = WorktreeOccEngine(self.edit_worker, git_fence=fence)
        spec = dict(slice_id="one", intent="Edit", verify_cmd="test -f base.txt", scope={"allowed": ["src/**"]})
        receipt = engine.submit(self.repo, branch="delivery", request_id="retry", slices=[spec])
        engine.handoff_camp(self.repo, receipt, failure="JOB_HOST_START_FAILED")
        state = self.repo_state
        run = state.run(receipt.run_id)
        item = run["slices"]["one"]
        item.update(ready=False, host_released=False)
        state.save_run(run)
        fence.reset_mock()
        with self.assertRaises(BbxError):
            engine.run_slice(self.repo, receipt.run_id, "one")
        item["host_released"] = True
        state.save_run(run)
        fence.reset_mock()
        row = engine.run_slice(self.repo, receipt.run_id, "one", auto_stage=True)
        self.assertTrue(row["staged"], row)
        fence.assert_called_once_with(self.repo / ".git")
        self.assertFalse(Path(item["wt_real"]).exists())
        self.assertEqual(state.run(receipt.run_id)["request"], run["request"])

    def test_reverify_and_recast_keep_committed_progress(self):
        turns = []

        def worker(request):
            turns.append(parsed_prompt(request)["base_sha"])
            return complete(request)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "retry")
        with self.verifier(return_value=3):
            bad = engine.run_slice(self.repo, "batch", "retry")
        self.assertEqual(bad["reason"], "VERIFY_NONZERO_EXIT", bad)
        spec = engine.update_spec(self.repo, "batch", "retry", patch={"intent": "Retry the check"})
        self.assertEqual(spec["spec_version"], 2)
        cast = engine.recast_slice(self.repo, "batch", "retry", reason="Restart")
        self.assertEqual(cast["previous_head_source"], "imported_ref")
        self.assertEqual(cast["previous_head_sha"], bad["pinned_oid"])
        self.assertNotIn("damaged_reason", cast)
        self.assertIsNone(cast["archive"])
        self.assertFalse(Path(run["slices"]["retry"]["wt_real"]).exists())
        with self.verifier(return_value=3):
            retried = engine.run_slice(self.repo, "batch", "retry", expect_round=1)
        with self.verifier(side_effect=self.verify_output):
            verified = engine.reverify_slice(self.repo, "batch", "retry", expect_round=2, auto_stage=True)
        self.assertTrue(verified["staged"], verified)
        self.assertEqual(verified["staged_oid"], retried["pinned_oid"])
        self.assertEqual(len(turns), 2)

    def test_rebase_target_replays_loose_and_packed_objects_without_dispatch(self):
        state = self.repo_state
        for mode, file_count in (("loose", 1), ("pack", 120)):
            with self.subTest(mode=mode):
                worker = Mock(side_effect=lambda request: complete(request, "src/original.txt"))
                engine = WorktreeOccEngine(worker)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{mode}", goal="Recover target rebase", run_id=mode,
                    slices=[{"slice_id": "one", "intent": "Change the slice", "verify_cmd": "test -f base.txt",
                             "scope": {"allowed": ["src/**"]}}],
                )["run"]
                first = self.run_and_stage(engine, "one", run_id=mode)
                wt = Path(run["slices"]["one"]["wt_real"])
                child = Path(run["child_wt"])
                for index in range(file_count):
                    (child / f"target-{index}").write_text(f"Target content {index}\n")
                commit_paths(child, "Advance the target", ".")
                target = _git.head(child)
                if mode == "pack":
                    command(self.repo, "repack", "-ad")
                with interrupt_at_staged_ref(first["staged_ref"]), self.assertRaises(KeyboardInterrupt):
                    engine.run_slice(self.repo, mode, "one", rebase_target=True, auto_stage=True)
                recovered = engine.reverify_slice(self.repo, mode, "one", auto_stage=True, expect_round=2)
                self.assertTrue(recovered["resumed_pending_stage"])
                self.assertTrue(recovered["staged"], recovered)
                worker.assert_called_once()
                self.assertFalse(wt.exists())
                self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), recovered["staged_oid"])
                self.assertEqual(_git.line(self.repo, "rev-parse", recovered["staged_oid"] + "^"), target)
                item = state.run(mode)["slices"]["one"]
                self.assertEqual((item["generation"], item["attempts_used"]), (2, 1))
                self.assertEqual([row["base_sha"] for row in item["rounds"]], [self.base, target])
                self.assertEqual(len(recovered["full_commits"]), 1)
                landed = engine.land_batch(self.repo, mode)
                self.assertEqual(_git.head(child), landed["landed_oid"])
                self.assertEqual((child / "src/original.txt").read_text(), "one\n")
                self.assertTrue((child / f"target-{file_count - 1}").is_file())

    def test_recast_uses_ledger_head_after_reset(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "damaged")
        wt = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        imported = _git.imported_ref("batch", "damaged")
        self.assertEqual(_git.ref_oid(self.repo, imported), completed["head_sha"])

        self.assertFalse(wt.exists())
        rebuilt = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertIsNone(rebuilt["archive"])
        self.assertEqual(rebuilt["previous_head_source"], "imported_ref")
        self.assertEqual(rebuilt["previous_head_sha"], completed["head_sha"])
        self.assertEqual(rebuilt["head_sha"], self.base)
        self.assertEqual(_git.ref_oid(self.repo, imported), completed["head_sha"])
        self.assertFalse(wt.exists())
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertEqual(recovered["head_sha"], self.base)
        self.assertFalse(wt.exists())
        self.assertTrue(engine.run_slice(self.repo, "batch", "damaged")["ok"])

    def test_recast_rejects_a_worktree_path_mismatched_in_the_ledger(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        self.init(engine, "alpha", "beta")
        state = self.repo_state
        run = state.run("batch")
        other = run["slices"]["beta"]["wt_real"]
        run["slices"]["alpha"]["wt_real"] = other
        state.save_run(run)
        with self.assertRaises(BbxError) as caught:
            engine.recast_slice(self.repo, "batch", "alpha")
        self.assertEqual(caught.exception.code, "WORKER_PATH_DENY")
        self.assertFalse(Path(other).exists())
        self.assertIsNone(state.run("batch")["slices"]["alpha"]["pending_recast"])


class JoinRecoveryExam(LeaseKernelBase):
    def interrupted_rebase_with_stable_reverify(self, rid):
        command(self.child, "commit", "--allow-empty", "-m", "Advance")
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, rid, "one", rebase_target=True)
        run = self.repo_state.run(rid)
        item = run["slices"]["one"]
        source, replay = item["rounds"]
        head = item["head_sha"]
        # Stable recovery closes the interrupted export, then audits the pre-rebase HEAD.
        denied = BbxError("audit", "GIT_FENCE_DENY").to_payload()
        replay.update(state="finished", ended_at="stopped", reason="ROUND_INTERRUPTED", recovery_error=denied)
        item["generation"] += 1
        failed = dict(round_id="r3", dispatch_kind="reverify", generation=item["generation"], lease_id="verify",
                      spec=item["spec"], spec_version=item["spec_version"], state="finished", ended_at="stopped",
                      turn=_rounds._turn_data(TurnResult(True, 0, worker_state="completed")),
                      ok=False, staged=False, fence_ok=False, delta_commits=[],
                      reason="GIT_FENCE_DENY", failure=denied, base_sha=item["base_sha"], expected_head_sha=head,
                      head_sha=head, pinned_oid=head, candidate_round_id=source["round_id"])
        item["rounds"].append(failed)
        return run

    def test_recast_checks_unstarted_ticket_separately_from_narrower_manual_round(self):
        receipt = self.submit("recover", spec("one", "src/**"))
        self.engine.handoff_camp(self.repo, receipt, failure="JOB_HOST_START_FAILED")
        args = self.repo, receipt.run_id, "one"
        self.engine.recast_slice(*args)
        self.engine.update_spec(*args, patch={"scope": spec("one")["scope"]})
        self.assertTrue(self.engine.run_slice(*args)["ok"])
        run = self.interrupted_rebase_with_stable_reverify(receipt.run_id)
        item = run["slices"]["one"]
        recovery = item["recovery"]
        self.assertEqual(recovery["write_scope"], ["src/**"])
        self.assertGreater(item["rounds"][0]["generation"], recovery["generation"])
        binding = run["request"]["receipt"]["tickets"][0]["binding"]
        state = self.repo_state
        for record, changes in (
                (recovery, dict(write_scope=[])), (recovery, dict(write_scope=["../invalid"])),
                (recovery, dict(write_scope="src/**")), (recovery, dict(lease_id="other")),
                (binding, dict(attempt_id="other")), (recovery, dict(pool_instance_id="pool")),
                (recovery, dict(thread_id="thread")), (recovery, dict(turn_id="turn")),
                (recovery, dict(candidate_oid=item["head_sha"])), (recovery, dict(manifest_sha256="digest"))):
            with self.subTest(changes=changes), patch.dict(record, changes):
                state.save_run(run)
                with self.assertRaises(BbxError):
                    self.engine.recast_slice(*args)
                self.assertEqual(state.run(receipt.run_id), run)
        state.save_run(run)
        self.check_error("REBASE_INTERRUPTED", self.engine.run_slice, *args, rebase_target=True)
        reset = self.engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_imported_oid"], item["rounds"][1]["pinned_oid"])
        after = state.run(receipt.run_id)["slices"]["one"]
        for key in ("rounds", "recovery", "attempts_used"):
            self.assertEqual(after[key], item[key])

    def test_recast_audits_rejections_before_and_after_stable_reset(self):
        ticket, = self.submit("recover", spec("one")).tickets
        args = self.repo, ticket.run_id, "one"
        with self.verifier(return_value=1):
            self.assertFalse(self.job(ticket.lease_id)["ok"])
        state = self.repo_state
        run = self.interrupted_rebase_with_stable_reverify(ticket.run_id)
        item = run["slices"]["one"]
        source, replay, failed = item["rounds"]
        head = item["head_sha"]
        ref = _git.imported_ref(ticket.run_id, "one")
        # The stable reset consumes generation 4. The next manual dispatch consumes 5 without starting.
        item.update(generation=5, head_sha=item["base_sha"], recast_after_round_id="r3",
                    recasts=[dict(previous_head_sha=head, previous_head_source="ledger")])
        metrics = dict(authorized_attempt_ids=[], started_attempt_ids=[], unknown_attempt_ids=[])
        turn = _rounds._turn_data(TurnResult(False, 1, reason="WORKER_GIT_DENY", metrics=metrics))
        rejected = dict(round_id="r4", dispatch_kind="worker", generation=5, lease_id="dispatch",
                        spec=item["spec"], spec_version=item["spec_version"], state="finished", ended_at="stopped",
                        turn=turn, ok=False, staged=False, fence_ok=None, delta_commits=[], reason=turn["reason"],
                        runner_authority=replay["runner_authority"], attempt_states={}, attempt_state="rejected",
                        attempt_no=2, base_sha=item["base_sha"], expected_head_sha=item["base_sha"],
                        head_sha=item["base_sha"])
        item["rounds"].append(rejected)
        for record, changes in (
                (source, dict(candidate_delta={})), (replay, dict(candidate_delta={})),
                (item["recovery"], dict(lease_id="foreign")), (item["recovery"], dict(state="ACTIVE")),
                (item["recovery"], dict(write_scope=["src/**"])),
                (failed, dict(generation=4)), (failed, dict(candidate_round_id="r2")),
                (failed, dict(pinned_oid=replay["pinned_oid"])), (failed, dict(failure={})),
                (failed, dict(turn={})), (failed, dict(spec_version=2)), (failed, dict(fence_ok=True)),
                (failed, dict(dynamic_read_pins=[])), (item, dict(generation=4)), (item, dict(generation=6)),
                (item, dict(recast_after_round_id="r4")), (item, dict(recasts=[])),
                (rejected, dict(generation=4)), (rejected, dict(lease_id="verify")),
                (rejected, dict(base_sha=head)), (rejected, dict(expected_head_sha=head)),
                (rejected, dict(head_sha=head)), (rejected, dict(pinned_oid=head, candidate_round_id="r1")),
                (rejected, dict(spec=dict(item["spec"], intent="changed"))), (rejected, dict(candidate_delta={})),
                (rejected, dict(attempt_states={"worker": "unused"})), (rejected, dict(attempt_no=3)),
                (turn, dict(started_attempt_ids=["worker"])), (turn, dict(start_unknown=True)),
                (turn["metrics"], dict(turn_started=True)),
                (turn, dict(turn_id="active")), (turn["metrics"], dict(authorized_attempt_ids=["worker"])),
                (turn["metrics"], dict(started_attempt_ids=["worker"])),
                (turn["metrics"], dict(unknown_attempt_ids=["worker"]))):
            with self.subTest(changes=changes), patch.dict(record, changes):
                state.save_run(run)
                with self.assertRaises(BbxError):
                    self.engine.recast_slice(*args)
                self.assertEqual(state.run(ticket.run_id), run)
                self.assertEqual(_git.ref_oid(self.repo, ref), replay["pinned_oid"])
        state.save_run(run)
        self.check_error("REBASE_INTERRUPTED", self.engine.run_slice, *args, rebase_target=True)
        reset = self.engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_imported_oid"], replay["pinned_oid"])
        after = state.run(ticket.run_id)["slices"]["one"]
        self.assertEqual(after["rounds"], item["rounds"])
        self.assertEqual(after["attempts_used"], 1)

    def submit_candidate(self):
        self.deadline = time() + 3600
        self.engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=1, deadline_ts=self.deadline))
        (self.child / "AGENTS.md").write_text("Rules")
        commit_paths(self.child, "Rules", "AGENTS.md")
        ticket, = self.submit("recover", spec("one")).tickets
        self.rid = ticket.run_id
        result = self.job(ticket.lease_id)
        self.assertTrue(result["ok"], result)
        self.assertEqual([pin["path"] for pin in result["dynamic_read_pins"]], ["AGENTS.md"])
        return ticket.lease_id

    def test_failed_absorption_preserves_round_receipt_through_reverify_and_recast(self):
        key = self.submit_candidate()
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(key)["reason"], "VERIFY_NONZERO_EXIT")
        args = self.repo, self.rid, "one"
        staged = self.engine.reverify_slice(*args, auto_stage=True)
        self.assertTrue(staged["staged"], staged)
        before = self.repo_state.run(self.rid)["slices"]["one"]
        self.assertFalse(before["rounds"][0]["join_verify"]["ok"])
        self.check_error("REBASE_TARGET_UNCHANGED", self.engine.run_slice, *args, rebase_target=True)
        reset = self.engine.recast_slice(*args)
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        after = self.repo_state.run(self.rid)["slices"]["one"]
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["attempts_used"], 1)
        self.engine.settle_context_leases(self.unexpected_worker)

    def test_failed_manual_dispatch_can_withdraw_import_from_previous_generation(self):
        key = self.submit_candidate()
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(key)["state"], "ESCALATED")
        args = self.repo, self.rid, "one"
        path = "src/one.txt"
        self.engine.update_spec(*args, patch={"edits": [dict(op="create", path=path, new="B")]})
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(*args)
        self.engine.update_spec(*args, patch={"edits": [dict(op="edit", path=path, old="missing", new="C")]})
        failed = self.engine.run_slice(*args, continue_turn=True, fresh_session=True)
        self.assertEqual(failed["reason"], "INVALID_EDITS")
        state = self.repo_state
        run = state.run(self.rid)
        item = run["slices"]["one"]
        first, replacement, last = item["rounds"]
        self.assertEqual(last["generation"], replacement["generation"] + 1)
        self.assertEqual(item["attempts_used"], 1)
        ref = _git.imported_ref(self.rid, "one")
        self.assertEqual(_git.ref_oid(self.repo, ref), first["pinned_oid"])
        imported, = item.pop("retired_imports")
        self.assertEqual(imported, replacement["pinned_oid"])
        _git.publish_ref(self.repo, ref, imported)
        with patch.dict(replacement, generation=last["generation"]):
            state.save_run(run)
            self.check_error("STAGED_CHAIN_MISMATCH", self.engine.recast_slice, *args)
            self.assertEqual(state.run(self.rid), run)
        state.save_run(run)
        self.assertEqual(self.engine.recast_slice(*args)["abandoned_imported_oid"], imported)
        after = state.run(self.rid)["slices"]["one"]
        for field in ("rounds", "attempts_used", "recovery"):
            self.assertEqual(after[field], item[field])

    def escalate_group(self, *slices):
        tickets = self.submit("group", *slices).tickets
        with self.verifier(return_value=1):
            for ticket in tickets:
                self.job(ticket.lease_id)
                self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")
        return tickets[0].run_id

    def recover_group(self, rid, *sids):
        for sid in sids:
            staged = self.engine.reverify_slice(self.repo, rid, sid, auto_stage=True)
            self.assertTrue(staged["staged"], staged)

    def test_submit_handoff_isolates_combination_and_binds_only_on_published_tip(self):
        deadline = time() + 3600
        self.engine.branch_configure(self.repo, "delivery", BranchContract(deadline_ts=deadline))
        check = "test ! -f src/two.txt"
        rid = self.escalate_group(dict(spec("one"), verify_cmd=check), spec("two"))
        self.recover_group(rid, "one", "two")
        self.check_error("VERIFY_NONZERO_EXIT", self.engine.land_batch, self.repo, rid)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.land_batch(self.repo, rid, handoff=True)
        partial = self.engine.land_batch(self.repo, rid, handoff=True)
        target = _git.head(self.child)
        self.assertEqual(partial["slice_heads"], {"one": target})
        self.assertEqual(partial["conflicted_slices"], ["two"])
        self.assertEqual(partial["conflict_diagnostics"]["two"]["verify"]["command"], check)
        self.assertFalse((self.child / "src/two.txt").exists())
        self.check_error("SLICE_ALREADY_LANDED", self.engine.recast_slice, self.repo, rid, "one")
        self.engine.recast_slice(self.repo, rid, "two")

    def test_submit_prior_command_isolates_only_incompatible_recovery(self):
        check = "test ! -f src/two.txt"
        rid = self.escalate_group(dict(spec("one"), verify_cmd=check), spec("two"), spec("three"))
        self.recover_group(rid, "one")
        self.engine.land_batch(self.repo, rid, handoff=True)
        self.recover_group(rid, "two", "three")
        self.check_error("VERIFY_NONZERO_EXIT", self.engine.land_batch, self.repo, rid)
        partial = self.engine.land_batch(self.repo, rid, handoff=True)
        self.assertEqual(set(partial["slice_heads"]), {"one", "three"})
        self.assertEqual(partial["conflicted_slices"], ["two"])
        retry = self.engine.land_batch(self.repo, rid, handoff=True)
        self.assertFalse(retry["advanced"])
        self.assertEqual(retry["conflict_diagnostics"]["two"]["verify"]["command"], check)


if __name__ == "__main__":
    unittest.main()
