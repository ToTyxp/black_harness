"""Shared setup and operations for plan tree contract tests."""

from dataclasses import asdict, replace

from boxes.worktree_occ import WorktreeOccEngine, _git
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, commit_paths


class _OccPlanTreeBase(OccTestBase):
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

    def review(self, branch, verdict="PASS", *, plan_sha256=None):
        with self.engine.open_branch_review(self.repo, branch) as review:
            return self.engine.commit_branch_review(self.repo, review, {"verdict": verdict, "intent_aligned": True},
                                                    frozen_objective_reviewed=True,
                                                    plan_sha256=plan_sha256, review_mode="trunk_final")

    def merge_without_review_credit(self, branch, verified):
        result = self.engine.merge_branch(self.repo, branch, verified)
        self.assertEqual(len(asdict(result.merged_child)), 7)
        self.assertEqual(_git.head(self.parent), result.main_after)
        with self.engine.open_branch_review(self.repo, "plan") as facts:
            self.assertEqual(facts.merged_children[-1].verified_sha, verified)
            self.assertEqual(facts.merged_children[-1], result.merged_child)
        return result
