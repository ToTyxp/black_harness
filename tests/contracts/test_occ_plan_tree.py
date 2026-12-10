"""Plan tree configuration, merge recovery, and aggregate review evidence."""

from dataclasses import replace
from hashlib import sha256
from inspect import Parameter, signature
import json
from pathlib import Path

from boxes.worktree_occ import WorktreeOccEngine, _delivery, _git
from boxes.worktree_occ._state import write_json
from contracts.worktree_contract import BranchContract, WorktreeOccPort
from tests.contracts._occ_test_base import OccTestBase, command, commit_paths
from vocab import BbxError


class OccPlanTreeExam(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.commit_worker)
        self.parent_ref = "refs/heads/feat/plan"
        self.parent_contract = BranchContract(gate="test -f base.txt", agy_session_dir=str(self.root))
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
        result = self.engine.work(self.repo, branch="plan--one", run_id="child-run",
                                  default_verify_cmd="test -f base.txt",
                                  slices=[{"slice_id": "leaf", "intent": "Add leaf",
                                           "scope": {"allowed": ["src/**"]}}])
        self.assertTrue(result["ok"], result)
        verified = result["head_sha"]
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
            self.assertTrue(review.aggregated_children_eligible)
            self.assertFalse(child.exists())
            gate = self.engine.verify_checkout(review.sandbox_cwd, review.contract.gate)
            self.assertTrue(gate["ok"], gate)
            self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                             gate_only_refresh=True)

        receipt = self.engine.merge_branch(self.repo, "plan--one", verified, cleanup=True)
        self.assertEqual(receipt["dest_ref"], self.parent_ref)
        [child_record] = self.engine.branch_configure(self.repo, "plan", self.parent_contract).merged_children
        self.assertTrue(child_record.review_passed)
        self.assertEqual(child_record.parent_contract_version, 1)
        self.assertEqual(child_record.parent_before, self.base)
        self.assertEqual(child_record.parent_after, verified)
        self.assertEqual(self.engine.gc(self.repo, apply=True)["removed_clones"], [])
        self.engine.merge_main(self.repo, "plan", verified, cleanup=True)
        self.assertEqual(self.engine.merge_branch(self.repo, "plan--one", verified), receipt)
        self.assertIn(str(worker), self.engine.gc(self.repo, apply=True)["removed_clones"])

    def test_sibling_clean_sync_carries_review_and_blocking_review_prevents_gate_only(self):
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
            self.assertTrue(review.zero_overlap_eligible)
        two = _git.head(second)
        self.engine.merge_branch(self.repo, "plan--two", two)

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.aggregated_children_eligible)
            self.review("plan", "ISSUES_FOUND")
            with self.assertRaises(BbxError) as stale:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)

        self.review("plan")
        self.change(self.repo, "upstream.txt")
        command(self.parent, "merge", "--no-edit", "main")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.aggregated_children_eligible)
            self.change(self.repo, "upstream-again.txt")
            with self.assertRaises(BbxError) as stale_base:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True)
            self.assertEqual(stale_base.exception.code, "BRANCH_REVIEW_CAS_FAILED")

    def test_legacy_merge_evidence_without_parent_instance_requires_full_review(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        path = _delivery._instance_path(self.repo_state, self.parent_ref)
        data = json.loads(path.read_bytes())
        del data["merged_children"][0]["parent_instance_id"]
        write_json(path, data)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)

    def test_unreviewed_child_can_merge_but_disqualifies_aggregate_review(self):
        child = self.add_child("plan--one")
        verified = self.change(child, "unreviewed.txt")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)

    def test_unfrozen_objective_disqualifies_exact_and_zero_overlap_merges(self):
        first = self.add_child("plan--one")
        second = self.add_child("plan--two")
        one = self.change(first, "one.txt")
        self.change(second, "two.txt")
        self.review("plan--one", frozen_objective_reviewed=False)
        self.review("plan--two", frozen_objective_reviewed=False)

        exact = self.engine.merge_branch(self.repo, "plan--one", one)
        self.assertIs(exact["merged_child"]["review_passed"], False)
        command(second, "merge", "--no-edit", self.parent_ref)
        synced = self.engine.merge_branch(self.repo, "plan--two", _git.head(second))
        self.assertIs(synced["merged_child"]["review_passed"], False)
        self.assertEqual(_git.head(self.parent), _git.head(second))
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)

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
        merged = self.engine.merge_branch(self.repo, "plan--one", verified)
        self.assertEqual(merged["merged_child"]["parent_plan_sha256"], digest)
        self.assertIs(merged["merged_child"]["review_passed"], False)
        self.assertEqual(_git.head(self.parent), verified)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)

    def test_merge_requires_parent_identity_and_version_from_review(self):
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
                merged = self.engine.merge_branch(self.repo, branch, verified)
                self.assertIs(merged["merged_child"]["review_passed"], False)
                self.assertEqual(_git.head(self.parent), verified)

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
            self.assertTrue(review.zero_overlap_eligible)
            refreshed = self.engine.commit_branch_review(
                self.repo, review, {"verdict": "PASS", "intent_aligned": True}, gate_only_refresh=True,
            )
        self.assertEqual(refreshed.parent_plan_sha256, first.parent_plan_sha256)
        merged = self.engine.merge_branch(self.repo, "plan--one", _git.head(child))
        self.assertIs(merged["merged_child"]["review_passed"], False)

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
            self.assertTrue(review.aggregated_children_eligible)
            self.assertEqual(review.aggregated_plan_sha256, digest)
            with self.assertRaises(BbxError) as invalid:
                self.engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True)
            self.assertEqual(invalid.exception.code, "INVALID_REVIEW_REPORT")
            plan.write_bytes(b"Integrate one.txt and two.txt.\n")
            with self.assertRaises(BbxError) as drift:
                self.engine.commit_branch_review(self.repo, review, report, gate_only_refresh=True, plan_sha256=digest)
            self.assertEqual(drift.exception.code, "BRANCH_REVIEW_PLAN_CHANGED")
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertIsNone(review.prior_review)
            self.assertFalse(review.aggregated_children_eligible)

        plan.write_bytes(original)
        path = _delivery._instance_path(self.repo_state, self.parent_ref)
        data = json.loads(path.read_bytes())
        del data["merged_children"][0]["parent_plan_sha256"]
        write_json(path, data)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)

    def test_only_aligned_pass_with_matching_frozen_plan_evidence_clears_block(self):
        plan = self.root / "plan.md"
        plan.write_bytes(b"Integrate one.txt.\n")
        digest = sha256(plan.read_bytes()).hexdigest()
        self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, plan=str(plan)))
        child = self.add_child("plan--one")
        verified = self.change(child, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", verified)
        self.review("plan", "ISSUES_FOUND", plan_sha256=digest)

        for frozen, aligned, evidence in (
            (False, True, digest),
            (True, False, digest),
            (True, True, None),
            (True, True, sha256(b"Different plan").hexdigest()),
        ):
            with self.subTest(frozen=frozen, aligned=aligned, evidence=evidence):
                with self.engine.open_branch_review(self.repo, "plan") as review:
                    self.engine.commit_branch_review(
                        self.repo, review, {"verdict": "PASS", "intent_aligned": aligned},
                        frozen_objective_reviewed=frozen, plan_sha256=evidence,
                    )
                with self.engine.open_branch_review(self.repo, "plan") as review:
                    self.assertFalse(review.aggregated_children_eligible)

        self.review("plan", plan_sha256=digest)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.aggregated_children_eligible)

    def test_aggregate_review_checks_trunk_protection_on_rename_source(self):
        protected = replace(self.parent_contract, protect=("BASE.*",))
        self.engine.branch_configure(self.repo, "plan", protected)
        child = self.add_child("plan--one")
        command(child, "mv", "base.txt", "renamed.txt")
        command(child, "commit", "-m", "Rename protected file")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", _git.head(child))

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)
            with self.assertRaises(BbxError) as rejected:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True)
            self.assertEqual(rejected.exception.code, "INVALID_REVIEW_REPORT")

    def test_trunk_contract_update_invalidates_existing_merge_evidence(self):
        first = self.add_child("plan--one")
        one = self.change(first, "one.txt")
        self.review("plan--one")
        self.engine.merge_branch(self.repo, "plan--one", one)

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertTrue(review.aggregated_children_eligible)
            updated = self.engine.branch_configure(self.repo, "plan", replace(self.parent_contract, goal="New goal"))
            self.assertEqual(updated.contract_version, review.contract_version + 1)
            self.assertEqual(updated.merged_children[0].parent_contract_version, review.contract_version)
            with self.assertRaises(BbxError) as stale:
                self.engine.commit_branch_review(self.repo, review, {"verdict": "PASS", "intent_aligned": True},
                                                 gate_only_refresh=True)
            self.assertEqual(stale.exception.code, "BRANCH_REVIEW_CAS_FAILED")

        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)
        second = self.add_child("plan--two")
        two = self.change(second, "two.txt")
        self.review("plan--two")
        merged = self.engine.merge_branch(self.repo, "plan--two", two)
        self.assertEqual(merged["merged_child"]["parent_contract_version"], updated.contract_version)
        with self.engine.open_branch_review(self.repo, "plan") as review:
            self.assertFalse(review.aggregated_children_eligible)
