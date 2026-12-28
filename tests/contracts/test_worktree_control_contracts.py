"""Control receipts and the redacted worktree projection."""

from dataclasses import FrozenInstanceError, asdict, fields, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from contracts.policies.guard_policy import GUARD_POLICY_PATH, load_guard_policy
from contracts.ports.guard_contract import BranchWorktreeStatus, RpcApprovalRequest, TurnSandboxPolicy, TurnSandboxRequest
from contracts.ports.review_contract import has_frozen_objective_evidence
from contracts.ports.runner_contract import (
    RUNNER_AUTHORITY_PROTOCOL, WORKER_RECEIPT_SCHEMA, TurnRequest, TurnResult, next_attempt_id,
)
from contracts.ports.worktree_contract import (
    F3_MAX_PARALLEL_SLOTS, BranchContract, BranchReviewRecord, CowHandle, SliceSpec,
    LeaseTicket, MergeReceipt, SubmitResult, TicketBinding, VerifyResult,
)
from contracts.primitives.batch_edits import BatchEdit, ContextRead
from contracts.primitives.json_strict import dumps_strict, loads_strict
from vocab import BbxError


class WorkerControlTests(TestCase):
    def test_worker_receipt_and_inline_edit_contracts(self):
        self.assertEqual((RUNNER_AUTHORITY_PROTOCOL, F3_MAX_PARALLEL_SLOTS), (2, 4))
        schema = WORKER_RECEIPT_SCHEMA
        props = schema["properties"]
        self.assertEqual(set(schema["required"]), {"state", "summary", "assumptions", "edits", "reads"})
        self.assertEqual(set(props), set(schema["required"]))
        self.assertEqual(set(props["state"]["enum"]), {"completed", "need_context", "blocked", "failed"})
        for name, kind in (("edits", BatchEdit), ("reads", ContextRead)):
            item = props[name]["items"]
            self.assertFalse(item["additionalProperties"])
            self.assertEqual(set(item["required"]), {f.name for f in fields(kind)})
            self.assertEqual(set(item["properties"]), set(item["required"]))
        edits = (BatchEdit("create", "a", new="x"),)
        self.assertEqual(SliceSpec("goal", "test").edits, ())
        self.assertEqual(SliceSpec("goal", "test", edits=edits).edits, TurnResult(True, 0, edits=edits).edits)
        reads = (ContextRead("b", 2, 4),)
        result = TurnResult(True, 0, worker_state="need_context", reads=reads)
        self.assertEqual((result.edits, result.reads), ((), reads))
        for invalid in (None, list(edits), edits * 2):
            with self.subTest(edits=invalid):
                with self.assertRaises(ValueError):
                    SliceSpec("goal", "test", edits=invalid)
                with self.assertRaises(ValueError):
                    TurnResult(True, 0, edits=invalid)
        with self.assertRaises(ValueError):
            TurnResult(True, 0, reads=list(reads))

    def test_worker_sandbox_is_readonly_and_has_no_graph(self):
        policy = load_guard_policy()
        self.assertEqual(set(policy.sandboxes), {"readonly", "cow"})
        self.assertEqual(set(policy.rpc_roles["worker"]), {"readonly"})
        worker = policy.rpc_roles["worker"]["readonly"]
        self.assertEqual((worker.git_dir_access, worker.jj_dir_access), ("none", "none"))
        self.assertFalse(worker.allow_git_write or worker.allow_jj)
        for kind in (TurnRequest, TurnSandboxRequest, TurnSandboxPolicy, RpcApprovalRequest):
            self.assertNotIn("graph_dir", {f.name for f in fields(kind)})
        sandbox = TurnSandboxPolicy("worker", worker.policy_id, "worker", "readonly", "/empty", "/repo",
                                    git_dir_access=worker.git_dir_access)
        self.assertEqual(TurnSandboxPolicy.from_dict(sandbox.to_dict()), sandbox)
        for patch in (dict(graph_dir=None), dict(sandbox="worktree"), dict(sandbox="cow"),
                      dict(writable_roots=["/tmp"]), dict(network_access=True), dict(git_dir_access="read"),
                      dict(filesystem={"/repo": "write"})):
            with self.assertRaises(ValueError):
                TurnSandboxPolicy.from_dict(sandbox.to_dict() | patch)

    def test_policy_rejects_worker_permission_drift(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "guard-policy.json"
        for patch in (dict(allow_jj=True), dict(git_dir_access="read"), dict(graph_git_dir_access="none"),
                      dict(allow_git_write=True), dict(jj_dir_access="write")):
            data = loads_strict(GUARD_POLICY_PATH.read_bytes())
            data["rpc_roles"]["worker"]["sandboxes"]["readonly"].update(patch)
            path.write_text(dumps_strict(data))
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                load_guard_policy(path)

    def test_retry_ids_preserve_opaque_budget_identity(self):
        self.assertEqual(next_attempt_id("a", 0), "a")
        self.assertEqual(next_attempt_id("a", 1), "a:2")
        self.assertEqual(next_attempt_id("run:slice:1:2", 2), "run:slice:1:2:3")
        for count in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                next_attempt_id("a", count)

    def test_unconfirmed_stop_disables_salvage_without_pool_loss(self):
        for code in (75, 124):
            result = TurnResult(False, code, can_retry_salvage=True)
            self.assertFalse(result.stop_unconfirmed)
            self.assertTrue(result.can_retry_salvage)
            pending = replace(result, stop_unconfirmed=True)
            self.assertFalse(pending.can_retry_salvage)
            self.assertFalse(pending.pool_exited)

    def test_cow_cleanup_requires_explicit_confirmation(self):
        stopped = []
        handle = CowHandle(Path("checkout"), lambda: stopped.append(True))
        with self.assertRaises(FrozenInstanceError):
            handle.checkout = Path("other")
        self.assertFalse(stopped)
        handle.mark_stopped()
        self.assertEqual(stopped, [True])


class ReviewEvidenceTests(TestCase):
    def setUp(self):
        self.contract = BranchContract()
        self.root = BranchReviewRecord(
            1, 2, "a" * 40, "b" * 40, "", "/review.json", "PASS", True,
            frozen_objective_reviewed=True, review_mode="trunk_final", merged_child_count=2,
        )
        self.delta = replace(self.root, round=2, review_mode="incremental", reviewed_sha="c" * 40,
                             prior_reviewed_sha=self.root.reviewed_sha)
        self.sync = replace(self.delta, round=3, review_mode="gate_only_skip", reviewed_sha="d" * 40,
                            prior_reviewed_sha=self.delta.reviewed_sha)

    def test_only_main_trunk_final_can_anchor_evidence(self):
        other = "refs/heads/feat/tree"
        self.assertFalse(has_frozen_objective_evidence(replace(self.contract, base_ref=other), self.root, ()))
        for change in ({"review_mode": "trunk_seam"}, {"review_mode": "subbranch"}, {"review_mode": None},
                       {"base_ref": other}, {"gate_only_refresh": True}, {"frozen_objective_reviewed": False}):
            with self.subTest(change=change):
                root = replace(self.root, **change)
                self.assertFalse(has_frozen_objective_evidence(self.contract, root, (root,)))
                self.assertFalse(has_frozen_objective_evidence(self.contract, self.sync, (root, self.delta, self.sync)))

    def test_inherited_evidence_requires_continuous_history(self):
        history = (self.root, self.delta, self.sync)
        self.assertTrue(has_frozen_objective_evidence(self.contract, self.sync, history))
        self.assertFalse(has_frozen_objective_evidence(self.contract, self.sync, history[:2]))
        for change in ({"round": 1}, {"prior_reviewed_sha": None}, {"contract_version": 3},
                       {"base_ref": "refs/heads/feat/tree"}, {"plan_sha256": "e" * 64},
                       {"merged_child_count": 3}, {"frozen_objective_reviewed": False}):
            with self.subTest(change=change):
                history = (self.root, replace(self.delta, **change), self.sync)
                self.assertFalse(has_frozen_objective_evidence(self.contract, self.sync, history))

    def test_incremental_reuse_requires_alignment_and_gate_reuse_also_requires_pass(self):
        refresh = replace(self.delta, gate_only_refresh=True)
        skip = replace(self.delta, review_mode="gate_only_skip")
        issues = replace(self.root, verdict="ISSUES_FOUND")
        for prior in (issues, replace(issues, intent_aligned=False), replace(self.root, intent_aligned=False)):
            self.assertEqual(has_frozen_objective_evidence(self.contract, self.delta, (prior, self.delta)),
                             prior.intent_aligned)
            for record in (refresh, skip):
                self.assertFalse(has_frozen_objective_evidence(self.contract, record, (prior, record)))

    def test_unaligned_intermediate_round_breaks_all_descendants(self):
        broken = replace(self.delta, intent_aligned=False)
        for record in (self.sync, replace(self.sync, review_mode="incremental")):
            history = (self.root, broken, record)
            self.assertFalse(has_frozen_objective_evidence(self.contract, record, history))
            later = replace(self.delta, round=4, prior_reviewed_sha=record.reviewed_sha)
            self.assertFalse(has_frozen_objective_evidence(self.contract, later, (*history, later)))

    def test_sync_and_its_descendants_require_a_passing_full_review(self):
        for root in (replace(self.root, verdict="ISSUES_FOUND"), replace(self.root, intent_aligned=False)):
            for sync in (self.sync, replace(self.sync, review_mode="incremental", gate_only_refresh=True)):
                with self.subTest(root=root, sync=sync):
                    history = (root, self.delta, sync)
                    self.assertEqual(has_frozen_objective_evidence(self.contract, self.delta, history),
                                     root.intent_aligned)
                    self.assertFalse(has_frozen_objective_evidence(self.contract, sync, history))
                    later = replace(self.delta, round=4, prior_reviewed_sha=sync.reviewed_sha)
                    self.assertFalse(has_frozen_objective_evidence(self.contract, later, (*history, later)))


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

    def test_verification_timings_are_nonnegative_integers(self):
        result = VerifyResult(True, 0, "check", "", "", False, ("a.py",))
        self.assertEqual((result.setup_ms, result.exec_ms, result.postcheck_ms), (0, 0, 0))
        timed = replace(result, setup_ms=12, exec_ms=34, postcheck_ms=5)
        self.assertEqual((timed.setup_ms, timed.exec_ms, timed.postcheck_ms), (12, 34, 5))
        self.assertEqual(timed.matched_repo_paths, result.matched_repo_paths)
        for field in ("setup_ms", "exec_ms", "postcheck_ms"):
            for bad in (True, False, -1, 1.0, "1", None):
                with self.subTest(field=field, value=bad), self.assertRaises(ValueError):
                    replace(timed, **{field: bad})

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
