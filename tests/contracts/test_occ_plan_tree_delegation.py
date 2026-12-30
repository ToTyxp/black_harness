"""Delegation registration, scope, sibling coordination, and delivery."""

from dataclasses import replace
from hashlib import sha256
import json
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _git, _lease_state, _merge, _records, _state
from boxes.worktree_occ._state import write_json
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR
from tests.contracts._occ_plan_tree_base import _DelegationBase
from tests.contracts._occ_test_base import commit_paths
from vocab import BbxError, CHILD_WORKTREES_DIR


class DelegationLifecycleExam(_DelegationBase):
    def test_open_binds_protection_budget_and_scope_and_forbids_reconfiguration(self):
        with self.assertRaises(BbxError):
            self.delegate(max_parallel=3)
        with self.assertRaises(BbxError):
            self.delegate(max_attempts=4)
        with self.assertRaises(BbxError):
            self.delegate(gate="")
        self.engine = WorktreeOccEngine(self.unexpected_worker, validate_verify_command=lambda *_: "denied")
        with self.assertRaises(BbxError):
            self.delegate()
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        opened = self.delegate(protect=["src/private"], read_pins=["base.txt"])
        child = opened["child_branch"]
        self.assertEqual(child, "feat/plan--dep-one")
        self.assertIn(f"parent=feat/plan delegation={opened['delegation_id']} gen=1", opened["lock_header"])
        lease, = self.engine.list_delegations(self.repo, "plan")
        self.assertTrue(lease.read_pins[0].blob_oid)
        binding = self.binding(child)
        children = self.repo_state.workspace_root / CHILD_WORKTREES_DIR
        self.assertEqual(self.parent.parent, children)
        key = sha256(_records.child_ref(child).encode()).hexdigest()[:16]
        self.assertEqual(binding.child_wt, children / DELEGATION_WORKTREES_DIR / f"plan--dep-one-{key}")
        self.assertEqual(opened["child_wt"], str(binding.child_wt))
        self.assertEqual(binding.delegation_id, lease.delegation_id)
        self.assertEqual(binding.delegation_parent_ref, "refs/heads/feat/plan")
        self.assertEqual(binding.protect, ("src/protected.txt", "src/private"))
        self.assertEqual((binding.allowed_scope,), self.binding("plan").active_delegation_scopes)
        contract = self.engine.active_branch(self.repo, child).contract
        self.assertEqual((contract.max_parallel, contract.max_attempts, contract.deadline_ts), (2, 3, None))
        with self.assertRaises(BbxError):
            self.delegate(child)
        with self.assertRaises(BbxError):
            self.delegate(deputy="two", allow=["SRC/file"])
        with self.assertRaises(BbxError):
            self.engine.branch_configure(self.repo, child, self.contract, reset=True)
        with self.assertRaises(BbxError) as denied:
            self.engine.branch_configure(self.repo, child, self.contract)
        self.assertEqual(denied.exception.code, "DELEGATION_MANAGED")
        with self.assertRaises(BbxError):
            self.engine.branch_configure(self.repo, "plan", self.contract, reset=True)
        for branch in ("plan", child):
            with self.assertRaises(BbxError) as denied, self.engine.open_branch_review(self.repo, branch):
                self.fail("Review opened while delegated")
            if branch == child:
                self.assertEqual(denied.exception.code, "DELEGATION_REVIEW_DENIED")
        with self.assertRaises(BbxError):
            self.engine.merge_main(self.repo, "plan", self.base)

    def test_submit_checks_deduplicated_protection_budget_before_issuing_ticket(self):
        patterns = tuple(f"protected/{index}" for index in range(600))
        self.engine.branch_configure(self.repo, "plan", replace(self.contract, protect=patterns))
        spec = {"slice_id": "work", "intent": "Write", "verify_cmd": self.contract.gate,
                "scope": {"allowed": ["src/**"], "protected": [f"extra/{i}" for i in range(600)]}}
        with self.assertRaises(BbxError) as denied:
            self.engine.submit(self.repo, branch="plan", request_id="worker", slices=[spec])
        self.assertEqual(denied.exception.code, "BAD_SLICE_SPEC")
        self.assertFalse(self.engine.open_leases(self.repo, "plan"))
        spec["scope"]["protected"] = list(patterns)
        result = self.engine.submit(self.repo, branch="plan", request_id="worker", slices=[spec])
        self.assertEqual(len(result.tickets), 1)

    def test_oversized_protection_union_never_publishes_a_pending_delegation(self):
        patterns = tuple(f"protected/{index}" for index in range(1024))
        self.engine.branch_configure(self.repo, "plan", replace(self.contract, protect=patterns))
        with self.assertRaises(BbxError) as denied:
            self.delegate(protect=["extra"])
        self.assertEqual(denied.exception.code, "BAD_BRANCH_CONTRACT")
        self.assertFalse(list(self.repo_state.subdir("delegation_branches").glob("*.pending")))
        self.assertEqual(self.engine.list_delegations(self.repo, "plan"), ())

    def test_open_rejects_ambiguous_inherited_and_extra_protection_before_registration(self):
        for inherited in (False, True):
            patterns = ("src/a,b",)
            if inherited:
                self.engine.branch_configure(self.repo, "plan", replace(self.contract, protect=patterns))
            with self.assertRaises(BbxError) as denied:
                self.delegate(protect=() if inherited else patterns)
            self.assertEqual(denied.exception.code, "INVALID_LOCK_VALUE")
            self.assertEqual(self.engine.list_delegations(self.repo, "plan"), ())
            self.assertIsNone(_git.ref_oid(self.repo, _records.child_ref("plan--dep-one")))
            self.assertFalse(list(self.repo_state.subdir("instances").glob("*.pending")))
            self.assertFalse(list(self.repo_state.subdir("delegation_branches").glob("*.pending")))

    def test_status_preserves_full_delegation_scope(self):
        state = self.repo_state
        scope = ("界" * 254 + "/") * 16 + "界" * 15 + "🌿"
        opened = self.delegate(allow=(scope,))
        path = _records.delegation_path(state, opened["delegation_id"])
        parent = next(row for row in self.engine.status(self.repo)["branches"] if row["branch"] == "feat/plan")
        self.assertEqual(parent["delegations"][0]["write_scope"], (scope,))

        self.assertEqual(json.loads(path.read_bytes())["write_scope"], [scope])

    def test_delegation_directory_cannot_redirect_creation_to_ordinary_children(self):
        root = self.parent.parent / DELEGATION_WORKTREES_DIR
        root.symlink_to(self.parent.parent, target_is_directory=True)
        with self.assertRaises(BbxError) as redirected:
            self.delegate()
        self.assertEqual(redirected.exception.code, "BAD_STATE_PATH")
        self.assertIsNone(_git.ref_oid(self.repo, _records.child_ref("plan--dep-one")))

    def test_dirty_delegated_checkout_blocks_cow(self):
        child = self.delegate()["child_branch"]
        wt = self.binding(child).child_wt
        (wt / "src/draft").touch()
        with self.assertRaises(BbxError) as dirty, self.engine.create_cow_sandbox(wt):
            self.fail("Opened a CoW diagnostic on uncommitted delegation changes")
        self.assertEqual(dirty.exception.code, "DIRTY_CHILD_WORKTREE")

    def test_shrink_and_merge_enforce_scope_on_committed_link_target(self):
        child = self.delegate(allow=["src/**", "base.txt"])["child_branch"]
        wt = self.binding(child).child_wt
        (wt / "src/link").symlink_to("../base.txt")
        commit_paths(wt, "Link to base", "src/link")
        with self.assertRaises(BbxError) as denied:
            self.engine.shrink_delegation(self.repo, branch=child, allow=["src/**"])
        self.assertEqual(denied.exception.code, "SCOPE_SHRINK_DENIED")
        self.assertIn("base.txt", denied.exception.message)
        self.engine.shrink_delegation(self.repo, branch=child, allow=["src/link", "base.txt"])
        self.engine.merge_branch(self.repo, child, _git.head(wt))
        self.assertTrue((self.parent / "src/link").is_symlink())

    def test_merge_rejects_link_outside_delegation(self):
        child = self.delegate()["child_branch"]
        wt = self.binding(child).child_wt
        (wt / "src/link").symlink_to("../base.txt")
        commit_paths(wt, "Link outside scope", "src/link")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, child, _git.head(wt))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("base.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_shrink_checks_all_dirty_and_committed_paths(self):
        child = self.delegate(allow=["src/**", "docs/**"])["child_branch"]
        wt = self.binding(child).child_wt
        self.change(child, "src/a")
        (wt / "docs").mkdir()
        (wt / "docs/b").touch()
        for scope in ([], ["**"], ["src/a", "extra"], ["docs/**"], ["src/**"], ["docs/**", "src/**"]):
            with self.subTest(scope=scope), self.assertRaises(BbxError) as denied:
                self.engine.shrink_delegation(self.repo, branch=child, allow=scope)
            self.assertEqual(denied.exception.code, "SCOPE_SHRINK_DENIED")
        (wt / "docs/b").unlink()
        result = self.engine.shrink_delegation(self.repo, branch=child, allow=["src/a", "src/lib/**"])
        self.assertEqual(result["generation"], 1)
        self.assertEqual(self.engine.active_branch(self.repo, child).contract.allowed_scope, ("src/a", "src/lib/**"))
        sibling = self.delegate(deputy="two", allow=["docs/**"])["child_branch"]
        self.engine.merge_branch(self.repo, child, _git.head(wt))
        self.assertEqual(self.binding(sibling).delegation_state, "ACTIVE")
        self.assertEqual(self.binding("plan").active_delegation_scopes, (("docs/**",),))

    def test_disjoint_delegations_merge_in_order_before_parent_review(self):
        first = self.delegate(allow=["src/a"])["child_branch"]
        second = self.delegate(deputy="two", allow=["src/b"], gate="test -f src/a && test -f src/b")["child_branch"]
        one = self.change(first, "src/a")
        two = self.change(second, "src/b")
        receipt = self.engine.merge_branch(self.repo, first, one)
        with patch.object(_merge._verify, "verify_at") as gate, patch.object(_git, "advance") as advance:
            self.assertEqual(self.engine.merge_branch(self.repo, first, one), receipt)
            gate.assert_not_called()
            advance.assert_not_called()
        self.assertEqual(_git.head(self.parent), one)
        self.assertEqual(self.binding(first).delegation_state, "ABSORBED")
        self.assertEqual(self.binding(second).delegation_state, "ACTIVE")
        self.assertEqual(self.binding("plan").active_delegation_scopes, (("src/b",),))
        self.assertEqual(len(self.engine.active_branch(self.repo, "plan").merged_children), 1)
        with self.assertRaises(BbxError) as blocked, self.engine.open_branch_review(self.repo, "plan"):
            self.fail("Review opened with an active delegation")
        self.assertEqual(blocked.exception.code, "OPEN_LEASES")
        with self.assertRaises(BbxError) as blocked:
            self.engine.merge_main(self.repo, "plan", one)
        self.assertEqual(blocked.exception.code, "OPEN_LEASES")
        self.engine.merge_branch(self.repo, second, two)
        self.assertEqual(self.binding("plan").active_delegation_scopes, ())
        self.assertEqual([self.binding(branch).delegation_state for branch in (first, second)], ["ABSORBED"] * 2)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual([row.verified_sha for row in review.merged_children], [one, two])
            self.assertTrue(review.merged_children_chain_valid)

    def test_disjoint_siblings_do_not_exempt_open_parent_slices(self):
        child = self.delegate(allow=["src/a"])["child_branch"]
        self.delegate(deputy="two", allow=["src/b"])
        self.submit_worker("plan", "src/c")
        with self.assertRaises(BbxError) as blocked:
            self.engine.merge_branch(self.repo, child, self.base)
        self.assertEqual(blocked.exception.code, "OPEN_LEASES")

    def test_unknown_sibling_blocks_delivery_even_if_pool_exits_during_gate(self):
        child = self.delegate(allow=["src/a"])["child_branch"]
        sibling = self.delegate(deputy="two", allow=["src/b"])["child_branch"]
        ticket = self.submit_worker(sibling, "src/b")
        tip = self.change(child, "src/a")

        def lose_pool(*_):
            _lease_state.pool_lost(self.repo_state, "pool", ticket.lease_id)
            return 0

        with self.verifier(side_effect=lose_pool) as gate:
            for _ in range(2):
                with self.assertRaises(BbxError) as blocked:
                    self.engine.merge_branch(self.repo, child, tip)
                self.assertEqual(blocked.exception.code, "OPEN_LEASES")
            gate.assert_called_once()
        self.assertEqual(_git.head(self.parent), self.base)
        self.assertEqual(self.binding(child).delegation_state, "ACTIVE")

    def test_merge_rechecks_sibling_scope_after_unlocked_gate(self):
        child = self.delegate(allow=["src/a"])["child_branch"]
        sibling = self.delegate(deputy="two", allow=["src/b"])["child_branch"]
        tip = self.change(child, "src/a")
        state = self.repo_state

        def corrupt_scope(*_):
            lease = _records.lookup(state, _records.child_ref(sibling))
            _lease_state.save_delegation(state, replace(lease, write_scope=("SRC/**",)))
            return 0

        with self.verifier(side_effect=corrupt_scope) as gate, self.assertRaises(BbxError) as blocked:
            self.engine.merge_branch(self.repo, child, tip)
        gate.assert_called_once()
        self.assertEqual(blocked.exception.code, "OPEN_LEASES")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_reused_delegation_branch_counts_workers_only_for_their_instance(self):
        old = self.delegate()
        branch = old["child_branch"]
        self.engine.merge_branch(self.repo, branch, self.base, cleanup=True)
        new = self.delegate()
        self.assertEqual(new["child_branch"], branch)
        self.assertNotEqual(new["child_instance_id"], old["child_instance_id"])
        ticket = self.submit_worker(branch, "src/a")
        _lease_state.pool_lost(self.repo_state, "pool", ticket.lease_id)
        parent = next(row for row in self.engine.status(self.repo)["branches"] if row["branch"] == "feat/plan")
        counts = {row["delegation_id"]: (row["open_child_leases"], row["unknown_child_leases"])
                  for row in parent["delegations"]}
        self.assertEqual(counts, {old["delegation_id"]: (0, 0), new["delegation_id"]: (1, 1)})

    def test_parallel_parent_change_requires_green_composite_and_disjoint_paths(self):
        child = self.delegate(gate="test ! -f side")["child_branch"]
        tip = self.change(child, "src/a")
        before = self.change("plan", "side")
        with self.assertRaises(BbxError) as failed:
            self.engine.merge_branch(self.repo, child, tip)
        self.assertEqual(failed.exception.code, "CHILD_GATE_FAILED")
        self.assertEqual(_git.head(self.parent), before)
        self.assertEqual(self.binding(child).delegation_state, "ACTIVE")
        self.engine.escalate_delegation(self.repo, branch=child)
        before = self.change("plan", "src/a")
        with self.assertRaises(BbxError) as overlap:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(overlap.exception.code, "MERGE_OVERLAP_REQUIRES_SYNC")
        self.assertEqual(_git.head(self.parent), before)

    def test_plan_subbranch_same_tip_new_delegation_remains_unreviewed(self):
        sub = "feat/plan--sub"
        self.engine.branch_configure(self.repo, sub, replace(self.contract, base_ref="feat/plan"))
        tip = self.change(sub, "feature")
        with self.assertRaises(BbxError) as denied, self.engine.open_branch_review(self.repo, sub):
            self.fail("Plan child review opened")
        self.assertEqual(denied.exception.code, "SUBBRANCH_REVIEW_DISALLOWED")
        child = self.delegate(sub)["child_branch"]
        self.engine.merge_branch(self.repo, child, tip)
        statuses = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
        self.assertEqual(statuses[sub]["review_status"], "UNREVIEWED")
        self.assertEqual(statuses[sub]["delegations"][0]["state"], "ABSORBED")
        self.engine.merge_branch(self.repo, sub, tip)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            row, = review.merged_children
            self.assertEqual(row.verified_sha, tip)

    def test_merge_branch_enumerates_runs_once_per_lock_window_and_rechecks_after_gate(self):
        child = self.delegate(deputy="alpha", allow=("src/a",))["child_branch"]
        self.delegate(deputy="beta", allow=("src/b",))
        self.delegate(deputy="gamma", allow=("src/c",))
        # Seed hot runs on unrelated branches and one archived run.
        state = self.repo_state
        hot_dir = state.subdir("runs", create=True)
        cold_dir = state.archive("runs", create=True)
        for idx in range(4):
            write_json(hot_dir / f"idle{idx}.json", {
                "run_id": f"idle{idx}", "target_ref": f"refs/heads/feat/other-{idx}",
                "instance_id": f"inst_{idx}", "planned_slices": [], "slices": {},
                "landed": None, "partial_landed": None,
            })
        write_json(cold_dir / "cold0.json", {
            "run_id": "cold0", "target_ref": "refs/heads/feat/archived",
            "instance_id": "inst_cold", "planned_slices": [], "slices": {},
            "landed": None, "partial_landed": None,
        })
        tip = self.change(child, "src/a")
        run_reads = []
        real_read = _state._read_run_with_mtime

        def count_run_read(path, run_id, *, required=True):
            run_reads.append(run_id)
            return real_read(path, run_id, required=required)

        with patch.object(_state, "_read_run_with_mtime", side_effect=count_run_read):
            self.engine.merge_branch(self.repo, child, tip)
        # 5 distinct run files read once before the unlocked gate and once after (10 total, not 5 * 5+ reads).
        self.assertEqual(len(run_reads), 10)
        self.assertEqual(set(run_reads), {"idle0", "idle1", "idle2", "idle3", "cold0"})

        # A lease opened while the gate runs unlocked is still caught by the post-gate fresh scan.
        second = self.delegate(deputy="delta", allow=("src/d",))["child_branch"]
        second_tip = self.change(second, "src/d")

        def open_parent_lease_during_gate(*_):
            self.submit_worker("plan", "side")
            return 0

        with self.verifier(side_effect=open_parent_lease_during_gate), self.assertRaises(BbxError) as blocked:
            self.engine.merge_branch(self.repo, second, second_tip)
        self.assertEqual(blocked.exception.code, "OPEN_LEASES")
