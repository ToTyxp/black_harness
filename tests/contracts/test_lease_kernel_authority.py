"""Lease wait instances, delegated execution and runner authority."""

from dataclasses import replace
import json
import os
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine, _gc, _git, _lease_state
from boxes.worktree_occ._state import State, file_lock
from contracts.cli.receipt_contract import encode_cli_receipt
from contracts.ports.runner_contract import (
    AttemptIdentity, PoolBinding, StopConfirmation, TurnResult, runner_authority_for,
)
from contracts.ports.worktree_contract import POLICY_LOCK_FILE, BranchContract
from tests._support.lease import LeaseKernelBase, spec
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD
from vocab import BbxError


class LeaseWaitInstanceExam(LeaseKernelBase):
    def unread_failure(self):
        batch = self.submit("old", spec("one"))
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Changed"))
        self.check_error("BRANCH_CONTRACT_CHANGED", self.job, batch.tickets[0].lease_id)
        return batch

    def check_reopened_branch(self, batch):
        old, = batch.tickets
        self.assertEqual(self.wait(), {"ok": True, "timed_out": False, "pending": []})
        self.check_error("LEASE_NOT_FOUND", self.wait, old.lease_id)
        self.assertEqual(self.submit("old", spec("one")), replace(batch, replayed=True))
        new, = self.submit("new", spec("one")).tickets
        self.assertNotEqual(new.instance_id, old.instance_id)
        self.check_error("LEASE_NOT_FOUND", self.wait, old.lease_id, new.lease_id)
        pending = {"ok": True, "timed_out": True, "pending": [new.lease_id]}
        self.assertEqual(self.wait(), pending)
        self.assertEqual(self.wait(new.lease_id), pending)
        self.job(new.lease_id)
        result = self.wait()
        self.assertEqual((result["state"], result["lease_id"]), ("ABSORBED", new.lease_id))
        self.assertNotIn("reported", self.repo_state.run(old.run_id)["slices"]["one"])

    def test_wait_after_reset(self):
        batch = self.unread_failure()
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"), reset=True)
        self.check_reopened_branch(batch)

    def test_wait_after_merge_cleanup_and_reopen(self):
        batch = self.unread_failure()
        self.approve_delivery(self.engine)
        self.engine.merge_main(self.repo, "delivery", self.base, cleanup=True)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"))
        self.check_reopened_branch(batch)

    def test_wait_reports_same_instance_contract_failure_once(self):
        old, = self.unread_failure().tickets
        result = self.wait()
        self.assertEqual((result["state"], result["detail"], result["lease_id"]),
                         ("ESCALATED", "BRANCH_CONTRACT_CHANGED", old.lease_id))
        self.assertTrue(self.repo_state.run(old.run_id)["slices"]["one"]["reported"])
        self.assertEqual(self.wait()["pending"], [])

    def test_reset_between_scan_and_transaction_keeps_failure_unread(self):
        old, = self.unread_failure().tickets
        transaction = State.slice_transaction

        def reset_before_lock(state, run_id, slice_id):
            self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="New"), reset=True)
            return transaction(state, run_id, slice_id)

        with patch.object(State, "slice_transaction", reset_before_lock):
            self.check_error("BRANCH_INSTANCE_MISMATCH", self.wait)
        self.assertNotIn("reported", self.repo_state.run(old.run_id)["slices"]["one"])


