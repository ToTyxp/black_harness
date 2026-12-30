"""Exercise runtime handoffs with doubles restricted to the public Port signatures."""

from contextlib import nullcontext, redirect_stderr
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest import TestCase
from unittest.mock import ANY, call, create_autospec, patch

from assembly import bbx_job_host, container
from contracts.cli.receipt_contract import compact_submit_result
from contracts.ports.guard_contract import SecurityGuardPort
from contracts.ports.lead_contract import LeadPort
from contracts.ports.ledger_contract import FactEventInput, FactLedgerPort
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.policies.review_policy import get_gate_execution_policy
from contracts.ports.review_contract import ReviewOutcome, ReviewPort, ReviewRequest, has_frozen_objective_evidence
from contracts.ports.runner_contract import (
    AttemptIdentity, BudgetEnvelope, CodexRunnerPort, PoolLiveSnapshot, StopConfirmation, TurnRequest, TurnResult,
    runner_authority_for,
)
from contracts.ports.worktree_contract import (
    BranchContract, BranchReviewRecord, BranchReviewSnapshot, VerifyResult,
    MergeReceipt,
    CowHandle, LeaseTicket, SubmitResult, TicketBinding, WorkerEvents, WorktreeOccPort,
)
from scripts.checks import check_handoff_contracts
from tests._support.runtime import RuntimeTestBase
from vocab import BbxError


class PortScanTests(TestCase):
    def scan(self, contract, engine, *, helper='', caller=''):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            for file, source in (
                ('contracts/ports/sample_contract.py', contract),
                ('boxes/sample/engine.py', engine),
                ('boxes/sample/helpers.py', helper),
                ('assembly/caller.py', caller),
            ):
                if source:
                    path = root / file
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(source, encoding='utf-8')
            return check_handoff_contracts.scan_repository(root)

    def test_async_static_export_preserves_unbound_signature(self):
        contract = 'class SamplePort(Protocol):\n    async def read(self, key, *, limit=1): ...\n'
        facade = 'class SampleEngine:\n    read = staticmethod(fetch)\n'
        function = 'async def fetch(key, *, limit=1):\n    return key\n'
        for local in (False, True):
            with self.subTest(local=local):
                def scan(source):
                    if local:
                        return self.scan(contract, source + facade)
                    return self.scan(contract, 'from .helpers import fetch\n' + facade, helper=source)

                self.assertEqual(scan(function), [])
                issue, = scan(function.replace('limit=1', 'limit'))
                path = 'boxes/sample/engine.py' if local else 'boxes/sample/helpers.py'
                self.assertEqual((issue.file, issue.line), (path, 1))
                self.assertIn('incompatible with SamplePort.read', issue.invariant)

    def test_implementation_projection_rechecks_original_source(self):
        contract = 'class SamplePort(Protocol):\n    def read(self, key): ...\n'
        engine = ('from .helpers import normalize\n'
                  'class SampleEngine:\n'
                  '    def read(self, key):\n'
                  '        value = normalize(key)\n'
                  '# The comment does not end the method.\n'
                  '        return value\n')
        self.assertEqual(self.scan(contract, engine), [])
        issue, = self.scan(contract, engine.replace('self, key', 'self, other'))
        self.assertEqual((issue.file, issue.line), ('boxes/sample/engine.py', 3))
        self.assertIn('incompatible with SamplePort.read', issue.invariant)
        issues = self.scan(contract, engine.replace('return value', 'return )'))
        self.assertEqual([(i.file, i.line) for i in issues if 'cannot scan source' in i.invariant],
                         [('boxes/sample/engine.py', 6)])

    def test_static_export_projection_rechecks_original_source(self):
        contract = 'class SamplePort(Protocol):\n    def read(self, key): ...\n'
        engine = 'from .helpers import fetch\nclass SampleEngine:\n    read = staticmethod(fetch)\n'
        helper = ('def normalize(key):\n    value = key\n# Still inside normalize.\n    return value\n'
                  'def fetch(key): return normalize(key)\n')
        self.assertEqual(self.scan(contract, engine, helper=helper), [])
        issue, = self.scan(contract, engine, helper=helper.replace('fetch(key)', 'fetch()'))
        self.assertEqual((issue.file, issue.line), ('boxes/sample/helpers.py', 5))
        self.assertIn('incompatible with SamplePort.read', issue.invariant)

    _PORTS = ('@dataclass(frozen=True)\nclass Receipt:\n    ok: bool\n'
              'class ReaderPort(Protocol):\n'
              '    def read(self, key) -> Receipt: ...\n'
              '    def flush(self): ...\n'
              'class WriterPort(Protocol):\n'
              '    def write(self, *, value): ...\n'
              '    def flush(self): ...\n')

    def test_concrete_receiver_checks_each_declaring_port(self):
        caller = ('from boxes.sample.engine import Combined as Client\n'
                  'class RuntimeContainer:\n    service: Client\n'
                  'def run(rt, reader: ReaderPort):\n'
                  '    fetch = rt.service.read\n'
                  '    result = fetch("key")\n'
                  '    Client().write(value=result)\n'
                  '    rt.service.flush()\n')
        invalid = ('    fetch()\n'
                   '    Client().write(1)\n'
                   '    rt.service.other()\n'
                   '    result.get("ok")\n'
                   '    reader.write(value=result)\n'
                   '    rt.service.flush(1)\n')
        for bases in ('ReaderPort, WriterPort', 'WriterPort, ReaderPort'):
            with self.subTest(bases=bases):
                engine = (f'class Combined({bases}):\n'
                          '    def read(self, key): pass\n'
                          '    def write(self, *, value): pass\n'
                          '    def flush(self): pass\n')
                self.assertEqual(self.scan(self._PORTS, engine, caller=caller), [])
                issues = self.scan(self._PORTS, engine, caller=caller + invalid)
                self.assertEqual([(i.file, i.line) for i in issues],
                                 [('assembly/caller.py', line) for line in range(9, 15)])
                for issue, message in zip(issues, ('ReaderPort.read', 'WriterPort.write', 'undeclared method',
                                                   'typed receipt Receipt', 'ReaderPort.write', 'ReaderPort.flush')):
                    self.assertIn(message, issue.invariant)
                self.assertIn('WriterPort.flush', issues[-1].invariant)

    def test_multi_port_implementation_checks_missing_and_incompatible_methods(self):
        engine = ('class Combined(ReaderPort, WriterPort):\n'
                  '    def read(self): pass\n'
                  '    def flush(self): pass\n')
        missing, incompatible = self.scan(self._PORTS, engine)
        self.assertIn('missing WriterPort.write', missing.invariant)
        self.assertIn('incompatible with ReaderPort.read', incompatible.invariant)

    def test_conflicting_public_signatures_are_visible_even_with_variadic_implementation(self):
        contract = ('class ReaderPort(Protocol):\n    def open(self, key): ...\n'
                    'class WriterPort(Protocol):\n    def open(self, *, value): ...\n')
        engine = 'class Combined(WriterPort, ReaderPort):\n    def open(self, *args, **kwargs): pass\n'
        issue, = self.scan(contract, engine)
        self.assertEqual((issue.file, issue.line), ('boxes/sample/engine.py', 1))
        self.assertIn('conflicting Port signatures', issue.invariant)
        self.assertIn('ReaderPort.open(key)', issue.invariant)
        self.assertIn('WriterPort.open(*, value)', issue.invariant)


