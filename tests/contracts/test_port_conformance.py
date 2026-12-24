"""Exercise runtime handoffs with doubles restricted to the public Port signatures."""

from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
import fcntl
from hashlib import sha256
from inspect import Parameter, getmembers, iscoroutinefunction, isfunction, signature
from io import StringIO
import json
from time import monotonic
from unittest.mock import ANY, call, create_autospec, patch

from assembly import bbx_job_host, container
from boxes.review_engine import ReviewEngine
from boxes.worktree_occ import WorktreeOccEngine
from contracts.ports.guard_contract import SecurityGuardPort
from contracts.ports.lead_contract import LeadPort
from contracts.ports.ledger_contract import FactEventInput, FactLedgerPort
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.review_contract import ReviewOutcome, ReviewPort, ReviewRequest, has_frozen_objective_evidence
from contracts.ports.runner_contract import (
    BudgetEnvelope, CodexRunnerPort, PoolLiveSnapshot, StopConfirmation, TurnRequest, TurnResult,
)
from contracts.ports.worktree_contract import (
    BranchContract, BranchReviewRecord, BranchReviewSnapshot, VerifyResult,
    WorkerEvents, WorktreeOccPort,
)
from tests.assembly._assembly_test_base import RuntimeTestBase
from vocab import BbxError


def _port(port):
    return create_autospec(port, instance=True, spec_set=True)


class RuntimePortTests(RuntimeTestBase):
    def test_bound_implementations_cover_every_port_method(self):
        rt = self.runtime
        for port, box in (
            (WorktreeOccPort, rt.occ), (CodexRunnerPort, rt.runner), (ReviewPort, rt.review),
            (SecurityGuardPort, rt.guard), (FactLedgerPort, rt.ledger), (LeadPort, rt.relay),
        ):
            for name, declaration in getmembers(port, isfunction):
                if name.startswith("_"):
                    continue
                with self.subTest(port=port.__name__, method=name):
                    # An inherited Protocol stub has the right signature but no implementation.
                    self.assertIsNot(getattr(type(box), name), declaration)
                    method = getattr(box, name)
                    self.assertEqual(iscoroutinefunction(method), iscoroutinefunction(declaration))
                    # Compare bound parameters, including static exports and inherited lease methods.
                    expected = signature(declaration.__get__(box))
                    actual = signature(method)
                    detail = f"{type(box).__name__}.{name}{actual} must support {port.__name__}.{name}{expected}"
                    by_name = dict(actual.parameters)
                    for index, param in enumerate(expected.parameters.values()):
                        self.assertIn(param.name, by_name, detail)
                        found = by_name.pop(param.name)
                        if param.kind != Parameter.KEYWORD_ONLY:
                            self.assertEqual(list(actual.parameters)[index], param.name, detail)
                        self.assertEqual(found.replace(annotation=Parameter.empty),
                                         param.replace(annotation=Parameter.empty), detail)
                    for extra in by_name.values():
                        self.assertIsNot(extra.default, Parameter.empty, detail)

    def test_cutover_holds_launch_lock_through_drain_and_swap(self):
        lock = self.cfg_dir / ".pool-launch.lock"

        def check_locked():
            with lock.open("rb") as other, self.assertRaises(BlockingIOError):
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

        def drain(timeout_sec):
            check_locked()
            calls.append(("drain", timeout_sec))
            return drained

        def swap():
            check_locked()
            calls.append("swap")
            if error:
                raise RuntimeError("swap failed")

        runner = self.runtime.runner
        for drained, error in ((True, None), (False, "failed to drain"), (True, "swap failed")):
            with self.subTest(error=error), patch.object(runner, "drain_pool", side_effect=drain):
                calls = []
                with self.assertRaisesRegex(RuntimeError, error) if error else nullcontext():
                    runner.drain_under_launch_lock(swap, 2.5)
                self.assertEqual(calls, [("drain", 2.5)] + (["swap"] if drained else []))
                with lock.open("rb") as other:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_occ_invalid_claim_do_not_dispatch(self):
        runner, guard = _port(CodexRunnerPort), _port(SecurityGuardPort)
        occ = WorktreeOccEngine(worker_turn=runner.run_turn, git_fence=guard.check_git_fence)
        with self.assertRaises(BbxError) as error:
            occ.run_job(self.tmp, lease_id="lease", generation=0)
        self.assertEqual(error.exception.code, "LEASE_MISMATCH")
        runner.run_turn.assert_not_called()
        guard.check_git_fence.assert_not_called()


