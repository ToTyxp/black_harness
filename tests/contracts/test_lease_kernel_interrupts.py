"""Lease interruption, stop confirmation and publication recovery."""

from contextlib import ExitStack
from dataclasses import replace
import os
from unittest.mock import patch

from boxes.worktree_occ import WorktreeOccEngine, _budget, _candidate_tree, _context_pack, _git
from boxes.worktree_occ._state import State
from contracts.ports.runner_contract import PoolBinding, StopConfirmation, TurnResult
from contracts.ports.worktree_contract import BranchContract
from tests._support.lease import LeaseKernelBase, spec
from vocab import BbxError


class LeaseInterruptExam(LeaseKernelBase):
    def test_failure_before_authorization_releases_scope_without_charge(self):
        self.engine = WorktreeOccEngine(self.unexpected_worker)

        def fail(ticket, code):
            key = ticket.lease_id
            self.check_error(code, self.job, key)
            result = self.wait(key)
            self.assertEqual((result["state"], result["detail"]), ("ESCALATED", code))
            self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
            self.assertEqual(self.repo_state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)
            self.check_error("LEASE_MISMATCH", self.job, key)

        ticket, = self.submit("workspace", spec("one")).tickets
        with patch.object(self.engine._rounds, "run", side_effect=BbxError("worktree", "CREATE_FAILED")):
            fail(ticket, "CREATE_FAILED")
        contract = BranchContract(deadline_ts=_budget.time() + 60)
        self.engine.branch_configure(self.repo, "delivery", contract)
        ticket, = self.submit("deadline", spec("one")).tickets
        with patch.object(_budget, "time", return_value=_budget.time() + 120):
            fail(ticket, "BUDGET_DEADLINE_EXCEEDED")
        ticket, = self.submit("contract", spec("one")).tickets
        self.engine.branch_configure(self.repo, "delivery", replace(contract, goal="Changed"))
        fail(ticket, "BRANCH_CONTRACT_CHANGED")

    def test_claimed_before_workspace_requires_proven_host_exit(self):
        ticket, = self.submit("claim", spec("one")).tickets
        key = ticket.lease_id

        def before_workspace(*args):
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            with patch.object(os, "kill", side_effect=PermissionError):
                self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            raise KeyboardInterrupt

        with (patch.object(self.engine._rounds, "run", side_effect=before_workspace),
              self.assertRaises(KeyboardInterrupt)):
            self.job(key)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(key)["state"], "ABORTED")

    def _escalated_run(self):
        ticket, = self.submit("recover", spec("one")).tickets
        self.job(ticket.lease_id)
        with self.verifier(return_value=1):
            self.assertEqual(self.wait(ticket.lease_id)["state"], "ESCALATED")
        return ticket.run_id

    def test_interrupted_lease_scope_across_authorization(self):
        for scenario in (
            type(self)._abort_recovery_before_authorization_requires_stopped_owner,
            type(self)._batch_abort_before_authorization_requires_stopped_owner,
            type(self)._authorized_batch_without_stop_proof_keeps_scope,
            type(self)._authorized_recovery_without_stop_proof_keeps_scope,
            type(self)._interruption_after_authorization_keeps_scope,
        ):
            with self.subTest(scenario=scenario.__name__), ExitStack() as stack:
                # Interrupted leases persist on disk, so each path needs a fresh repository.
                case = type(self)()
                stack.callback(case.doCleanups)
                case.setUp()
                scenario(case)

    def _abort_recovery_before_authorization_requires_stopped_owner(self):
        run_id = self._escalated_run()
        state = self.repo_state

        def interrupt(*args):
            self.snapshot = state.run(run_id)
            key = self.snapshot["slices"]["one"]["lease"]["lease_id"]
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            raise KeyboardInterrupt

        with patch.object(_context_pack, "initial", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, run_id, "one", continue_turn=True)
        item = self.snapshot["slices"]["one"]
        key = item["lease"]["lease_id"]
        self.assertEqual(self.abort(key)["state"], "ABORTED")

        # A killed host leaves its owner PID on disk instead of unwinding the round.
        attempt = item["rounds"][-1]
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            for record, field, stale in (
                (attempt, "lease_id", "other"), (attempt, "generation", 0),
                (attempt["budget"], "attempt_id", "other"), (attempt, "owner_pid", 0),
                (item["lease"], "pool_instance_id", "pool"),
            ):
                with self.subTest(field=field), patch.dict(record, {field: stale}):
                    state.save_run(self.snapshot)
                    self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            state.save_run(self.snapshot)
            self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def _batch_abort_before_authorization_requires_stopped_owner(self):
        self.init(self.engine, "one")
        state = self.repo_state

        def interrupt(*args):
            self.snapshot = state.run("batch")
            key = self.snapshot["slices"]["one"]["lease"]["lease_id"]
            self.assertEqual(self.abort(key)["state"], "UNKNOWN")
            raise KeyboardInterrupt

        with patch.object(_context_pack, "initial", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, "batch", "one")
        # Restore the durable round as left by a host killed before cleanup.
        state.save_run(self.snapshot)
        key = self.snapshot["slices"]["one"]["lease"]["lease_id"]
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
        self.submit("retry", spec("one"))

    def _authorized_batch_without_stop_proof_keeps_scope(self):
        def interrupt(request):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(interrupt)
        self.init(self.engine, "one")
        with self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, "batch", "one")
        lease, = self.engine.open_leases(self.repo, "delivery")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(lease.lease_id)["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def _authorized_recovery_without_stop_proof_keeps_scope(self):
        run_id = self._escalated_run()

        def interrupt(request):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(interrupt)
        with self.assertRaises(KeyboardInterrupt):
            self.engine.run_slice(self.repo, run_id, "one", continue_turn=True)
        lease, = self.engine.open_leases(self.repo, "delivery")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(lease.lease_id)["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def _interruption_after_authorization_keeps_scope(self):
        def interrupted(request):
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(interrupted)
        ticket, = self.submit("authorized", spec("one")).tickets
        with self.assertRaises(KeyboardInterrupt):
            self.job(ticket.lease_id)
        self.assertEqual(self.wait(ticket.lease_id)["state"], "UNKNOWN")
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.abort(ticket.lease_id)["state"], "UNKNOWN")
        self.check_error("SCOPE_CONFLICT", self.submit, "retry", spec("one"))

    def test_confirm_start_write_failure_keeps_charge_and_scope_until_verified_stop(self):
        def worker(request):
            with patch.object(State, "save_run", side_effect=OSError("confirmation write failed")):
                request.confirm_start(request.budget.attempt_id)
            self.fail("confirmation unexpectedly succeeded")

        self.engine = WorktreeOccEngine(worker)
        self.init(self.engine, "manual")
        for mode in ("manual", "async"):
            with self.subTest(mode=mode):
                if mode == "manual":
                    result = self.engine.run_slice(self.repo, "batch", mode)
                else:
                    ticket, = self.submit("write", spec(mode, "src/**")).tickets
                    result = self.job(ticket.lease_id)
                lease, = self.engine.open_leases(self.repo, "delivery")
                self.assertEqual((lease.lease_id, lease.state), (result["lease_id"], "UNKNOWN"))
                item = self.repo_state.run(lease.run_id)["slices"][mode]
                attempt = item["rounds"][-1]
                self.assertEqual(attempt["turn"]["reason"], "BUDGET_WRITE_FAILED")
                self.assertTrue(attempt["turn"]["start_unknown"])
                self.assertEqual(attempt["attempt_states"], {lease.attempt_id: "started"})
                self.assertEqual((attempt["attempt_state"], item["attempts_used"]), ("consumed", 1))
                self.assertFalse(self.abort(lease.lease_id, lambda _: StopConfirmation(False))["ok"])
                self.check_error("SCOPE_CONFLICT", self.submit, "conflict", spec("other"))
                self.assertEqual(self.abort(lease.lease_id, lambda _: StopConfirmation(True))["state"], "ABORTED")
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_tier_retry_binds_only_the_new_turn_before_host_loss(self):
        def worker(request):
            first = PoolBinding("pool", "thread", "first", request.lease_id, request.generation)
            request.on_pool_binding(first)
            request.confirm_start(request.budget.attempt_id)
            second = request.reserve_attempt(request.budget.attempt_id)
            request.on_pool_binding(replace(first, turn_id="second"))
            request.confirm_start(second)
            raise KeyboardInterrupt

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.engine.submit(self.repo, branch="delivery", request_id="retry",
                                     slices=[spec("one")], max_attempts=2).tickets
        key = ticket.lease_id
        with self.assertRaises(KeyboardInterrupt):
            self.job(key)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.state, lease.turn_id), ("UNKNOWN", "second"))
        stale = StopConfirmation(True, "stopped", "pool", "thread", "first")
        self.assertFalse(self.abort(key, lambda _: stale)["ok"])
        self.assertTrue(self.abort(key, lambda binding: replace(stale, turn_id=binding["turn_id"]))["ok"])

    def test_early_abort_accepts_only_the_authorized_retry_binding(self):
        def worker(request):
            first = PoolBinding("pool", "thread", "first", request.lease_id, request.generation)
            request.on_pool_binding(first)
            request.confirm_start(request.budget.attempt_id)
            request.reserve_attempt(request.budget.attempt_id)
            self.assertEqual(self.abort(request.lease_id)["state"], "UNKNOWN")
            self.check_error("LEASE_MISMATCH", self.engine.bind_lease, self.repo, first,
                             attempt_id=request.budget.attempt_id)
            request.on_pool_binding(replace(first, turn_id="second"))
            return self.edit_worker(request)

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.engine.submit(self.repo, branch="delivery", request_id="abort-retry",
                                     slices=[spec("one")], max_attempts=2).tickets
        key = ticket.lease_id
        with patch.object(_candidate_tree, "export") as export:
            self.check_error("LEASE_MISMATCH", self.job, key)
            export.assert_not_called()
        self.assertEqual(self.wait(key)["state"], "UNKNOWN")
        self.check_error("LEASE_MISMATCH", self.job, key)
        stale = StopConfirmation(True, "stopped", "pool", "thread", "first")
        self.assertFalse(self.abort(key, lambda _: stale)["ok"])
        self.assertTrue(self.abort(key, lambda binding: replace(stale, turn_id=binding["turn_id"]))["ok"])

    def test_disconnect_after_confirmed_start_keeps_both_kinds_of_lease(self):
        def disconnected(request):
            attempt = request.budget.attempt_id
            binding = PoolBinding("pool", "thread", "turn", request.lease_id, request.generation)
            request.on_pool_binding(binding)
            request.confirm_start(attempt)
            return TurnResult(False, 75, reason="pool_unavailable", started_attempt_ids=(attempt,),
                              start_unknown=False)

        self.engine = WorktreeOccEngine(disconnected)
        self.init(self.engine, "manual")
        for mode in ("manual", "async"):
            with self.subTest(mode=mode):
                if mode == "manual":
                    result = self.engine.run_slice(self.repo, "batch", mode)
                else:
                    ticket, = self.submit("disconnect", spec(mode, "src/**")).tickets
                    result = self.job(ticket.lease_id)
                lease, = self.engine.open_leases(self.repo, "delivery")
                self.assertEqual((lease.lease_id, lease.state), (result["lease_id"], "UNKNOWN"))
                self.assertEqual(result["attempt_state"], "consumed")
                self.check_error("SCOPE_CONFLICT", self.submit, "conflict", spec("other"))
                self.check_error("LEASE_REQUIRED", self.engine.run_slice, self.repo, lease.run_id, mode)
                self.assertFalse(self.abort(lease.lease_id, lambda _: StopConfirmation(False))["ok"])
                self.assertEqual((lease.pool_instance_id, lease.thread_id, lease.turn_id), ("pool", "thread", "turn"))
                self.assertFalse(self.abort(lease.lease_id, lambda _: StopConfirmation(True))["ok"])
                proof = StopConfirmation(True, "stopped", "pool", "thread", "turn")
                self.assertEqual(self.abort(lease.lease_id, lambda _: proof)["state"], "ABORTED")
                self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_open_leases_follow_real_wal_until_terminal_exit(self):
        ticket, = self.submit("observe", spec("one")).tickets
        expected, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((expected.lease_id, expected.state), (ticket.lease_id, ticket.state))
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            lost, = self.engine.open_leases(self.child, "delivery")
            self.assertEqual((lost.lease_id, lost.state), (ticket.lease_id, "UNKNOWN"))
        projection, = self.repo_state.subdir("leases").glob("*.json")
        projection.write_text("invalid")
        self.check_error("SCOPE_CONFLICT", self.submit, "blocked", spec("one"))
        self.assertIs(self.submit("observe", spec("one")).replayed, True)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), (expected,))
        key = ticket.lease_id
        self.job(key)
        submitted, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((submitted.lease_id, submitted.state), (key, "SUBMITTED"))
        self.assertEqual(self.wait(key)["state"], "ABSORBED")
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())
        ticket, = self.submit("stop", spec("two")).tickets
        self.assertEqual(self.abort(ticket.lease_id)["state"], "ABORTED")
        self.check_error("LEASE_MISMATCH", self.job, ticket.lease_id)
        self.assertEqual(self.engine.open_leases(self.repo, "delivery"), ())

    def test_abort_reconciles_unpublished_checkout_after_contract_change(self):
        ticket, = self.submit("pending", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        path = self.child / "src/one.txt"
        self.assertEqual(path.read_text(), "one\n")
        path.write_text("local edit")
        self.check_error("DIRTY_WORKTREE", self.abort, key)
        self.assertEqual(path.read_text(), "local edit")
        self.assertTrue(self.repo_state.run(ticket.run_id)["pending_landing"])
        path.write_text("one\n")
        self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertFalse(path.exists())
        self.assertEqual(_git.head(self.child), self.base)
        self.assertIsNone(self.repo_state.run(ticket.run_id)["pending_landing"])
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))

    def test_wait_replaces_unpublished_success_with_failed_join_on_retry(self):
        ticket, = self.submit("retry", spec("one")).tickets
        self.job(ticket.lease_id)
        with self.interrupt_after_checkout(self.child), self.assertRaises(KeyboardInterrupt):
            self.wait(ticket.lease_id)
        run = self.repo_state.run(ticket.run_id)
        prior = run["pending_landing"]["verify"]
        self.assertTrue(prior["ok"])
        # An interrupted writer can leave the provisional result on the attempt.
        run["slices"]["one"]["rounds"][-1]["join_verify"] = prior
        self.repo_state.save_run(run)
        with self.verifier(return_value=1) as verify:
            result = self.wait(ticket.lease_id)
            self.assertEqual(result["state"], "ESCALATED")
            self.assertFalse(result["ok"])
            self.assertTrue(result["local_verify"]["ok"])
            self.assertFalse(result["join_verify"]["ok"])
            self.assertEqual(result["verify"], result["join_verify"])
            self.assertEqual(self.wait(ticket.lease_id), result)
            verify.assert_called_once()
        self.assertEqual(_git.head(self.child), self.base)
        self.assertFalse((self.child / "src/one.txt").exists())

    def test_wait_clears_unpublished_wal_before_contract_rejection(self):
        ticket, = self.submit("wal", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)
        with patch.object(_git, "publish_ref", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        self.assertTrue(self.repo_state.run(ticket.run_id)["pending_landing"])
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.check_error("BRANCH_CONTRACT_CHANGED", self.wait, key)
        self.assertIsNone(self.repo_state.run(ticket.run_id)["pending_landing"])
        self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.assertNotIn("join_verify", self.wait(key))
        self.assertEqual(_git.head(self.child), self.base)

    def test_abort_accounts_for_committed_publication_after_contract_change(self):
        ticket, = self.submit("published", spec("one")).tickets
        key = ticket.lease_id
        self.job(key)
        with self.interrupt_after_advance(), self.assertRaises(KeyboardInterrupt):
            self.wait(key)
        tip = _git.head(self.child)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.assertEqual(self.abort(key)["state"], "ABSORBED")
        self.assertEqual(self.repo_state.run(ticket.run_id)["landed"]["landed_oid"], tip)
        self.assertEqual(_git.head(self.child), tip)
        self.assertFalse(self.engine.open_leases(self.repo, "delivery"))
