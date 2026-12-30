"""Atomic camp ownership, host loss and recovery."""

from collections import UserDict, UserList
from dataclasses import replace
import os
from threading import Barrier
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine, _lease_state, _leases
from boxes.worktree_occ._state import State
from contracts.ports.runner_contract import TurnResult
from contracts.ports.worktree_contract import WorkerEvents
from tests._support.lease import LeaseKernelBase, spec
from vocab import BbxError


class CampExam(LeaseKernelBase):
    def test_wait_replays_each_slice_landing(self):
        tickets = self.submit("replay", spec("one"), spec("two")).tickets
        landed = {}
        for ticket in tickets:
            self.job(ticket.lease_id)
            landed[ticket.lease_id] = self.wait(ticket.lease_id)["landed_oid"]
        self.assertEqual(len(set(landed.values())), 2)
        for key, oid in landed.items():
            self.assertEqual(self.wait(key)["landed_oid"], oid)

    def test_wait_preserves_blocked_and_timeout_receipts(self):
        for sid, turn in (
            ("blocked", TurnResult(True, 0, worker_state="blocked", summary="SCOPE_BLOCKED: expand scope")),
            ("timeout", TurnResult(False, 124, reason="turn_timeout", summary="incomplete")),
        ):
            self.engine = WorktreeOccEngine(lambda request: turn)
            key = self.submit(sid, spec(sid)).tickets[0].lease_id
            for receipt in (self.job(key), self.wait(key)):
                self.assertEqual(receipt["worker_state"], turn.worker_state)
                self.assertEqual(receipt["summary"], turn.summary)
                self.assertIsNone(receipt["fence_ok"])

    def test_parallel_tickets_record_independent_events(self):
        barrier = Barrier(2, timeout=15)
        finish = Mock(return_value="event")

        def worker(request):
            barrier.wait()
            return self.edit_worker(request)

        events = WorkerEvents(lambda repo, key: key, finish)
        self.engine = WorktreeOccEngine(worker, worker_events=events)
        receipt = self.submit("parallel", spec("one"), spec("two"))
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        self.engine.run_camp(self.repo, receipt)
        self.assertCountEqual([call.args[-1] for call in finish.call_args_list],
                              [ticket.attempt_id for ticket in receipt.tickets])
        items = self.repo_state.run(receipt.run_id)["slices"]
        for item in items.values():
            self.assertTrue(item["host_released"])
            self.assertEqual((item["lease"]["state"], item["lease"]["job_pid"]), ("SUBMITTED", os.getpid()))

    def test_start_failure_preserves_abort_and_recovers_unprepared_workspace(self):
        receipt = self.submit("failure", spec("one"), spec("two"))
        self.abort(receipt.tickets[0].lease_id)
        self.engine.handoff_camp(self.repo, receipt, failure="JOB_HOST_START_FAILED")
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertEqual(items["one"]["lease"]["state"], "ABORTED")
        item = items["two"]
        self.assertEqual((item["lease"]["state"], item["lease"]["detail"], item["ready"], item["attempts_used"]),
                         ("ESCALATED", "JOB_HOST_START_FAILED", True, 0))
        result = self.engine.run_slice(self.repo, receipt.run_id, "two")
        self.assertTrue(result["ok"], result)

    def test_abort_after_handoff_before_go_skips_only_that_ticket(self):
        receipt = self.submit("go", spec("one"), spec("two"))
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        self.assertEqual(self.abort(receipt.tickets[0].lease_id)["state"], "ABORTED")
        self.engine.run_camp(self.repo, receipt)
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertTrue(items["one"]["ready"])
        self.assertEqual(items["one"]["lease"]["state"], "ABORTED")
        self.assertEqual(items["two"]["lease"]["state"], "SUBMITTED")

    def test_one_wait_parks_the_entire_lost_camp(self):
        receipt = self.submit("loss", spec("one"), spec("two"), spec("three"))
        self.abort(receipt.tickets[-1].lease_id)
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.wait(receipt.tickets[0].lease_id)["state"], "UNKNOWN")
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertEqual({sid: item["lease"]["state"] for sid, item in items.items()},
                         {"one": "UNKNOWN", "two": "UNKNOWN", "three": "ABORTED"})

    def test_default_wait_parks_lost_peer_behind_existing_unknown(self):
        receipt = self.submit("mixed", spec("one"), spec("two"))
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        run = self.repo_state.run(receipt.run_id)
        run["slices"]["one"]["lease"].update(state="UNKNOWN", detail="stop_unconfirmed")
        self.repo_state.save_run(run)
        with patch.object(os, "kill", side_effect=ProcessLookupError):
            self.assertEqual(self.wait()["state"], "UNKNOWN")
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertEqual(items["one"]["lease"]["detail"], "stop_unconfirmed")
        self.assertEqual(items["two"]["lease"]["detail"], "JOB_HOST_LOST")
        self.assertEqual(items["two"]["lease"]["state"], "UNKNOWN")

    def test_shared_host_releases_aborted_thread_and_consumes_sibling(self):
        receipt = self.submit("shared", spec("one"), spec("two"))
        key = receipt.tickets[0].lease_id
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        create = self.engine._rounds.run

        def prepare(request):
            if request.sid == "one":
                self.assertEqual(self.abort(key)["state"], "UNKNOWN")
                raise BbxError("job", "SETUP_FAILED")
            return create(request)

        with patch.object(self.engine._rounds, "run", side_effect=prepare):
            self.check_error("SETUP_FAILED", self.engine.run_camp, self.repo, receipt)
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertTrue(all(item["host_released"] for item in items.values()))
        self.assertEqual(items["two"]["lease"]["state"], "SUBMITTED")
        self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.check_error("LEASE_MISMATCH", self.engine.run_camp, self.repo, receipt)


