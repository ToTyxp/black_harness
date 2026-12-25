"""A detached worker keeps only its own write scope."""

from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.runner_contract import PoolBinding, TurnResult
from tests._support.lease import LeaseKernelBase, spec


class DetachedTurnExam(LeaseKernelBase):
    def test_synchronous_cancellation_parks_only_unconfirmed_turn(self):
        def worker(request):
            first = request.budget.attempt_id
            request.confirm_start(first)
            return TurnResult(False, 130, reason="turn_cancelled", started_attempt_ids=(first,),
                              stop_unconfirmed=unconfirmed)

        self.engine = WorktreeOccEngine(worker)
        self.init(self.engine, "confirmed", "pending")
        for sid, unconfirmed in (("confirmed", False), ("pending", True)):
            result = self.engine.run_slice(self.repo, "batch", sid)
            self.assertEqual(result["turn"]["reason"], "turn_cancelled")
            leases = self.engine.open_leases(self.repo, "delivery")
            self.assertEqual([row.state for row in leases], ["UNKNOWN"] if unconfirmed else [])

    def test_unconfirmed_stop_keeps_charge_and_skips_salvage_without_parking_peers(self):
        def worker(request):
            return TurnResult(False, 124, session_id="one", pool_instance_id="shared", stop_unconfirmed=True,
                              can_retry_salvage=True, metrics={"turn_started": False})

        self.engine = WorktreeOccEngine(worker)
        a, b = self.submit("detach", spec("one"), spec("two")).tickets
        for ticket in (a, b):
            self.engine.bind_lease(self.repo, PoolBinding("shared", ticket.slice_id, None,
                                                        ticket.lease_id, ticket.generation))
        result = self.job(a.lease_id)
        self.assertTrue(result["turn"]["stop_unconfirmed"])
        self.assertNotIn("dirty_paths", result)
        self.assertEqual(result["attempt_states"], {a.attempt_id: "unknown"})
        self.assertEqual(self.repo_state.run(a.run_id)["slices"]["one"]["attempts_used"], 1)
        self.assertEqual({row.slice_id: row.state for row in self.engine.open_leases(self.repo, "delivery")},
                         {"one": "UNKNOWN", "two": "ACTIVE"})
