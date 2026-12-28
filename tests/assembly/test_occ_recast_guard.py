"""Recast virtual slices without touching a checkout."""

from pathlib import Path

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from tests.contracts._occ_test_base import OccTestBase


class OccRecastGuardExam(OccTestBase):
    def test_recast_retains_imported_head_and_resets_virtual_slice(self):
        engine = WorktreeOccEngine(self.edit_worker, git_fence=check_git_fence)
        run = self.init(engine, "damaged", "ledger")
        slice_dir = Path(run["slices"]["damaged"]["wt_real"])
        completed = engine.run_slice(self.repo, "batch", "damaged")
        self.assertTrue(completed["ok"], completed)
        self.assertFalse(slice_dir.exists())
        recovered = engine.recast_slice(self.repo, "batch", "damaged")
        self.assertIsNone(recovered["archive"])
        self.assertEqual(recovered["previous_head_source"], "imported_ref")
        self.assertEqual(recovered["previous_head_sha"], completed["head_sha"])
        self.assertEqual(recovered["head_sha"], self.base)
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "damaged")), completed["head_sha"])
        self.assertFalse(slice_dir.exists())
        self.assertTrue(engine.run_slice(self.repo, "batch", "damaged")["ok"])

        ledger_dir = Path(run["slices"]["ledger"]["wt_real"])
        recovered = engine.recast_slice(self.repo, "batch", "ledger")
        self.assertEqual(recovered["previous_head_source"], "ledger")
        self.assertEqual(recovered["previous_head_sha"], self.base)
        self.assertEqual(recovered["head_sha"], self.base)
        self.assertFalse(ledger_dir.exists())