class PortHandoffTests(RuntimeTestBase):
    def setUp(self):
        super().setUp()
        self.guard = _port(SecurityGuardPort)
        self.ledger = _port(FactLedgerPort)
        self.runner = _port(CodexRunnerPort)
        self.occ = _port(WorktreeOccPort)
        with (patch.object(container, "SecurityGuard", autospec=True, return_value=self.guard),
              patch.object(container, "FactLedger", autospec=True, return_value=self.ledger),
              patch.object(container, "CodexRunner", autospec=True, return_value=self.runner) as runner,
              patch.object(container, "WorktreeOccEngine", autospec=True, return_value=self.occ) as occ,
              patch.object(container, "AgyRelay", autospec=True, return_value=_port(LeadPort))):
            self.rt = container.build_runtime(config_dir=self.cfg_dir, log_dir=self.log_dir)
        self.assertIsInstance(self.rt, container.RuntimeContainer)
        self.worker = occ.call_args.kwargs
        self.runner_args = runner.call_args.kwargs

    def test_cutover_delegates_to_runner_port(self):
        swap = create_autospec(lambda: None)
        with patch.object(container, "CodexRunner", return_value=self.runner) as factory:
            container.drain_under_launch_lock(self.cfg_dir, swap)
        factory.assert_called_once_with(config_dir=self.cfg_dir)
        self.runner.drain_under_launch_lock.assert_called_once_with(swap, 15.0)
        swap.assert_not_called()

    def test_worker_dispatch_uses_occ_identity_and_pairs_ledger_events(self):
        self.assertIs(self.runner_args["approval_handler"], self.guard.evaluate_rpc_approval)
        self.assertIs(self.runner_args["sandbox_resolver"], self.guard.resolve_turn_sandbox)
        self.assertIs(self.runner_args["seatbelt_denied_paths"], self.guard.worker_seatbelt_denied_paths)
        self.assertIs(self.worker["git_fence"], self.guard.check_git_fence)
        repo = str(self.tmp)
        req = TurnRequest(repo, repo, "work", role="worker", sandbox="worktree", lease_id="lease",
                          generation=3, budget=BudgetEnvelope(attempt_id="attempt"))
        self.occ.worker_request_id.return_value = "request"
        self.ledger.append_event.side_effect = ["reserved", "finished"]
        turn = self.runner.run_turn.return_value = TurnResult(True, 0, preflight_event_id="reserved")
        events = self.worker["worker_events"]
        self.assertIsInstance(events, WorkerEvents)
        started = monotonic()
        self.assertEqual(events.preflight(repo, "attempt"), "reserved")
        self.assertIs(self.worker["worker_turn"](req), turn)
        self.occ.worker_request_id.assert_called_once_with(req)
        self.runner.run_turn.assert_called_once_with(req, request_id="request")
        self.assertEqual(events.finish(repo, turn, started, "attempt"), "finished")
        reserve, finish = [entry.args[0] for entry in self.ledger.append_event.call_args_list]
        self.assertEqual(reserve, FactEventInput("codex_runner", "turn_preflight", 0, repo=repo, workspace=repo,
                                                provider="codex", correlation_id="attempt",
                                                idempotency_key="attempt:reserve"))
        self.assertEqual((finish.action, finish.correlation_id, finish.idempotency_key, finish.preflight_event_id),
                         ("turn_complete", "attempt", "attempt:finish", "reserved"))
        self.occ.worker_request_id.side_effect = BbxError("lease", "LEASE_MISMATCH")
        with self.assertRaises(BbxError) as error:
            self.worker["worker_turn"](replace(req, generation=2))
        self.assertEqual(error.exception.code, "LEASE_MISMATCH")
        self.runner.run_turn.assert_called_once_with(req, request_id="request")

    def test_recorded_stop_precedes_interrupt_and_preserves_the_binding(self):
        binding = dict(request_id="req", attempt_id="attempt", lease_id="lease", generation=3,
                       pool_instance_id="pool", thread_id="thread", turn_id="turn")
        proof = StopConfirmation(True, "stopped", "pool", "thread", "turn")
        self.runner.recorded_stop.return_value = proof
        self.assertIs(self.rt.confirm_stopped(binding), proof)
        self.runner.recorded_stop.assert_called_once_with("req", "attempt", "lease", 3, "pool", "thread", "turn")
        self.runner.interrupt_turn.assert_not_called()
        self.runner.recorded_stop.return_value = StopConfirmation(False)
        denied = self.runner.interrupt_turn.return_value = StopConfirmation(False, "binding_mismatch")
        self.assertIs(self.rt.confirm_stopped(binding), denied)
        self.runner.interrupt_turn.assert_called_once_with(**binding)
        self.runner.read_pool_live_status.assert_not_called()

    def test_unbound_stop_requires_one_matching_live_generation(self):
        binding = dict(request_id="req", attempt_id="attempt", lease_id="lease", generation=3)
        live = dict(lease_id="lease", generation=3, pool_instance_id="pool", session_id="thread", turn_id="turn")
        self.runner.recorded_stop.return_value = StopConfirmation(False)
        self.runner.read_pool_live_status.return_value = PoolLiveSnapshot(True, active_turns=2, live_turns=(live, live))
        self.assertFalse(self.rt.confirm_stopped(binding).confirmed)
        self.runner.read_pool_live_status.return_value = PoolLiveSnapshot(True, active_turns=1, live_turns=(live,))
        self.assertFalse(self.rt.confirm_stopped({**binding, "generation": 2}).confirmed)
        self.assertFalse(self.rt.confirm_stopped({**binding, "thread_id": "other"}).confirmed)
        self.runner.interrupt_turn.assert_not_called()
        proof = self.runner.interrupt_turn.return_value = StopConfirmation(True)
        self.assertIs(self.rt.confirm_stopped(binding), proof)
        self.runner.recorded_stop.assert_called_with("req", "attempt", "lease", 3, None, None, None)
        self.runner.interrupt_turn.assert_called_once_with(**binding, pool_instance_id="pool",
                                                          thread_id="thread", turn_id="turn")

    def test_job_host_claims_only_the_requested_generation(self):
        self.occ.run_job.side_effect = [{"ok": True}, BbxError("lease", "LEASE_MISMATCH", "private", exit_code=3)]
        with (patch.object(bbx_job_host, "build_runtime", return_value=self.rt),
              redirect_stderr(StringIO()) as stderr):
            self.assertEqual(bbx_job_host.main([str(self.tmp), "lease", "3"]), 0)
            self.assertEqual(bbx_job_host.main([str(self.tmp), "lease", "2"]), 3)
        self.assertEqual(self.occ.method_calls, [call.run_job(self.tmp, lease_id="lease", generation=n)
                                                for n in (3, 2)])
        self.assertEqual(json.loads(stderr.getvalue()), {"code": "LEASE_MISMATCH", "lease_id": "lease"})

    def review_snapshot(self):
        self.assertIsInstance(self.rt.review, ReviewEngine)
        plan = self.tmp / "plan.md"
        self.plan_content = b"Deliver a.py"
        plan.write_bytes(self.plan_content)
        contract = BranchContract(plan=str(plan), goal="Implement the feature", gate="make check")
        snapshot = BranchReviewSnapshot(
            "feat/tree", "refs/heads/feat/tree", self.tmp / "child", self.tmp / "cow", "instance", 2,
            contract, "a" * 40, "b" * 40, "1 file changed", None, False, changed_files=("a.py",),
        )
        self.guard.validate_bbx_paths.return_value = None
        self.guard.validate_verify_command.return_value = None
        self.occ.open_branch_review.return_value = nullcontext(snapshot)
        return snapshot

    def test_failed_gate_returns_through_review_port_without_turn_or_archive(self):
        snapshot = self.review_snapshot()
        self.occ.verify_checkout.return_value = VerifyResult(False, 7, snapshot.contract.gate, "", "VERIFY_NONZERO_EXIT", False)
        review = _port(ReviewPort)
        review.run_review.side_effect = self.rt.review.run_review
        receipt = self._local_bbx(replace(self.rt, review=review), "review", str(self.tmp),
                                  "--branch", snapshot.branch, expected_code=7)
        policy = resolve_role_turn_policy("review")
        review.run_review.assert_called_once_with(
            ReviewRequest(self.tmp, snapshot.branch, model=policy.model, effort=policy.effort),
        )
        self.assertEqual(receipt["reason"], "REVIEW_GATE_FAILED")
        self.runner.run_turn.assert_not_called()
        self.ledger.append_event.assert_called_once()
        event = self.ledger.append_event.call_args.args[0]
        self.assertEqual((event.component, event.action, event.exit_code, event.is_anomaly, event.anomaly_type),
                         ("bbx_cli", "verify_failed", 7, True, "VERIFY_CMD_FAILED"))
        self.assertEqual(event.raw_diag, "REVIEW_GATE_FAILED")
        self.assertEqual(event.metrics, {"instance_id": "instance", "gate_reason": "VERIFY_NONZERO_EXIT"})
        self.occ.commit_branch_review.assert_not_called()

    def test_review_passes_pinned_facts_through_gate_turn_and_archive(self):
        snapshot = self.review_snapshot()
        contract = snapshot.contract
        digest = sha256(self.plan_content).hexdigest()
        self.occ.verify_checkout.return_value = VerifyResult(True, 0, contract.gate, "", "", False)
        report = {"verdict": "PASS", "intent_aligned": True, "problem_summary": "Delivered a.py",
                  "issues": [], "assumptions": ["Uses the default configuration"], "open_items": []}
        self.runner.run_turn.return_value = TurnResult(True, 0, raw_text=json.dumps(report))
        self.ledger.append_event.return_value = "event"
        archive = self.tmp / "archive.json"
        record = BranchReviewRecord(
            1, 2, snapshot.head_sha, snapshot.main_base_sha, snapshot.diff_stat, str(archive), "PASS", True,
            frozen_objective_reviewed=True, plan_sha256=digest, review_mode="trunk_final",
        )
        self.assertTrue(has_frozen_objective_evidence(contract, record, (record,)))
        self.occ.commit_branch_review.return_value = record
        outcome = self.rt.review.run_review(ReviewRequest(self.tmp, snapshot.branch, multi_agent=True))
        self.assertIsInstance(outcome, ReviewOutcome)
        self.occ.open_branch_review.assert_called_once_with(self.tmp, snapshot.branch)
        self.guard.validate_verify_command.assert_called_once_with(contract.gate, str(snapshot.sandbox_cwd))
        self.occ.verify_checkout.assert_called_once_with(snapshot.sandbox_cwd, contract.gate)
        self.runner.run_turn.assert_called_once_with(ANY)
        turn = self.runner.run_turn.call_args.args[0]
        self.assertIsInstance(turn, TurnRequest)
        self.assertEqual((turn.role, turn.sandbox, turn.repo, turn.cwd),
                         ("review", "cow", str(snapshot.child_wt), str(snapshot.sandbox_cwd)))
        envelope = json.loads(turn.prompt)
        self.assertTrue(turn.multi_agent and envelope["multi_agent"])
        self.assertEqual(envelope["objective"]["branch_goal"], contract.goal)
        self.assertEqual(envelope["objective"]["plan"], contract.plan)
        self.assertEqual(envelope["scope"]["diff_range"], f"{snapshot.main_base_sha}...{snapshot.head_sha}")
        self.ledger.append_event.assert_called_once_with(ANY)
        self.assertEqual(self.ledger.append_event.call_args.args[0].action, "turn_complete")
        self.occ.commit_branch_review.assert_called_once_with(
            self.tmp, snapshot, report, out=None, agy_session_dir=None, validate_output=ANY,
            gate_only_refresh=False, frozen_objective_reviewed=True, plan_sha256=digest,
            prior_reviewed_sha=None, review_mode="trunk_final",
        )
        self.occ.commit_branch_review.call_args.kwargs["validate_output"](archive, True)
        self.guard.validate_bbx_paths.assert_called_with("review", {"out": str(archive)}, ANY,
                                                         child_wt=snapshot.child_wt, review_archive=True)
        receipt = outcome.receipt
        self.assertEqual((outcome.exit_code, receipt["verdict"], receipt["reviewed_sha"], receipt["out"]),
                         (0, "PASS", snapshot.head_sha, str(archive)))
        self.assertEqual(receipt["preflight_event_id"], "event")
