"""Shared fixtures for worktree OCC recast and rebase contracts."""

from pathlib import Path
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _candidate_tree, _git
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from contracts.primitives.batch_edits import BatchEdit
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccRebaseBase(OccTestBase):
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