def _port(port):
    return create_autospec(port, instance=True, spec_set=True)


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

    def test_lead_writer_covers_binding_and_unwinds_on_failure(self):
        self.guard.validate_bbx_paths.return_value = None
        for bound in (False, True):
            with self.subTest(bound=bound), patch("assembly.bbx_cli.occ_writer") as writer:
                def dispatch(repo, snapshot, tier, *, conversation, action, on_bound):
                    writer.return_value.__enter__.assert_called_once()
                    writer.return_value.__exit__.assert_not_called()
                    if bound:
                        on_bound()
                        writer.return_value.__exit__.assert_called_once()
                    raise BbxError("lead", "AGY_FAILED")

                self.rt.relay.dispatch.side_effect = dispatch
                result = self._local_bbx(self.rt, "lead", str(self.tmp), "--branch", "feat/topic",
                                         "--tier", "flash", expected_code=1)
                self.assertEqual(result["code"], "AGY_FAILED")
                writer.return_value.__exit__.assert_called_once()

    def test_gc_handoffs_and_dry_run_writer_exclusion(self):
        self.assertIs(self.worker["active_cow_paths"], self.runner.active_cow_paths)
        removed = self.tmp / "removed"
        self.occ.gc.return_value = {"refs": [], "sealed_instances": ["sealed"],
                                    "historical_worktrees": [str(removed)]}
        self.runner.gc.return_value = {"turn_tmp": []}
        self.rt.relay.gc.return_value = {"bindings": []}
        linked = self.tmp / "linked"
        linked.mkdir()
        entry = self.tmp / ".git/worktrees/linked"
        entry.mkdir(parents=True)
        (entry / "commondir").write_text("../..\n")
        (entry / "gitdir").write_text(str(linked / ".git"))
        (linked / ".git").write_text(f"gitdir: {entry}\n")
        primary = sha256(f"{self.tmp}\0sealed".encode()).hexdigest()
        with patch("assembly.bbx_cli.occ_writer") as writer:
            result = self._local_bbx(self.rt, "gc", str(self.tmp))
            writer.assert_not_called()
            self.assertEqual(result, {"ok": True, "refs": [], "sealed_instances": ["sealed"],
                                      "historical_worktrees": [str(removed)], "runner": {"turn_tmp": []},
                                      "relay": {"bindings": []}})
            self._local_bbx(self.rt, "gc", str(linked), "--apply")
            writer.assert_called_once_with(self.cfg_dir)
        self.assertEqual(self.occ.gc.call_args_list, [call(self.tmp, apply=False), call(linked, apply=True)])
        self.assertEqual(self.runner.gc.call_args_list, [call(apply=a) for a in (False, True)])
        self.assertEqual(self.rt.relay.gc.call_args_list,
                         [call(apply=a, sealed_keys=(primary,), primary_keys=(primary,)) for a in (False, True)])

    def test_merge_cleanup_scopes_collection_and_preserves_success_on_failure(self):
        receipt = MergeReceipt("feat/x", "parent", "a", "b", "b", (), {}, "main", "record")
        self.occ.merge_main.return_value = receipt
        self.occ.gc.side_effect = OSError("busy")
        self.assertIs(self.rt.merge_main(self.tmp, "feat/x", "b", cleanup=True, confirm=bool), receipt)
        self.occ.gc.assert_called_once_with(self.tmp, apply=True, instance_ids=("parent",))
        self.rt.cleanup_merged_trunk(self.tmp, replace(receipt, instance_id="new"))
        self.occ.gc.assert_called_with(self.tmp, apply=True, instance_ids=("new",))
        self.runner.gc.assert_not_called()
        self.rt.relay.gc.assert_not_called()

    def test_meter_batch_uses_one_ledger_call(self):
        events = [FactEventInput("runtime_hook", "agy_response", 0)]
        self.ledger.append_events.return_value = ("id",)
        self.assertEqual(container.safe_append_events(self.ledger, events), ("id",))
        self.ledger.append_events.assert_called_once_with(events)
        self.ledger.append_event.assert_not_called()

    def test_cutover_delegates_to_runner_port(self):
        swap = create_autospec(lambda: None)
        with patch.object(container, "CodexRunner", return_value=self.runner) as factory:
            container.drain_under_launch_lock(self.cfg_dir, swap)
        factory.assert_called_once_with(config_dir=self.cfg_dir)
        self.runner.drain_under_launch_lock.assert_called_once_with(
            swap, container.DRAIN_TIMEOUT_SEC + 2 * container.PROCESS_SHUTDOWN_TIMEOUT_SEC,
        )
        swap.assert_not_called()

    def test_worker_dispatch_uses_occ_identity_and_pairs_ledger_events(self):
        self.assertIs(self.runner_args["approval_handler"], self.guard.evaluate_rpc_approval)
        self.assertIs(self.runner_args["sandbox_resolver"], self.guard.resolve_turn_sandbox)
        self.assertIs(self.runner_args["seatbelt_denied_paths"], self.guard.worker_seatbelt_denied_paths)
        self.assertIs(self.worker["git_fence"], self.guard.check_git_fence)
        repo = str(self.tmp / "repo")
        req = TurnRequest(str(self.tmp / ".worker-cwd"), repo, "work", role="worker", sandbox="readonly",
                          lease_id="lease", generation=3, budget=BudgetEnvelope(attempt_id="attempt"))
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

    def test_absent_attempt_requires_issuing_authority_and_offline_host_exit(self):
        identity = AttemptIdentity("req", "attempt", "lease", 3)
        binding = dict(request_id="req", attempt_id="attempt", lease_id="lease", generation=3)
        authority = runner_authority_for(self.cfg_dir)
        self.runner.recorded_stop.return_value = StopConfirmation(False)
        self.runner.interrupt_turn.return_value = StopConfirmation(False)
        for stamp in (None, dict(authority, protocol=1), dict(authority, protocol=True),
                      runner_authority_for(self.tmp / "other"), authority):
            with self.subTest(authority=stamp):
                row = dict(binding, runner_authority=stamp)
                self.runner.read_pool_live_status.return_value = PoolLiveSnapshot(True, pool_instance_id="pool")
                self.runner.interrupt_turn.reset_mock()
                self.rt.confirm_stopped(row)
                self.runner.interrupt_turn.assert_called_once_with(
                    **binding, pool_instance_id=None, allow_unstarted_fence=stamp == authority,
                )
                self.runner.read_pool_live_status.return_value = PoolLiveSnapshot(False)
                self.assertFalse(self.rt.confirm_stopped(dict(row, host_exited=False)).confirmed)
                if stamp != authority:
                    self.assertFalse(self.rt.confirm_stopped(dict(row, host_exited=True)).confirmed)
        self.runner.fence_offline_unstarted.assert_not_called()
        proof = StopConfirmation(True, "not_started", "offline", unstarted=identity)
        self.runner.fence_offline_unstarted.return_value = proof
        self.assertIs(self.rt.confirm_stopped(dict(binding, runner_authority=authority, host_exited=True)), proof)
        self.runner.fence_offline_unstarted.assert_called_once_with(identity)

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
        self.occ.run_camp.side_effect = [None, BbxError("lease", "LEASE_MISMATCH", "private", exit_code=3)]
        expected = []
        with (patch.object(bbx_job_host, "build_runtime", return_value=self.rt),
              patch.object(bbx_job_host, "_await_go", return_value=True), redirect_stderr(StringIO()) as stderr):
            for n, code in ((3, 0), (2, 3)):
                binding = TicketBinding("req", "lease", n, "inst", "run", "s", "a")
                ticket = LeaseTicket("lease", "req", "branch", "inst", "run", "s", n, "ACTIVE", "a", binding)
                receipt = SubmitResult("req", "run", (ticket,), False)
                self.assertEqual(bbx_job_host.main([str(self.tmp), json.dumps(compact_submit_result(receipt))]), code)
                expected.append(call.run_camp(self.tmp, receipt))
        self.assertEqual(self.occ.method_calls, expected)
        self.assertEqual(json.loads(stderr.getvalue()), {"code": "LEASE_MISMATCH", "lease_id": "lease"})

    def review_snapshot(self):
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
        self.occ.create_cow_sandbox.return_value = nullcontext(CowHandle(self.tmp / "turn", lambda: None))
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
        self.occ.verify_checkout.assert_called_once_with(
            snapshot.sandbox_cwd, snapshot.contract.gate, gate_policy=get_gate_execution_policy(),
        )
        self.assertEqual(receipt["reason"], "REVIEW_GATE_FAILED")
        self.assertIs(type(receipt["preflight_gate_ms"]), int)
        self.assertGreaterEqual(receipt["preflight_gate_ms"], 0)
        self.assertNotIn("review_llm_ms", receipt)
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
        self.occ.verify_checkout.return_value = VerifyResult(True, 0, contract.gate, "", "", False, queue_wait_ms=83)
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
        self.occ.verify_checkout.assert_called_once_with(
            snapshot.sandbox_cwd, contract.gate, gate_policy=get_gate_execution_policy(),
        )
        self.runner.run_turn.assert_called_once_with(ANY)
        turn = self.runner.run_turn.call_args.args[0]
        self.assertIsInstance(turn, TurnRequest)
        self.assertEqual((turn.role, turn.sandbox, turn.repo, turn.cwd),
                         ("review", "cow", str(snapshot.child_wt), str(self.tmp / "turn")))
        envelope = json.loads(turn.prompt)
        self.assertTrue(turn.multi_agent and envelope["multi_agent"])
        self.assertEqual(envelope["objective"]["branch_goal"], contract.goal)
        self.assertEqual(envelope["objective"]["plan"], contract.plan)
        self.assertEqual(envelope["scope"]["diff_range"], f"{snapshot.main_base_sha}...{snapshot.head_sha}")
        self.ledger.append_event.assert_called_once_with(ANY)
        self.assertEqual(self.ledger.append_event.call_args.args[0].action, "turn_complete")
        receipt = outcome.receipt
        for key in ("preflight_gate_ms", "review_llm_ms"):
            self.assertIs(type(receipt[key]), int)
            self.assertGreaterEqual(receipt[key], 0)
        self.assertEqual(envelope["preflight_checks"]["preflight_gate_ms"], receipt["preflight_gate_ms"])
        self.assertEqual(envelope["preflight_checks"]["gate_verified"]["duration_ms"], receipt["preflight_gate_ms"])
        for checks in (envelope["preflight_checks"], receipt["preflight_checks"]):
            self.assertEqual(checks["gate_verified"]["queue_wait_ms"], 83)
        self.occ.commit_branch_review.assert_called_once_with(
            self.tmp, snapshot, report, out=None, agy_session_dir=None, validate_output=ANY,
            gate_only_refresh=False, frozen_objective_reviewed=True, plan_sha256=digest,
            prior_reviewed_sha=None, review_mode="trunk_final",
            preflight_gate_ms=receipt["preflight_gate_ms"], review_llm_ms=receipt["review_llm_ms"],
        )
        self.occ.commit_branch_review.call_args.kwargs["validate_output"](archive, True)
        self.guard.validate_bbx_paths.assert_called_with("review", {"out": str(archive)}, ANY,
                                                         child_wt=snapshot.child_wt, review_archive=True)
        self.assertEqual((outcome.exit_code, receipt["verdict"], receipt["reviewed_sha"], receipt["out"]),
                         (0, "PASS", snapshot.head_sha, str(archive)))
        self.assertEqual(receipt["preflight_event_id"], "event")
