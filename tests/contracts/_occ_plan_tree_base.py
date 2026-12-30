"""Shared setup and operations for plan tree contract tests."""

from dataclasses import asdict, replace

import multiprocessing
import os
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _git, _lease_state, _snapshots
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


def _interrupt_open(repo, stage):
    owner, name = (_snapshots, "save_branch_snapshot") if stage == "instance" else (_lease_state, "save_delegation")
    save = getattr(owner, name)

    def interrupt(state, record):
        if stage != "checkout":
            save(state, record)
        os._exit(72)  # Simulate cancellation without unwinding the registration.

    with patch.object(owner, name, interrupt):
        WorktreeOccEngine(None).open_delegation(repo, branch="plan", deputy_id="one", allow=["src/**"],
                                               goal="Deliver", gate="test -f base.txt")


class _DelegationBase(OccTestBase):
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
        ticket, = self.engine.submit(self.repo, branch=branch, request_id="worker", slices=[spec]).tickets
        return ticket

    def interrupt_open(self, stage):
        process = multiprocessing.get_context("spawn").Process(target=_interrupt_open, args=(self.repo, stage))
        process.start()
        process.join(15)
        if process.is_alive():
            process.kill()
            process.join()
        self.assertEqual(process.exitcode, 72)
