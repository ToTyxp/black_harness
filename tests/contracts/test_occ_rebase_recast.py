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

    def test_changed_frozen_budget_permits_withdrawal_only_on_text_conflict(self):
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

    def test_rebase_recovers_persisted_mixed_resolution_without_redispatch(self):
        worker = Mock(side_effect=[
            TurnResult(True, 0, worker_state="completed", edits=(
                BatchEdit("create", "src/clean", new="keep"), BatchEdit("edit", "base.txt", "base", "mine"))),
            TurnResult(True, 0, worker_state="completed", edits=(BatchEdit("edit", "base.txt", "other", "both"),)),
        ])
        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2))
        run = self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={"scope": {"allowed": ["base.txt", "src/clean"]}})
        self.run_and_stage(engine, "one")
        child = Path(run["child_wt"])
        (child / "base.txt").write_text("other")
        command(child, "commit", "-am", "Conflict")
        with patch.object(engine._rounds, "_audit", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)
        result = engine.run_slice(self.repo, "batch", "one", continue_turn=True, auto_stage=True)
        self.assertTrue(result["staged"], result)
        self.assertEqual(worker.call_count, 2)
        engine.land_batch(self.repo, "batch")
        self.assertEqual((child / "base.txt").read_text(), "both")
        self.assertEqual((child / "src/clean").read_text(), "keep")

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


if __name__ == "__main__":
    unittest.main()
