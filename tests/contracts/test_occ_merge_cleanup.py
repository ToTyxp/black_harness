"""Merge cleanup preserves dirty, locked, and open worktrees."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import unittest

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from contracts.runner_contract import TurnRequest
from tests.contracts._occ_test_base import OccTestBase, command, complete
from vocab import BbxError


class OccMergeCleanupExam(OccTestBase):
    def test_merge_cleanup_rejects_dirty_child_before_advancing_main(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        tracked = child / "base.txt"
        tracked.write_text("verified change\n", encoding="utf-8")
        command(child, "commit", "-am", "Verified change")
        verified = _git.head(child)

        def reject_dirty_child():
            with self.assertRaises(BbxError) as caught:
                engine.merge_main(self.repo, "delivery", verified, cleanup=True)
            self.assertEqual(caught.exception.code, "DIRTY_CHILD_WORKTREE")
            self.assertEqual(_git.head(self.repo), self.base)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "base\n")
            self.assertEqual(_git.head(child), verified)
            self.assertEqual(engine.status(self.repo)["merges"], [])

        untracked = child / "untracked.txt"
        untracked.touch()
        reject_dirty_child()
        untracked.unlink()
        tracked.write_text("unverified change\n", encoding="utf-8")
        reject_dirty_child()
        command(child, "add", "base.txt")
        reject_dirty_child()
        command(child, "restore", "--staged", "--worktree", "base.txt")

        merged = engine.merge_main(self.repo, "delivery", verified, cleanup=True)
        self.assertEqual(merged["main_after"], verified)
        self.assertEqual(_git.head(self.repo), verified)
        self.assertFalse(child.exists())

    def test_merge_cleanup_rejects_locked_child_before_advancing_main(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        command(child, "commit", "--allow-empty", "-m", "Verified change")
        verified = _git.head(child)
        _, state = _git.repository(self.repo)
        records = state.subdir("merges")
        before = list(records.iterdir()) if records.exists() else []

        for options in ((), ("--reason", "Keep checkout")):
            with self.subTest(options=options):
                command(self.repo, "worktree", "lock", *options, str(child))
                with self.assertRaises(BbxError) as caught:
                    engine.merge_main(self.repo, "delivery", verified, cleanup=True)
                self.assertEqual(caught.exception.code, "CHILD_WORKTREE_LOCKED")
                self.assertEqual(_git.head(self.repo), self.base)
                self.assertEqual(_git.head(child), verified)
                self.assertEqual(list(records.iterdir()) if records.exists() else [], before)
                command(self.repo, "worktree", "unlock", str(child))

    def test_merge_dispositions_and_gc_preserve_dirty_moved_and_open_clones(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "landed", "resolved", "dirty", "moved")
        open_run = self.init(engine, "open", run_id="still-open")
        paths = {sid: Path(item["wt_real"]) for sid, item in run["slices"].items()}
        staged = engine.run_slice(self.repo, "batch", "landed", auto_stage=True)
        self.assertTrue(staged["staged"])
        with ThreadPoolExecutor(max_workers=3) as workers:
            unresolved = workers.map(lambda sid: engine.run_slice(self.repo, "batch", sid),
                                     ("resolved", "dirty", "moved"))
            for result in unresolved:
                self.assertTrue(result["ok"])
        (paths["dirty"] / "untracked").touch()
        self.commit_content(
            TurnRequest(str(paths["moved"]), str(self.repo), '{"slice_id":"moved"}'),
            "src/new.txt", b"Later local commit\n",
            use_step_git=True,
        )
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_clones"], [])
        keep = _delivery.prepared_ref(run)
        _git.publish_ref(self.repo, keep, landed["landed_oid"])
        child = Path(run["child_wt"])
        (child / "src/resolved.txt").write_text("Coordinator resolution\n")
        command(child, "add", "src/resolved.txt")
        command(child, "commit", "-m", "Resolve remaining slices")
        verified = _git.head(child)
        merged = engine.merge_main(self.repo, "feat/delivery", verified)
        self.assertEqual(merged["slice_dispositions"], {"batch": {
            "landed": "engine_landed", "resolved": "coordinator_resolved",
            "dirty": "coordinator_resolved", "moved": "coordinator_resolved",
        }})
        self.assertEqual(engine.status(self.repo, "batch")["run"]["merged_verified_sha"], verified)
        with self.assertRaises(BbxError) as err:
            engine.run_slice(self.repo, "batch", "resolved")
        self.assertEqual(err.exception.code, "RUN_CLOSED")
        preview = engine.gc(self.repo)
        self.assertEqual(preview["removed_refs"], [])
        self.assertTrue(paths["resolved"].is_dir())
        collected = engine.gc(self.repo, apply=True)
        self.assertEqual(set(collected["removed_clones"]), {str(paths["landed"]), str(paths["resolved"])})
        self.assertIn(keep, collected["removed_refs"])
        self.assertIn(staged["staged_ref"], collected["removed_refs"])
        self.assertIn(_git.imported_ref("batch", "resolved"), collected["removed_refs"])
        for path in (paths["dirty"], paths["moved"], Path(open_run["slices"]["open"]["wt_real"])):
            self.assertTrue(path.is_dir())


if __name__ == "__main__":
    unittest.main()
