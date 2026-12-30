"""Worktree OCC contracts for recasting virtual slices."""

from pathlib import Path
import subprocess
import sys
from time import time
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _budget, _candidate_tree, _git
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from contracts.primitives.batch_edits import BatchEdit
from tests.contracts._occ_rebase_base import OccRebaseBase
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, command, commit_paths, complete
from vocab import BbxError


class OccRecastExam(OccRebaseBase):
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
