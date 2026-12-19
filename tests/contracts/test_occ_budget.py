"""Frozen branch limits, durable attempts and parallel dispatch."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import json
from threading import Event
from time import time

from boxes.worktree_occ import WorktreeOccEngine
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import OccTestBase, command, complete
from vocab import BbxError


class OccBudgetExam(OccTestBase):
    def test_budget_preflight_validates_explicit_worker_overrides(self):
        cap = resolve_role_turn_policy("worker").allowed_efforts[0]
        contract = BranchContract(max_effort=cap)
        WorktreeOccEngine.check_budget(contract, None, None, 1)
        WorktreeOccEngine.check_budget(contract, None, cap.upper(), 1)
        for model, effort in (("", None), (None, ""), (None, "invalid")):
            with self.subTest(model=model, effort=effort), self.assertRaises(BbxError) as caught:
                WorktreeOccEngine.check_budget(contract, model, effort, 1)
            self.assertEqual(caught.exception.code, "BUDGET_REJECTED")

    def test_existing_run_cannot_dispatch_under_a_replaced_budget(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2))
        self.init(engine, "one")
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=1))
        with self.assertRaises(BbxError) as changed:
            engine.run_slice(self.repo, "batch", "one")
        self.assertEqual(changed.exception.code, "BRANCH_BUDGET_CHANGED")
        self.assertEqual(self.repo_state.run("batch")["slices"]["one"]["attempts_used"], 0)

    def test_preflight_and_execution_use_durable_slice_quota_across_recast(self):
        calls = []

        def worker(request):
            calls.append(request)
            item = self.repo_state.run("batch")["slices"]["one"]
            self.assertEqual(item["attempts_used"], 1)
            self.assertEqual(item["rounds"][-1]["budget"], asdict(request.budget))
            if len(calls) == 1:
                return TurnResult(False, 75, phase="preflight", reason="LEDGER_WRITE_FAILED")
            return TurnResult(False, 75, reason="NO_COMMITS", metrics={"turn_started": True})

        contract = BranchContract(frozen_model="fixed", max_effort="medium", max_attempts=1, max_parallel=1,
                                  deadline_ts=time() + 60)
        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", contract)
        run = self.init(engine, "one")
        engine.update_spec(self.repo, "batch", "one", patch={"effort": contract.max_effort})
        self.assertEqual(engine.active_branch(self.repo, "delivery").contract, contract)
        self.assertEqual(run["branch_contract"], json.loads(json.dumps(asdict(contract))))
        for options in ({"model": "other"}, {"effort": "high"}):
            with self.assertRaises(BbxError) as error:
                engine.run_slice(self.repo, "batch", "one", **options)
            self.assertEqual(error.exception.phase, "budget")
        self.assertFalse(calls)
        first = engine.run_slice(self.repo, "batch", "one")
        self.assertEqual(first["attempt_state"], "rejected")
        self.assertEqual(self.repo_state.run("batch")["slices"]["one"]["attempts_used"], 0)
        second = engine.run_slice(self.repo, "batch", "one", max_attempts=2)
        self.assertEqual(second["attempt_state"], "consumed")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1].model, "fixed")
        self.assertEqual(calls[1].budget.max_attempts, 1)
        self.assertNotEqual(calls[0].budget.attempt_id, calls[1].budget.attempt_id)

        recovered = WorktreeOccEngine(worker)
        with self.assertRaises(BbxError) as denied:
            recovered.run_slice(self.repo, "batch", "one")
        self.assertEqual(denied.exception.code, "BUDGET_ATTEMPTS_EXHAUSTED")
        recovered.recast_slice(self.repo, "batch", "one")
        with self.assertRaises(BbxError) as exhausted:
            recovered.run_slice(self.repo, "batch", "one")
        self.assertEqual(exhausted.exception.code, "BUDGET_ATTEMPTS_EXHAUSTED")
        item = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual((item["generation"], item["attempts_used"], len(calls)), (2, 1, 2))

    def test_rebase_target_cannot_reopen_exhausted_slice_quota(self):
        engine = WorktreeOccEngine(self.edit_worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=1))
        run = self.init(engine, "one")
        staged = self.run_and_stage(engine, "one")
        before = self.repo_state.run("batch")["slices"]["one"]
        command(run["child_wt"], "commit", "--allow-empty", "-m", "Advance target")
        recovered = WorktreeOccEngine(self.unexpected_worker)
        with self.assertRaises(BbxError) as exhausted:
            recovered.run_slice(self.repo, "batch", "one", rebase_target=True)
        self.assertEqual(exhausted.exception.code, "BUDGET_ATTEMPTS_EXHAUSTED")
        item = self.repo_state.run("batch")["slices"]["one"]
        self.assertEqual(item, before)
        self.assertEqual(command(self.repo, "rev-parse", staged["staged_ref"]).stdout.strip(), staged["pinned_oid"])
        landed = recovered.land_batch(self.repo, "batch")
        self.assertEqual(command(self.repo, "show", f"{landed['landed_oid']}:src/one.txt").stdout, "one\n")

    def test_two_attempts_cap_effort_and_reverification_is_free(self):
        calls = []

        def worker(request):
            calls.append(request)
            self.edit(request)
            if len(calls) == 1:
                return TurnResult(False, 75, reason="NO_COMMITS")
            return complete(request)

        engine = WorktreeOccEngine(worker)
        cap = resolve_role_turn_policy("worker").effort
        engine.branch_configure(self.repo, "delivery", BranchContract(max_attempts=2, max_effort=cap))
        self.init(engine, "retry")
        result = engine.run_slice(self.repo, "batch", "retry", max_attempts=2)
        self.assertEqual(result["reason"], "NO_COMMITS")
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.repo_state.run("batch")["slices"]["retry"]["attempts_used"], 1)
        result = engine.run_slice(self.repo, "batch", "retry", continue_turn=True, expect_round=1)
        self.assertTrue(result["ok"], result)
        self.assertEqual([request.effort for request in calls], [cap, cap])
        self.assertEqual(len({request.budget.attempt_id for request in calls}), 2)
        staged = engine.reverify_slice(self.repo, "batch", "retry", auto_stage=True)
        self.assertEqual(staged["staged_oid"], result["pinned_oid"])
        self.assertEqual(self.repo_state.run("batch")["slices"]["retry"]["attempts_used"], 2)

    def test_one_parallel_slot_covers_concurrent_runs_and_releases_on_return(self):
        entered, release = Event(), Event()

        def worker(request):
            entered.set()
            self.assertTrue(release.wait(5))
            return self.edit_worker(request)

        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(max_parallel=1, max_attempts=1))
        self.init(engine, "one")
        self.init(engine, "two", run_id="other")
        with ThreadPoolExecutor(1) as pool:
            running = pool.submit(engine.run_slice, self.repo, "batch", "one")
            try:
                self.assertTrue(entered.wait(3))
                rejected = engine.run_slice(self.repo, "other", "two")
                self.assertEqual(rejected["reason"], "BUDGET_PARALLEL_EXCEEDED")
                self.assertEqual(self.repo_state.run("other")["slices"]["two"]["attempts_used"], 0)
            finally:
                release.set()
            self.assertTrue(running.result()["ok"])
        self.assertTrue(engine.run_slice(self.repo, "other", "two")["ok"])

    def test_invalid_limits_and_expired_deadline_fail_before_execution(self):
        engine = WorktreeOccEngine(self.unexpected_worker)
        for patch in ({"max_effort": "max"}, {"max_attempts": True}, {"max_parallel": 0},
                      {"frozen_model": " "}, {"deadline_ts": float("nan")}):
            with self.subTest(patch=patch), self.assertRaises(BbxError) as caught:
                engine.branch_configure(self.repo, "delivery", replace(BranchContract(), **patch))
            self.assertEqual(caught.exception.code, "BAD_BRANCH_CONTRACT")
        engine.branch_configure(self.repo, "delivery", BranchContract(deadline_ts=time() - 1))
        self.init(engine, "expired")
        with self.assertRaises(BbxError) as expired:
            engine.run_slice(self.repo, "batch", "expired")
        self.assertEqual(expired.exception.code, "BUDGET_DEADLINE_EXCEEDED")
        self.assertFalse(self.repo_state.run("batch")["slices"]["expired"]["rounds"])
