"""Plan tree configuration, merge recovery, and aggregate review evidence."""

from collections import namedtuple
from dataclasses import asdict, replace
from hashlib import sha256
from inspect import Parameter, signature
import json
import multiprocessing
import os
from pathlib import Path
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _delivery, _git, _jj_backend, _lease_state, _merge, _records
from boxes.worktree_occ._state import file_lock, write_json
from contracts.ports.worktree_contract import DELEGATION_WORKTREES_DIR, POLICY_LOCK_FILE, BranchContract, WorktreeOccPort
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError, CHILD_WORKTREES_DIR, RUN_LOCKS_SUBDIR


class OccPlanTreeExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.edit_worker)
        self.parent_ref = "refs/heads/feat/plan"
        self.parent_contract = BranchContract(goal="Deliver plan", gate="test -f base.txt", agy_session_dir=str(self.root))
        self.child_contract = replace(self.parent_contract, base_ref="feat/plan")
        self.engine.branch_configure(self.repo, "plan", self.parent_contract)
        self.parent = self.checkout("plan")

    def checkout(self, branch):
        return self.engine.resolve_child_worktree(self.repo, branch).child_wt

    def add_child(self, branch):
        self.engine.branch_configure(self.repo, branch, self.child_contract)
        return self.checkout(branch)

    def change(self, checkout, name):
        (checkout / name).write_text(name + "\n", encoding="utf-8")
        commit_paths(checkout, f"Add {name}", name)
        return _git.head(checkout)

    def review(self, branch, verdict="PASS", *, frozen_objective_reviewed=True, plan_sha256=None):
        with self.engine.open_branch_review(self.repo, branch) as review:
            return self.engine.commit_branch_review(self.repo, review, {"verdict": verdict, "intent_aligned": True},
                                                    frozen_objective_reviewed=frozen_objective_reviewed,
                                                    plan_sha256=plan_sha256)

    def test_child_base_is_frozen_and_used_for_creation_review_and_status(self):
        base_specified = signature(WorktreeOccPort.branch_configure).parameters["base_specified"]
        self.assertEqual(base_specified.kind, Parameter.KEYWORD_ONLY)
        self.assertIsNone(base_specified.default)
        parent_head = self.change(self.parent, "parent.txt")
        child = self.add_child("plan--one")
        self.assertEqual(_git.head(child), parent_head)
        self.assertEqual(self.engine.resolve_child_worktree(self.repo, "plan--one").base_ref, self.parent_ref)
        updated = self.engine.branch_configure(self.repo, "plan--one", self.parent_contract)
        self.assertEqual(updated.contract.base_ref, self.parent_ref)
        with self.assertRaises(BbxError) as immutable:
            self.engine.branch_configure(self.repo, "plan--one", self.parent_contract, base_specified=True)
        self.assertEqual(immutable.exception.code, "BASE_BRANCH_IMMUTABLE")
        with self.assertRaises(BbxError) as cycle:
            self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, base_ref="feat/plan--one"),
                                         reset=True)
        self.assertEqual(cycle.exception.code, "BASE_BRANCH_CYCLE")

        with self.engine.open_branch_review(self.repo, "plan--one") as review:
            self.assertEqual(review.base_ref, self.parent_ref)
            self.assertEqual(review.main_base_sha, parent_head)
            self.assertEqual(_git.ref_oid(review.sandbox_cwd, self.parent_ref), parent_head)
            self.assertEqual(_git.ref_oid(review.sandbox_cwd, _git.MAIN_REF), self.base)
        self.review("plan--one")
        status = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
        self.assertEqual(status["feat/plan--one"]["base_sha"], parent_head)
        self.assertEqual(status["feat/plan--one"]["review_status"], "FRESH")

    def test_merge_recovery_updates_parent_then_main_and_gc(self):
        child = self.add_child("plan--one")
        receipt = self.engine.submit(
            self.repo, branch="plan--one", request_id="leaf", run_id="child-run", default_verify_cmd="test -f base.txt",
            slices=[{"slice_id": "leaf", "intent": "Add leaf", "scope": {"allowed": ["src/**"]}}],
        )
        [ticket] = receipt.tickets
        key = ticket.lease_id
        self.engine.run_job(self.repo, lease_id=key, generation=ticket.generation)
        result = self.engine.wait_any(self.repo, branch="plan--one", lease_ids=[key], timeout_sec=0)
        self.assertEqual(result["state"], "ABSORBED", result)
        verified = result["landed_oid"]
        worker = Path(self.engine.status(self.repo, "child-run")["run"]["slices"]["leaf"]["wt_real"])
        self.review("plan--one")
        with self.assertRaises(BbxError) as wrong_route:
            self.engine.merge_main(self.repo, "plan--one", verified)
        self.assertEqual(wrong_route.exception.code, "SUBBRANCH_USE_MERGE_BRANCH")
        (self.parent / "untracked").touch()
        with self.assertRaises(BbxError) as dirty:
            self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(dirty.exception.code, "DIRTY_WORKTREE")
        self.assertEqual(_git.head(self.parent), self.base)
        (self.parent / "untracked").unlink()
        with self.interrupt_after_checkout(self.parent), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(_git.head(self.parent), self.base)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(_git.head(self.parent), verified)
        self.assertTrue((self.parent / "src/leaf.txt").exists())
        self.assertEqual(_git.head(self.repo), self.base)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.merged_children_chain_valid)
            self.assertEqual(review.trunk_direct_commit_files, ())
            self.assertFalse(review.has_direct_branch_runs)
            self.assertFalse(child.exists())
            gate = self.engine.verify_checkout(review.sandbox_cwd, review.contract.gate)
            self.assertTrue(gate.ok, gate)
            self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                             frozen_objective_reviewed=True, review_mode="trunk_seam")

        receipt = self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(receipt.dest_ref, self.parent_ref)
        [child_record] = self.engine.branch_configure(self.repo, "plan", self.parent_contract).merged_children
        self.assertTrue(child_record.review_passed)
        self.assertEqual(child_record.parent_contract_version, 1)
        self.assertEqual(child_record.parent_before, self.base)
        self.assertEqual(child_record.parent_after, verified)
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_clones"], [])
        self.engine.merge_main(self.repo, "plan", verified, cleanup=True)
        self.assertEqual(self.engine.merge_branch(self.repo, "plan--one", verified), receipt)
        self.assertIn(str(worker), self.engine.gc(self.repo, apply=True)["removed_clones"])

    def test_trunk_skip_and_derived_incremental_require_semantic_review(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "feature.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        report = {"verdict": "PASS", "intent_aligned": True}
        for mode in ("gate_only_skip", "incremental"):
            with self.subTest(mode=mode):
                if mode == "incremental":
                    verified = self.change(self.parent, "extra.txt")
                with self.engine.open_branch_review(self.repo, "plan") as review:
                    self.engine.commit_branch_review(
                        self.repo, review, report, review_mode=mode, gate_only_refresh=mode == "gate_only_skip",
                        frozen_objective_reviewed=True, prior_reviewed_sha=review.prior_reviewed_sha,
                    )
                status = next(row for row in self.engine.status(self.repo)["branches"]
                              if row["target_ref"] == self.parent_ref)
                self.assertEqual(status["review_status"], "UNREVIEWED")
                with self.assertRaises(BbxError) as denied:
                    self.engine.merge_main(self.repo, "plan", verified)
                self.assertEqual(denied.exception.code, "DELIVERY_REVIEW_REQUIRED")
                self.assertEqual(_git.head(self.repo), self.base)

    def test_sibling_sync_preserves_chain_and_archive_checks_history_and_base(self):
        protected = replace(self.parent_contract, protect=("upstream*.txt",))
        self.engine.branch_configure(self.repo, "plan", protected)
        first = self.add_child("plan--one")
        second = self.add_child("plan--two")
        one = self.change(first, "one.txt")
        self.change(second, "two.txt")
        self.review("plan--one")
        self.review("plan--two")
        self.engine.merge_branch(self.repo, "plan--one", one, cleanup=True)
        command(second, "merge", "--no-edit", self.parent_ref)
        with self.engine.open_branch_review(self.repo, "plan--two") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                             gate_only_refresh=True, review_mode="gate_only_skip")
        two = _git.head(second)
        self.engine.merge_branch(self.repo, "plan--two", two)

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.merged_children_chain_valid)
            self.assertEqual([row.parent_after for row in review.merged_children], [one, two])
            self.assertTrue(all(row.review_passed for row in review.merged_children))
            self.review("plan", "ISSUES_FOUND")
            with self.assertRaises(BbxError) as stale:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.reviews[-1].verdict, "ISSUES_FOUND")
            self.assertTrue(review.merged_children_chain_valid)

        self.review("plan")
        self.change(self.repo, "upstream.txt")
        command(self.parent, "merge", "--no-edit", "main")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            self.assertEqual(review.trunk_direct_commit_files, ())
            self.change(self.repo, "upstream-again.txt")
            with self.assertRaises(BbxError) as stale_base:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale_base.exception.code, "BRANCH_REVIEW_CAS_FAILED")

    def test_legacy_merge_evidence_keeps_missing_parent_identity(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        path = _delivery._instance_path(self.repo_state, self.parent_ref)
        data = json.loads(path.read_bytes())
        del data["merged_children"][0]["parent_instance_id"]
        write_json(path, data)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertIsNone(review.merged_children[0].parent_instance_id)

    def merge_without_review_credit(self, branch, verified):
        result = self.engine.merge_branch(self.repo, branch, verified)
        self.assertFalse(result.merged_child.review_passed)
        self.assertIsNone(result.merged_child.review_out_path)
        self.assertEqual(_git.head(self.parent), result.main_after)
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertEqual(facts.merged_children[-1].verified_sha, verified)
            self.assertFalse(facts.merged_children[-1].review_passed)
        return result

    def test_unreviewed_child_merges_without_review_credit(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "unreviewed.txt")
        self.merge_without_review_credit("plan--one", verified)

    def test_legacy_dual_objective_child_cannot_supply_merge_credit(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Background")
        self.child_contract = replace(self.child_contract, plan=str(plan))
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        legacy = self.review("plan--one", plan_sha256=sha256(plan.read_bytes()).hexdigest())
        self.assertTrue(legacy.frozen_objective_reviewed)
        self.assertIsNone(legacy.review_mode)
        self.merge_without_review_credit("plan--one", verified)

    def test_prior_review_covers_only_landings_before_the_reviewed_integration(self):
        one = self.change(self.add_child("one"), "one.txt")
        self.engine.merge_branch(self.repo, "one", one)
        self.change(self.parent, "integration.txt")
        self.review("plan")
        two = self.change(self.add_child("two"), "two.txt")
        self.change(self.parent, "fix.txt")
        self.engine.merge_branch(self.repo, "two", two)
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertNotEqual(facts.merged_children[-1].parent_after, two)
            self.assertEqual(facts.prior_covered_landings, (one,))

    def test_disjoint_merge_reuses_review_bound_to_both_diverged_tips(self):
        first = self.add_child("one")
        second = self.add_child("two")
        one = self.change(first, "one.txt")
        two = self.change(second, "two.txt")
        self.review("one")
        self.engine.merge_branch(self.repo, "one", one)
        reviewed = self.review("two")
        self.assertEqual((reviewed.main_base_sha, reviewed.reviewed_sha), (one, two))
        with self.verifier(side_effect=AssertionError("repeated child gate")):
            receipt = self.engine.merge_branch(self.repo, "two", two)
        self.assertEqual(receipt.merged_child.merge_parents, (one, two))
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertTrue(facts.merged_children[-1].review_passed)
            self.assertEqual(facts.merged_children[-1].review_out_path, reviewed.out_path)
            self.assertEqual(facts.trunk_direct_commit_files, ())

    def test_review_of_diverged_tips_expires_on_parent_advance_and_cannot_relax_main(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.change(self.parent, "first.txt")
        self.review("leaf")
        self.change(self.parent, "second.txt")
        with self.verifier(return_value=0) as gate:
            merged = self.merge_without_review_credit("leaf", tip)
        gate.assert_called_once()

        self.change(self.repo, "upstream.txt")
        prior = self.engine.active_branch(self.repo, "plan")
        self.review("plan")
        with self.assertRaises(BbxError) as delivery:
            self.engine.verified_delivery(self.repo, prior, merged.main_after)
        self.assertEqual(delivery.exception.code, "DELIVERY_REVIEW_REQUIRED")
        with self.assertRaises(BbxError) as merge:
            self.engine.merge_main(self.repo, "plan", merged.main_after)
        self.assertEqual(merge.exception.code, "NON_FAST_FORWARD")

    def test_direct_deletion_after_upstream_sync_survives_equal_interval_trees(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.review("leaf")
        self.engine.merge_branch(self.repo, "leaf", tip)
        self.change(self.repo, "upstream.txt")
        command(self.parent, "merge", "--no-edit", "main")
        command(self.parent, "rm", "upstream.txt")
        command(self.parent, "commit", "-m", "Drop upstream file")
        self.assertEqual(_git.diff_paths(self.parent, tip, "HEAD"), ())
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.trunk_direct_commit_files, ("upstream.txt",))

    def test_direct_interval_excludes_clean_sync_but_includes_discarded_upstream_changes(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        self.review("leaf")
        self.engine.merge_branch(self.repo, "leaf", tip)
        self.change(self.repo, "synced.txt")
        command(self.parent, "merge", "--no-edit", "main")
        self.change(self.repo, "discarded.txt")
        command(self.parent, "merge", "--no-edit", "-s", "ours", "main")
        child = self.add_child("second")
        second = self.change(child, "second.txt")
        self.review("second")
        self.engine.merge_branch(self.repo, "second", second)
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertEqual(facts.trunk_direct_commit_files, ("discarded.txt",))

    def test_shared_child_tip_preserves_distinct_review_evidence(self):
        first = self.add_child("one")
        second = self.add_child("two")
        tip = self.change(first, "shared.txt")
        command(second, "merge", "--ff-only", tip)
        one = self.review("one")
        self.engine.merge_branch(self.repo, "one", tip)
        two = self.review("two")
        self.engine.merge_branch(self.repo, "two", tip)

        snapshot = self.engine.active_branch(self.repo, "plan")
        a, b = snapshot.merged_children
        self.assertNotEqual(a.instance_id, b.instance_id)
        self.assertEqual((a.parent_after, b.parent_after), (tip, tip))
        self.assertEqual((a.review_out_path, b.review_out_path), (one.out_path, two.out_path))
        self.assertEqual((a.changed_files, b.changed_files), (("shared.txt",), ()))
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.merged_children, snapshot.merged_children)

    def test_unfrozen_objective_has_no_review_credit_on_both_merge_paths(self):
        first = self.add_child("plan--one")
        second = self.add_child("plan--two")
        one = self.change(first, "one.txt")
        self.change(second, "two.txt")
        self.review("plan--one", frozen_objective_reviewed=False)
        self.review("plan--two", frozen_objective_reviewed=False)

        self.merge_without_review_credit("plan--one", one)
        self.merge_without_review_credit("plan--two", _git.head(second))

    def test_parent_plan_drift_after_child_review_disqualifies_merge_evidence(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Deliver one.txt.\n")
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, plan=str(plan)))
        self.child_contract = replace(self.child_contract, goal="Deliver one.txt")
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        digest = sha256(plan.read_bytes()).hexdigest()
        reviewed = self.review("plan--one")
        self.assertIsNone(reviewed.plan_sha256)
        self.assertEqual(reviewed.parent_plan_sha256, digest)

        plan.write_bytes(b"Deliver one.txt and two.txt.\n")
        self.merge_without_review_credit("plan--one", verified)

    def test_review_credit_requires_parent_identity_and_version_from_review(self):
        for suffix, reset in (("reset", True), ("update", False), ("legacy", None)):
            with self.subTest(suffix=suffix):
                branch = f"plan--{suffix}"
                child = self.add_child(branch)
                verified = self.change(child, f"{suffix}.txt")
                reviewed = self.review(branch)
                if reset is None:
                    path = _delivery._instance_path(self.repo_state, f"{self.parent_ref}--{suffix}")
                    data = json.loads(path.read_bytes())
                    del data["review_evidence"][str(reviewed.round)]["parent_instance_id"]
                    write_json(path, data)
                else:
                    contract = self.parent_contract if reset else replace(self.parent_contract, goal=suffix)
                    parent = self.engine.branch_configure(
                        self.repo, "plan", contract, reset=reset,
                    )
                    if reset:
                        self.assertNotEqual(parent.instance_id, reviewed.parent_instance_id)
                        self.assertEqual(parent.contract_version, reviewed.parent_contract_version)
                    else:
                        self.assertEqual(parent.instance_id, reviewed.parent_instance_id)
                        self.assertGreater(parent.contract_version, reviewed.parent_contract_version)
                self.merge_without_review_credit(branch, verified)

    def test_child_sync_refresh_carries_original_parent_plan_evidence(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Integrate one.txt.\n")
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, plan=str(plan)))
        child = self.add_child("plan--one")
        self.change(child, "one.txt")
        first = self.review("plan--one")

        plan.write_bytes(b"Integrate one.txt and two.txt.\n")
        self.change(self.parent, "parent.txt")
        command(child, "merge", "--no-edit", self.parent_ref)
        with self.engine.open_branch_review(self.repo, "plan--one") as review:
            self.assertTrue(review.zero_overlap_sync_proven)
            refreshed = self.engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                gate_only_refresh=True, review_mode="gate_only_skip", prior_reviewed_sha=first.reviewed_sha,
            )
        self.assertEqual(refreshed.parent_plan_sha256, first.parent_plan_sha256)
        self.merge_without_review_credit("plan--one", _git.head(child))

    def test_aggregate_review_requires_parent_plan_evidence_at_open_and_archive(self):
        plan = self.root / "plan.md"
        original = b"Integrate one.txt.\n"
        plan.write_bytes(original)
        digest = sha256(original).hexdigest()
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, plan=str(plan)))
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        report = {"verdict": "PASS", "intent_aligned": True}

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.plan_sha256, digest)
            self.assertEqual(review.merged_children[0].parent_plan_sha256, digest)
            with self.assertRaises(BbxError) as invalid:
                self.engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True,
                                                 review_mode="gate_only_skip")
            self.assertEqual(invalid.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")
            plan.write_bytes(b"Integrate one.txt and two.txt.\n")
            with self.assertRaises(BbxError) as drift:
                self.engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True,
                                                 review_mode="gate_only_skip", plan_sha256=digest)
            self.assertEqual(drift.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertIsNone(review.prior_review)
            self.assertEqual(review.merged_children[0].parent_plan_sha256, digest)
            self.assertNotEqual(review.plan_sha256, digest)

        plan.write_bytes(original)
        path = _delivery._instance_path(self.repo_state, self.parent_ref)
        data = json.loads(path.read_bytes())
        del data["merged_children"][0]["parent_plan_sha256"]
        write_json(path, data)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.plan_sha256, digest)
            self.assertIsNone(review.merged_children[0].parent_plan_sha256)

    def test_review_history_preserves_objective_evidence_and_rejects_stale_plan(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Integrate one.txt.\n")
        digest = sha256(plan.read_bytes()).hexdigest()
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, plan=str(plan)))
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        self.review("plan", "ISSUES_FOUND", plan_sha256=digest)

        for frozen, aligned in ((False, True), (True, False)):
            with self.engine.open_branch_review(self.repo, "plan") as review:
                self.engine.commit_branch_review(
                    self.repo, review, {"verdict": "PASS", "intent_aligned": aligned},
                    frozen_objective_reviewed=frozen, plan_sha256=digest,
                )
        for evidence in (None, sha256(b"Different plan").hexdigest()):
            with self.subTest(evidence=evidence), self.assertRaises(BbxError) as stale:
                self.review("plan", plan_sha256=evidence)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")
        self.review("plan", plan_sha256=digest)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual([(r.verdict, r.intent_aligned, r.frozen_objective_reviewed) for r in review.reviews], [
                ("ISSUES_FOUND", True, True), ("PASS", True, False), ("PASS", False, True), ("PASS", True, True),
            ])
            self.assertTrue(all(r.plan_sha256 == digest for r in review.reviews))

    def test_parent_and_child_share_one_protection_budget_for_repeated_patterns(self):
        patterns = tuple(f"protected/{index}" for index in range(600))
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, protect=patterns))
        self.engine.branch_configure(self.repo, "leaf", replace(self.child_contract, protect=patterns))
        tip = self.change(self.checkout("leaf"), "src/allowed")
        self.assertEqual(self.engine.merge_branch(self.repo, "leaf", tip).main_after, tip)

    def test_fast_forward_checks_parent_protection_on_link_target(self):
        contract = replace(self.parent_contract, protect=("SRC/PROTECTED.txt",))
        self.engine.branch_configure(self.repo, "plan", contract)
        child = self.add_child("leaf")
        (child / "src/link").symlink_to("protected.txt")
        commit_paths(child, "Add link", "src/link")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "leaf", _git.head(child))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("src/protected.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_diverged_merge_resolves_child_link_through_parent_tree(self):
        self.child_contract = replace(self.child_contract, protect=("src/protected.txt",))
        self.change(self.parent, "src/hop")
        child = self.add_child("leaf")
        (child / "src/link").symlink_to("hop")
        commit_paths(child, "Add link", "src/link")
        (self.parent / "src/hop").unlink()
        (self.parent / "src/hop").symlink_to("protected.txt")
        commit_paths(self.parent, "Redirect hop", "src/hop")
        current = _git.head(self.parent)
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "leaf", _git.head(child))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("src/protected.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), current)

    def test_merge_checks_parent_unicode_question_mark_protection(self):
        protected = replace(self.parent_contract, protect=("src/?.py",))
        self.engine.branch_configure(self.repo, "plan", protected)
        child = self.add_child("plan--one")
        tip = self.change(child, "src/é.py")
        self.review("plan--one")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "plan--one", tip)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertEqual(_git.head(self.parent), self.base)

    def test_merge_checks_trunk_protection_on_rename_source(self):
        protected = replace(self.parent_contract, protect=("BASE.*",))
        self.engine.branch_configure(self.repo, "plan", protected)
        child = self.add_child("plan--one")
        command(child, "mv", "base.txt", "renamed.txt")
        command(child, "commit", "-m", "Rename protected file")
        self.review("plan--one")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "plan--one", _git.head(child))
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        self.assertIn("base.txt", denied.exception.message)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_trunk_contract_update_invalidates_existing_merge_evidence(self):
        first = self.add_child("plan--one")
        one = self.change(first, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", one)

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual(review.merged_children[0].parent_contract_version, review.contract_version)
            updated = self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, goal="New goal"))
            self.assertEqual(updated.contract_version, review.contract_version + 1)
            self.assertEqual(updated.merged_children[0].parent_contract_version, review.contract_version)
            with self.assertRaises(BbxError) as stale:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True, review_mode="gate_only_skip")
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertNotEqual(review.merged_children[0].parent_contract_version, review.contract_version)
        second = self.add_child("plan--two")
        two = self.change(second, "two.txt")
        self.review("plan--two")
        merged = self.engine.merge_branch(self.repo, "plan--two", two)
        self.assertEqual(merged.merged_child.parent_contract_version, updated.contract_version)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertEqual([row.parent_contract_version for row in review.merged_children],
                             [updated.contract_version - 1, updated.contract_version])

    def test_parallel_children_recover_exact_two_parent_commit_and_track_direct_intervals(self):
        self.change(self.parent, "contract.txt")
        first = self.add_child("one")
        second = self.add_child("two")
        third = self.add_child("three")
        one = self.change(first, "one.txt")
        two = self.change(second, "two.txt")
        (third / "one.txt").write_text("parallel change\n")
        commit_paths(third, "Competing change", "one.txt")
        three = _git.head(third)
        ff = self.engine.merge_branch(self.repo, "one", one)
        self.assertEqual(ff.main_after, one)
        self.assertEqual(set(asdict(ff.timing)), {"child_gate_ms", "merge_construct_ms", "cas_checkout_ms"})
        (self.parent / "one.txt").write_text("integration\n")
        commit_paths(self.parent, "Integrate one", "one.txt")
        before = _git.head(self.parent)
        with self.interrupt_after_checkout(self.parent), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "two", two)
        [pending] = self.repo_state.subdir("merges").glob(".*.pending")
        journal = json.loads(pending.read_bytes())
        after = journal["main_after"]
        self.assertNotEqual(after, two)
        self.assertEqual(journal["verified_sha"], two)
        self.assertEqual(_git.head(self.parent), before)
        self.assertTrue((self.parent / "two.txt").exists())
        wrong = _git.line(self.repo, "commit-tree", f"{after}^{{tree}}", "-p", before, "-p", three, "-m", "Wrong source")
        write_json(pending, {**journal, "main_after": wrong})
        with self.assertRaises(BbxError) as mismatch:
            self.engine.merge_branch(self.repo, "two", two)
        self.assertEqual(mismatch.exception.code, "MERGE_RECORD_CONFLICT")
        write_json(pending, journal)
        with (patch.object(_merge, "_merge_commit", side_effect=AssertionError("reconstructed merge")),
              self.verifier(side_effect=AssertionError("repeated gate"))):
            with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
                self.engine.merge_branch(self.repo, "two", two)
            self.assertEqual(_git.head(self.parent), after)
            self.assertEqual(_git.line(self.repo, "show", "-s", "--format=%P", after), f"{before} {two}")
            receipt = self.engine.merge_branch(self.repo, "two", two)
            self.assertEqual(receipt, self.engine.merge_branch(self.repo, "two", two))
        self.assertFalse(pending.exists())
        self.assertEqual(receipt.main_after, after)
        self.assertEqual(receipt.verified_sha, two)
        self.assertEqual(receipt.merged_child.merge_parents, (before, two))
        self.assertEqual(set(asdict(receipt.timing)), set(asdict(ff.timing)))
        (self.parent / "two.txt").write_text("follow up\n")
        commit_paths(self.parent, "Integrate two", "two.txt")
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertTrue(facts.merged_children_chain_valid)
            self.assertEqual(facts.trunk_direct_commit_files, ("contract.txt", "one.txt", "two.txt"))
            self.assertFalse(facts.has_direct_branch_runs)
            a, b = facts.merged_children
            self.assertEqual((a.changed_files, b.changed_files), (("one.txt",), ("two.txt",)))
            self.assertEqual(b.merge_parents, (before, two))
            self.assertEqual((b.verified_sha, b.parent_after), (two, after))
        with self.assertRaises(BbxError) as caught:
            self.engine.merge_branch(self.repo, "three", three)
        self.assertEqual(caught.exception.code, "MERGE_OVERLAP_REQUIRES_SYNC")
        self.assertEqual(caught.exception.details["overlap_files"], ["one.txt"])

    def test_unlocked_pinned_gate_rechecks_versions_and_open_leases(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        state = self.repo_state
        active = self.engine.active_branch(self.repo, "leaf")
        run = {"target_ref": active.target_ref, "instance_id": active.instance_id, "run_id": "leaf",
               "slices": {}, "pending_landing": None, "landed": None}
        state.save_run(run)

        def concurrent_change(checkout, writable, cmd, log):
            self.assertNotEqual(checkout, child)
            self.assertEqual(_git.head(checkout), tip)
            self.assertEqual(_git.ref_oid(checkout, self.parent_ref), self.base)
            with (file_lock(state.root / POLICY_LOCK_FILE, blocking=False),
                  file_lock(state.subdir("runs") / "leaf.lock", blocking=False)):
                pass
            self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, goal="changed"))
            return 0

        with self.verifier(side_effect=concurrent_change), self.assertRaises(BbxError) as race:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(race.exception.code, "BRANCH_CAS_FAILED")
        self.assertIsNone(self.engine.active_branch(self.repo, "leaf").gate_verified_sha)

        def concurrent_lease(*args):
            item = {"slice_id": "new", "generation": 1, "spec": {"scope": {"allowed": ["src/**"]}}}
            _lease_state.new_lease(run, item, "request", "attempt")
            run["slices"]["new"] = item
            state.save_run(run)
            return 0

        with self.verifier(side_effect=concurrent_lease), self.assertRaises(BbxError) as lease:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(lease.exception.code, "OPEN_LEASES")
        self.assertEqual(_git.head(self.parent), self.base)
        self.assertIsNone(self.engine.active_branch(self.repo, "leaf").gate_verified_sha)

    def test_gate_version_cache_and_rollback_evidence(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        with patch.object(_git, "advance", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "leaf", tip)
        active = self.engine.active_branch(self.repo, "leaf")
        self.assertEqual((active.gate_verified_sha, active.gate_verified_contract_version), (tip, 1))
        path = _delivery._instance_path(self.repo_state, active.target_ref)
        data = json.loads(path.read_bytes())
        self.assertNotIn("gate_verified_sha", data)
        self.assertNotIn("gate_verified_contract_version", data)
        self.assertEqual(data["gate_evidence"]["verified_sha"], tip)
        with self.verifier(side_effect=AssertionError("repeated gate")), patch.object(
            _git, "advance", side_effect=KeyboardInterrupt
        ), self.assertRaises(KeyboardInterrupt):
            self.engine.merge_branch(self.repo, "leaf", tip)
        updated = self.engine.branch_configure(self.repo, "leaf", replace(self.child_contract, gate="exit 3"))
        self.assertEqual(updated.contract_version, 2)
        self.assertIsNone(updated.gate_verified_sha)
        self.assertIsNone(updated.gate_verified_contract_version)
        rewritten = json.loads(path.read_bytes())
        rewritten["gate_evidence"] = data["gate_evidence"]
        write_json(path, rewritten)
        self.assertIsNone(self.engine.active_branch(self.repo, "leaf").gate_verified_sha)
        with self.assertRaises(BbxError) as failed:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(failed.exception.code, "CHILD_GATE_FAILED")
        self.assertEqual(failed.exception.details["gate_result"]["exit_code"], 3)
        self.assertEqual(_git.head(self.parent), self.base)

    def test_child_snapshot_legacy_unpack_and_stale_index_recompute(self):
        child = self.add_child("leaf")
        tip = self.change(child, "leaf.txt")
        reviewed = self.review("leaf")
        with self.verifier(side_effect=AssertionError("fresh review already passed")):
            self.engine.merge_branch(self.repo, "leaf", tip)
        path = _delivery._instance_path(self.repo_state, self.parent_ref)
        data = json.loads(path.read_bytes())
        LegacyChild = namedtuple("LegacyChild", (
            "child_ref", "instance_id", "verified_sha", "parent_before", "parent_after",
            "review_passed", "parent_contract_version", "parent_plan_sha256", "parent_instance_id",
        ))
        [row] = data["merged_children"]
        self.assertEqual(LegacyChild(**row).verified_sha, tip)
        entry = data["child_evidence"][f"{tip}:{tip}"]
        self.assertEqual(entry["review_out_path"], reviewed.out_path)
        entry["changed_files"] = ["stale"]
        data["child_evidence"] = {f"{tip}:{self.base}": entry}
        write_json(path, data)
        [stored] = self.engine.active_branch(self.repo, "plan").merged_children
        self.assertIsNone(stored.review_out_path)
        self.assertEqual(stored.changed_files, ())
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertEqual(facts.merged_children[0].changed_files, ("leaf.txt",))

    def test_child_protection_and_directory_file_merge_conflict(self):
        self.child_contract = replace(self.child_contract, protect=("**/private",))
        child = self.add_child("leaf")
        tip = self.change(child, "src/private")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, "leaf", tip)
        self.assertEqual(denied.exception.code, "GIT_FENCE_DENY")
        other = self.add_child("other")
        (other / "dir").mkdir()
        tip = self.change(other, "dir/file")
        before = self.change(self.parent, "dir")
        with self.assertRaises(BbxError) as conflict:
            self.engine.merge_branch(self.repo, "other", tip)
        self.assertEqual(conflict.exception.code, "MERGE_CONFLICT")
        self.assertEqual(_git.head(self.parent), before)


