"""Control receipts and the redacted worktree projection."""

from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from unittest import TestCase

from contracts.ports.guard_contract import BranchWorktreeStatus
from contracts.ports.worktree_contract import (
    LeaseTicket, MergeReceipt, ObserverDelegation, ObserverLease, ObserverMerge, ObserverRun,
    ObserverWorktreeStatus, SubmitResult, TicketBinding, VerifyResult,
)
from vocab import BbxError


class WorktreeControlTests(TestCase):
    def setUp(self):
        self.binding = TicketBinding("request", "lease", 1, "instance", "run", "slice", "attempt")
        self.ticket = LeaseTicket("lease", "request", "branch", "instance", "run", "slice",
                                  1, "ACTIVE", "attempt", self.binding)

    def test_launch_identity_is_bound_before_serialization(self):
        self.assertEqual(asdict(self.ticket)["binding"], asdict(self.binding))
        for bad in (True, 0, -1, 1.0, "1", None):
            for value in (self.binding, self.ticket):
                with self.subTest(value=value, generation=bad), self.assertRaises(BbxError):
                    replace(value, generation=bad)
        for bad in ("", "  ", None, 1):
            with self.subTest(lease_id=bad), self.assertRaises(BbxError):
                replace(self.binding, lease_id=bad)
        for field in ("request_id", "lease_id", "instance_id", "run_id", "slice_id", "attempt_id"):
            with self.subTest(field=field), self.assertRaises(BbxError):
                replace(self.ticket, binding=replace(self.binding, **{field: "other"}))
        with self.assertRaises(BbxError):
            replace(self.ticket, binding=asdict(self.binding))

    def test_fresh_and_replayed_batches_share_validation(self):
        binding = replace(self.binding, lease_id="second", slice_id="two", attempt_id="another")
        second = replace(self.ticket, lease_id="second", slice_id="two", attempt_id="another", binding=binding)
        for replayed in (False, True):
            result = SubmitResult("request", "run", (self.ticket, second), replayed)
            for patch in ({"tickets": ()}, {"tickets": (self.ticket, second, self.ticket)},
                          {"tickets": (self.ticket, {})}, {"tickets": [self.ticket]},
                          {"request_id": "other"}, {"run_id": "other"}, {"ok": False}):
                with self.subTest(patch=patch, replayed=replayed), self.assertRaises(BbxError) as error:
                    replace(result, **patch)
                self.assertEqual(error.exception.code, "INVALID_JOB_RECEIPT")
        for bad in (0, 1, None, "false"):
            with self.subTest(replayed=bad), self.assertRaises(BbxError):
                replace(result, replayed=bad)

    def test_verification_and_merge_snapshots(self):
        verified = VerifyResult(False, 1, "check", "tail", "VERIFY_NONZERO_EXIT", False, ("a.py",))
        self.assertEqual(verified.matched_repo_paths, ("a.py",))
        with self.assertRaises(FrozenInstanceError):
            verified.ok = True
        with self.assertRaises(ValueError):
            replace(verified, matched_repo_paths=["a.py"])
        dispositions = {"run": {"slice": "engine_landed"}}
        merged = MergeReceipt("refs/heads/child", "instance", "before", "after", "verified",
                              ("run",), dispositions, "refs/heads/main", "merge.json")
        dispositions["run"].clear()
        self.assertEqual(merged.slice_dispositions["run"]["slice"], "engine_landed")
        with self.assertRaises(TypeError):
            merged.slice_dispositions["run"]["slice"] = "coordinator_resolved"

    def test_observer_excludes_internal_identity_at_every_level(self):
        lease = ObserverLease("lease", "UNKNOWN", "branch", "run", "slice", 1)
        status = ObserverWorktreeStatus(
            runs=(ObserverRun("run", "goal", 0, 1, "run_active", "now"),),
            merges=(ObserverMerge("now", run_ids=("run",)),),
            leases=(lease,),
            delegations=(ObserverDelegation("dep", 1, "parent", "branch", "ACTIVE", ("src/**",),
                                            None, None, None, 1, 1),),
        )
        self.assertEqual(status.corrupt_delegations, 0)
        self.assertNotIn("instance_id", repr(asdict(status)))
        private = {"instance_id": "secret"}
        for field in ("runs", "merges", "leases", "delegations"):
            with self.subTest(field=field), self.assertRaises(TypeError):
                replace(status, **{field: (private,)})
        with self.assertRaises(TypeError):
            replace(status, leases=(replace(lease, branch=private),))
        with self.assertRaises(TypeError):
            replace(status, merges=(ObserverMerge("now", run_ids=(private,)),))

    def test_worker_scopes_are_distinct_from_delegations(self):
        status = BranchWorktreeStatus(Path("/child"), True, active_delegation_scopes=(("docs/**",),))
        self.assertEqual(status.active_worker_scopes, ())
        busy = replace(status, active_worker_scopes=(("src/**",),))
        self.assertEqual(busy.active_delegation_scopes, (("docs/**",),))
        with self.assertRaises(FrozenInstanceError):
            busy.active_worker_scopes = ()
        for field in ("active_worker_scopes", "active_delegation_scopes"):
            for invalid in ([("src/**",)], ("src/**",), (["src/**"],), ((1,),)):
                with self.subTest(field=field, invalid=invalid), self.assertRaises(TypeError):
                    replace(status, **{field: invalid})
