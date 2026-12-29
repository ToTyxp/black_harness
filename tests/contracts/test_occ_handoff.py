"""Worktree OCC contracts for shared paths, conflict isolation, and partial landing."""

from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _landing, _git
from boxes.worktree_occ._state import file_lock
from boxes.worktree_occ.hooks.rules import BLOB_LIMIT
from contracts.policies.guard_policy import get_guard_policy
from tests.contracts._occ_test_base import OccTestBase, commit_paths, complete, parsed_prompt
from vocab import BbxError


class OccHandoffExam(OccTestBase):
    def add_shared_base(self):
        lines = [f"line {number}\n".encode() for number in range(40)]
        (self.repo / "src/shared.txt").write_bytes(b"".join(lines))
        commit_paths(self.repo, "Shared base", ".")
        return lines

    def test_handoff_recovers_under_policy_lock_and_never_advances_zero_slices(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "ready", "later")
        child = Path(run["child_wt"])
        state = self.repo_state
        advance = _git.advance

        with patch.object(_git, "advance") as unexpected:
            empty = engine.land_batch(self.repo, "batch", handoff=True)
            unexpected.assert_not_called()
        self.assertTrue(empty["partial"])
        self.assertFalse(empty["advanced"])
        self.assertIsNone(empty["landed_oid"])
        self.assertEqual(empty["pending_slices"], ["ready", "later"])
        self.assertIsNone(state.run("batch")["partial_landed"])
        self.run_and_stage(engine, "ready")

        def interrupted(*args, **kwargs):
            with self.assertRaises(BbxError) as err, file_lock(state.root / ".policy.lock", blocking=False):
                self.fail("Landing released its policy lock before publication")
            self.assertEqual(err.exception.code, "SLICE_LOCK_BUSY")
            advance(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(_git, "advance", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        pending = state.run("batch")["pending_f3_landing"]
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
        self.assertIsNone(state.run("batch")["pending_f3_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))
        self.run_and_stage(engine, "later")
        with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(_git.head(child), recovered["landed_oid"])
        self.assertTrue((child / "src/later.txt").exists())
        landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertFalse(landed["partial"])
        self.assertEqual(set(landed["slice_heads"]), {"ready", "later"})
        self.assertIsNone(state.run("batch")["partial_landed"])

    def test_unpublished_handoff_cannot_downgrade_full_retry(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "ready", "later")
        child = Path(run["child_wt"])
        self.run_and_stage(engine, "ready")
        with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        with self.assertRaises(BbxError) as caught:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(caught.exception.code, "SLICES_NOT_STAGED")
        self.assertEqual(_git.head(child), run["base_sha"])
        self.assertFalse((child / "src/ready.txt").exists())
        self.assertIsNone(self.repo_state.run("batch")["pending_f3_landing"])
        self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))
        self.assertTrue(engine.land_batch(self.repo, "batch", handoff=True)["partial"])

    def test_unpublished_full_retry_uses_requested_mode(self):
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "ready")
        child = Path(run["child_wt"])
        self.run_and_stage(engine, "ready")
        with self.interrupt_after_checkout(child), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch")
        self.assertEqual(self.repo_state.run("batch")["pending_f3_landing"]["mode"], "full")
        self.assertEqual(_git.head(child), run["base_sha"])

        # Checkout restoration also calls read-tree. Interrupt only the new publication.
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            engine.land_batch(self.repo, "batch", handoff=True)
        pending = self.repo_state.run("batch")["pending_f3_landing"]
        self.assertEqual(pending["mode"], "handoff")
        self.assertEqual(_git.head(child), pending["landed_oid"])
        with patch.object(_git, "advance") as advance:
            result = engine.land_batch(self.repo, "batch")
            advance.assert_not_called()
        self.assertEqual(result["mode"], "handoff")
        self.assertEqual(result["landed_oid"], pending["landed_oid"])
        self.assertIsNone(self.repo_state.run("batch")["pending_f3_landing"])

    def test_handoff_isolates_reader_of_prior_slice_and_allows_recast(self):
        dependency = "src/writer.txt"
        (self.repo / dependency).write_text("old")
        commit_paths(self.repo, "Dependency", dependency)
        engine = WorktreeOccEngine(self.edit_worker)
        run = self.init(engine, "writer", "reader", "other")
        engine.update_spec(self.repo, "batch", "reader", patch={"context_refs": [dependency]})
        for sid in run["planned_slices"]:
            self.run_and_stage(engine, sid)
        child = Path(run["child_wt"])
        with self.assertRaises(BbxError) as drift:
            engine.land_batch(self.repo, "batch")
        self.assertEqual(drift.exception.code, "API_PIN_DRIFT")
        self.assertEqual(_git.head(child), run["base_sha"])
        result = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(set(result["slice_heads"]), {"writer", "other"})
        self.assertEqual(result["conflicted_slices"], ["reader"])
        diagnostic = result["conflict_diagnostics"]["reader"]
        self.assertEqual((diagnostic["code"], diagnostic["error"]), ("API_PIN_DRIFT", dependency))
        self.assertFalse((child / "src/reader.txt").exists())
        self.assertEqual((child / dependency).read_text(), "writer\n")
        engine.settle_context_leases(self.unexpected_worker)
        engine.recast_slice(self.repo, "batch", "reader")
        engine.settle_context_leases(self.unexpected_worker)
        retry = engine.run_slice(self.repo, "batch", "reader", rebase_target=True, auto_stage=True)
        self.assertTrue(retry["staged"], retry)
        self.assertEqual(retry["base_sha"], result["landed_oid"])
        self.assertFalse(engine.land_batch(self.repo, "batch")["partial"])

    def test_multi_file_slice_is_atomic_when_one_file_conflicts(self):
        def worker(request):
            sid = parsed_prompt(request)["slice_id"]
            dest = "src/temporary.txt" if sid == "independent" else "src/shared.txt"
            return complete(request, dest, "src/temporary.txt") if sid == "conflict" else complete(request, dest)

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "conflict", "independent")
        child = Path(run["child_wt"])
        for sid in run["planned_slices"]:
            self.run_and_stage(engine, sid)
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

    def test_python_merge_isolates_the_slice_introducing_duplicate_arguments(self):
        path = "src/function.py"
        base = "def f(left,\n    # separate hunks\n    right):\n    pass\n"
        (self.repo / path).write_text(base)
        commit_paths(self.repo, "Python input", path)
        for name, second in (("invalid", "shared"), ("valid", "other")):
            with self.subTest(name=name):
                def worker(request):
                    sid = parsed_prompt(request)["slice_id"]
                    text = base.replace(sid, "shared" if sid == "left" else second)
                    return complete(request, path, contents={path: text})

                engine = WorktreeOccEngine(worker)
                run = engine.batch_init(self.repo, branch=name, run_id=name, slices=[dict(
                    slice_id=sid, intent="Rename argument", verify_cmd="test -f base.txt",
                    scope=dict(allowed=[path])) for sid in ("left", "right")])["run"]
                child = Path(run["child_wt"])
                left, right = [self.run_and_stage(engine, sid, run_id=name) for sid in ("left", "right")]
                if name == "invalid":
                    with self.assertRaises(BbxError) as failed:
                        engine.land_batch(self.repo, name)
                    self.assertEqual(failed.exception.code, "BATCH_CONFLICT")
                    self.assertIn("function.py", str(failed.exception))
                    self.assertEqual(_git.head(child), run["base_sha"])
                    self.assertIsNone(_git.ref_oid(self.repo, _landing.prepared_ref(run)))
                    receipt = engine.land_batch(self.repo, name, handoff=True)
                    self.assertEqual(receipt["conflicted_slices"], ["right"])
                    self.assertIn("function.py", receipt["conflict_diagnostics"]["right"]["error"])
                    self.assertEqual(_git.head(child), left["staged_oid"])
                    self.assertEqual(_git.ref_oid(self.repo, right["staged_ref"]), right["staged_oid"])
                    self.assertEqual((child / path).read_text(), base.replace("left", "shared"))
                else:
                    receipt = engine.land_batch(self.repo, name)
                    self.assertEqual(receipt["shared_paths_merged"], [path])
                    self.assertEqual((child / path).read_text(), base.replace("left", "shared").replace("right", second))

    def test_merge_tree_merges_disjoint_hunks_and_rechecks_merged_blob(self):
        base_lines = self.add_shared_base()
        limit = get_guard_policy().limits.max_blob_bytes
        for name, size in (("disjoint", 8), ("oversized", limit // 2 + 1)):
            with self.subTest(run=name):
                def worker(request):
                    first = parsed_prompt(request)["slice_id"] == "left"
                    lines = base_lines.copy()
                    lines[2 if first else 30] = b"A" * size + b"\n" if first else b"B" * size + b"\n"
                    return complete(request, "src/shared.txt", contents={"src/shared.txt": b"".join(lines).decode()})

                engine = WorktreeOccEngine(worker)
                run = engine.batch_init(
                    self.repo, branch=f"feat/{name}", goal="Merge two hunks", run_id=name,
                    slices=[{"slice_id": sid, "intent": "Modify one hunk", "verify_cmd": "test -f src/shared.txt",
                             "scope": {"allowed": ["SRC/**"]}} for sid in ("left", "right")],
                )["run"]
                child = Path(run["child_wt"])
                for sid in run["planned_slices"]:
                    self.run_and_stage(engine, sid, run_id=name)
                if name == "oversized":
                    with self.assertRaises(BbxError) as err:
                        engine.land_batch(self.repo, name)
                    self.assertEqual(err.exception.code, "GIT_FENCE_DENY")
                    self.assertIn(f"exceeds {BLOB_LIMIT}", str(err.exception))
                    self.assertEqual(_git.head(child), run["base_sha"])
                else:
                    receipt = engine.land_batch(self.repo, name)
                    self.assertEqual(receipt["shared_paths_merged"], ["src/shared.txt"])
                    lines = (child / "src/shared.txt").read_bytes().splitlines()
                    self.assertEqual((lines[2], lines[30]), (b"A" * size, b"B" * size))

    def test_handoff_returns_partial_landing_for_conflicted_slice(self):
        def worker(request):
            return complete(request, "src/shared.txt")

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "first", "second", run_id="conflict", command_line="test -f src/shared.txt")
        for sid in run["planned_slices"]:
            self.run_and_stage(engine, sid, run_id="conflict")
        result = engine.land_batch(self.repo, "conflict", handoff=True)
        self.assertEqual(result["run_id"], "conflict")
        self.assertTrue(result["advanced"])
        self.assertTrue(result["partial"])
        self.assertEqual(result["conflicted_slices"], ["second"])
        self.assertEqual((Path(run["child_wt"]) / "src/shared.txt").read_text(encoding="utf-8"), "first\n")


if __name__ == "__main__":
    unittest.main()
