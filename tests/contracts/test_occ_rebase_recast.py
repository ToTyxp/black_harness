"""Worktree OCC contracts for recasting virtual slices."""

from pathlib import Path
import subprocess
import sys
from time import time
import unittest
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _budget, _candidate_tree, _git, _rounds, _verify
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from contracts.primitives.batch_edits import BatchEdit
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import (
    DEFAULT_VERIFY_CMD, OccTestBase, command, commit_paths, complete, interrupt_at_staged_ref, parsed_prompt,
)
from vocab import BbxError


class OccRecastExam(OccTestBase):
    def interrupted_inline_replacement(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        run = self.init(engine, "one")
        args = self.repo, "batch", "one"

        def update(text):
            engine.update_spec(*args, patch={"edits": [dict(op="create", path="src/one", new=text)]})

        update("A")
        first = engine.run_slice(*args)
        update("B")
        with self.verifier(side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.run_slice(*args)
        update("A")
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance")
        item = self.repo_state.run("batch")["slices"]["one"]
        ref = _git.imported_ref("batch", "one")
        self.assertEqual(item["head_sha"], first["pinned_oid"])
        self.assertEqual(_git.ref_oid(self.repo, ref), item["rounds"][-1]["pinned_oid"])
        return engine, args, ref, item

    def check_retired_replacement(self, ref, before):
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        first, replacement, _ = item["rounds"]
        self.assertEqual(first, before["rounds"][0])
        self.assertEqual(replacement["pinned_oid"], before["rounds"][1]["pinned_oid"])
        self.assertEqual(replacement["recovery_error"]["code"], "CANDIDATE_REBUILD_REQUIRED")
        self.assertEqual(item["attempts_used"], before["attempts_used"])
        self.assertEqual(item["retired_imports"], [replacement["pinned_oid"]])
        self.assertEqual(_git.ref_oid(self.repo, ref), first["pinned_oid"])
        # Reproduce a snapshot written before dispatch settled the outstanding import.
        del item["retired_imports"]
        self.repo_state.save_run(run)
        _git.publish_ref(self.repo, ref, replacement["pinned_oid"])
        return run

    def test_failed_inline_export_after_interrupted_replacement_allows_recast_and_rebase(self):
        engine, args, ref, before = self.interrupted_inline_replacement()
        child = Path(self.repo_state.run("batch")["child_wt"])
        (child / "src/input").write_text("target")
        commit_paths(child, "Add target anchor", "src/input")
        engine.update_spec(*args, patch={"edits": [dict(op="edit", path="src/input", old="target", new="C")]})
        failed = engine.run_slice(*args, continue_turn=True, fresh_session=True)
        self.assertEqual(failed["reason"], "INVALID_EDITS")
        self.assertNotIn("pinned_oid", failed)
        run = self.check_retired_replacement(ref, before)
        item = run["slices"]["one"]
        first, replacement, last = item["rounds"]
        for row, change in ((last, dict(pinned_oid=self.base)), (last, dict(spec_version=1)),
                            (replacement, dict(candidate_delta={})), (first, dict(candidate_delta={}))):
            with self.subTest(change=change), patch.dict(row, change):
                self.repo_state.save_run(run)
                with self.assertRaises(BbxError):
                    engine.recast_slice(*args)
                self.assertEqual(self.repo_state.run("batch"), run)
                self.assertEqual(_git.ref_oid(self.repo, ref), replacement["pinned_oid"])
        self.repo_state.save_run(run)
        reset = engine.recast_slice(*args)
        self.assertEqual(reset["abandoned_imported_oid"], replacement["pinned_oid"])
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"], item["rounds"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        result = engine.run_slice(*args, rebase_target=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(_git.output(self.repo, "show", result["head_sha"] + ":src/input"), b"C")

    def test_second_interruption_before_reverify_import_can_resume(self):
        engine, args, ref, before = self.interrupted_inline_replacement()
        with patch.object(_git, "publish_ref", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.reverify_slice(*args)
        run = self.check_retired_replacement(ref, before)
        item = run["slices"]["one"]
        self.assertEqual(item["rounds"][-1]["pinned_oid"], before["head_sha"])
        self.assertEqual(item["rounds"][-1]["state"], "started")
        verified = engine.reverify_slice(*args, expect_round=3)
        self.assertTrue(verified["ok"], verified)
        self.assertEqual(_git.ref_oid(self.repo, ref), before["head_sha"])
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["retired_imports"], [before["rounds"][1]["pinned_oid"]])
        self.assertEqual(after["rounds"][:2], item["rounds"][:2])
        self.assertEqual(after["rounds"][2]["reason"], "ROUND_INTERRUPTED")
        self.assertEqual(after["attempts_used"], before["attempts_used"])

    def test_failed_recovery_leaves_both_inline_exports_withdrawable_before_rebase(self):
        engine, args, ref, before = self.interrupted_inline_replacement()
        state = self.repo_state
        git = _git.git
        imported = before["rounds"][1]["pinned_oid"]

        def interrupt_restore(repo, *command, **kwargs):
            if command[:3] == ("update-ref", "--no-deref", ref):
                self.assertEqual(command[3:], (before["head_sha"], imported))
                raise KeyboardInterrupt
            return git(repo, *command, **kwargs)

        for _ in range(2):
            with patch.object(_git, "git", interrupt_restore), self.assertRaises(KeyboardInterrupt):
                engine.run_slice(*args, rebase_target=True)
            item = state.run("batch")["slices"]["one"]
            self.assertEqual(item["retired_imports"], [imported])
            self.assertEqual(_git.ref_oid(self.repo, ref), imported)
            self.assertIsNone(item["pending_f3_rebase"])
            self.assertEqual(item["generation"], before["generation"])
            self.assertEqual(item["attempts_used"], before["attempts_used"])
            self.assertEqual(len(item["rounds"]), 2)
        engine.update_spec(*args, patch={"verify_cmd": "true"})
        run = state.run("batch")
        item = run["slices"]["one"]
        first, interrupted = item["rounds"]
        self.assertEqual(interrupted["recovery_error"]["code"], "CANDIDATE_REBUILD_REQUIRED")
        self.assertEqual(first, before["rounds"][0])
        self.assertEqual(imported, interrupted["pinned_oid"])
        for row, changes in ((first, dict(candidate_delta={})), (first, dict(generation=2)),
                             (first, dict(spec=interrupted["spec"])), (interrupted, dict(spec=first["spec"])),
                             (interrupted, dict(candidate_delta={})), (interrupted, dict(generation=2)),
                             (interrupted, dict(candidate_round_id="r1")), (interrupted, dict(spec_version=1))):
            with self.subTest(round_id=row["round_id"], changes=changes), patch.dict(row, changes):
                state.save_run(run)
                with self.assertRaises(BbxError):
                    engine.recast_slice(*args)
                self.assertEqual(state.run("batch"), run)
                self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        state.save_run(run)
        reset = engine.recast_slice(*args)
        self.assertEqual(reset["previous_head_sha"], before["head_sha"])
        self.assertEqual(reset["previous_head_source"], "ledger")
        self.assertEqual(reset["abandoned_imported_oid"], imported)
        self.assertNotIn("abandoned_rebase", reset)
        after = state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"], item["rounds"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertEqual(_git.ref_oid(self.repo, ref), imported)
        self.assertTrue(engine.run_slice(*args, rebase_target=True)["ok"])

    def test_rebase_restores_audited_head_after_replacement_recovery_fails(self):
        engine, args, ref, before = self.interrupted_inline_replacement()
        result = engine.run_slice(*args, rebase_target=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(_git.ref_oid(self.repo, ref), result["pinned_oid"])
        self.assertEqual(_git.output(self.repo, "show", result["pinned_oid"] + ":src/one"), b"A")
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["rebases"][-1]["old_head_sha"], before["head_sha"])
        self.assertEqual(after["retired_imports"], [before["rounds"][1]["pinned_oid"]])
        self.assertEqual(after["attempts_used"], before["attempts_used"])

    def test_foreign_import_blocks_recovery_and_withdrawal_without_a_journal(self):
        engine, args, ref, before = self.interrupted_inline_replacement()
        _git.publish_ref(self.repo, ref, self.base)
        for method, options in ((engine.run_slice, dict(rebase_target=True)), (engine.recast_slice, {})):
            with self.assertRaises(BbxError) as denied:
                method(*args, **options)
            self.assertEqual(denied.exception.code, "STAGED_CHAIN_MISMATCH")
            self.assertEqual(self.repo_state.run("batch")["slices"]["one"], before)
            self.assertEqual(_git.ref_oid(self.repo, ref), self.base)

    def test_rebase_recovers_matching_import_and_rejects_a_displaced_source(self):
        engine, args, ref, before = self.interrupted_inline_replacement()
        interrupted = before["rounds"][-1]
        engine.update_spec(*args, patch={"edits": interrupted["spec"]["edits"]})
        result = engine.run_slice(*args, rebase_target=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(_git.output(self.repo, "show", result["head_sha"] + ":src/one"), b"B")
        run = self.repo_state.run("batch")
        item = run["slices"]["one"]
        self.assertEqual(item["rebases"][-1]["old_head_sha"], interrupted["pinned_oid"])
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance again")
        _git.publish_ref(self.repo, ref, before["head_sha"])
        with self.assertRaises(BbxError) as denied:
            engine.run_slice(*args, rebase_target=True)
        self.assertEqual(denied.exception.code, "STAGED_CHAIN_MISMATCH")
        self.assertEqual(self.repo_state.run("batch"), run)
        self.assertEqual(_git.ref_oid(self.repo, ref), before["head_sha"])

    def test_ancestor_distinguishes_reverse_history_from_git_failure(self):
        command(self.repo, "commit", "--allow-empty", "-m", "Advance")
        tip = _git.head(self.repo)
        self.assertIs(_git.ancestor(self.repo, self.base, tip), True)
        self.assertIs(_git.ancestor(self.repo, tip, self.base), False)
        missing = "0" * len(tip)
        with self.assertRaises(BbxError) as expected:
            _git.git(self.repo, "merge-base", "--is-ancestor", missing, tip)
        with self.assertRaises(BbxError) as failed:
            _git.ancestor(self.repo, missing, tip)
        self.assertEqual(failed.exception.code, "GIT_FAILED")
        self.assertEqual(failed.exception.to_payload(), expected.exception.to_payload())

    def test_rebase_ancestor_failure_preserves_candidate_and_diagnostics(self):
        engine, child, first, worker = self.mixed_conflict()
        before = self.repo_state.run("batch")
        target = _git.head(child)
        git = _git.git

        def fail_query(repo, *args, **kwargs):
            if args == ("merge-base", "--is-ancestor", before["base_sha"], target):
                return subprocess.CompletedProcess(args, 128, b"", b"fatal: cannot read commit\n")
            return git(repo, *args, **kwargs)

        with patch.object(_git, "git", fail_query), self.assertRaises(BbxError) as failed:
            engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)
        expected = BbxError("git", "GIT_FAILED", "fatal: cannot read commit", exit_code=128)
        self.assertEqual(failed.exception.to_payload(), expected.to_payload())
        self.assertEqual(self.repo_state.run("batch"), before)
        self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), first["staged_oid"])
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "one")), first["staged_oid"])
        self.assertEqual(_git.head(child), target)
        worker.assert_called_once()
        retry = engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)
        self.assertTrue(retry["staged"], retry)

    def test_python_replay_checks_clean_hunks_before_dispatch_and_preserves_source(self):
        path, conflict = "src/function.py", "src/choice.py"
        base = "def f(left,\n    # separate hunks\n    right):\n    pass\n"
        (self.repo / path).write_text(base)
        (self.repo / conflict).write_text("choice = 0\n")
        (self.repo / "src/untouched.py").write_text("def broken\n")
        commit_paths(self.repo, "Python inputs", "src")
        for name in ("clean", "mixed"):
            with self.subTest(name=name):
                edits = [BatchEdit("edit", path, "left", "shared"),
                         BatchEdit("create", "src/copied.py", new="copied = True\n")]
                if name == "mixed":
                    edits.append(BatchEdit("edit", conflict, "0", "1"))
                worker = Mock(side_effect=[
                    TurnResult(True, 0, worker_state="completed", edits=tuple(edits)),
                    TurnResult(True, 0, worker_state="completed", edits=(BatchEdit("edit", conflict, "2", "3"),)),
                ])
                engine = WorktreeOccEngine(worker)
                engine.branch_configure(self.repo, name, BranchContract(max_attempts=2))
                run = engine.batch_init(self.repo, branch=name, run_id=name, slices=[dict(
                    slice_id="one", intent="Rename argument", verify_cmd=DEFAULT_VERIFY_CMD,
                    scope=dict(allowed=["src/**"]))])["run"]
                first = self.run_and_stage(engine, "one", run_id=name)
                child = Path(run["child_wt"])
                (child / path).write_text(base.replace("right", "shared"))
                if name == "mixed":
                    (child / conflict).write_text("choice = 2\n")
                commit_paths(child, "Concurrent argument rename", "src")
                target = _git.head(child)
                before = self.repo_state.run(name)["slices"]["one"]
                with self.assertRaises(BbxError) as failed:
                    engine.run_slice(self.repo, name, "one", rebase_target=True, auto_stage=True)
                self.assertEqual(failed.exception.code, "INVALID_EDITS")
                self.assertIn("function.py", str(failed.exception))
                self.assertEqual(self.repo_state.run(name)["slices"]["one"], before)
                self.assertEqual(_git.head(child), target)
                for ref in (first["staged_ref"], _git.imported_ref(name, "one")):
                    self.assertEqual(_git.ref_oid(self.repo, ref), first["pinned_oid"])
                worker.assert_called_once()
                (child / path).write_text(base.replace("right", "other"))
                commit_paths(child, "Use distinct argument", path)
                expected = base.replace("left", "shared").replace("right", "other")
                with patch.object(_candidate_tree, "check_python_syntax_batch",
                                  wraps=_candidate_tree.check_python_syntax_batch) as check:
                    retry = engine.run_slice(self.repo, name, "one", rebase_target=True, auto_stage=True)
                self.assertTrue(retry["staged"], retry)
                check.assert_any_call({path: expected.encode()})
                engine.land_batch(self.repo, name)
                self.assertEqual((child / path).read_text(), expected)
                if name == "mixed":
                    self.assertEqual((child / conflict).read_text(), "choice = 3\n")
                self.assertEqual(worker.call_count, 2 if name == "mixed" else 1)

    def test_divergent_renames_of_one_source_reject_rebase_without_dispatch(self):
        (self.repo / "src/input").write_text("shared content\n")
        commit_paths(self.repo, "Input", "src/input")
        worker = Mock(side_effect=self.unexpected_worker)
        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "one")
        args = self.repo, "batch", "one"
        engine.update_spec(*args, patch={"edits": [dict(op="rename", from_path="src/input", path="src/mine")]})
        staged = self.run_and_stage(engine, "one")
        child = Path(run["child_wt"])
        (child / "src/input").rename(child / "src/theirs")
        commit_paths(child, "Upstream rename", "src")
        before = self.repo_state.run("batch")["slices"]["one"]
        with self.assertRaises(BbxError) as conflict:
            engine.run_slice(*args, rebase_target=True)
        self.assertEqual(conflict.exception.code, "REBASE_NON_TEXT_CONFLICT")
        worker.assert_not_called()
        self.assertEqual(before["attempts_used"], 0)
        self.assertEqual(self.repo_state.run("batch")["slices"]["one"], before)
        self.assertEqual(_git.ref_oid(self.repo, staged["staged_ref"]), staged["staged_oid"])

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
        self.assertFalse(list((engine._config_dir / "context-leases").glob("*.json")))
        self.assertTrue(engine.run_slice(self.repo, "batch", "one", rebase_target=True, auto_stage=True)["staged"])
        engine.land_batch(self.repo, "batch")
        engine.settle_context_leases(self.unexpected_worker)

    def test_interrupted_inline_rebase_is_invisible_to_stable_dispatch(self):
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
        engine.settle_context_leases(self.unexpected_worker)
        item = self.repo_state.run("batch")["slices"]["one"]
        self.assertIsNone(item["pending_rebase"])
        self.assertEqual(item["pending_f3_rebase"]["target_tip"], _git.head(run["child_wt"]))
        state = self.repo_state
        snapshot = state.run("batch")
        with patch.dict(snapshot["slices"]["one"], pending_rebase=item["pending_f3_rebase"]):
            state.save_run(snapshot)
            with self.assertRaises(BbxError) as ambiguous:
                engine.recast_slice(self.repo, "batch", "one")
            self.assertEqual(ambiguous.exception.code, "REBASE_INTERRUPTED")
        state.save_run(snapshot)
        self.assertFalse(list((engine._config_dir / "context-leases").glob("*.json")))
        _git.publish_ref(self.repo, first["staged_ref"], self.base)
        with self.assertRaises(BbxError) as foreign:
            engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(foreign.exception.code, "STAGE_SHA_MISMATCH")
        self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), self.base)
        _git.publish_ref(self.repo, first["staged_ref"], first["staged_oid"])
        result = engine.recast_slice(self.repo, "batch", "one")
        self.assertEqual(result["abandoned_rebase"]["old_head_sha"], first["staged_oid"])
        self.assertNotIn("abandoned_imported_oid", result)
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
                self.assertIsNone(item["pending_f3_rebase"])
                self.assertEqual((item["attempts_used"], item["generation"]), (1, 2))
                self.assertEqual(item["base_sha"], _git.head(run["child_wt"]))
                recovered.land_batch(self.repo, name)

    def test_deadline_blocks_conflict_dispatch_but_allows_recast(self):
        deadline = time() + 3600
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2, deadline_ts=deadline))
        run = self.init(engine, "one")
        first = self.run_and_stage(engine, "one")
        child = Path(run["child_wt"])
        (child / "src/one.txt").write_text("other\n")
        command(child, "add", "src/one.txt")
        command(child, "commit", "-m", "Conflict")
        self.assertEqual(_git.ref_oid(self.repo, first["staged_ref"]), first["staged_oid"])
        with patch.object(_budget, "time", return_value=deadline):
            with self.assertRaises(BbxError) as expired:
                engine.run_slice(self.repo, "batch", "one", rebase_target=True)
            self.assertEqual(expired.exception.code, "BUDGET_DEADLINE_EXCEEDED")
            engine.recast_slice(self.repo, "batch", "one")
        engine.settle_context_leases(self.unexpected_worker)

    def test_changed_frozen_budget_blocks_rebase_but_allows_recast(self):
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2))
        run = self.init(engine, "one")
        first = self.run_and_stage(engine, "one")
        self.assertTrue(first["dynamic_read_pins"])
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=3))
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
        engine.settle_context_leases(self.unexpected_worker)
        engine.recast_slice(self.repo, "batch", "one")
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        after = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        engine.settle_context_leases(self.unexpected_worker)

    def shared_handoff(self, *others, first_command):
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
        run = self.init(engine, "first", "second", *others)
        engine.update_spec(self.repo, "batch", "first", patch={"verify_cmd": first_command})
        self.run_and_stage(engine, "first")
        engine.land_batch(self.repo, "batch", handoff=True)
        staged = self.run_and_stage(engine, "second")
        return engine, run, staged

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
