"""Snapshot checkout isolation and branch contract publication."""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _clones, _delivery, _git
from boxes.worktree_occ._state import State, file_lock
from contracts.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, complete
from vocab import BbxError


class OccBranchSnapshotExam(OccTestBase):
    def test_cow_checkout_has_independent_files_and_objects(self):
        engine = WorktreeOccEngine(lambda _: complete())
        (self.repo / "base.txt").write_text("local edit\n", encoding="utf-8")
        with engine.create_cow_sandbox(self.repo) as checkout:
            self.assertEqual(command(checkout, "rev-parse", "HEAD").stdout.strip(), self.base)
            self.assertEqual((checkout / "base.txt").read_text(encoding="utf-8"), "base\n")
            (checkout / "base.txt").write_text("private\n", encoding="utf-8")
            obj = next(path for path in (checkout / ".git/objects").rglob("*") if path.is_file())
            self.assertEqual(obj.stat().st_nlink, 1)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "local edit\n")
        self.assertFalse(checkout.exists())

    def test_cow_from_delivery_worktree_carries_main_for_review_diff(self):
        engine = WorktreeOccEngine(lambda _: self.fail("Unexpected worker"))
        child = Path(engine.child_create(self.repo, "delivery").child_wt)
        (child / "base.txt").write_text("delivery change\n", encoding="utf-8")
        for staged in (False, True):
            with self.subTest(staged=staged):
                if staged:
                    command(child, "add", "base.txt")
                with self.assertRaises(BbxError) as dirty, engine.create_cow_sandbox(child):
                    self.fail("Opened a CoW diagnostic on uncommitted delivery changes")
                self.assertEqual(dirty.exception.code, "DIRTY_CHILD_WORKTREE")
        command(child, "commit", "-am", "Delivery change")
        (self.repo / "src/protected.txt").write_text("main change\n", encoding="utf-8")
        command(self.repo, "commit", "-am", "Advance main")
        expected = command(child, "diff", "refs/heads/main...HEAD").stdout
        self.assertIn("+delivery change\n", expected)

        with engine.create_cow_sandbox(child) as checkout:
            self.assertEqual(_git.head(checkout), _git.head(child))
            self.assertEqual(_git.ref_oid(checkout, _git.MAIN_REF), _git.head(self.repo))
            self.assertEqual(command(checkout, "diff", "refs/heads/main...HEAD").stdout, expected)

    def test_branch_snapshot_lock_order_and_policy_reentrancy(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        _, state = _git.repository(self.repo)
        with state.policy_lock():
            with patch("boxes.worktree_occ._state.file_lock", side_effect=AssertionError("second flock")):
                with state.policy_lock():
                    pass
            with self.assertRaises(BbxError) as busy, file_lock(state.root / ".policy.lock", blocking=False):
                self.fail("The policy lock was released by its nested context")
            self.assertEqual(busy.exception.code, "SLICE_LOCK_BUSY")

        stack = []
        acquisitions = set()
        ranks = {"slice_lock": 0, "run_lock": 1, "policy_lock": 2}

        def trace(name):
            original = getattr(State, name)

            @contextmanager
            def traced(*args, **kwargs):
                if stack:
                    self.assertLessEqual(ranks[stack[-1]], ranks[name], (stack, name))
                stack.append(name)
                acquisitions.add(tuple(stack))
                try:
                    with original(*args, **kwargs):
                        yield
                finally:
                    stack.pop()
            return traced

        create_worker = _clones.create_worker

        def clone_without_policy(*args, **kwargs):
            self.assertEqual(stack, ["slice_lock"])
            return create_worker(*args, **kwargs)

        with (patch.object(State, "policy_lock", trace("policy_lock")),
              patch.object(State, "run_lock", trace("run_lock")),
              patch.object(State, "slice_lock", trace("slice_lock")),
              patch.object(_clones, "create_worker", side_effect=clone_without_policy)):
            self.init(engine, "one")
            self.assertIn(("run_lock", "policy_lock"), acquisitions)
            self.assertTrue(engine.run_slice(self.repo, "batch", "one", auto_stage=True)["staged"])
            acquisitions.clear()
            with state.slice_lock("batch", "one"):
                self.assertTrue(engine.land_batch(self.repo, "batch")["advanced"])
            self.assertIn(("slice_lock", "run_lock", "policy_lock"), acquisitions)

            with engine.open_branch_review(self.repo, "delivery") as review:
                acquisitions.clear()
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                            agy_session_dir=str(self.root))
            self.assertEqual(acquisitions, {("policy_lock",)})

    def test_contract_upsert_rechecks_old_staged_slice_at_publication(self):
        def worker(request):
            self.commit(request)
            return complete()

        engine = WorktreeOccEngine(worker)
        contract = BranchContract(goal="Ship", gate="test -f base.txt", agy_session_dir=str(self.root))
        original = engine.branch_configure(self.repo, "delivery", contract)
        self.assertEqual(original.contract_version, 1)
        self.assertEqual(engine.branch_configure(self.repo, "delivery", contract), original)
        with engine.open_branch_review(self.repo, "delivery") as review:
            engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True})
        run = self.init(engine, "late")
        self.assertEqual(run["slices"]["late"]["spec"]["contract_version"], original.contract_version)
        self.assertTrue(engine.run_slice(self.repo, "batch", "late", auto_stage=True)["staged"])
        updated = replace(contract, protect=("src/late.txt",))
        prepare = _delivery._prepare

        def upsert_during_prepare(*args, **kwargs):
            snapshot = engine.branch_configure(self.repo, "delivery", updated)
            self.assertEqual(snapshot.instance_id, original.instance_id)
            self.assertEqual(snapshot.contract_version, 2)
            return prepare(*args, **kwargs)

        with (patch.object(_delivery, "_prepare", side_effect=upsert_during_prepare),
              self.assertRaises(BbxError) as rejected):
            engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(rejected.exception.code, "GIT_FENCE_DENY")
        self.assertIn("src/late.txt", str(rejected.exception))
        self.assertEqual(_git.head(run["child_wt"]), self.base)
        [status] = engine.status(self.repo)["branches"]
        self.assertEqual(status["review_status"], "CONTRACT_CHANGED")
        self.assertIsNone(status["plan"])
        self.assertEqual(status["goal"], updated.goal)
        self.assertEqual(status["gate"], updated.gate)
        self.assertEqual(status["protect"], list(updated.protect))
        self.assertEqual(engine.resolve_child_worktree(self.repo, "delivery").protect, updated.protect)
        self.assertEqual(self.init(engine, "late")["slices"]["late"]["spec"], run["slices"]["late"]["spec"])


if __name__ == "__main__":
    unittest.main()
