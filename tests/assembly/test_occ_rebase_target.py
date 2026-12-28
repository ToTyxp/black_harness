"""Rebase a clean candidate without another worker turn."""

from pathlib import Path
import unittest
from unittest.mock import Mock

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete, interrupt_at_staged_ref


class OccTargetRebaseExam(OccTestBase):
    def test_rebase_target_replays_loose_and_packed_objects_without_dispatch(self):
        state = self.repo_state
        for mode, file_count in (("loose", 1), ("pack", 120)):
            with self.subTest(mode=mode):
                worker = Mock(side_effect=lambda request: complete(request, "src/original.txt"))
                engine = WorktreeOccEngine(worker, git_fence=check_git_fence)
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


if __name__ == "__main__":
    unittest.main()
