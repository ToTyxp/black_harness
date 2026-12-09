"""Resume an interrupted target rebase with independent Git objects."""

from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.security_guard.git_fence import check_git_fence
from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _git
from contracts.runner_contract import TurnResult
from tests.contracts._occ_test_base import OccTestBase, command, parsed_prompt


class OccTargetRebaseExam(OccTestBase):
    def test_rebase_target_recovers_with_loose_and_packed_objects_in_same_session(self):
        _, state = _git.repository(self.repo)
        for mode, file_count in (("loose", 1), ("pack", 120)):
            with self.subTest(mode=mode):
                calls = []

                def worker(request):
                    calls.append(request)
                    payload = parsed_prompt(request)
                    path = "src/original.txt" if payload["round_id"] == "r1" else "src/final.txt"
                    self.commit(request, destination=path)
                    return TurnResult(True, 0, session_id="kept-session", worker_state="completed")

                engine = WorktreeOccEngine(worker, git_fence=check_git_fence)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{mode}", goal="Recover target rebase", run_id=mode,
                    slices=[{"slice_id": "one", "intent": "Change the slice", "verify_cmd": "test -f base.txt",
                             "scope": {"allowed": ["src/**"]}}],
                )["run"]
                first = engine.run_slice(self.repo, mode, "one", auto_stage=True)
                self.assertTrue(first["staged"], first)
                wt = Path(run["slices"]["one"]["wt_real"])
                store = wt / ".task-tmp/step-repo.git"
                patch_file = wt / ".task-tmp/prior-slice.patch"
                child = Path(run["child_wt"])
                for index in range(file_count):
                    (child / f"target-{index}").write_text(f"Target content {index}\n")
                command(child, "add", ".")
                command(child, "commit", "-m", "Advance the target")
                target = _git.head(child)
                before_packs = set((store / "objects/pack").glob("*.pack"))
                (wt / "untracked").touch()
                git = _git.git

                def interrupted(repo, *args, **kwargs):
                    if repo == wt and args[:3] == ("checkout", "-f", "-B"):
                        if mode == "loose":
                            git(repo, *args, **kwargs)
                        raise KeyboardInterrupt
                    return git(repo, *args, **kwargs)

                with patch.object(_git, "git", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
                    engine.run_slice(self.repo, mode, "one", rebase_target=True)
                pending = state.run(mode)["slices"]["one"]["pending_rebase"]
                self.assertEqual(pending["session_id"], "kept-session")
                self.assertTrue(pending["patch_exported"])
                self.assertIn(b"src/original.txt", patch_file.read_bytes())
                patch_stat = patch_file.stat()
                self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
                self.assertFalse((wt / "untracked").exists())
                check_git_fence(store)
                if mode == "pack":
                    self.assertTrue(set((store / "objects/pack").glob("*.pack")) - before_packs)
                    self.assertEqual(_git.head(wt), first["staged_oid"])
                    expected_head = target
                else:
                    self.assertTrue((store / "objects" / target[:2] / target[2:]).is_file())
                    self.commit_content(
                        calls[0], "src/post-rebase.txt", b"Preserve work created after the reset\n",
                    )
                    expected_head = _git.head(wt)
                recovered = engine.run_slice(self.repo, mode, "one", rebase_target=True, auto_stage=True)
                self.assertTrue(recovered["staged"], recovered)
                self.assertEqual(calls[0].cwd, calls[1].cwd)
                self.assertEqual(calls[1].session_id, "kept-session")
                self.assertEqual(parsed_prompt(calls[1])["base_sha"], target)
                self.assertEqual(parsed_prompt(calls[1])["expected_head_sha"], expected_head)
                self.assertIn(".task-tmp/prior-slice.patch", parsed_prompt(calls[1])["note"])
                self.assertEqual(patch_file.stat().st_mtime_ns, patch_stat.st_mtime_ns)
                item = state.run(mode)["slices"]["one"]
                self.assertIsNone(item["pending_rebase"])
                self.assertEqual([row["base_sha"] for row in item["rounds"]], [self.base, target])
                self.assertEqual(len(recovered["full_commits"]), 2 if mode == "loose" else 1)
                landed = engine.land_batch(self.repo, mode)
                self.assertEqual(_git.head(child), landed["landed_oid"])
                self.assertTrue((child / "src/final.txt").is_file())


if __name__ == "__main__":
    unittest.main()