def _interrupt_open(repo, stage):
    owner, name = (_delivery, "save_branch_snapshot") if stage == "instance" else (_lease_state, "save_delegation")
    save = getattr(owner, name)

    def interrupt(state, record):
        if stage != "checkout":
            save(state, record)
        os._exit(72)  # Simulate cancellation without unwinding the registration.

    with patch.object(owner, name, interrupt):
        WorktreeOccEngine(None).open_delegation(repo, branch="plan", deputy_id="one", allow=["src/**"],
                                               goal="Deliver", gate="test -f base.txt")


class DelegationExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.unexpected_worker)
        self.contract = BranchContract(goal="Plan", gate="test -f base.txt", protect=("src/protected.txt",),
                                       max_parallel=2, max_attempts=3, agy_session_dir=str(self.root))
        self.engine.branch_configure(self.repo, "plan", self.contract)
        self.parent = self.binding("plan").child_wt

    def binding(self, branch):
        return self.engine.resolve_child_worktree(self.repo, branch)

    def delegate(self, branch="plan", deputy="one", allow=("src/**",), gate="test -f base.txt", **options):
        return self.engine.open_delegation(self.repo, branch=branch, deputy_id=deputy, allow=allow,
                                           goal="Deliver", gate=gate, **options)

    def change(self, branch, name):
        checkout = self.binding(branch).child_wt
        (checkout / name).write_text(name + "\n")
        commit_paths(checkout, f"Write {name}", name)
        return _git.head(checkout)

    def submit_worker(self, branch, scope):
        spec = {"slice_id": "work", "intent": "Write one file", "scope": {"allowed": [scope]},
                "verify_cmd": self.contract.gate}
        with patch.object(_jj_backend, "require_version"):
            ticket, = self.engine.submit(self.repo, branch=branch, request_id="worker", slices=[spec]).tickets
        return ticket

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
        key = sha256(_delivery.child_ref(child).encode()).hexdigest()[:16]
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
            with self.assertRaises(BbxError), self.engine.open_branch_review(self.repo, branch):
                self.fail("Review opened while delegated")
        with self.assertRaises(BbxError):
            self.engine.merge_main(self.repo, "plan", self.base)

    def test_submit_checks_deduplicated_protection_budget_before_issuing_ticket(self):
        patterns = tuple(f"protected/{index}" for index in range(600))
        self.engine.branch_configure(self.repo, "plan", replace(self.contract, protect=patterns))
        spec = {"slice_id": "work", "intent": "Write", "verify_cmd": self.contract.gate,
                "scope": {"allowed": ["src/**"], "protected": [f"extra/{i}" for i in range(600)]}}
        with patch.object(_jj_backend, "require_version"):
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
            self.assertIsNone(_git.ref_oid(self.repo, _delivery.child_ref("plan--dep-one")))
            self.assertFalse(list(self.repo_state.subdir("instances").glob("*.pending")))
            self.assertFalse(list(self.repo_state.subdir("delegation_branches").glob("*.pending")))

    def interrupt_open(self, stage):
        process = multiprocessing.get_context("spawn").Process(target=_interrupt_open, args=(self.repo, stage))
        process.start()
        process.join(15)
        if process.is_alive():
            process.kill()
            process.join()
        self.assertEqual(process.exitcode, 72)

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
                self.assertIsNone(_git.ref_oid(self.repo, _delivery.child_ref(branch)))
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
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_branches"], [_delivery.child_ref(child)])
        self.assertEqual(self.repo_state.records("delegation_branches"), [])
        self.assertTrue(self.binding("plan").registered)

    def test_observer_bounds_short_text_without_changing_authoritative_records(self):
        state = self.repo_state
        scope = ("界" * 254 + "/") * 16 + "界" * 15 + "🌿"
        opened = self.delegate(allow=(scope,))
        path = _records.delegation_path(state, opened["delegation_id"])
        parent = next(row for row in self.engine.status(self.repo)["branches"] if row["branch"] == "feat/plan")
        self.assertEqual(parent["delegations"][0]["write_scope"], (scope,))

        goal = "\0" + "🌿" * 2048
        write_json(state.subdir(RUN_LOCKS_SUBDIR, create=True) / "long.json", {"run_id": "long", "goal": goal})

        status = self.engine.observer_status(self.repo)
        self.assertEqual(status.runs[0].goal, "\ufffd" + "🌿" * 2047)
        self.assertEqual(status.delegations[0].write_scope, (scope[:-1],))
        self.assertEqual(state.run("long")["goal"], goal)
        self.assertEqual(json.loads(path.read_bytes())["write_scope"], [scope])

    def test_observer_isolates_invalid_delegation_evidence(self):
        opened = self.delegate()
        state = self.repo_state
        path = _records.delegation_path(state, opened["delegation_id"])
        record = json.loads(path.read_bytes())
        for field in ("takeover_oid", "merged_oid", "frozen_draft_sha", "child_instance_id"):
            with self.subTest(field=field):
                write_json(path, {**record, field: {"instance_id": "private"}})
                status = self.engine.observer_status(self.repo)
                self.assertEqual((status.delegations, status.corrupt_delegations), ((), 1))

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

    def test_delegation_directory_cannot_redirect_creation_to_ordinary_children(self):
        root = self.parent.parent / DELEGATION_WORKTREES_DIR
        root.symlink_to(self.parent.parent, target_is_directory=True)
        with self.assertRaises(BbxError) as redirected:
            self.delegate()
        self.assertEqual(redirected.exception.code, "BAD_STATE_PATH")
        self.assertIsNone(_git.ref_oid(self.repo, _delivery.child_ref("plan--dep-one")))

    def test_dirty_delegated_checkout_blocks_cow(self):
        child = self.delegate()["child_branch"]
        wt = self.binding(child).child_wt
        (wt / "src/draft").touch()
        with self.assertRaises(BbxError) as dirty, self.engine.create_cow_sandbox(wt):
            self.fail("Opened a CoW diagnostic on uncommitted delegation changes")
        self.assertEqual(dirty.exception.code, "DIRTY_CHILD_WORKTREE")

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
        instance = _delivery._instance_path(state, _delivery.child_ref(child))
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
        self.engine.merge_branch(self.repo, first, one)
        self.assertEqual(_git.head(self.parent), one)
        self.assertEqual(self.binding("plan").active_delegation_scopes, (("src/b",),))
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
            lease = _records.lookup(state, _delivery.child_ref(sibling))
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
        observer = asdict(self.engine.observer_status(self.repo))
        self.assertNotIn("instance_id", observer["leases"][0])
        for rows in (parent["delegations"], observer["delegations"]):
            counts = {row["delegation_id"]: (row["open_child_leases"], row["unknown_child_leases"]) for row in rows}
            self.assertEqual(counts, {old["delegation_id"]: (0, 0), new["delegation_id"]: (1, 1)})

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
            self.assertFalse(row.review_passed)
            self.assertIsNone(row.review_out_path)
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
        self.change("plan", "base.txt")
        with self.assertRaises(BbxError) as denied:
            self.engine.merge_branch(self.repo, child, tip)
        self.assertEqual(denied.exception.code, "API_PIN_DRIFT")
        self.engine.escalate_delegation(self.repo, branch=child)
        with self.assertRaises(BbxError) as denied:
            self.engine.takeover_delegation(self.repo, branch=child, draft_sha=tip)
        self.assertEqual(denied.exception.code, "API_PIN_DRIFT")

    def test_plan_subbranch_same_tip_new_delegation_invalidates_review_and_propagates(self):
        sub = "feat/plan--sub"
        self.engine.branch_configure(self.repo, sub, replace(self.contract, base_ref="feat/plan"))
        tip = self.change(sub, "feature")
        with self.engine.open_branch_review(self.repo, sub) as review:
            self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                             frozen_objective_reviewed=True, review_mode="subbranch")
        child = self.delegate(sub)["child_branch"]
        self.engine.merge_branch(self.repo, child, tip)
        statuses = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
        self.assertEqual(statuses[sub]["review_status"], "UNREVIEWED")
        self.assertEqual(statuses[sub]["delegations"][0]["state"], "ABSORBED")
        self.engine.merge_branch(self.repo, sub, tip)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            row, = review.merged_children
            self.assertFalse(row.review_passed)
            self.assertIsNone(row.review_out_path)