class DelegatedLeaseExam(LeaseKernelBase):
    def setUp(self):
        super().setUp()
        self.branch = self.engine.open_delegation(
            self.repo, branch="delivery", deputy_id="api", allow=["src/**"], gate=DEFAULT_VERIFY_CMD, goal="API",
        )["child_branch"]

    def dispatch(self, key, *slices):
        return self.engine.submit(self.repo, branch=self.branch, request_id=key, slices=slices)

    def test_delegation_does_not_reserve_run_names_and_gc_preserves_real_runs(self):
        lease, = self.engine.list_delegations(self.repo, "delivery")
        run_id = "delegation-" + lease.delegation_id
        self.assertFalse(self.engine.run_matches_branch(self.repo, run_id, "delivery"))
        self.check_error("RUN_NOT_FOUND", self.engine.status, self.repo, run_id)
        self.check_error("RUN_NOT_FOUND", self.engine.land_batch, self.repo, run_id)
        self.assertEqual(self.wait()["pending"], [])
        request = dict(branch="delivery", request_id="side", run_id=run_id, slices=[spec("side", "side")])
        ticket, = self.engine.submit(self.repo, **request).tickets
        self.engine.abort_delegation(self.repo, branch=self.branch)
        self.engine.gc(self.repo, apply=True)
        held, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual(held.lease_id, ticket.lease_id)
        self.assertEqual(self.engine.status(self.repo)["total_runs"], 1)

    def failed_workspace(self):
        ticket, = self.dispatch("workspace", spec("one")).tickets
        with patch.object(self.engine._rounds, "run", side_effect=BbxError("worktree", "CREATE_FAILED")):
            self.check_error("CREATE_FAILED", self.job, ticket.lease_id)
        return ticket

    def test_wait_reports_failed_workspace_after_shrink_and_still_checks_generation(self):
        ticket = self.failed_workspace()
        self.engine.shrink_delegation(self.repo, branch=self.branch, allow=["src/two.txt"])
        result = self.engine.wait_any(self.repo, branch=self.branch, timeout_sec=0)
        self.assertEqual((result["state"], result["detail"], result["lease_id"]),
                         ("ESCALATED", "CREATE_FAILED", ticket.lease_id))
        self.assertEqual(self.engine.wait_any(self.repo, branch=self.branch, timeout_sec=0)["pending"], [])
        state = self.repo_state
        run = state.run(ticket.run_id)
        self.assertTrue(run["slices"]["one"]["reported"])
        run["delegation_generation"] += 1
        state.save_run(run)
        self.check_error("DELEGATION_REVOKED", self.engine.wait_any, self.repo, branch=self.branch,
                         lease_ids=[ticket.lease_id], timeout_sec=0)

    def test_wait_ignores_receipts_from_a_previous_delegation_on_the_same_branch(self):
        old = self.failed_workspace()
        self.engine.merge_branch(self.repo, self.branch, self.base, cleanup=True)
        new = self.engine.open_delegation(self.repo, branch="delivery", deputy_id="api", allow=["src/**"],
                                          gate=DEFAULT_VERIFY_CMD, goal="New API")
        self.assertNotEqual(new["child_instance_id"], old.instance_id)
        self.assertEqual(self.engine.wait_any(self.repo, branch=self.branch, timeout_sec=0)["pending"], [])
        self.check_error("LEASE_NOT_FOUND", self.engine.wait_any, self.repo, branch=self.branch,
                         lease_ids=[old.lease_id], timeout_sec=0)
        self.assertNotIn("reported", self.repo_state.run(old.run_id)["slices"]["one"])

    def test_reopened_delegation_replays_history_without_execution_authority(self):
        original = self.dispatch("history", spec("one"))
        ticket, = original.tickets
        self.engine.abort_lease(self.repo, branch=self.branch, lease_id=ticket.lease_id)
        self.engine.merge_branch(self.repo, self.branch, self.base, cleanup=True)
        current = self.engine.open_delegation(self.repo, branch="delivery", deputy_id="api", allow=["src/**"],
                                              gate=DEFAULT_VERIFY_CMD, goal="New API")
        self.assertNotEqual(current["child_instance_id"], ticket.instance_id)
        state = self.repo_state

        def check_history():
            replay = self.dispatch("history", spec("one"))
            self.assertEqual(replay, replace(original, replayed=True))
            self.check_error("REQUEST_CONFLICT", self.dispatch, "history", spec("two"))
            self.check_error("INVALID_JOB_RECEIPT", self.engine.handoff_camp, self.repo, replay, job_pid=os.getpid())
            self.check_error("LEASE_NOT_FOUND", self.engine.wait_any, self.repo, branch=self.branch,
                             lease_ids=[ticket.lease_id], timeout_sec=0)
            self.assertEqual(self.engine.open_leases(self.repo, self.branch), ())

        check_history()
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        state.request_path("history").unlink()
        check_history()
        with state.policy_lock():
            _gc._archive_run(state, state.run(original.run_id))
        self.assertFalse(any(run["run_id"] == original.run_id for run in state.hot_runs()))
        check_history()
        state.request_path("history").unlink()
        check_history()
        self.check_error("LEASE_NOT_FOUND", self.job, ticket.lease_id)
        fresh, = self.dispatch("fresh", spec("one")).tickets
        self.assertEqual(fresh.instance_id, current["child_instance_id"])

    def test_admission_shrink_and_late_job_fences(self):
        self.check_error("SCOPE_CONFLICT", self.submit, "parent", spec("one"))
        self.check_error("OUTSIDE_DELEGATION_SCOPE", self.dispatch, "escape", spec("one", "**"))
        ticket, = self.dispatch("child", spec("one")).tickets
        self.check_error("OUTSIDE_DELEGATION_SCOPE", self.engine.update_spec, self.repo, ticket.run_id,
                         "one", patch={"scope": {"allowed": ["docs/**"]}})
        self.check_error("SCOPE_SHRINK_DENIED", self.engine.shrink_delegation, self.repo,
                         branch=self.branch, allow=["src/two.txt"])
        self.engine.shrink_delegation(self.repo, branch=self.branch, allow=["src/one.txt"])
        self.submit("released", spec("two"))
        self.check_error("SCOPE_CONFLICT", self.engine.open_delegation, self.repo, branch="delivery",
                         deputy_id="two", allow=["src/two.txt"], goal="Two", gate=DEFAULT_VERIFY_CMD)
        self.assertEqual(self.engine.open_leases(self.repo, self.branch)[0].lease_id, ticket.lease_id)
        result = self.engine.escalate_delegation(self.repo, branch=self.branch)
        self.assertEqual(result["state"], "ESCALATED")
        self.assertIsNone(result["frozen_draft_sha"])
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        self.check_error("DELEGATION_REVOKED", self.dispatch, "child", spec("one"))
        self.check_error("DELEGATION_REVOKED", self.engine.bind_lease, self.repo,
                         PoolBinding("pool", "thread", "turn", ticket.lease_id, 1))
        self.check_error("DELEGATION_REVOKED", self.engine.land_batch, self.repo, ticket.run_id)
        self.submit("returned", spec("one"))

    def test_shared_exit_keeps_parent_scope_until_stop_confirmed_outside_locks(self):
        parent, = self.submit("parent", spec("side", "side")).tickets
        ticket, = self.dispatch("child", spec("one")).tickets
        for row in (parent, ticket):
            self.engine.bind_lease(self.repo, PoolBinding("pool", row.slice_id, "turn", row.lease_id, 1))
        state = self.repo_state
        _lease_state.pool_lost(state, "pool", parent.lease_id)
        for branch in ("delivery", self.branch):
            self.assertEqual(self.engine.open_leases(self.repo, branch)[0].state, "UNKNOWN")
        delegation, = self.engine.list_delegations(self.repo, "delivery")
        with self.assertRaises(BbxError) as raised:
            self.engine.escalate_delegation(self.repo, branch=self.branch)
        self.assertEqual(raised.exception.code, "OPEN_CHILD_LEASES")
        blocked = self.engine.abort_delegation(self.repo, branch=self.branch)
        for action, payload in (("escalate", raised.exception.to_payload()), ("abort", blocked)):
            for profile in ("cli", "mcp"):
                with self.subTest(action=action, profile=profile):
                    receipt = json.loads(encode_cli_receipt(payload, profile, command="delegate"))
                    self.assertIs(receipt["ok"], False)
                    self.assertEqual(receipt["code"], "OPEN_CHILD_LEASES")
                    for key in ("delegation_id", "parent_instance_id", "child_instance_id",
                                "parent_branch", "child_branch", "generation", "state"):
                        self.assertEqual(receipt[key], getattr(delegation, key), key)
                    child, = receipt["open_child_leases"]
                    self.assertEqual((child["lease_id"], child["state"]), (ticket.lease_id, "UNKNOWN"))
        self.check_error("OPEN_LEASES", self.engine.merge_branch, self.repo, self.branch, self.base)
        with patch.object(State, "policy_lock", side_effect=AssertionError("status took a lock")):
            rows = {row["branch"]: row for row in self.engine.status(self.repo)["branches"]}
            summary, = rows["feat/delivery"]["delegations"]
            self.assertEqual((summary["state"], summary["open_child_leases"], summary["unknown_child_leases"]),
                             ("ACTIVE", 1, 1))
            self.assertNotIn("goal", summary)

        def confirm(binding):
            self.assertEqual(binding["lease_id"], ticket.lease_id)
            with file_lock(state.root / POLICY_LOCK_FILE, blocking=False):
                return StopConfirmation(True, pool_instance_id="pool", thread_id="one", turn_id="turn")

        self.assertEqual(self.engine.abort_delegation(self.repo, branch=self.branch,
                                                     confirm_stopped=confirm)["state"], "ABORTED")
        self.assertEqual(self.engine.resolve_child_worktree(self.repo, "delivery").active_delegation_scopes, ())

    def test_shrink_keeps_live_worker_and_revocation_fences_wait_after_verification(self):
        ticket, = self.dispatch("child", spec("one")).tickets
        self.engine.shrink_delegation(self.repo, branch=self.branch, allow=["src/one.txt"])
        self.job(ticket.lease_id)

        def revoke(*_):
            self.engine.escalate_delegation(self.repo, branch=self.branch)
            return 0

        with self.verifier(side_effect=revoke):
            self.check_error("DELEGATION_REVOKED", self.engine.wait_any, self.repo, branch=self.branch, timeout_sec=0)
        self.assertEqual(_git.head(self.engine.resolve_child_worktree(self.repo, self.branch).child_wt), self.base)

    def test_wrong_delegation_generation_cannot_use_a_valid_slice_ticket(self):
        ticket, = self.dispatch("worker", spec("one")).tickets
        state = self.repo_state
        run = state.run(ticket.run_id)
        run["delegation_generation"] += 1
        state.save_run(run)
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        self.check_error("DELEGATION_REVOKED", self.engine.bind_lease, self.repo,
                         PoolBinding("pool", "thread", "turn", ticket.lease_id, ticket.generation))
        self.assertNotIn("claimed", state.run(ticket.run_id)["slices"]["one"])

    def test_late_worker_receipt_cannot_publish_after_stop_confirmation(self):
        def worker(request):
            result = self.edit_worker(request)
            self.engine.abort_delegation(self.repo, branch=self.branch, confirm_stopped=lambda _: StopConfirmation(True))
            return result

        self.engine = WorktreeOccEngine(worker)
        ticket, = self.dispatch("worker", spec("one")).tickets
        self.check_error("DELEGATION_REVOKED", self.job, ticket.lease_id)
        self.assertEqual(self.engine.list_delegations(self.repo, "delivery")[0].state, "ABORTED")
        self.assertIsNone(_git.ref_oid(self.repo, _git.imported_ref(ticket.run_id, "one")))
        self.assertEqual(_git.head(self.engine.resolve_child_worktree(self.repo, self.branch).child_wt), self.base)

    def test_takeover_includes_absorbed_slices_only(self):
        first, second, queued = self.dispatch("batch", spec("one"), spec("two"), spec("three")).tickets
        for ticket in (first, second):
            key = ticket.lease_id
            self.job(key)
            result = self.engine.wait_any(self.repo, branch=self.branch, lease_ids=[key], timeout_sec=0)
            self.assertEqual(result["state"], "ABSORBED", result)
        frozen = self.engine.escalate_delegation(self.repo, branch=self.branch)
        self.assertEqual(frozen["frozen_draft_sha"], result["landed_oid"])
        self.check_error("DELEGATION_REVOKED", self.job, queued.lease_id)
        self.engine.takeover_delegation(self.repo, branch=self.branch, draft_sha=result["landed_oid"])
        for name in ("one", "two"):
            self.assertEqual((self.child / f"src/{name}.txt").read_text(), name + "\n")
        self.assertFalse((self.child / "src/three.txt").exists())
        with self.engine.open_branch_review(self.repo, "delivery") as review:
            row, = review.merged_children
            self.assertEqual(row.verified_sha, result["landed_oid"])
            self.assertEqual(row.changed_files, ("src/one.txt", "src/two.txt"))


