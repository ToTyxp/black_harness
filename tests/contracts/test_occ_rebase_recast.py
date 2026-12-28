"""Worktree OCC contracts for recasting virtual slices."""

from pathlib import Path
import subprocess
import sys
from time import time
import unittest
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _budget, _candidate_tree, _git
from boxes.worktree_occ._state import read_json, write_json
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from contracts.primitives.batch_edits import BatchEdit
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccRecastExam(OccTestBase):
    def test_mixed_replay_rechecks_clean_rename_before_resolving_text_conflict(self):
        (self.repo / "src/input").write_text("input")
        (self.repo / "src/shared").write_text("shared")
        commit_paths(self.repo, "Inputs", "src")
        for name, dest, code in (("outside", "outside", "GIT_FENCE_DENY"),
                                 ("protected", "src/guarded", "PROTECTED_PATH"),
                                 ("live", "src/new", "GIT_FENCE_DENY")):
            with self.subTest(dest=dest):
                worker = Mock(side_effect=lambda request: complete(request, "src/input", "src/shared"))
                engine = WorktreeOccEngine(worker)
                engine.branch_configure(self.repo, name, BranchContract(max_attempts=2))
                run = engine.batch_init(self.repo, branch=name, run_id=name, slices=[dict(
                    slice_id="one", intent="Modify", verify_cmd="test -f base.txt", context_refs=["base.txt"],
                    scope=dict(allowed=["src/**"], protected=["src/guarded"]))])["run"]
                first = self.run_and_stage(engine, "one", run_id=name)
                before = self.repo_state.run(name)["slices"]["one"]
                self.assertTrue(first["dynamic_read_pins"])
                child = Path(run["child_wt"])
                (child / "src/input").rename(child / dest)
                (child / "src/shared").write_text("other")
                commit_paths(child, "Rename and conflict", ".")
                if name == "live":
                    engine.branch_configure(self.repo, name, BranchContract(max_attempts=2, protect=(dest,)))
                with self.assertRaises(BbxError) as conflict:
                    engine.land_batch(self.repo, name)
                self.assertEqual(conflict.exception.code, "BATCH_CONFLICT")
                with self.assertRaises(BbxError) as denied:
                    engine.run_slice(self.repo, name, "one", rebase_target=True)
                self.assertEqual(denied.exception.code, code)
                reset = engine.recast_slice(self.repo, name, "one")
                self.assertEqual(reset["replay_failure"], dict(denied.exception.to_payload(), target_tip=_git.head(child)))
                self.assertEqual(reset["old_staged_oid"], first["staged_oid"])
                self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
                after = self.repo_state.run(name)["slices"]["one"]
                self.assertEqual(after["rounds"], before["rounds"])
                self.assertEqual(after["attempts_used"], 1)
                worker.assert_called_once()
                engine.settle_context_leases(self.unexpected_worker)

    def test_process_exit_before_rebase_publication_is_reconciled_after_retry(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        run = self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={
            "edits": [dict(op="create", path="src/one", new="first")]})
        self.run_and_stage(engine, "one")
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
        before = self.repo_state.run("batch")
        script = """
import os
import sys
from unittest.mock import patch
from boxes.worktree_occ import WorktreeOccEngine, _lease_state

with patch.object(_lease_state, "save_run", side_effect=lambda *args: os._exit(17)):
    WorktreeOccEngine(None).run_slice(sys.argv[1], "batch", "one", rebase_target=True)
"""
        crash = subprocess.run([sys.executable, "-B", "-c", script, self.repo], timeout=30)
        self.assertEqual(crash.returncode, 17)
        self.assertEqual(self.repo_state.run("batch"), before)
        locator, = (engine._config_dir / "context-leases").glob("*.json")
        original = read_json(locator)
        write_json(locator, dict(original, binding="invalid"))
        with self.assertRaises(BbxError) as mismatch:
            engine.settle_context_leases(self.unexpected_worker)
        self.assertEqual(mismatch.exception.code, "LEASE_MISMATCH")
        self.assertTrue(locator.exists())
        write_json(locator, original)
        self.assertTrue(engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)["staged"])
        engine.land_batch(self.repo, "batch")
        engine.settle_context_leases(self.unexpected_worker)
        self.assertFalse(locator.exists())

    def test_interrupted_inline_rebase_blocks_rollback_until_recast(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        run = self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={
            "edits": [dict(op="create", path="src/one", new="first")]})
        first = self.run_and_stage(engine, "one")
        self.assertEqual(first["dynamic_read_pins"], [])
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
        with patch.object(type(self.repo_state), "save_run", side_effect=OSError), self.assertRaises(OSError):
            engine.run_slice(self.repo, "batch", "one", rebase_target=True)
        engine.settle_context_leases(self.unexpected_worker)
        self.assertIsNone(self.repo_state.run("batch")["slices"]["one"]["pending_rebase"])
        with patch.object(_candidate_tree, "export", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "one", rebase_target=True)
        with self.assertRaises(BbxError) as blocked:
            engine.settle_context_leases(self.unexpected_worker)
        self.assertEqual(blocked.exception.code, "CONTEXT_LEASE_PENDING")
        _git.publish_ref(self.repo, first["staged_ref"], self.base)
        with self.assertRaises(BbxError) as foreign:
            engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(foreign.exception.code, "STAGE_SHA_MISMATCH")
        self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), self.base)
        _git.publish_ref(self.repo, first["staged_ref"], first["staged_oid"])
        result = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(result["abandoned_rebase"]["old_head_sha"], first["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        engine.settle_context_leases(self.unexpected_worker)
        self.assertTrue(engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)["ok"])
        engine.land_batch(self.repo, "batch")

    def test_rebase_interruption_keeps_staged_source_and_exhausted_budget(self):
        for name, interrupt, retry in (("export", "export", dict(rebase_target=True)),
                                       ("audit", "audit", dict(continue_turn=True))):
            with self.subTest(name=name):
                engine = WorktreeOccEngine(self.edit_worker)
                engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=1))
                run = self.init(engine, name, run_id=name)
                first = self.run_and_stage(engine, name, run_id=name)
                command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
                with self.assertRaises(BbxError) as denied:
                    engine.recast_slice(self.repo, name, name)
                self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")
                recovered = WorktreeOccEngine(self.unexpected_worker)
                target, method = ((_candidate_tree, "export") if interrupt == "export"
                                  else (recovered._rounds, "_audit"))
                with patch.object(target, method, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    recovered.run_slice(self.repo, name, name, rebase_target=True, auto_stage=True)
                item = self.repo_state.run(name)["slices"][name]
                self.assertEqual(item["base_sha"], run["base_sha"])
                self.assertEqual(item["staged_oid"], first["pinned_oid"])
                self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), first["pinned_oid"])
                with self.assertRaises(BbxError):
                    recovered.land_batch(self.repo, name)
                result = recovered.run_slice(self.repo, name, name, auto_stage=True, **retry)
                self.assertTrue(result["staged"], result)
                item = self.repo_state.run(name)["slices"][name]
                self.assertIsNone(item["pending_rebase"])
                self.assertEqual((item["attempts_used"], item["generation"]), (1, 2))
                self.assertEqual(item["base_sha"], _git.head(run["child_wt"]))
                recovered.land_batch(self.repo, name)

    def test_recast_keeps_resolvable_text_conflict_until_frozen_deadline(self):
        deadline = time() + 3600
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2, deadline_ts=deadline))
        run = self.init(engine, "one")
        first = self.run_and_stage(engine, "one")
        child = Path(run["child_wt"])
        (child / "src/one.txt").write_text("other\n")
        command(child, "add", "src/one.txt")
        command(child, "commit", "-m", "Conflict")
        with self.assertRaises(BbxError) as denied:
            engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")
        self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), first["staged_oid"])
        with patch.object(_budget, "time", return_value=deadline):
            with self.assertRaises(BbxError) as expired:
                engine.run_slice(self.repo, "batch", "one", rebase_target=True)
            self.assertEqual(expired.exception.code, "BUDGET_DEADLINE_EXCEEDED")
            reset = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(reset["replay_failure"]["code"], expired.exception.code)
        engine.settle_context_leases(self.unexpected_worker)

    def test_changed_frozen_budget_requires_publication_failure(self):
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2))
        run = self.init(engine, "one")
        first = self.run_and_stage(engine, "one")
        self.assertTrue(first["dynamic_read_pins"])
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=3))
        with self.assertRaises(BbxError) as denied:
            engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")
        child = Path(run["child_wt"])
        (child / "src/one.txt").write_text("other\n")
        command(child, "add", "src/one.txt")
        command(child, "commit", "-m", "Conflict")
        before = self.repo_state.run("batch")["slices"]["one"]
        with self.assertRaises(BbxError) as conflict:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(conflict.exception.code, "BATCH_CONFLICT")
        with self.assertRaises(BbxError) as changed:
            engine.run_slice(self.repo, "batch", "one", rebase_target=True)
        self.assertEqual(changed.exception.code, "BRANCH_BUDGET_CHANGED")
        with self.assertRaises(BbxError) as pending:
            engine.settle_context_leases(self.unexpected_worker)
        self.assertEqual(pending.exception.code, "CONTEXT_LEASE_PENDING")
        result = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(result["replay_failure"]["code"], changed.exception.code)
        self.assertEqual(result["replay_failure"]["target_tip"], _git.head(child))
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        engine.settle_context_leases(self.unexpected_worker)

    def shared_handoff(self, *others, deadline=None, first_command=None):
        shared = "src/shared"
        lines = [f"line {i}\n" for i in range(20)]
        (self.repo / shared).write_text("".join(lines))
        commit_paths(self.repo, "Shared input", shared)

        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid in others:
                return complete(request)
            changed = lines.copy()
            changed[0 if sid == "first" else -1] = sid + "\n"
            return complete(request, shared, contents={shared: "".join(changed)})

        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(deadline_ts=deadline))
        run = self.init(engine, "first", "second", *others)
        if first_command:
            engine.update_spec(self.repo, "batch", "first", patch={"verify_cmd": first_command})
        self.run_and_stage(engine, "first")
        engine.land_batch(self.repo, "batch", handoff=True)
        staged = self.run_and_stage(engine, "second")
        return engine, run, staged

    def test_changed_budget_blocks_clean_replay_after_shared_join_failure(self):
        engine, run, staged = self.shared_handoff()
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=3))
        args = self.repo, "batch", "second"
        with self.assertRaises(BbxError) as denied:
            engine.recast_slice(*args)
        self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")
        with self.verifier(return_value=1), self.assertRaises(BbxError) as failed:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(failed.exception.code, "SHARED_MERGE_VERIFY_FAILED")
        with self.assertRaises(BbxError) as changed:
            engine.run_slice(*args, rebase_target=True)
        self.assertEqual(changed.exception.code, "BRANCH_BUDGET_CHANGED")
        reset = engine.recast_slice(*args)
        target = _git.head(run["child_wt"])
        self.assertEqual(reset["replay_failure"], dict(changed.exception.to_payload(), target_tip=target))
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        engine.settle_context_leases(self.unexpected_worker)

    def test_landed_command_blocks_remaining_candidate_only_on_verified_target(self):
        deadline = time() + 3600
        check = "! grep -qx second src/shared"
        engine, run, staged = self.shared_handoff(deadline=deadline, first_command=check)
        args = self.repo, "batch", "second"
        target = _git.head(run["child_wt"])
        with self.assertRaises(BbxError) as failed:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(failed.exception.code, "SHARED_MERGE_VERIFY_FAILED")
        self.assertIn(check, str(failed.exception))
        state = self.repo_state
        snapshot = state.run("batch")
        item = snapshot["slices"]["second"]
        binding = item["join_failure"]
        self.assertEqual(binding["peers"], {})
        self.assertEqual(binding["landed_owner"], snapshot["partial_landed"]["commit_map"][0])
        self.assertTrue(staged["dynamic_read_pins"])
        with self.assertRaises(BbxError) as denied:
            engine.recast_slice(*args)
        self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")
        with patch.object(_budget, "time", return_value=deadline):
            with self.assertRaises(BbxError) as expired:
                engine.run_slice(*args, rebase_target=True)
            self.assertEqual(expired.exception.code, "BUDGET_DEADLINE_EXCEEDED")
            for row, changes in ((binding["landed_owner"], dict(source_oid=self.base)),
                                 (binding, dict(target_tip=self.base)),
                                 (item["rounds"][-1]["join_verify"], dict(command="different"))):
                with self.subTest(changes=changes), patch.dict(row, changes):
                    state.save_run(snapshot)
                    with self.assertRaises(BbxError) as stale:
                        engine.recast_slice(*args)
                    self.assertEqual(stale.exception.code, "SLICE_ALREADY_STAGED")
            state.save_run(snapshot)
            reset = engine.recast_slice(*args)
        self.assertEqual(reset["replay_failure"], dict(expired.exception.to_payload(), target_tip=target))
        self.assertIsNone(_git.ref_oid(self.repo, staged["staged_ref"]))
        self.assertEqual(_git.head(run["child_wt"]), target)
        engine.settle_context_leases(self.unexpected_worker)

    def test_landed_command_failure_spares_independent_rebased_candidate(self):
        check = "! grep -qx second src/shared"
        engine, run, staged = self.shared_handoff("third", first_command=check)
        child = Path(run["child_wt"])
        target = _git.head(child)
        self.run_and_stage(engine, "third")
        third = engine.run_slice(self.repo, "batch", "third", rebase_target=True, auto_stage=True)
        self.assertTrue(third["staged"], third)
        self.assertEqual(third["base_sha"], target)

        with self.assertRaises(BbxError) as failed:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(failed.exception.code, "SHARED_MERGE_VERIFY_FAILED")
        self.assertEqual(_git.head(child), target)
        with self.assertRaises(BbxError) as denied:
            engine.recast_slice(self.repo, "batch", "third")
        self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")
        snapshot = self.repo_state.run("batch")
        second = snapshot["slices"]["second"]
        self.assertEqual(second["join_failure"]["staged_oid"], staged["staged_oid"])
        self.assertEqual(second["join_failure"]["peers"], {"third": third["staged_oid"]})
        self.assertEqual(second["join_failure"]["landed_owner"], snapshot["partial_landed"]["commit_map"][0])
        self.assertEqual(second["rounds"][-1]["join_verify"]["command"], check)
        self.assertNotIn("join_failure", snapshot["slices"]["third"])
        self.assertNotIn("join_verify", snapshot["slices"]["third"]["rounds"][-1])

        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(landed["conflicted_slices"], ["second"])
        self.assertEqual(landed["slice_heads"]["third"], third["staged_oid"])
        self.assertEqual((child / "src/third.txt").read_text(), "third\n")
        self.assertNotIn("second", (child / "src/shared").read_text())

    def test_landed_command_failing_only_in_combination_cannot_authorize_recast(self):
        deadline = time() + 3600
        check = "test ! -f src/third.txt || ! grep -qx second src/shared"
        engine, _, _ = self.shared_handoff("third", deadline=deadline, first_command=check)
        self.run_and_stage(engine, "third")
        with self.assertRaises(BbxError) as failed:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(failed.exception.code, "SHARED_MERGE_VERIFY_FAILED")
        slices = self.repo_state.run("batch")["slices"]
        with patch.object(_budget, "time", return_value=deadline):
            for sid in ("second", "third"):
                self.assertNotIn("join_failure", slices[sid])
                with self.assertRaises(BbxError) as denied:
                    engine.recast_slice(self.repo, "batch", sid)
                self.assertEqual(denied.exception.code, "SLICE_ALREADY_STAGED")

    def test_handoff_isolation_binds_failure_to_unchanged_target(self):
        deadline = time() + 3600
        check = "! grep -qx second src/shared"
        engine, run, staged = self.shared_handoff(deadline=deadline, first_command=check)
        isolated = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertFalse(isolated["advanced"])
        self.assertEqual(isolated["conflict_diagnostics"]["second"]["verify"]["command"], check)
        with patch.object(_budget, "time", return_value=deadline):
            reset = engine.recast_slice(self.repo, "batch", "second")
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        self.assertEqual(reset["replay_failure"]["target_tip"], _git.head(run["child_wt"]))
        engine.settle_context_leases(self.unexpected_worker)

    def mixed_conflict(self):
        worker = Mock(side_effect=[
            TurnResult(True, 0, worker_state="completed", edits=(
                BatchEdit("create", "src/clean", new="keep"), BatchEdit("edit", "base.txt", "base", "mine"))),
            TurnResult(True, 0, worker_state="completed", edits=(BatchEdit("edit", "base.txt", "other", "both"),)),
        ])
        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2))
        run = self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={"scope": {"allowed": ["base.txt", "src/clean"]}})
        first = self.run_and_stage(engine, "one")
        child = Path(run["child_wt"])
        (child / "base.txt").write_text("other")
        command(child, "commit", "-am", "Conflict")
        return engine, child, first, worker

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

    def interrupted_mixed_resolution(self):
        engine, child, first, worker = self.mixed_conflict()
        with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)
        state = self.repo_state
        interrupted = state.run("batch")
        with patch.dict(interrupted["slices"]["one"]["rounds"][-1], generation=3):
            state.save_run(interrupted)
            with self.assertRaises(BbxError) as denied:
                engine.run_slice(self.repo, "batch", "one", continue_turn=True)
            self.assertEqual(denied.exception.code, "CANDIDATE_MISMATCH")
            self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), first["staged_oid"])
        state.save_run(interrupted)
        with (patch.object(_candidate_tree, "export", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            engine.run_slice(self.repo, "batch", "one", continue_turn=True)
        item = self.repo_state.run("batch")["slices"]["one"]
        _, resolved, interrupted = item["rounds"]
        self.assertTrue(resolved["fence_ok"])
        self.assertTrue(resolved["dynamic_read_pins"])
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), resolved["pinned_oid"])
        self.assertNotIn("pinned_oid", interrupted)
        self.assertEqual(item["attempts_used"], 2)
        self.assertEqual(worker.call_count, 2)
        return WorktreeOccEngine(self.unexpected_worker), child, first, resolved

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
        for changes in (dict(generation=3), dict(base_sha=self.base), dict(candidate_round_id="r1")):
            with self.subTest(changes=changes), patch.dict(original, changes):
                state.save_run(run)
                with self.assertRaises(BbxError) as denied:
                    engine.recast_slice(self.repo, "batch", "one")
                self.assertEqual(denied.exception.code, "STAGED_CHAIN_MISMATCH")
                self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), first["staged_oid"])
        state.save_run(run)
        reset = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(reset["abandoned_rebase"]["target_tip"], _git.head(child))
        self.assertEqual(reset["old_staged_oid"], first["staged_oid"])
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), resolved["pinned_oid"])
        self.assertEqual(state.run("batch")["slices"]["one"]["attempts_used"], 2)
        engine.settle_context_leases(self.unexpected_worker)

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

    def test_recast_uses_ledger_head_after_reset(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "damaged")
        wt = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        imported = _git.imported_ref("batch", "damaged")
        self.assertEqual(_git.ref_oid(self.repo, imported), completed["head_sha"])

        rebuilt = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(rebuilt["head_sha"], self.base)
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertFalse(wt.exists())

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

    def test_failed_join_needs_both_current_evidence_and_denied_clean_replay(self):
        key = self.submit_candidate()
        command(self.child, "rm", "base.txt")
        command(self.child, "commit", "-m", "Remove unpinned verification dependency")
        failed = self.wait(key)
        self.assertEqual(failed["reason"], "VERIFY_NONZERO_EXIT")
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        first = self.engine.reverify_slice(self.repo, self.rid, "one", auto_stage=True)
        self.assertTrue(first["staged"], first)
        args = self.repo, self.rid, "one"
        self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, *args)
        command(self.child, "commit", "--allow-empty", "-m", "New target")
        with patch.object(_budget, "time", return_value=self.deadline):
            self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, *args)
        self.check_error("VERIFY_NONZERO_EXIT", self.engine.land_batch, self.repo, self.rid)
        before = self.repo_state.run(self.rid)["slices"]["one"]
        self.assertEqual(before["join_failure"]["target_tip"], _git.head(self.child))
        self.assertEqual(before["join_failure"]["staged_oid"], first["staged_oid"])
        self.assertFalse(before["rounds"][-1]["join_verify"]["ok"])
        self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, *args)
        self.check_error("CONTEXT_LEASE_PENDING", self.engine.settle_context_leases, self.unexpected_worker)
        with patch.object(_budget, "time", return_value=self.deadline):
            self.check_error("BUDGET_DEADLINE_EXCEEDED", self.engine.run_slice, *args, rebase_target=True)
            reset = self.engine.recast_slice(*args)
        self.assertEqual(reset["replay_failure"]["code"], "BUDGET_DEADLINE_EXCEEDED")
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        after = self.repo_state.run(self.rid)["slices"]["one"]
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["attempts_used"], 1)
        self.engine.settle_context_leases(self.unexpected_worker)

    def test_same_base_join_failure_survives_reverify_of_export_only(self):
        key = self.submit_candidate()
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(key)["reason"], "VERIFY_NONZERO_EXIT")
        args = self.repo, self.rid, "one"
        staged = self.engine.reverify_slice(*args, auto_stage=True)
        self.assertTrue(staged["staged"], staged)
        state = self.repo_state
        run = state.run(self.rid)
        item = run["slices"]["one"]
        for row, changes in ((item["join_failure"], dict(staged_oid=self.base)),
                             (item["rounds"][0]["join_verify"], dict(ok=True)),
                             (item["rounds"][0]["join_verify"], dict(command="different"))):
            with self.subTest(changes=changes), patch.dict(row, changes):
                state.save_run(run)
                self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, *args)
        state.save_run(run)
        self.check_error("REBASE_TARGET_UNCHANGED", self.engine.run_slice, *args, rebase_target=True)
        reset = self.engine.recast_slice(*args)
        self.assertEqual(reset["replay_failure"]["code"], "REBASE_TARGET_UNCHANGED")
        self.assertEqual(reset["old_staged_oid"], staged["staged_oid"])
        self.engine.settle_context_leases(self.unexpected_worker)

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
        for sid, item in self.repo_state.run(rid)["slices"].items():
            self.assertNotIn("join_failure", item)
            self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, self.repo, rid, sid)

        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.land_batch(self.repo, rid, handoff=True)
        self.assertNotIn("join_failure", self.repo_state.run(rid)["slices"]["two"])
        partial = self.engine.land_batch(self.repo, rid, handoff=True)
        target = _git.head(self.child)
        self.assertEqual(partial["slice_heads"], {"one": target})
        self.assertEqual(partial["conflicted_slices"], ["two"])
        self.assertEqual(partial["conflict_diagnostics"]["two"]["verify"]["command"], check)
        self.assertFalse((self.child / "src/two.txt").exists())
        run = self.repo_state.run(rid)
        self.assertNotIn("join_failure", run["slices"]["one"])
        binding = run["slices"]["two"]["join_failure"]
        self.assertEqual(binding["target_tip"], target)
        self.assertEqual(binding["landed_owner"], partial["commit_map"][0])
        self.assertEqual(binding["peers"], {})
        with patch.object(_budget, "time", return_value=deadline):
            reset = self.engine.recast_slice(self.repo, rid, "two")
        self.assertEqual(reset["replay_failure"]["target_tip"], target)

    def test_submit_prior_command_isolates_only_incompatible_recovery(self):
        check = "test ! -f src/two.txt"
        rid = self.escalate_group(dict(spec("one"), verify_cmd=check), spec("two"), spec("three"))
        self.recover_group(rid, "one")
        prior = self.engine.land_batch(self.repo, rid, handoff=True)
        self.recover_group(rid, "two", "three")
        self.check_error("VERIFY_NONZERO_EXIT", self.engine.land_batch, self.repo, rid)
        slices = self.repo_state.run(rid)["slices"]
        self.assertEqual(slices["two"]["join_failure"]["landed_owner"], prior["commit_map"][0])
        self.assertNotIn("join_failure", slices["three"])
        partial = self.engine.land_batch(self.repo, rid, handoff=True)
        self.assertEqual(set(partial["slice_heads"]), {"one", "three"})
        self.assertEqual(partial["conflicted_slices"], ["two"])
        self.assertNotIn("join_failure", self.repo_state.run(rid)["slices"]["two"])
        retry = self.engine.land_batch(self.repo, rid, handoff=True)
        self.assertFalse(retry["advanced"])
        binding = self.repo_state.run(rid)["slices"]["two"]["join_failure"]
        self.assertEqual(binding["target_tip"], partial["landed_oid"])
        self.assertEqual(binding["landed_owner"], prior["commit_map"][0])

    def test_manual_join_failure_binds_failed_command_and_peer_candidates(self):
        rid = self.escalate_group(spec("one"), dict(spec("two"), verify_cmd="true"))
        self.recover_group(rid, "one", "two")
        with self.verifier(return_value=1):
            self.check_error("VERIFY_NONZERO_EXIT", self.engine.land_batch, self.repo, rid)
        self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, self.repo, rid, "two")
        state = self.repo_state
        run = state.run(rid)
        peers = run["slices"]["one"]["join_failure"]["peers"]
        self.assertEqual(peers, {"two": run["slices"]["two"]["staged_oid"]})
        with patch.dict(peers, two=self.base):
            state.save_run(run)
            self.check_error("SLICE_ALREADY_STAGED", self.engine.recast_slice, self.repo, rid, "one")
        state.save_run(run)
        reset = self.engine.recast_slice(self.repo, rid, "one")
        self.assertEqual(reset["replay_failure"]["code"], "REBASE_TARGET_UNCHANGED")


if __name__ == "__main__":
    unittest.main()