class LeaseAdmissionAndWaitExam(LeaseKernelBase):
    def unread_success(self):
        batch = self.submit("old", spec("one"), spec("two"))
        one, two = batch.tickets
        for ticket in batch.tickets:
            self.job(ticket.lease_id)
        receipt = self.wait(one.lease_id)
        self.assertEqual(receipt["group_lease_ids"], [one.lease_id, two.lease_id])
        self.assertIs(self.repo_state.run(batch.run_id)["slices"]["two"]["reported"], False)
        return batch

    def test_failed_run_save_and_request_replay_preserve_unread_success(self):
        batch = self.unread_success()
        save = State.save_run

        def fail_new(state, run):
            if run["run_id"] != batch.run_id:
                raise PermissionError("new run")
            save(state, run)

        with patch.object(State, "save_run", fail_new), self.assertRaises(PermissionError):
            self.submit("new", spec("three"))
        self.assertEqual(self.submit("old", spec("one"), spec("two")), replace(batch, replayed=True))
        self.assertIs(self.repo_state.run(batch.run_id)["slices"]["two"]["reported"], False)
        self.assertEqual(self.wait()["lease_id"], batch.tickets[1].lease_id)
        self.assertEqual(self.wait()["pending"], [])

    def test_committed_run_retires_success_even_when_indexes_fail(self):
        batch = self.unread_success()
        with (patch.object(_lease_state, "_write_lease_index", side_effect=PermissionError),
              patch.object(State, "index_request", side_effect=PermissionError)):
            new = self.submit("new", spec("three"))
        self.assertFalse(new.replayed)
        self.assertEqual(new.lease_index_warning, "PermissionError REQUEST_INDEX_WRITE_FAILED:PermissionError")
        self.assertIs(self.repo_state.run(batch.run_id)["slices"]["two"]["reported"], True)
        self.assertEqual(self.wait(), {"ok": True, "timed_out": True, "pending": [new.tickets[0].lease_id]})
        self.assertEqual(self.wait(batch.tickets[1].lease_id)["state"], "ABSORBED")
        replay = self.submit("new", spec("three"))
        self.assertEqual(replay, replace(new, replayed=True, lease_index_warning=None))

    def test_retirement_failure_preserves_launch_authority_and_warns(self):
        batch = self.unread_success()
        save = State.save_run

        def fail_old(state, run):
            if run["run_id"] == batch.run_id:
                raise PermissionError("old run")
            save(state, run)

        with patch.object(State, "save_run", fail_old):
            new = self.submit("new", spec("three"))
        self.assertFalse(new.replayed)
        self.assertEqual(new.lease_index_warning, "RECEIPT_RETIRE_FAILED:PermissionError")
        self.assertEqual(self.wait()["lease_id"], batch.tickets[1].lease_id)
        self.engine.handoff_camp(self.repo, new, job_pid=os.getpid())

    def test_sequence_inputs_share_request_fingerprint_and_filter_wait(self):
        request = dict(branch="delivery", request_id="seq")
        slices = [spec("one"), spec("two")]
        batch = self.engine.submit(self.repo, **request, slices=UserList(map(UserDict, slices)))
        for values in (slices, tuple(slices), UserList(slices)):
            self.assertEqual(self.engine.submit(self.repo, **request, slices=values), replace(batch, replayed=True))
        self.check_error("REQUEST_CONFLICT", self.engine.submit, self.repo, **request,
                         slices=UserList(reversed(slices)))
        key = batch.tickets[1].lease_id
        result = self.engine.wait_any(self.repo, branch="delivery", lease_ids=UserList([key]), timeout_sec=0)
        self.assertEqual(result, {"ok": True, "timed_out": True, "pending": [key]})

    def test_invalid_sequences_and_unrepresentable_timeout_are_contract_errors(self):
        for values in ("", b"", UserList([None]), {"one"}):
            with self.subTest(values=values):
                self.check_error("INVALID_SLICES", self.engine.submit, self.repo, branch="delivery",
                                 request_id="invalid", slices=values)
                self.check_error("BAD_LEASE_IDS", self.engine.wait_any, self.repo, branch="delivery",
                                 lease_ids=values, timeout_sec=0)
        for timeout in (10**400, -1, True, float("inf"), float("nan")):
            with self.subTest(timeout=timeout):
                self.check_error("BAD_WAIT_TIMEOUT", self.engine.wait_any, self.repo, branch="delivery",
                                 timeout_sec=timeout)

    def test_invalid_historical_pid_is_unknown_and_never_proves_exit(self):
        self.assertTrue(_lease_state.is_valid_pid(2**31 - 1))
        for pid in (None, True, -1, 0, 1.0, 2**31, 10**100):
            self.assertFalse(_lease_state.is_valid_pid(pid))
        ticket, = self.submit("pid", spec("one")).tickets
        state = self.repo_state
        run = state.run(ticket.run_id)
        row = run["slices"]["one"]["lease"]
        row["job_pid"] = 2**31
        state.save_run(run)
        with patch.object(os, "kill") as probe:
            lease, = self.engine.open_leases(self.repo, "delivery")
            self.assertEqual((lease.state, lease.detail), ("UNKNOWN", "JOB_HOST_LOST"))
            self.assertFalse(_lease_state.host_exited(row["job_pid"]))
            self.assertEqual(self.wait(ticket.lease_id)["state"], "UNKNOWN")
            probe.assert_not_called()
        with patch.object(os, "kill", side_effect=OverflowError):
            self.assertEqual(_lease_state.projected(dict(row, job_pid=1)).state, "UNKNOWN")
            self.assertFalse(_lease_state.host_exited(1))

    def test_claim_after_loss_recheck_resumes_wait_with_original_deadline(self):
        batch = self.submit("race", spec("one"))
        ticket, = batch.tickets
        state = self.repo_state
        run = state.run(batch.run_id)
        run["slices"]["one"]["lease"]["job_pid"] = 0
        state.save_run(run)
        park = _leases._park_lost
        clock = Mock(return_value=10)

        def claim_after_recheck(state, lease):
            lost = park(state, lease)
            self.assertEqual(lost.state, "UNKNOWN")
            self.engine.handoff_camp(self.repo, batch, job_pid=os.getpid())
            clock.return_value = 11
            return lost

        with (patch.object(_leases, "_park_lost", side_effect=claim_after_recheck) as recheck,
              patch.object(_leases, "monotonic", clock),
              patch.object(_leases, "sleep", side_effect=AssertionError("deadline expired"))):
            result = self.engine.wait_any(self.repo, branch="delivery", lease_ids=[ticket.lease_id], timeout_sec=1)
        recheck.assert_called_once()
        self.assertEqual(result, {"ok": True, "timed_out": True, "pending": [ticket.lease_id]})