class LeaseAuthorityExam(LeaseKernelBase):
    def setUp(self):
        super().setUp()
        self.worker = Mock()
        self.config = self.root / "config"
        self.engine = WorktreeOccEngine(self.worker, config_dir=self.config / "nested" / "..")
        self.ticket, = self.submit("stop", spec("one")).tickets

    def test_fence_requires_current_authorization_and_both_host_exits(self):
        ticket = self.ticket
        state = self.repo_state

        def interrupt(request):
            self.snapshot = state.run(ticket.run_id)
            raise KeyboardInterrupt

        self.worker.side_effect = interrupt
        with self.assertRaises(KeyboardInterrupt):
            self.job(ticket.lease_id)
        item = self.snapshot["slices"]["one"]
        attempt = item["rounds"][-1]
        authority = runner_authority_for(self.config)
        self.assertEqual(attempt["runner_authority"], authority)
        self.assertEqual(attempt["attempt_states"], {ticket.attempt_id: "authorized"})
        attempt["owner_pid"] = item["lease"]["job_pid"] + 1
        state.save_run(self.snapshot)
        confirm = Mock(return_value=StopConfirmation(False))
        for exits in ([None], [ProcessLookupError, PermissionError], [ProcessLookupError, None]):
            with self.subTest(exits=exits), patch.object(os, "kill", side_effect=exits):
                self.assertFalse(self.abort(ticket.lease_id, confirm)["ok"])
                binding, = confirm.call_args.args
                self.assertEqual(binding["runner_authority"], authority)
                self.assertIs(binding["host_exited"], False)

        identity = AttemptIdentity(ticket.request_id, ticket.attempt_id, ticket.lease_id, ticket.generation)
        confirm.return_value = StopConfirmation(True, "not_started", "pool", unstarted=identity)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertTrue(self.abort(ticket.lease_id, confirm)["ok"])
        self.assertIs(confirm.call_args.args[0]["host_exited"], True)
        self.assertEqual(state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)

    def test_legacy_or_mismatched_attempt_cannot_authorize_a_fence(self):
        self.worker.return_value = TurnResult(False, 75, start_unknown=True)
        self.job(self.ticket.lease_id)
        state = self.repo_state
        run = state.run(self.ticket.run_id)
        attempt = run["slices"]["one"]["rounds"][-1]
        confirm = Mock(return_value=StopConfirmation(False))
        for record, field, value in (
            (attempt, "generation", True), (attempt, "lease_id", "stale"),
            (attempt["budget"], "attempt_id", "stale"), (attempt, "runner_authority", None),
        ):
            with self.subTest(field=field), patch.dict(record), patch.object(os, "kill", side_effect=ProcessLookupError):
                if value is None:
                    del record[field]
                else:
                    record[field] = value
                state.save_run(run)
                confirm.reset_mock()
                self.assertFalse(self.abort(self.ticket.lease_id, confirm)["ok"])
                self.assertIsNone(confirm.call_args.args[0].get("runner_authority"))

    def test_open_thread_without_start_keeps_pool_and_allows_unstarted_proof(self):
        ticket = self.ticket
        self.worker.return_value = TurnResult(False, 75, session_id="opened", pool_instance_id="pool",
                                              stop_unconfirmed=True)
        self.job(ticket.lease_id)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.pool_instance_id, lease.thread_id, lease.turn_id), ("pool", None, None))
        identity = AttemptIdentity(ticket.request_id, ticket.attempt_id, ticket.lease_id, ticket.generation)
        proof = StopConfirmation(True, "not_started", "pool", unstarted=identity)
        self.assertTrue(self.abort(ticket.lease_id, lambda _: proof)["ok"])
        self.assertEqual(self.repo_state.run(ticket.run_id)["slices"]["one"]["attempts_used"], 0)

    def test_reported_start_binds_thread_even_without_turn_id(self):
        self.worker.return_value = TurnResult(False, 75, session_id="thread", pool_instance_id="pool",
                                              started_attempt_ids=(self.ticket.attempt_id,), stop_unconfirmed=True)
        self.job(self.ticket.lease_id)
        lease, = self.engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.pool_instance_id, lease.thread_id, lease.turn_id), ("pool", "thread", None))
