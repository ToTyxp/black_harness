"""Delivery branch identity and run binding contracts."""

from contextlib import contextmanager
from dataclasses import replace
import os
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _delivery, _git
from boxes.worktree_occ._state import State, write_json
from contracts.ports.worktree_contract import (
    STATUS_GOAL_PREVIEW_CHARS, STATUS_RUNS_LIMIT, STATUS_SLICE_PREVIEW_LIMIT, BranchContract,
    ObserverLease, ObserverMerge, ObserverRun, ObserverWorktreeStatus,
)
from tests.contracts._occ_test_base import OccTestBase, command
from vocab import BbxError


class OccBranchBindingExam(OccTestBase):
    def test_checkout_requires_normal_index_entries_and_no_untracked_files(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            command(self.repo, "update-index", f"--{flag}", "base.txt")
            self.assertFalse(_git.clean(self.repo, expected=self.base))
            command(self.repo, "update-index", f"--no-{flag}", "base.txt")
        self.assertTrue(_git.clean(self.repo, expected=self.base))
        (self.repo / "src/new.txt").touch()
        self.assertFalse(_git.clean(self.repo, expected=self.base))

    def test_ref_lookup_is_exact_and_rejects_live_and_dangling_aliases(self):
        parent = "refs/heads/feat/group"
        command(self.repo, "branch", "feat/group/child", self.base)
        self.assertIsNone(_git.ref_oid(self.repo, parent))
        self.assertEqual(_git.ref_oid(self.repo, parent + "/child"), self.base)
        alias = "refs/heads/feat/alias"
        for target in ("refs/heads/main", "refs/heads/absent"):
            command(self.repo, "symbolic-ref", alias, target)
            with self.assertRaises(BbxError) as caught:
                _git.ref_oid(self.repo, alias)
            self.assertEqual(caught.exception.code, "SYMBOLIC_REF_DENY")

    def test_legacy_branch_snapshot_and_gc_recheck_under_lock(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        child = engine.branch_configure(self.repo, "delivery", BranchContract())
        target = child.target_ref
        branch = target.removeprefix("refs/heads/")
        state = self.repo_state
        path = _delivery._instance_path(state, target)
        write_json(path, {"target_ref": target, "instance_id": child.instance_id})
        legacy = _delivery.load_branch_snapshot(state, target)
        self.assertFalse(legacy.contract.configured)
        self.assertEqual(legacy.contract_version, 1)
        with engine.open_branch_review(self.repo, "delivery") as review:
            self.assertEqual(review.instance_id, legacy.instance_id)
            self.assertFalse(review.contract.configured)
        status = engine.resolve_child_worktree(self.repo, target)
        command(self.repo, "worktree", "remove", str(status.child_wt))
        command(self.repo, "branch", "-D", branch)
        self.assertTrue(engine.gc(self.repo)["branches"][0]["reclaimable"])

        original_lock = State.policy_lock

        @contextmanager
        def restore_ref_before_lock(locked_state):
            _git.publish_ref(self.repo, target, self.base)
            with original_lock(locked_state):
                yield

        with patch.object(State, "policy_lock", restore_ref_before_lock):
            self.assertEqual(engine.gc(self.repo, apply=True)["removed_branches"], [])
        self.assertEqual(_delivery.load_branch_snapshot(state, target), legacy)
        command(self.repo, "branch", "-D", branch)

        @contextmanager
        def replace_snapshot_before_lock(locked_state):
            with original_lock(locked_state):
                _delivery.save_branch_snapshot(state, replace(legacy, instance_id="inst_replacement"))
                yield

        with patch.object(State, "policy_lock", replace_snapshot_before_lock):
            self.assertEqual(engine.gc(self.repo, apply=True)["removed_branches"], [])
        self.assertEqual(engine.gc(self.repo, apply=True)["removed_branches"], [target])
        self.assertFalse(path.exists())

    def test_child_ref_prefixes_slugs_and_rejects_non_feature_refs(self):
        for branch in ("delivery", "feat/delivery", "refs/heads/feat/delivery"):
            with self.subTest(branch=branch):
                self.assertEqual(_delivery.child_ref(branch), "refs/heads/feat/delivery")
        for branch, code in (("main", "MAIN_BRANCH_DENY"), ("MAIN", "MAIN_BRANCH_DENY"),
                             ("refs/heads/main", "MAIN_BRANCH_DENY"), ("HEAD", "BAD_BRANCH"),
                             ("bugfix/x", "BAD_CHILD_BRANCH"), ("refs/heads/delivery", "BAD_CHILD_BRANCH")):
            with self.subTest(branch=branch), self.assertRaises(BbxError) as err:
                _delivery.child_ref(branch)
            self.assertEqual(err.exception.code, code)

    def test_resolve_child_worktree_requires_the_managed_registration(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        status = engine.resolve_child_worktree(self.repo, "delivery")
        self.assertFalse(status.registered)
        self.assertFalse(status.child_wt.exists())
        self.assertIsNone(engine.resolve_child_worktree(self.repo, "main"))
        self.assertIsNone(engine.resolve_child_worktree(self.root, "delivery"))

        child = engine.branch_configure(self.repo, "delivery", BranchContract())
        branch = child.target_ref.removeprefix("refs/heads/")
        registered = engine.resolve_child_worktree(self.repo, child.target_ref)
        self.assertEqual(registered.child_wt, status.child_wt)
        self.assertTrue(registered.registered)
        self.assertEqual(engine.resolve_child_worktree(status.child_wt, branch), registered)

        duplicate = self.root / "duplicate"
        command(self.repo, "worktree", "add", "--force", str(duplicate), branch)
        self.assertEqual(engine.resolve_child_worktree(self.repo, branch), status)
        command(self.repo, "worktree", "remove", str(duplicate))
        self.assertEqual(engine.resolve_child_worktree(self.repo, branch), registered)

        moved = status.child_wt.rename(self.root / "moved")
        status.child_wt.symlink_to(moved, target_is_directory=True)
        self.assertEqual(engine.resolve_child_worktree(self.repo, branch), status)

    def test_run_matches_only_its_current_branch_instance(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        run = self.init(engine, "one")
        engine.branch_configure(self.repo, "other", BranchContract())
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery"))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "other"))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "main"))
        self.assertFalse(engine.run_matches_branch(self.repo, "missing", "delivery"))
        self.assertFalse(engine.run_matches_branch(self.repo, "../batch", "delivery"))
        self.assertFalse(engine.run_matches_branch(self.root, "batch", "delivery"))

        command(self.repo, "worktree", "remove", run["child_wt"])
        command(self.repo, "branch", "-D", "feat/delivery")
        recreated = engine.branch_configure(self.repo, "delivery", BranchContract())
        self.assertNotEqual(recreated.instance_id, run["instance_id"])
        self.assertEqual(str(engine.resolve_child_worktree(self.repo, "delivery").child_wt), run["child_wt"])
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery"))

    def test_run_binding_requires_protection_in_every_current_and_staged_spec(self):
        engine = WorktreeOccEngine(self.edit_worker)
        self.init(engine, "legacy", "current")
        required = (" SRC/PROTECTED.TXT ", "docs/")
        protected_scope = {"allowed": ["src/**"], "protected": ["src/protected.txt", "DOCS/**"]}
        engine.update_spec(self.repo, "batch", "current", patch={"scope": protected_scope})
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery", (required[0],)))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", required))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", ("../docs",)))

        self.run_and_stage(engine, "legacy")
        # Model a stored run whose current protection was strengthened after staging.
        state = self.repo_state
        run = state.run("batch")
        run["slices"]["legacy"]["spec"]["scope"] = protected_scope
        state.save_run(run)
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery", (required[0],)))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", required))

    def test_observer_does_not_initialize_missing_state_or_lock_workspaces(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        empty = ObserverWorktreeStatus()
        missing = self.root / "missing"
        with patch.object(State, "policy_lock", side_effect=AssertionError("observer acquired a lock")):
            for repo in (None, missing, self.home, self.repo):
                self.assertEqual(engine.observer_status(repo), empty)
        self.assertFalse(missing.exists())
        self.assertFalse(self.repo_state.root.exists())

    def test_observer_isolates_bad_records_and_limits_redacted_rows_independently(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        state = self.repo_state
        runs, merges = state.subdir("runs", create=True), state.subdir("merges", create=True)
        private = {"plan": "/private/plan", "protect": ["secret/**"], "child_wt": "/private/checkout"}
        write_json(runs / "first.json", {
            "run_id": "first", "goal": "Deliver", "planned_slices": ["a", "b"],
            "slices": {"a": {"staged_oid": self.base, "lease": {
                "lease_id": "claimed", "job_pid": os.getpid(), "state": "ACTIVE", "detail": "secret",
                "branch": "feat/test", "instance_id": "private", "slice_id": "a", "run_id": "first", "generation": 1,
            }}}, "landed": {"ts": "2026-01-02"}, "ts": "2026-01-01", **private,
        })
        write_json(runs / "second.json", {
            "run_id": "second", "partial_landed": {"landed_oid": self.base},
            "publication_leases": [{"lease_id": "lost", "state": "ACTIVE", "generation": 2,
                                    "branch": "feat/test", "instance_id": "private", "slice_id": "b",
                                    "run_id": "second", **private}],
        })
        write_json(merges / "a.json", {"main_after": self.base, "run_ids": ["first"], **private})
        write_json(merges / "b.json", {"verified_sha": self.base, "merged_at": "2026-01-03", **private})
        for path in (runs / "second.json", merges / "a.json"):
            os.utime(path, ns=(1_000_000_001, 1_000_000_001))
        (runs / "broken.json").write_bytes(b"{")
        (merges / "broken.json").write_bytes(b"[]")
        write_json(merges / "nested.json", {"run_ids": [private]})

        def snapshot():
            return {path: path.stat().st_mtime_ns for path in state.root.rglob("*")}

        before = snapshot()
        result = engine.observer_status(self.repo)
        stamp = "1970-01-01T00:00:01+00:00"
        self.assertEqual(result, ObserverWorktreeStatus(
            runs=(ObserverRun("first", "Deliver", 1, 2, "batch_landed", "2026-01-02"),
                  ObserverRun("second", "", 0, 0, "batch_partial_landed", stamp)),
            merges=(ObserverMerge("2026-01-03", verified_sha=self.base),
                    ObserverMerge(stamp, main_after=self.base, run_ids=("first",))),
            leases=(ObserverLease("lost", "UNKNOWN", "feat/test", "second", "b", 2),
                    ObserverLease("claimed", "ACTIVE", "feat/test", "first", "a", 1)),
            corrupt_runs=1, corrupt_merges=2,
        ))
        limited = engine.observer_status(self.repo, limit=1)
        self.assertEqual(limited, replace(result, runs=result.runs[:1], merges=result.merges[:1],
                                          leases=result.leases[:1]))
        self.assertEqual(snapshot(), before)

    def test_merge_status_only_projects_run_ids(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        merges = self.repo_state.subdir("merges", create=True)
        write_json(merges / "old.json", {"verified_sha": self.base, "runs": ["obsolete"]})
        self.assertEqual(engine.status(self.repo)["merges"][0]["runs"], [])
        self.assertEqual(engine.observer_status(self.repo).merges[0].run_ids, ())

    def test_repository_status_ranks_live_runs_before_newer_stale_runs(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        stale = self.init(engine, "old", run_id="old")
        self.approve_delivery(engine)
        engine.merge_main(self.repo, "delivery", self.base, cleanup=True)
        live = self.init(engine, "new", run_id="new")
        self.assertNotEqual(stale["instance_id"], live["instance_id"])
        state = self.repo_state
        runs_dir, merges_dir = state.subdir("runs"), state.subdir("merges")
        slice_ids = [f"slice-{index}" for index in range(STATUS_SLICE_PREVIEW_LIMIT + 1)]
        goal = "g" * (STATUS_GOAL_PREVIEW_CHARS + 1)
        planned = {sid: {"spec": {"intent": "Long intent"}, "rounds": [{"round_id": "r1"}],
                         "staged_oid": self.base if index < 2 else None}
                   for index, sid in enumerate(slice_ids)}
        live.update(goal=goal, planned_slices=slice_ids, slices=planned, manifest={"new": live["manifest"]["new"]})
        state.save_run(live)
        os.utime(runs_dir / "new.json", ns=(1, 1))
        merge_run_ids = [f"batch-{index}" for index in range(STATUS_SLICE_PREVIEW_LIMIT + 1)]
        for index in range(STATUS_RUNS_LIMIT + 2):
            run_id = f"old-{index:02}"
            state.save_run({**stale, "run_id": run_id})
            os.utime(runs_dir / f"{run_id}.json", ns=(2, 2))
            verified = f"{index + 1:040x}"
            merge_path = merges_dir / f"{verified}.json"
            write_json(merge_path, {
                "verified_sha": verified, "target_ref": live["target_ref"], "main_after": verified,
                "merged_at": f"2026-01-{index + 1:02}", "run_ids": merge_run_ids,
                "slice_dispositions": {run_id: {sid: "engine_landed" for sid in slice_ids}
                                       for run_id in merge_run_ids},
            })
            os.utime(merge_path, ns=(1, 1))
        os.utime(runs_dir / "old.json", ns=(2, 2))

        status = engine.status(self.repo)
        self.assertEqual(status["total_runs"], STATUS_RUNS_LIMIT + 4)
        self.assertEqual(status["total_merges"], STATUS_RUNS_LIMIT + 3)
        self.assertEqual(len(status["runs"]), STATUS_RUNS_LIMIT)
        self.assertEqual(len(status["merges"]), STATUS_RUNS_LIMIT)
        first, *history = status["runs"]
        self.assertEqual((first["run_id"], first["state"]), ("new", "active"))
        self.assertEqual([row["run_id"] for row in history],
                         [f"old-{index:02}" for index in range(STATUS_RUNS_LIMIT + 1, 2, -1)])
        self.assertTrue(all(row["state"] == "stale" for row in history))
        self.assertEqual(first["goal"], goal[:STATUS_GOAL_PREVIEW_CHARS])
        self.assertEqual(first["planned_slices"], slice_ids[:STATUS_SLICE_PREVIEW_LIMIT])
        self.assertEqual((first["total_slices"], first["staged_slices"]), (len(slice_ids), 2))
        self.assertNotIn("manifest", first)
        self.assertNotIn("slices", first)
        self.assertEqual(engine.status(self.repo, "new"), {"run": live})
        self.assertEqual([row["verified_sha"] for row in status["merges"]],
                         [f"{index:040x}" for index in range(STATUS_RUNS_LIMIT + 2, 2, -1)])
        self.assertEqual(status["merges"][0]["runs"], merge_run_ids[:STATUS_SLICE_PREVIEW_LIMIT])
        self.assertTrue(all("slice_dispositions" not in row for row in status["merges"]))


if __name__ == "__main__":
    unittest.main()
