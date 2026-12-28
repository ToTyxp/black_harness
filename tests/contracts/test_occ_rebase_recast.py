"""Worktree OCC contracts for recasting virtual slices."""

from pathlib import Path
import unittest

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from tests.contracts._occ_test_base import OccTestBase, complete, parsed_prompt
from vocab import BbxError


class OccRecastExam(OccTestBase):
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
