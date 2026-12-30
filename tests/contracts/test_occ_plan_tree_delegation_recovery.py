"""Delegation interruption, garbage collection, revocation, and takeover."""

import json
from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import _git, _lease_state, _records, _snapshots, _state
from boxes.worktree_occ._state import file_lock, write_json
from contracts.ports.worktree_contract import POLICY_LOCK_FILE
from tests.contracts._occ_plan_tree_base import _DelegationBase
from tests.contracts._occ_test_base import command
from vocab import BbxError


class DelegationRecoveryExam(_DelegationBase):
    def test_interrupted_registration_is_unwritable_and_recoverable_by_gc_or_retry(self):
        branch = "feat/plan--dep-one"
        for stage in ("checkout", "lease"):
            self.interrupt_open(stage)
            pending, = self.repo_state.subdir("delegation_branches").glob("*.pending")
            self.assertFalse(list(self.repo_state.subdir("instances").glob("*.pending")))
            self.assertFalse(self.binding(branch).registered)
            self.assertTrue(self.binding(branch).child_wt.is_dir())
            self.assertEqual([row["branch"] for row in self.engine.status(self.repo)["branches"]], ["feat/plan"])
            self.assertEqual(len(self.engine.gc(self.repo)["branches"]), 1)
            with self.assertRaises(BbxError):
                self.submit_worker(branch, "src/a")
            if stage == "checkout":
                self.engine.gc(self.repo, apply=True)
                self.assertFalse(pending.exists())
                self.assertIsNone(_git.ref_oid(self.repo, _records.child_ref(branch)))
                self.assertEqual(self.engine.list_delegations(self.repo, "plan"), ())
                self.assertEqual(self.repo_state.records("runs"), [])
        opened = self.delegate()
        lease, = self.engine.list_delegations(self.repo, "plan")
        self.assertEqual(lease.delegation_id, opened["delegation_id"])
        self.assertTrue(self.binding(branch).registered)
        self.assertEqual(self.repo_state.records("runs"), [])
        self.assertFalse(list(self.repo_state.subdir("instances").glob("*.pending")))
        self.assertFalse(pending.exists())

    def test_published_registration_survives_interruption_and_cleanup_before_retry(self):
        self.interrupt_open("instance")
        lease, = self.engine.list_delegations(self.repo, "plan")
        self.assertTrue(self.binding(lease.child_branch).registered)
        self.engine.merge_branch(self.repo, lease.child_branch, self.base, cleanup=True)
        opened = self.delegate()
        states = {row.delegation_id: row.state for row in self.engine.list_delegations(self.repo, "plan")}
        self.assertEqual(states, {lease.delegation_id: "ABSORBED", opened["delegation_id"]: "ACTIVE"})

    def test_gc_keeps_active_orphan_and_collects_only_the_revoked_instance(self):
        opened = self.delegate()
        child = opened["child_branch"]
        command(self.repo, "worktree", "remove", opened["child_wt"])
        command(self.repo, "branch", "-D", child)
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_branches"], [])
        self.engine.abort_delegation(self.repo, branch=child)
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_branches"], [_records.child_ref(child)])
        self.assertEqual(self.repo_state.records("delegation_branches"), [])
        self.assertTrue(self.binding("plan").registered)

    def test_gc_preserves_authoritative_scope_without_creating_runs(self):
        child = self.delegate()["child_branch"]
        self.engine.shrink_delegation(self.repo, branch=child, allow=["src/a"])
        for apply in (False, True):
            self.engine.gc(self.repo, apply=apply)
            self.assertEqual(self.binding("plan").active_delegation_scopes, (("src/a",),))
            self.assertEqual(self.repo_state.records("runs"), [])
        self.engine.abort_delegation(self.repo, branch=child)
        self.engine.gc(self.repo, apply=True)
        self.assertEqual(self.binding("plan").active_delegation_scopes, ())
        self.assertEqual(self.repo_state.records("runs"), [])

    def test_recovery_keeps_dirty_unpublished_checkout_and_its_reservation(self):
        self.interrupt_open("lease")
        child = self.binding("plan--dep-one")
        draft = child.child_wt / "src/draft"
        draft.write_text("local work")
        self.assertTrue(self.engine.gc(self.repo, apply=True)["warnings"])
        with self.assertRaises(BbxError) as blocked:
            self.delegate()
        self.assertEqual(blocked.exception.code, "DIRTY_CHILD_WORKTREE")
        self.assertEqual(draft.read_text(), "local work")
        self.assertEqual(self.binding("plan").active_delegation_scopes, (("src/**",),))
        self.assertFalse(self.binding("plan--dep-one").registered)

    def test_failed_registration_and_interrupted_shrink_never_publish_half_a_scope(self):
        with patch.object(_lease_state, "save_delegation", side_effect=OSError), self.assertRaises(OSError):
            self.delegate()
        self.assertFalse(self.binding("plan--dep-one").registered)
        self.assertEqual(self.engine.list_delegations(self.repo, "plan"), ())
        child = self.delegate(allow=["**"])["child_branch"]
        with patch.object(_lease_state, "save_delegation", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.shrink_delegation(self.repo, branch=child, allow=["src/**"])
        self.assertEqual(self.engine.active_branch(self.repo, child).contract.allowed_scope, ("**",))
        self.assertEqual(self.binding("plan").active_delegation_scopes, (("**",),))
        self.engine.shrink_delegation(self.repo, branch=child, allow=["src/**"])
        with self.assertRaises(BbxError):
            self.engine.shrink_delegation(self.repo, branch=child, allow=["src/**/**"])

    def test_revoked_branch_cannot_merge_as_an_ordinary_child_if_binding_is_lost(self):
        opened = self.delegate()
        child = opened["child_branch"]
        tip = self.change(child, "src/a")
        self.engine.abort_delegation(self.repo, branch=child)
        state = self.repo_state
        instance = _snapshots._instance_path(state, _records.child_ref(child))
        snapshot = json.loads(instance.read_bytes())
        write_json(instance, {**snapshot, "instance_id": "inst_legacy"})
        self.assertIsNone(self.binding(child))
        write_json(instance, snapshot)
        path = _records.delegation_path(state, opened["delegation_id"])
        original = json.loads(path.read_bytes())
        for change in ({"child_instance_id": "wrong"}, {"child_branch": "feat/other"},
                       {"parent_branch": "feat/other"}, {"delegation_id": "wrong"},
                       {"gate": "true"}, {"protect": []}, None):
            if change is None:
                path.unlink()
            else:
                write_json(path, {**original, **change})
            self.assertIsNone(self.binding(child))
            with self.assertRaises(BbxError) as rejected:
                self.engine.merge_branch(self.repo, child, tip)
            self.assertEqual(rejected.exception.code, "BAD_BRANCH_SNAPSHOT")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_takeover_checks_draft_ref_and_parent_instance(self):
        child = self.delegate()["child_branch"]
        tip = self.change(child, "src/a")
        lease = self.engine.escalate_delegation(self.repo, branch=child)
        ref = f"refs/bbx/drafts/{lease['delegation_id']}"
        self.assertEqual(_git.ref_oid(self.repo, ref), tip)
        command(self.repo, "update-ref", ref, self.base, tip)
        with self.assertRaises(BbxError) as denied:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(denied.exception.code, "DRAFT_MISMATCH")
        command(self.repo, "update-ref", ref, tip, self.base)
        self.engine.branch_configure(self.repo, "plan", self.contract, reset=True)
        with self.assertRaises(BbxError) as stale:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(stale.exception.code, "DELEGATION_MISMATCH")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_cleaned_delegation_replay_checks_owner_and_reachability_with_active_sibling(self):
        child = self.delegate(allow=["src/a"])["child_branch"]
        sibling = self.delegate(deputy="two", allow=["src/b"])["child_branch"]
        tip = self.change(child, "src/a")
        self.change("plan", "side")
        receipt = self.engine.merge_branch(self.repo, child, tip, cleanup=True)
        self.assertNotEqual(receipt.main_after, tip)
        self.assertIsNone(_git.ref_oid(self.repo, _records.child_ref(child)))
        self.assertEqual(self.engine.merge_branch(self.repo, child, tip, cleanup=True), receipt)
        self.assertEqual(_git.head(self.parent), receipt.main_after)
        self.assertEqual(len(self.engine.active_branch(self.repo, "plan").merged_children), 1)

        path = Path(receipt.merge_record)
        original = json.loads(path.read_bytes())
        write_json(path, {**original, "delegation_generation": original["delegation_generation"] + 1})
        with self.assertRaises(BbxError) as mismatch:
            self.engine.merge_branch(self.repo, child, tip)
        self.assertEqual(mismatch.exception.code, "DELEGATION_MISMATCH")
        write_json(path, original)

        # The verified child is reachable, but the published composite is not.
        command(self.parent, "reset", "--hard", tip)
        with self.assertRaises(BbxError) as moved:
            self.engine.merge_branch(self.repo, child, tip)
        self.assertEqual(moved.exception.code, "BASE_MOVED")
        self.assertEqual(_git.head(self.parent), tip)
        self.assertEqual(self.binding(sibling).delegation_state, "ACTIVE")

    def test_takeover_requires_clear_parent_even_with_disjoint_sibling(self):
        child = self.delegate(allow=["src/a"])["child_branch"]
        self.delegate(deputy="two", allow=["src/b"])
        draft = self.change(child, "src/a")
        self.engine.escalate_delegation(self.repo, branch=child)
        with self.assertRaises(BbxError) as blocked:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=draft)
        self.assertEqual(blocked.exception.code, "OPEN_LEASES")
        self.assertEqual(_git.head(self.parent), self.base)
        self.assertEqual(self.binding(child).delegation_state, "ESCALATED")

    def test_takeover_pins_only_committed_draft_and_recovers_publication(self):
        child = self.delegate(gate="exit 9")["child_branch"]
        draft = self.change(child, "src/a")
        wt = self.binding(child).child_wt
        (wt / "src/b").touch()
        frozen = self.engine.escalate_delegation(self.repo, branch=child, reason="blocked")
        self.assertEqual(frozen["dirty_paths"], ("src/b",))
        self.assertEqual(frozen["frozen_draft_sha"], draft)
        self.assertEqual(self.binding(child).delegation_generation, 2)
        self.assertEqual(self.binding("plan").active_delegation_scopes, ())
        late = self.change(child, "src/b")
        with self.assertRaises(BbxError):
            self.engine.merge_branch(self.repo, child, late)
        with self.assertRaises(BbxError):
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=late)
        self.change("plan", "other")
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=draft)
        receipt = self.engine.takeover_delegation(self.repo, branch=child, draft_sha=draft)
        self.assertEqual(receipt["takeover_oid"], _git.head(self.parent))
        self.assertEqual(receipt["state"], "ESCALATED")
        self.assertTrue((self.parent / "src/a").exists())
        self.assertFalse((self.parent / "src/b").exists())
        with self.assertRaises(BbxError):
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=draft)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            row, = review.merged_children
            self.assertEqual(row.verified_sha, draft)
            self.assertTrue(review.merged_children_chain_valid)

    def test_gate_runs_on_actual_merge_commit_and_recovery_precedes_revocation(self):
        child = self.delegate()["child_branch"]
        verified = self.change(child, "src/a")
        self.change("plan", "side")
        inspected = []
        state = self.repo_state

        def gate(checkout, *_):
            with file_lock(state.root / POLICY_LOCK_FILE, blocking=False):
                self.assertTrue((checkout / "src/a").exists() and (checkout / "side").exists())
                inspected.append(_git.head(checkout))
            return 0

        with self.verifier(side_effect=gate), self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, child, verified)
        self.assertEqual(inspected, [_git.head(self.parent)])
        result = self.engine.escalate_delegation(self.repo, branch=child)
        self.assertEqual((result["state"], result["merged_oid"]), ("ABSORBED", inspected[0]))
        self.assertEqual(self.binding("plan").active_delegation_scopes, ())
        self.engine.merge_branch(self.repo, child, verified)
        self.assertEqual(len(self.engine.active_branch(self.repo, "plan").merged_children), 1)

    def test_revocation_cancels_unpublished_checkout_before_takeover(self):
        child = self.delegate()["child_branch"]
        tip = self.change(child, "src/a")
        with self.interrupt_after_checkout(self.parent), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, child, tip, cleanup=True)
        self.assertEqual(_git.head(self.parent), self.base)
        self.assertTrue((self.parent / "src/a").exists())
        self.engine.escalate_delegation(self.repo, branch=child)
        self.assertTrue(_git.clean(self.parent, expected=self.base))
        self.assertFalse((self.parent / "src/a").exists())
        result = self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(result["takeover_oid"], tip)
        self.assertTrue(self.binding(child).registered)

    def test_revocation_wins_while_gate_is_unlocked(self):
        child = self.delegate()["child_branch"]
        verified = self.change(child, "src/a")

        def revoke(*_):
            self.engine.abort_delegation(self.repo, branch=child)
            return 0

        with self.verifier(side_effect=revoke), self.assertRaises(BbxError) as refused:
            self.engine.merge_branch(self.repo, child, verified)
        self.assertEqual(refused.exception.code, "DELEGATION_REVOKED")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_takeover_rejects_draft_outside_delegated_scope(self):
        child = self.delegate(allow=["src/a"])["child_branch"]
        draft = self.change(child, "outside")
        frozen = self.engine.escalate_delegation(self.repo, branch=child)
        self.assertEqual(frozen["frozen_draft_sha"], draft)
        with self.assertRaises(BbxError) as denied:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=draft)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_each_commit_and_rename_source_audited_even_on_takeover(self):
        child = self.delegate()["child_branch"]
        wt = self.binding(child).child_wt
        for old, new in (("src/protected.txt", "src/new"), ("src/new", "src/protected.txt")):
            command(wt, "mv", old, new)
            command(wt, "commit", "-m", "Rename")
        tip = self.change(child, "src/a")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, child, tip)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.engine.escalate_delegation(self.repo, branch=child)
        with self.assertRaises(BbxError) as denied:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_parent_pin_drift_blocks_normal_and_frozen_delivery(self):
        child = self.delegate(read_pins=["base.txt"])["child_branch"]
        tip = self.change(child, "src/a")
        before = self.change("plan", "base.txt")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, child, tip)
        self.assertEqual(denied.exception.code, "API_PIN_DRIFT")
        self.engine.escalate_delegation(self.repo, branch=child)
        with self.assertRaises(BbxError) as denied:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(denied.exception.code, "API_PIN_DRIFT")
        self.assertEqual(_git.head(self.parent), before)

    def test_merge_branch_pending_recovery_refreshes_only_recovered_runs(self):
        first_info = self.delegate(deputy="first", allow=("src/a",))
        first = first_info["child_branch"]
        second = self.delegate(deputy="second", allow=("src/b",))["child_branch"]
        first_tip = self.change(first, "src/a")
        second_tip = self.change(second, "src/b")
        state = self.repo_state
        hot_dir = state.subdir("runs", create=True)
        cold_dir = state.archive("runs", create=True)
        # Seed a landed run for `first` (so pending merge carries run_ids=["runfirst"]) plus unrelated hot/cold runs.
        write_json(hot_dir / "runfirst.json", {
            "run_id": "runfirst", "target_ref": _records.child_ref(first),
            "instance_id": first_info["child_instance_id"], "planned_slices": ["s1"], "slices": {},
            "landed": {"landed_oid": first_tip, "slice_heads": {"s1": first_tip}}, "partial_landed": None,
        })
        for idx in range(3):
            write_json(hot_dir / f"other{idx}.json", {
                "run_id": f"other{idx}", "target_ref": f"refs/heads/feat/unrelated-{idx}",
                "instance_id": f"inst_u_{idx}", "planned_slices": [], "slices": {},
                "landed": None, "partial_landed": None,
            })
        write_json(cold_dir / "cold0.json", {
            "run_id": "cold0", "target_ref": "refs/heads/feat/archived",
            "instance_id": "inst_cold", "planned_slices": [], "slices": {},
            "landed": None, "partial_landed": None,
        })
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, first, first_tip)
        self.assertTrue(list(state.subdir("merges").glob(".*.pending")))

        reads = []
        real_read = _state._read_run_with_mtime

        def track(path, run_id, *, required=True):
            reads.append(run_id)
            return real_read(path, run_id, required=required)

        with patch.object(_state, "_read_run_with_mtime", side_effect=track):
            self.engine.merge_branch(self.repo, second, second_tip)
        # Unrelated hot/cold runs are read once pre-gate and once post-gate (2 times each), never re-scanned on recovery.
        for unrelated in ("other0", "other1", "other2", "cold0"):
            self.assertEqual(reads.count(unrelated), 2, f"Unexpected re-scan of {unrelated}: {reads}")
        self.assertEqual(state.run("runfirst")["merged_verified_sha"], first_tip)
