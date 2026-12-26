"""Atomic camp ownership, host loss and recovery."""

import os
from threading import Barrier
from unittest.mock import Mock, patch

from boxes.worktree_occ import WorktreeOccEngine, _jj_backend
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
                         ("ESCALATED", "JOB_HOST_START_FAILED", False, 0))
        result = self.engine.run_slice(self.repo, receipt.run_id, "two")
        self.assertTrue(result["ok"], result)

    def test_abort_after_handoff_before_go_skips_only_that_ticket(self):
        receipt = self.submit("go", spec("one"), spec("two"))
        self.engine.handoff_camp(self.repo, receipt, job_pid=os.getpid())
        self.assertEqual(self.abort(receipt.tickets[0].lease_id)["state"], "ABORTED")
        self.engine.run_camp(self.repo, receipt)
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertFalse(items["one"]["ready"])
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
        create = _jj_backend.create_worker

        def prepare(repo, state, run, item, fence):
            if item["slice_id"] == "one":
                self.assertEqual(self.abort(key)["state"], "UNKNOWN")
                raise BbxError("job", "SETUP_FAILED")
            return create(repo, state, run, item, fence)

        with patch.object(_jj_backend, "create_worker", side_effect=prepare):
            self.check_error("SETUP_FAILED", self.engine.run_camp, self.repo, receipt)
        items = self.repo_state.run(receipt.run_id)["slices"]
        self.assertTrue(all(item["host_released"] for item in items.values()))
        self.assertEqual(items["two"]["lease"]["state"], "SUBMITTED")
        self.assertEqual(self.abort(key)["state"], "ABORTED")
        self.check_error("LEASE_MISMATCH", self.engine.run_camp, self.repo, receipt)
