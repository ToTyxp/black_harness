"""Worktree OCC contracts for rebuilding slice clones."""

from pathlib import Path
import shutil
import unittest
from unittest.mock import patch

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from tests.contracts._occ_test_base import OccTestBase, command, complete
from vocab import BbxError


class OccRecastExam(OccTestBase):
    def test_reverify_and_recast_keep_committed_progress(self):
        turns = []

        def worker(request):
            self.commit(request)
            turns.append(_git.head(request.cwd))
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "retry")
        with self.verifier(return_value=3):
            bad = engine.run_slice(self.repo, "batch", "retry")
        self.assertEqual(bad["reason"], "VERIFY_NONZERO_EXIT", bad)
        spec = engine.update_spec(self.repo, "batch", "retry", patch={"intent": "Retry the check"})
        self.assertEqual(spec["spec_version"], 2)
        cast = engine.recast_slice(self.repo, "batch", "retry", reason="Restart")
        self.assertEqual(cast["previous_head_source"], "worktree")
        self.assertEqual(cast["previous_head_sha"], turns[0])
        self.assertNotIn("damaged_reason", cast)
        self.assertEqual(command(Path(cast["archive"]), "rev-parse", "HEAD").stdout.strip(), turns[0])
        self.assertEqual(command(Path(run["slices"]["retry"]["wt_real"]), "rev-parse", "HEAD").stdout.strip(), self.base)
        with self.verifier(return_value=3):
            engine.run_slice(self.repo, "batch", "retry", expect_round=1)
        with self.verifier(side_effect=self.verify_output):
            verified = engine.reverify_slice(self.repo, "batch", "retry", expect_round=2, auto_stage=True)
        self.assertTrue(verified["staged"], verified)
        self.assertEqual(verified["staged_oid"], turns[1])
        self.assertEqual(len(turns), 2)

    def test_recast_archives_broken_store_and_resumes_rebuilding_from_base(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker, git_fence=check_git_fence)
        run = self.init(engine, "damaged", "ledger")
        slice_dir = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        shutil.rmtree(slice_dir / ".task-tmp/step-repo.git")
        (slice_dir / "unsaved").write_text("keep this")
        rename = Path.rename

        def interrupt(source, target):
            if target == slice_dir:
                raise KeyboardInterrupt
            return rename(source, target)

        with patch.object(Path, "rename", interrupt), self.assertRaises(KeyboardInterrupt):
            engine.recast_slice(self.repo, "batch", "damaged")
        pending = engine.status(self.repo, "batch")["run"]["slices"]["damaged"]["pending_recast"]
        archive = Path(pending["archive"])
        self.assertEqual((archive / "unsaved").read_text(), "keep this")
        self.assertFalse((archive / ".task-tmp/step-repo.git").exists())
        self.assertFalse(slice_dir.exists())
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(recovered["archive"], str(archive))
        self.assertEqual(recovered["previous_head_source"], "imported_ref")
        self.assertEqual(recovered["previous_head_sha"], completed["head_sha"])
        self.assertEqual(recovered["damaged_reason"], "WORKER_GIT_DENY")
        self.assertEqual(_git.head(slice_dir), self.base)
        self.assertTrue(_git.clean(slice_dir, worker=True))
        self.assertTrue(engine.run_slice(self.repo, "batch", "damaged")["ok"])

        ledger_dir = Path(run["slices"]["ledger"]["wt_real"])
        shutil.rmtree(ledger_dir / ".task-tmp/step-repo.git")
        recovered = engine.recast_slice(self.repo, "batch", "ledger")
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(_git.head(ledger_dir), self.base)

    def test_damaged_recast_uses_ledger_head_after_rebuild(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "damaged")
        wt = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        imported = _git.imported_ref("batch", "damaged")
        self.assertEqual(_git.ref_oid(self.repo, imported), completed["head_sha"])

        rebuilt = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(rebuilt["head_sha"], self.base)
        shutil.rmtree(wt / ".task-tmp/step-repo.git")
        with patch.object(Path, "rename", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            engine.recast_slice(self.repo, "batch", "damaged")
        _, state = _git.repository(self.repo)
        ledger = state.run("batch")
        pending = ledger["slices"]["damaged"]["pending_recast"]
        self.assertEqual(pending["previous_head_sha"], self.base)
        self.assertEqual(pending["previous_head_source"], "ledger")

        # Resume a pending record written by a recast that used the stale ref.
        pending.update(previous_head_sha=completed["head_sha"], previous_head_source="imported_ref")
        state.save_run(ledger)
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertEqual(recovered["damaged_reason"], "WORKER_GIT_DENY")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertEqual(_git.head(wt), self.base)

    def test_recast_rejects_a_worktree_path_mismatched_in_the_ledger(self):
        engine = WorktreeOccEngine(lambda _: complete())
        self.init(engine, "alpha", "beta")
        _, state = _git.repository(self.repo)
        run = state.run("batch")
        other = run["slices"]["beta"]["wt_real"]
        run["slices"]["alpha"]["wt_real"] = other
        state.save_run(run)
        with self.assertRaises(BbxError) as caught:
            engine.recast_slice(self.repo, "batch", "alpha")
        self.assertEqual(caught.exception.code, "WORKER_PATH_DENY")
        self.assertTrue(Path(other).is_dir())
        self.assertIsNone(state.run("batch")["slices"]["alpha"]["pending_recast"])


if __name__ == "__main__":
    unittest.main()
