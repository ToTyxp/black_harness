"""Snapshot checkout isolation and branch contract publication."""

from collections import namedtuple
from contextlib import contextmanager
from dataclasses import asdict, replace
import errno
import json
import unittest
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine
from boxes.worktree_occ import _journals, _landing, _records, _snapshots, _git
from boxes.worktree_occ._state import State, file_lock, write_json
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths, complete
from vocab import BbxError


LegacyContract = namedtuple("LegacyContract", (
    "protect", "plan", "goal", "gate", "agy_session_dir", "base_ref", "frozen_model",
    "max_effort", "max_attempts", "max_parallel", "deadline_ts",
))
LegacySnapshot = namedtuple("LegacySnapshot", (
    "target_ref", "instance_id", "contract_version", "contract", "reviews", "merged_verified_sha",
    "merged_children", "coordinator", "gate_evidence",
))


class OccBranchSnapshotExam(OccTestBase):
    def _reviewed_delivery(self, engine):
        contract = BranchContract(goal="Deliver", gate="test -f base.txt", agy_session_dir=str(self.root))
        engine.branch_configure(self.repo, "delivery", contract)
        checkout = engine.resolve_child_worktree(self.repo, "delivery").child_wt
        (checkout / "reviewed.txt").write_text("original\n")
        commit_paths(checkout, "Delivery", "reviewed.txt")
        self.approve_delivery(engine)
        snapshot = engine.active_branch(self.repo, "delivery")
        self.assertTrue(snapshot.reviews)
        return snapshot, checkout

    def _move_delivery(self, checkout):
        command(self.repo, "worktree", "remove", str(checkout))
        command(self.repo, "branch", "-m", "feat/delivery", "feat/saved")

    def test_missing_branch_with_open_ticket_keeps_review_and_lease_on_restoration(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        engine.submit(self.repo, branch="delivery", request_id="pending", slices=[
            {"slice_id": "one", "intent": "Write", "verify_cmd": old.contract.gate,
             "scope": {"allowed": ["src/a"]}},
        ])
        leases = engine.open_leases(self.repo, "delivery")
        self.assertEqual([lease.instance_id for lease in leases], [old.instance_id])
        self._move_delivery(checkout)
        with self.assertRaises(BbxError) as denied:
            engine.branch_configure(self.repo, "delivery", BranchContract(goal="Replacement"))
        self.assertEqual(denied.exception.code, "OPEN_LEASES")
        self.assertIsNone(_git.ref_oid(self.repo, old.target_ref))
        self.assertFalse(checkout.exists())
        self.assertEqual(_records.instance(self.repo_state, old.target_ref), old.instance_id)
        command(self.repo, "branch", "-m", "feat/saved", "feat/delivery")
        self.assertEqual(engine.branch_configure(self.repo, "delivery", old.contract), old)
        self.assertEqual(engine.open_leases(self.repo, "delivery"), leases)
        self.assertEqual(_git.head(checkout), old.reviews[-1].reviewed_sha)

    def test_failed_rebuild_preserves_snapshot_until_original_ref_returns(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self._move_delivery(checkout)
        path = _records.instance_path(self.repo_state, old.target_ref)
        original = path.read_bytes()
        git = _git.git

        def fail_add(repo, *args, **kwargs):
            if args[:2] == ("worktree", "add"):
                self.assertEqual(path.read_bytes(), original)
                raise BbxError("git", "GIT_FAILED", "checkout failed")
            return git(repo, *args, **kwargs)

        with patch.object(_git, "git", side_effect=fail_add), self.assertRaises(BbxError) as failed:
            engine.branch_configure(self.repo, "delivery", BranchContract(goal="Replacement"))
        self.assertEqual(failed.exception.code, "GIT_FAILED")
        self.assertEqual(path.read_bytes(), original)
        self.assertIsNone(_git.ref_oid(self.repo, old.target_ref))
        self.assertEqual(_git.ref_oid(self.repo, "refs/heads/feat/saved"), old.reviews[-1].reviewed_sha)
        command(self.repo, "branch", "-m", "feat/saved", "feat/delivery")
        self.assertEqual(engine.branch_configure(self.repo, "delivery", old.contract), old)
        self.assertEqual(engine.active_branch(self.repo, "delivery"), old)

    def test_rebuild_interrupt_before_publication_rolls_back_checkout_and_ref(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self._move_delivery(checkout)
        git = _git.git

        def interrupt_switch(repo, *args, **kwargs):
            result = git(repo, *args, **kwargs)
            if args[:1] == ("switch",):
                raise SystemExit(143)
            return result

        for stage, fault, error in (
            ("switch", patch.object(_git, "git", interrupt_switch), SystemExit),
            ("save", patch.object(_snapshots, "save_branch_snapshot", side_effect=KeyboardInterrupt), KeyboardInterrupt),
        ):
            with self.subTest(stage=stage):
                with fault, self.assertRaises(error):
                    engine.branch_configure(self.repo, "delivery", BranchContract(goal="Replacement"))
                self.assertEqual(_snapshots.load_branch_snapshot(self.repo_state, old.target_ref), old)
                self.assertIsNone(_git.ref_oid(self.repo, old.target_ref))
                self.assertFalse(checkout.exists())
                self.assertNotIn(checkout, [entry.path for entry in _git.worktrees(self.repo)])
        command(self.repo, "branch", "-m", "feat/saved", "feat/delivery")
        self.assertEqual(engine.branch_configure(self.repo, "delivery", old.contract), old)

    def test_rebuild_interrupt_after_replace_preserves_new_instance(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self._move_delivery(checkout)
        contract = BranchContract(goal="Replacement")
        save = _snapshots.save_branch_snapshot

        def interrupt_sync(state, snapshot, *, replaces):
            save(state, snapshot, replaces=replaces)
            raise KeyboardInterrupt

        with patch.object(_snapshots, "save_branch_snapshot", interrupt_sync), self.assertRaises(KeyboardInterrupt):
            engine.branch_configure(self.repo, "delivery", contract)
        published = _snapshots.load_branch_snapshot(self.repo_state, old.target_ref)
        self.assertNotEqual(published.instance_id, old.instance_id)
        self.assertEqual((published.contract, published.reviews), (contract, ()))
        self.assertEqual(_git.ref_oid(self.repo, old.target_ref), self.base)
        self.assertEqual(_git.head(checkout), self.base)
        self.assertEqual(engine.branch_configure(self.repo, "delivery", contract), published)

    def test_rebuild_save_failure_before_replace_restores_missing_branch(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self._move_delivery(checkout)
        path = _records.instance_path(self.repo_state, old.target_ref)
        original = path.read_bytes()

        def fail_save(state, snapshot, *, replaces):
            self.assertEqual(replaces, old.instance_id)
            self.assertEqual(_git.ref_oid(self.repo, old.target_ref), self.base)
            self.assertEqual(_git.head(checkout), self.base)
            raise OSError(errno.ENOSPC, "snapshot write failed")

        with patch.object(_snapshots, "save_branch_snapshot", fail_save), self.assertRaises(OSError) as failed:
            engine.branch_configure(self.repo, "delivery", BranchContract(goal="Replacement"))
        self.assertEqual(failed.exception.errno, errno.ENOSPC)
        self.assertEqual(path.read_bytes(), original)
        self.assertIsNone(_git.ref_oid(self.repo, old.target_ref))
        self.assertFalse(checkout.exists())
        self.assertNotIn(checkout, [entry.path for entry in _git.worktrees(self.repo)])
        command(self.repo, "branch", "-m", "feat/saved", "feat/delivery")
        self.assertEqual(engine.branch_configure(self.repo, "delivery", old.contract), old)
        self.assertEqual(_git.head(checkout), old.reviews[-1].reviewed_sha)

    def test_rebuild_save_failure_after_replace_keeps_published_instance(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self._move_delivery(checkout)
        save = _snapshots.save_branch_snapshot
        contract = BranchContract(goal="Replacement")

        def fail_sync(state, snapshot, *, replaces):
            save(state, snapshot, replaces=replaces)
            raise OSError("directory sync failed")

        with patch.object(_snapshots, "save_branch_snapshot", fail_sync), self.assertRaisesRegex(OSError, "sync failed"):
            engine.branch_configure(self.repo, "delivery", contract)
        published = _snapshots.load_branch_snapshot(self.repo_state, old.target_ref)
        self.assertNotEqual(published.instance_id, old.instance_id)
        self.assertEqual((published.contract, published.reviews), (contract, ()))
        self.assertEqual(_git.ref_oid(self.repo, old.target_ref), self.base)
        self.assertEqual(_git.head(checkout), self.base)
        self.assertEqual(engine.branch_configure(self.repo, "delivery", contract), published)
        self.assertEqual(_git.ref_oid(self.repo, "refs/heads/feat/saved"), old.reviews[-1].reviewed_sha)

    def test_rebuilt_branch_starts_with_independent_instance_and_review_history(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self.init(engine, "one")
        self.assertEqual(engine.open_leases(self.repo, "delivery"), ())
        self._move_delivery(checkout)
        contract = BranchContract(goal="Replacement")
        new = engine.branch_configure(self.repo, "delivery", contract)
        self.assertNotEqual(new.instance_id, old.instance_id)
        self.assertEqual((new.contract, new.contract_version, new.reviews), (contract, 1, ()))
        self.assertEqual(engine.active_branch(self.repo, "delivery"), new)
        self.assertEqual(_git.head(checkout), self.base)
        self.assertEqual(_git.ref_oid(self.repo, "refs/heads/feat/saved"), old.reviews[-1].reviewed_sha)
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", ()))
        self.assertEqual(self.init(engine, "one", run_id="fresh")["instance_id"], new.instance_id)

    def test_missing_branch_rejects_damaged_snapshot_before_checkout(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        old, checkout = self._reviewed_delivery(engine)
        self._move_delivery(checkout)
        path = _records.instance_path(self.repo_state, old.target_ref)
        record = json.loads(path.read_bytes())
        record["reviews"] = [{}]
        write_json(path, record)
        with self.assertRaises(BbxError) as damaged:
            engine.branch_configure(self.repo, "delivery", BranchContract())
        self.assertEqual(damaged.exception.code, "BAD_BRANCH_SNAPSHOT")
        self.assertEqual(json.loads(path.read_bytes()), record)
        self.assertIsNone(_git.ref_oid(self.repo, old.target_ref))
        self.assertFalse(checkout.exists())

    def test_ordinary_snapshots_and_runs_unpack_with_the_legacy_branch_contract(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Deliver", gate="test -f base.txt", max_parallel=2)
        parent = engine.branch_configure(self.repo, "delivery", contract)
        child = engine.branch_configure(self.repo, "leaf", replace(contract, base_ref=parent.target_ref))
        for _ in range(2):
            run = self.init(engine, "one")
            self.assertEqual(run["branch_contract"], json.loads(json.dumps(asdict(contract))))
        state = self.repo_state
        frozen = LegacyContract(**state.run("batch")["branch_contract"])
        self.assertEqual(frozen.max_parallel, 2)
        engine.merge_branch(self.repo, "leaf", self.base)
        for snapshot in (parent, child):
            path = _snapshots._instance_path(state, snapshot.target_ref)
            stored = LegacyContract(**json.loads(path.read_bytes())["contract"])
            self.assertEqual(stored.base_ref, snapshot.contract.base_ref)
            self.assertEqual(stored.goal, frozen.goal)

    def test_delegation_snapshots_stay_isolated_before_and_after_merge_and_abort(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Plan", gate="test -f base.txt", protect=("src/protected.txt",))
        parent = engine.branch_configure(self.repo, "plan", contract)
        state = self.repo_state

        def check_rollback(count):
            ordinary, = state.records("instances")
            self.assertEqual(LegacySnapshot(**ordinary).instance_id, parent.instance_id)
            self.assertEqual(LegacyContract(**ordinary["contract"]).gate, contract.gate)
            snapshots = [LegacySnapshot(**row) for row in state.records("delegation_branches")]
            self.assertEqual(len(snapshots), count)
            for snapshot in snapshots:
                stored = LegacyContract(**snapshot.contract)
                self.assertEqual(stored.gate, contract.gate)
                self.assertEqual(stored.base_ref, parent.target_ref)

        for count, action in enumerate(("merge", "abort"), start=1):
            opened = engine.open_delegation(self.repo, branch="plan", deputy_id=action, allow=["src/**"],
                                            gate=contract.gate, goal="Deliver")
            child = opened["child_branch"]
            check_rollback(count)
            engine.shrink_delegation(self.repo, branch=child, allow=["src/a"])
            restored = engine.active_branch(self.repo, child).contract
            self.assertEqual((restored.delegation_id, restored.delegation_depth, restored.allowed_scope),
                             (opened["delegation_id"], 1, ("src/a",)))
            if action == "merge":
                engine.merge_branch(self.repo, child, self.base)
            else:
                engine.abort_delegation(self.repo, branch=child)
            self.assertEqual(state.records("runs"), [])
            check_rollback(count)
            binding = engine.resolve_child_worktree(self.repo, child)
            self.assertEqual(binding.delegation_id, opened["delegation_id"])
            self.assertEqual(binding.delegation_state, "ABSORBED" if action == "merge" else "ABORTED")
        self.assertEqual(len(engine.gc(self.repo)["branches"]), 3)
        engine.status(self.repo)

    def test_delegation_fences_parent_dispatch_review_and_merge_until_revocation(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        contract = BranchContract(goal="Plan", gate="test -f base.txt", agy_session_dir=str(self.root))
        parent = engine.branch_configure(self.repo, "plan", contract)
        wt = engine.resolve_child_worktree(self.repo, "plan").child_wt
        (wt / "side").touch()
        commit_paths(wt, "Plan", "side")
        tip = _git.head(wt)
        self.approve_delivery(engine, "plan")
        opened = engine.open_delegation(self.repo, branch="plan", deputy_id="api", allow=["src/**"],
                                        gate=contract.gate, goal="API")
        child = opened["child_branch"]
        self.assertEqual(self.repo_state.records("runs"), [])
        self.assertEqual(engine.open_leases(self.repo, "plan"), ())
        status = engine.status(self.repo)
        self.assertEqual((status["total_runs"], status["runs"]), (0, []))
        self.assertEqual(_journals._branch_runs(self.repo_state, parent.target_ref), {})
        rows = {row["branch"]: row for row in status["branches"]}
        self.assertEqual(rows[child]["delegation_state"], "ACTIVE")
        self.assertNotIn("delegation_id", rows["feat/plan"])

        for scope in ("src/**", "src/a"):
            if scope == "src/a":
                engine.shrink_delegation(self.repo, branch=child, allow=[scope])
            self.assertEqual(engine.open_leases(self.repo, "plan"), ())
            self.assertEqual(engine.resolve_child_worktree(self.repo, "plan").active_delegation_scopes, ((scope,),))
            with self.assertRaises(BbxError) as conflict:
                engine.submit(self.repo, branch="plan", request_id="parent", slices=[
                    {"slice_id": "a", "intent": "Write", "verify_cmd": contract.gate,
                     "scope": {"allowed": ["src/a"]}},
                ])
            self.assertEqual(conflict.exception.code, "SCOPE_CONFLICT")
            with self.assertRaises(BbxError) as review, engine.open_branch_review(self.repo, "plan"):
                self.fail("Review opened with a reserved parent scope")
            self.assertEqual(review.exception.code, "OPEN_LEASES")
            with self.assertRaises(BbxError) as merge:
                engine.merge_main(self.repo, "plan", tip)
            self.assertEqual(merge.exception.code, "OPEN_LEASES")
        engine.escalate_delegation(self.repo, branch=child)
        self.assertEqual(self.repo_state.records("runs"), [])
        engine.merge_main(self.repo, "plan", tip, cleanup=True)
        row, = engine.status(self.repo)["branches"]
        self.assertEqual((row["branch"], row["delegation_id"], row["delegation_state"]),
                         (child, opened["delegation_id"], "ESCALATED"))


class OccBranchExecutionExam(OccTestBase):
    def test_rollback_cannot_register_or_merge_delegations_and_upgrade_restores_binding(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        parent = engine.branch_configure(self.repo, "plan", BranchContract(goal="Plan", gate="test -f base.txt"))
        checkout = engine.resolve_child_worktree(self.repo, "plan").child_wt
        subdir = State.subdir

        def legacy_subdir(state, name, *, create=False):
            # The rollback reader sees only ordinary instances and has no delegation leases.
            if name in ("delegation_branches", "delegations"):
                return self.root / "absent" / name
            return subdir(state, name, create=create)

        for outcome, revoke in (("ACTIVE", None), ("ABORTED", engine.abort_delegation),
                                ("ESCALATED", engine.escalate_delegation)):
            with self.subTest(outcome=outcome):
                opened = engine.open_delegation(self.repo, branch="plan", deputy_id=outcome, allow=["src/**"],
                                                gate=parent.contract.gate, goal="Deliver")
                child = opened["child_branch"]
                wt = engine.resolve_child_worktree(self.repo, child).child_wt
                (wt / "src/a").write_text(outcome)
                commit_paths(wt, "Deliver", "src/a")
                tip = _git.head(wt)
                if revoke:
                    revoke(self.repo, branch=child)
                self.assertTrue(_git.clean(wt, expected=tip))
                with patch.object(State, "subdir", legacy_subdir):
                    for result in (engine.status(self.repo), engine.gc(self.repo, apply=True)):
                        self.assertFalse(result.get("warnings"))
                        self.assertEqual([row["target_ref"] for row in result["branches"]], [parent.target_ref])
                    with self.assertRaises(BbxError) as occupied:
                        engine.branch_configure(self.repo, child, parent.contract)
                    self.assertEqual(occupied.exception.code, "DELEGATION_MANAGED")
                    with self.assertRaises(BbxError) as rejected:
                        engine.merge_branch(self.repo, child, tip)
                    self.assertEqual(rejected.exception.code, "NOT_A_SUBBRANCH")
                self.assertEqual(_git.head(checkout), self.base)
                binding = engine.resolve_child_worktree(self.repo, child)
                self.assertTrue(binding.registered)
                self.assertEqual((binding.child_wt, binding.delegation_id, binding.delegation_state),
                                 (wt, opened["delegation_id"], outcome))
                for result in (engine.status(self.repo), engine.gc(self.repo)):
                    self.assertIn(opened["child_instance_id"], {row["instance_id"] for row in result["branches"]})
                if outcome == "ACTIVE":
                    self.assertEqual(engine.abort_delegation(self.repo, branch=child)["state"], "ABORTED")
                with self.assertRaises(BbxError) as denied:
                    engine.merge_branch(self.repo, child, tip)
                self.assertEqual(denied.exception.code, "DELEGATION_REVOKED")
                if outcome == "ESCALATED":
                    engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
                    self.assertEqual(_git.head(checkout), tip)

    def test_delegated_run_keeps_legacy_contract_and_projects_the_bound_scope(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "plan", BranchContract())
        opened = engine.open_delegation(self.repo, branch="plan", deputy_id="api", allow=["src/**"],
                                        gate="test -f base.txt", goal="API")
        run = engine.batch_init(self.repo, branch=opened["child_branch"], slices=[
            {"slice_id": "one", "spec": {"intent": "Write", "verify_cmd": "test -f base.txt",
                                         "scope": {"allowed": ["src/a"], "protected": []}}},
        ])["run"]
        stored = LegacyContract(**self.repo_state.run(run["run_id"])["branch_contract"])
        self.assertEqual(stored.goal, "API")
        self.assertEqual(run["branch_contract"]["delegation_id"], opened["delegation_id"])
        self.assertEqual(run["branch_contract"]["allowed_scope"], ["src/**"])
        engine.shrink_delegation(self.repo, branch=opened["child_branch"], allow=["src/a"])
        projected = engine.status(self.repo, run["run_id"])["run"]["branch_contract"]
        self.assertEqual(projected, {**run["branch_contract"], "allowed_scope": ["src/a"]})

    def test_run_binding_does_not_fold_character_class_members_together(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(protect=("src/[ss].py",)))
        self.init(engine, "one")
        self.assertTrue(engine.run_matches_branch(self.repo, "batch", "delivery", ("src/[ss].py",)))
        self.assertFalse(engine.run_matches_branch(self.repo, "batch", "delivery", ("src/[ß].py",)))

    def test_reserved_names_never_resolve_or_update_an_ordinary_snapshot(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        parent = engine.branch_configure(self.repo, "plan", BranchContract())
        state = self.repo_state
        for branch in ("feat/plan--dep-update", "feat/plan--DEP-other"):
            target = _records.child_ref(branch)
            command(self.repo, "branch", branch, parent.target_ref)
            path = state.subdir("instances") / _snapshots._instance_path(state, target).name
            record = {"target_ref": target, "instance_id": "inst_legacy", "contract_version": 2,
                      "contract": {"base_ref": parent.target_ref, "goal": "Update", "gate": "true"}}
            write_json(path, record)
            self.assertIsNone(_snapshots.load_branch_snapshot(state, target))
            with self.assertRaises(BbxError) as damaged:
                engine.status(self.repo)
            self.assertEqual(damaged.exception.code, "BAD_BRANCH_SNAPSHOT")
            for reset in (False, True):
                with self.assertRaises(BbxError) as denied:
                    engine.branch_configure(self.repo, branch, BranchContract(goal="Revised"), reset=reset)
                self.assertEqual(denied.exception.code, "DELEGATION_MANAGED")
            with self.assertRaises(BbxError):
                engine.open_delegation(self.repo, branch=branch, deputy_id="api", allow=["src/**"],
                                       goal="API", gate="true")
            self.assertEqual(json.loads(path.read_bytes()), record)
            path.unlink()

    def test_unregistered_reserved_ref_cannot_parent_a_branch_or_delegation(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        branch = "feat/plan--dep-unregistered"
        command(self.repo, "branch", branch, self.base)
        with self.assertRaises(BbxError) as denied:
            engine.branch_configure(self.repo, "leaf", BranchContract(base_ref=branch))
        self.assertEqual(denied.exception.code, "DELEGATION_DEPTH_EXCEEDED")
        with self.assertRaises(BbxError) as denied:
            engine.open_delegation(self.repo, branch=branch, deputy_id="api", allow=["src/**"],
                                   goal="API", gate="true")
        self.assertEqual(denied.exception.code, "DELEGATION_DEPTH_EXCEEDED")

    def test_cow_checkout_has_independent_files_and_objects(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        (self.repo / "base.txt").write_text("local edit\n", encoding="utf-8")
        with engine.create_cow_sandbox(self.repo) as handle:
            checkout = handle.checkout
            handle.mark_stopped()
            self.assertEqual(command(checkout, "rev-parse", "HEAD").stdout.strip(), self.base)
            self.assertEqual((checkout / "base.txt").read_text(encoding="utf-8"), "base\n")
            (checkout / "base.txt").write_text("private\n", encoding="utf-8")
            obj = next(path for path in (checkout / ".git/objects").rglob("*") if path.is_file())
            self.assertEqual(obj.stat().st_nlink, 1)
            self.assertEqual((self.repo / "base.txt").read_text(encoding="utf-8"), "local edit\n")
        self.assertFalse(checkout.exists())

    def test_cow_from_delivery_worktree_carries_main_for_review_diff(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract())
        child = engine.resolve_child_worktree(self.repo, "delivery").child_wt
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

        with engine.create_cow_sandbox(child) as handle:
            checkout = handle.checkout
            handle.mark_stopped()
            self.assertEqual(_git.head(checkout), _git.head(child))
            self.assertEqual(_git.ref_oid(checkout, _git.MAIN_REF), _git.head(self.repo))
            self.assertEqual(command(checkout, "diff", "refs/heads/main...HEAD").stdout, expected)

    def test_branch_snapshot_lock_order_and_policy_reentrancy(self):
        state = self.repo_state
        with state.policy_lock():
            with patch("boxes.worktree_occ._state.file_lock", side_effect=AssertionError("second flock")):
                with state.policy_lock():
                    pass
            with self.assertRaises(BbxError) as busy, file_lock(state.root / ".policy.lock", blocking=False):
                self.fail("The policy lock was released by its nested context")
            self.assertEqual(busy.exception.code, "SLICE_LOCK_BUSY")

        stack = []
        acquisitions = set()
        ranks = {"policy_lock": 0, "run_lock": 1, "slice_lock": 2, "instance_jj_lock": 3}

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

        def assert_unlocked():
            self.assertEqual(stack, [])
            self.assert_execution_unlocked(state, "one")

        def worker(request):
            assert_unlocked()
            request.confirm_start(request.budget.attempt_id)
            assert_unlocked()
            with self.assertRaises(BbxError) as busy:
                engine.run_slice(self.repo, "batch", "one", continue_turn=True)
            self.assertEqual(busy.exception.code, "SLICE_LOCK_BUSY")
            return self.edit_worker(request)

        def verify(*args):
            assert_unlocked()
            return self.verify_output(*args)

        engine = WorktreeOccEngine(worker)
        contract = BranchContract(goal="Deliver", gate="test -f base.txt", max_parallel=1)
        engine.branch_configure(self.repo, "delivery", contract)
        with (patch.object(State, "policy_lock", trace("policy_lock")),
              patch.object(State, "run_lock", trace("run_lock")),
              patch.object(State, "slice_lock", trace("slice_lock")),
              patch.object(State, "instance_jj_lock", trace("instance_jj_lock")),
              self.verifier(side_effect=verify) as checks):
            self.init(engine, "one")
            self.assertFalse(any("instance_jj_lock" in locks for locks in acquisitions))
            acquisitions.clear()
            engine.update_spec(self.repo, "batch", "one", patch={"intent": "Edit one"})
            engine.recast_slice(self.repo, "batch", "one")
            self.assertTrue(engine.run_slice(self.repo, "batch", "one")["ok"])
            self.assertTrue(engine.reverify_slice(self.repo, "batch", "one", auto_stage=True)["staged"])
            self.assertEqual(checks.call_count, 2)
            self.assertIn(("policy_lock", "run_lock", "slice_lock"), acquisitions)
            acquisitions.clear()
            self.assertTrue(engine.land_batch(self.repo, "batch")["advanced"])
            self.assertIn(("policy_lock", "run_lock"), acquisitions)

            with engine.open_branch_review(self.repo, "delivery") as review:
                assert_unlocked()
                acquisitions.clear()
                engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                            agy_session_dir=str(self.root), frozen_objective_reviewed=True,
                                            review_mode="trunk_final")
            self.assertEqual(acquisitions, {("policy_lock",)})

            engine.merge_main(self.repo, "delivery", review.head_sha)
            self.assertIn(("policy_lock", "run_lock"), acquisitions)
            acquisitions.clear()
            engine.gc(self.repo, apply=True)
            self.assertEqual(acquisitions, {("policy_lock",)})

    def assert_execution_unlocked(self, state, *sids):
        paths = [state.root / ".policy.lock", state.lock_path("batch")]
        paths.extend(state.lock_path("batch", sid, create=True) for sid in sids)
        paths.extend(state.subdir("slots").glob("*"))
        for path in paths:
            with file_lock(path, blocking=False):
                pass

    def test_failed_start_write_does_not_keep_slice_or_parallel_slot_busy(self):
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_parallel=1))
        self.init(engine, "one")
        save_run = State.save_run

        def fail_after_replace(state, run):
            save_run(state, run)
            if run["slices"]["one"]["rounds"][-1].get("owner_pid"):
                raise OSError("directory sync failed")

        with patch.object(State, "save_run", fail_after_replace), self.assertRaises(OSError):
            engine.run_slice(self.repo, "batch", "one")
        result = engine.run_slice(self.repo, "batch", "one", continue_turn=True, expect_round=1)
        self.assertTrue(result["ok"], result)

    def test_shared_verify_releases_locks_and_preserves_concurrent_run_updates(self):
        path = "src/shared.txt"
        (self.repo / path).write_text("first\nmiddle\nlast\n")
        commit_paths(self.repo, "Independent hunks", path)

        def worker(request):
            sid = json.loads(request.prompt)["slice_id"]
            source = "first" if sid == "left" else "last"
            return complete(request, path, contents={path: "first\nmiddle\nlast\n".replace(source, sid)})

        engine = WorktreeOccEngine(worker)
        self.init(engine, "left", "right", "later")
        self.run_and_stage(engine, "left")
        self.run_and_stage(engine, "right")
        state = self.repo_state

        def verify(*args):
            self.assert_execution_unlocked(state, "left", "right", "later")
            engine.update_spec(self.repo, "batch", "later", patch={"intent": "Concurrent edit"})
            return self.verify_output(*args)

        with self.verifier(side_effect=verify):
            landed = engine.land_batch(self.repo, "batch", handoff=True)
        self.assertEqual(landed["shared_paths_merged"], ["src/shared.txt"], landed)
        self.assertEqual(landed["pending_slices"], ["later"])
        self.assertEqual(state.run("batch")["slices"]["later"]["spec"]["intent"], "Concurrent edit")

    def test_contract_upsert_rechecks_old_staged_slice_at_publication(self):
        engine = WorktreeOccEngine(self.edit_worker)
        contract = BranchContract(goal="Ship", gate="test -f base.txt", agy_session_dir=str(self.root))
        original = engine.branch_configure(self.repo, "delivery", contract)
        self.assertEqual(original.contract_version, 1)
        self.assertEqual(engine.branch_configure(self.repo, "delivery", contract), original)
        with engine.open_branch_review(self.repo, "delivery") as review:
            engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                        review_mode="trunk_final")
        run = self.init(engine, "late")
        self.assertEqual(run["slices"]["late"]["spec"]["contract_version"], original.contract_version)
        first = self.run_and_stage(engine, "late")
        before = self.repo_state.run("batch")["slices"]["late"]
        updated = replace(contract, protect=("src/late.txt",))
        prepare = _landing._prepare

        def upsert_during_prepare(*args, **kwargs):
            snapshot = engine.branch_configure(self.repo, "delivery", updated)
            self.assertEqual(snapshot.instance_id, original.instance_id)
            self.assertEqual(snapshot.contract_version, 2)
            return prepare(*args, **kwargs)

        with (patch.object(_landing, "_prepare", side_effect=upsert_during_prepare),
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
        engine.settle_context_leases(self.unexpected_worker)
        reset = engine.recast_slice(self.repo, "batch", "late", reason="Withdraw protected change")
        self.assertEqual(reset["old_staged_oid"], first["staged_oid"])
        after = self.repo_state.run("batch")["slices"]["late"]
        self.assertEqual(after["rounds"], before["rounds"])
        self.assertEqual(after["attempts_used"], before["attempts_used"])
        self.assertIsNone(_git.ref_oid(self.repo, first["staged_ref"]))
        self.assertEqual(_git.ref_oid(self.repo, _git.imported_ref("batch", "late")), first["staged_oid"])
        self.assertEqual(_git.head(run["child_wt"]), self.base)
        engine.settle_context_leases(self.unexpected_worker)


if __name__ == "__main__":
    unittest.main()
