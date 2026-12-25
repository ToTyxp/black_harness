"""A detached worker keeps only its own write scope."""

from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.runner_contract import PoolBinding, TurnResult
from tests._support.lease import LeaseKernelBase, spec


class DetachedTurnExam(LeaseKernelBase):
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
