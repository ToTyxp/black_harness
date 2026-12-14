"""Resume an interrupted target rebase with independent Git objects."""

from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git, _jj_backend
from tests.contracts._occ_test_base import OccTestBase, commit_paths, complete, parsed_prompt


class OccTargetRebaseExam(OccTestBase):
    def test_rebase_target_recovers_with_loose_and_packed_objects_in_same_session(self):
        state = self.repo_state
        for mode, file_count in (("loose", 1), ("pack", 120)):
            with self.subTest(mode=mode):
                calls = []

                def worker(request):
                    calls.append(request)
                    payload = parsed_prompt(request)
                    path = "src/original.txt" if payload["round_id"] == "r1" else "src/final.txt"
                    self.edit(request, destination=path)
                    return complete(request, path, session_id="kept-session")

                engine = WorktreeOccEngine(worker, git_fence=check_git_fence)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{mode}", goal="Recover target rebase", run_id=mode,
                    slices=[{"slice_id": "one", "intent": "Change the slice", "verify_cmd": "test -f base.txt",
                             "scope": {"allowed": ["src/**"]}}],
                )["run"]
                first = self.run_and_stage(engine, "one", run_id=mode)
                wt = Path(run["slices"]["one"]["wt_real"])
                store = Path(_git.line(wt, "rev-parse", "--path-format=absolute", "--git-common-dir"))
                patch_file = wt / ".task-tmp/prior-slice.patch"
                child = Path(run["child_wt"])
                for index in range(file_count):
                    (child / f"target-{index}").write_text(f"Target content {index}\n")
                commit_paths(child, "Advance the target", ".")
                target = _git.head(child)
                (wt / "untracked").touch()
                rebuild = _jj_backend.rebuild

                def interrupted(*args):
                    rebuild(*args)
                    raise KeyboardInterrupt

                with patch.object(_jj_backend, "rebuild", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                    engine.run_slice(self.repo, mode, "one", rebase_target=True)
                pending = state.run(mode)["slices"]["one"]["pending_rebase"]
                self.assertEqual(pending["session_id"], "kept-session")
                self.assertTrue((Path(pending["archive"]) / "untracked").is_file())
                self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
                self.assertFalse((wt / "untracked").exists())
                check_git_fence(store)
                self.assertEqual(_git.head(wt), target)
                self.write_content(calls[0], "src/post-rebase.txt", b"Preserve work after reset\n")
                recovered = engine.run_slice(self.repo, mode, "one", rebase_target=True, auto_stage=True)
                self.assertTrue(recovered["staged"], recovered)
                self.assertEqual(calls[0].cwd, calls[1].cwd)
                self.assertEqual(calls[1].session_id, "kept-session")
                self.assertEqual(parsed_prompt(calls[1])["base_sha"], target)
                self.assertEqual(parsed_prompt(calls[1])["expected_head_sha"], target)
                self.assertIn(".task-tmp/prior-slice.patch", parsed_prompt(calls[1])["note"])
                self.assertIn(b"src/original.txt", patch_file.read_bytes())
                self.assertTrue((wt / "src/post-rebase.txt").exists())
                item = state.run(mode)["slices"]["one"]
                self.assertIsNone(item["pending_rebase"])
                self.assertEqual((recovered["generation"], recovered["attempt_no"], item["attempts_used"]), (2, 2, 2))
                self.assertNotEqual(calls[0].budget.attempt_id, calls[1].budget.attempt_id)
                self.assertEqual([row["base_sha"] for row in item["rounds"]], [self.base, target])
                self.assertEqual(len(recovered["full_commits"]), 1)
                landed = engine.land_batch(self.repo, mode)
                self.assertEqual(_git.head(child), landed["landed_oid"])
                self.assertTrue((child / "src/final.txt").is_file())


if __name__ == "__main__":
    unittest.main()
