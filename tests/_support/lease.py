"""Lease registration and settlement fixtures for OCC and detached job hosts."""

from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.worktree_contract import BranchContract
from tests.contracts._occ_test_base import DEFAULT_VERIFY_CMD, OccTestBase
from vocab import BbxError


def spec(sid, pattern=None, pins=()):
    return {"slice_id": sid, "scope": {"allowed": [pattern or f"src/{sid}.txt"]},
            "intent": "Write one file", "read_pins": pins, "verify_cmd": DEFAULT_VERIFY_CMD}


class LeaseKernelBase(OccTestBase):
    def setUp(self):
        super().setUp()
        self.engine = WorktreeOccEngine(self.edit_worker)
        self.engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        self.child = self.engine.resolve_child_worktree(self.repo, "delivery").child_wt

    def job(self, key, generation=1):
        return self.engine.run_job(self.repo, lease_id=key, generation=generation)

    def submit(self, key, *slices):
        return self.engine.submit(self.repo, branch="delivery", request_id=key, slices=slices)

    def wait(self, *keys):
        return self.engine.wait_any(self.repo, branch="delivery", lease_ids=keys, timeout_sec=0)

    def abort(self, key, callback=None):
        return self.engine.abort_lease(self.repo, branch="delivery", lease_id=key, confirm_stopped=callback)

    def check_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(BbxError) as caught:
            fn(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)
