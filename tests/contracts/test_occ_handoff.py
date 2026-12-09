"""Worktree OCC contracts for shared paths, conflict isolation, and partial landing."""

from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from boxes.worktree_occ._state import file_lock
from tests.contracts._occ_test_base import OccTestBase, command, complete, parsed_prompt
from vocab import BbxError


class OccHandoffExam(OccTestBase):
    def add_shared_base(self):
        lines = [f"line {number}\n".encode() for number in range(40)]
        (self.repo / "src/shared.txt").write_bytes(b"".join(lines))
        command(self.repo, "add", ".")
        command(self.repo, "commit", "-m", "Shared base")
        return lines

    def test_handoff_recovers_under_policy_lock_and_never_advances_zero_slices(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "ready", "later")
        child = Path(run["child_wt"])
        _, state = _git.repository(self.repo)
        advance = _git.advance

        with patch.object(_git, "advance") as unexpected:
            empty = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertTrue(empty["partial"])
        self.assertFalse(empty["advanced"])
        self.assertIsNone(empty["landed_oid"])
        self.assertEqual(empty["pending_slices"], ["ready", "later"])
        self.assertIsNone(state.run("batch")["partial_landed"])
        self.assertTrue(engine.run_slice(self.repo, "batch", "ready", auto_stage=True)["staged"])

        def interrupted(*args, **kwargs):
            with self.assertRaises(BbxError) as err, file_lock(state.root / ".policy.lock", blocking=False):
                self.fail("Landing released its policy lock before publication")
            self.assertEqual(err.exception.code, "SLICE_LOCK_BUSY")
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_git, "advance", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        pending = state.run("batch")["pending_landing"]
        self.assertEqual(pending["mode"], "handoff")
        self.assertEqual(_git.head(child), pending["landed_oid"])
        with patch.object(_git, "advance") as unexpected:
            recovered = engine.land_batch(self.repo, "batch", handoff=True)
            zero = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertEqual(recovered["landed_oid"], pending["landed_oid"])
        self.assertIsNone(zero["landed_oid"])
        self.assertFalse(zero["advanced"])
        self.assertEqual(zero["pending_slices"], ["later"])
        self.assertIsNone(state.run("batch")["pending_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _delivery.prepared_ref(run)))
        self.assertTrue(engine.run_slice(self.repo, "batch", "later", auto_stage=True)["staged"])
        git = _git.git

        def after_checkout(repo, *args, **kwargs):
            result = git(repo, *args, **kwargs)
            if repo == child and args[:3] == ("read-tree", "-m", "-u"):
                raise KeyboardInterrupt
            return result

        with patch.object(_git, "git", side_effect=after_checkout), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(_git.head(child), recovered["landed_oid"])
        self.assertTrue((child / "src/later.txt").exists())
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertFalse(landed["partial"])
        self.assertEqual(set(landed["slice_heads"]), {"ready", "later"})
        self.assertIsNone(state.run("batch")["partial_landed"])

    def test_multi_commit_slice_is_atomic_when_later_commit_conflicts(self):
        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            if sid == "conflict":
                self.commit(request, destination="src/temporary.txt")
            dest = "src/temporary.txt" if sid == "independent" else "src/shared.txt"
            self.commit(request, destination=dest)
            return complete()

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "conflict", "independent")
        child = Path(run["child_wt"])
        batch = engine.run_batch(self.repo, "batch", auto_stage=True, max_attempts=1, head_start_sec=0)
        self.assertEqual([row["slice_id"] for row in batch["results"]], run["planned_slices"])
        for row in batch["results"]:
            self.assertTrue(row["staged"], row)
        with self.assertRaises(BbxError) as err:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(err.exception.code, "BATCH_CONFLICT")
        self.assertEqual(_git.head(child), self.base)
        receipt = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(receipt["conflicted_slices"], ["conflict"])
        self.assertEqual([entry["slice_id"] for entry in receipt["commit_map"]], ["first", "independent"])
        self.assertEqual((child / "src/temporary.txt").read_text(), "independent\n")
        with patch.object(_git, "advance") as unexpected:
            receipt = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertIsNone(receipt["landed_oid"])
        self.assertEqual(receipt["conflicted_slices"], ["conflict"])

    def test_merge_tree_merges_disjoint_hunks_and_rechecks_merged_blob(self):
        base_lines = self.add_shared_base()
        for name, size in (("disjoint", 8), ("oversized", 1024 * 1024 + 32)):
            with self.subTest(run=name):
                def worker(request):
                    first = parsed_prompt(request)["slice_id"] == "left"
                    lines = base_lines.copy()
                    lines[2 if first else 30] = b"A" * size + b"\n" if first else b"B" * size + b"\n"
                    self.commit_content(request, "src/shared.txt", b"".join(lines))
                    return complete()

                engine = WorktreeOccEngine(worker)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{name}", goal="Merge two hunks", run_id=name,
                    slices=[{"slice_id": sid, "intent": "Modify one hunk", "verify_cmd": "test -f src/shared.txt",
                             "scope": {"allowed": ["SRC/**"]}} for sid in ("left", "right")],
                )["run"]
                child = Path(run["child_wt"])
                batch = engine.run_batch(self.repo, name, auto_stage=True, max_attempts=1, head_start_sec=0)
                self.assertEqual([row["slice_id"] for row in batch["results"]], ["left", "right"])
                for row in batch["results"]:
                    self.assertTrue(row["staged"], row)
                if name == "oversized":
                    with self.assertRaises(BbxError) as err:
                        engine.land_batch(self.repo, name)
                    self.assertEqual(err.exception.code, "GIT_FENCE_DENY")
                    self.assertIn("exceeds 2 MiB", str(err.exception))
                    self.assertEqual(_git.head(child), run["base_sha"])
                else:
                    receipt = engine.land_batch(self.repo, name)
                    self.assertEqual(receipt["shared_paths_merged"], ["src/shared.txt"])
                    lines = (child / "src/shared.txt").read_bytes().splitlines()
                    self.assertEqual((lines[2], lines[30]), (b"A" * size, b"B" * size))

    def test_work_returns_partial_landing_for_conflicted_slice(self):
        def worker(request):
            self.commit(request, destination="src/shared.txt")
            return complete()

        engine = WorktreeOccEngine(worker)
        slices = [{"slice_id": sid, "intent": "Write shared file", "scope": {"allowed": ["src/**"]}}
                  for sid in ("first", "second")]
        result = engine.work(self.repo, branch="delivery", goal="Handoff", run_id="conflict", slices=slices, head_start_sec=0,
                             default_verify_cmd="test -f src/shared.txt")
        self.assertFalse(result["ok"], result)
        self.assertEqual(result["run_id"], "conflict")
        self.assertTrue(result["handoff"]["advanced"])
        self.assertTrue(result["handoff"]["partial"])
        self.assertEqual(result["handoff"]["conflicted_slices"], ["second"])
        self.assertEqual((Path(result["child_wt"]) / "src/shared.txt").read_text(encoding="utf-8"), "first\n")


if __name__ == "__main__":
    unittest.main()
