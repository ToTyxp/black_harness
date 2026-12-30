"""Shared lease binding for frozen context tests."""

from contracts.ports.runner_contract import PoolBinding
from tests._support.lease import LeaseKernelBase


class ContextExamBase(LeaseKernelBase):
    def bind(self, request, turn):
        key = request.budget.attempt_id
        self.assertEqual(self.engine.worker_request_id(request), "context")
        row, = self.engine.open_leases(self.repo, "delivery")
        self.assertIsNone(row.turn_id)
        self.assertEqual(row.lease_id, request.lease_id)
        request.on_pool_binding(PoolBinding("pool", "thread", turn, request.lease_id, request.generation))
        request.confirm_start(key)
        return dict(pool_instance_id="pool", session_id="thread", turn_id=turn, started_attempt_ids=(key,))
