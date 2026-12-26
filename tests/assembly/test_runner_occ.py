"""Runner preflight, app-server routing, local Unix transport, and pool lifecycle contracts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import signal
import sys
from threading import Event
from unittest.mock import patch

from assembly.container import build_runtime
from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.transport import LineReader, control
from boxes.codex_runner.turn import Turn
from boxes.codex_runner.wire import encode
from boxes.worktree_occ import WorktreeOccEngine, _jj_backend
from boxes.worktree_occ._state import State
from contracts.policies.model_policy import get_pool_policy
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, StopConfirmation, TurnResult
from contracts.ports.worktree_contract import BranchContract
from tests._support.fake_codex_server import FakeCodex
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase, thread_response
from tests.contracts._occ_test_base import OccTestBase, command
from vocab import BbxError


class SalvageFakeCodex(FakeCodex):
    def __init__(self, emit, log_path, interrupt):
        super().__init__(emit)
        self.log_path = Path(log_path)
        self.interrupt_behavior = interrupt

    def model_list(self, method, request_id, params):
        self.reply(request_id, {"data": []})

    def open_thread(self, method, request_id, params):
        self.thread_method = method
        self.cwd = Path(params["cwd"])
        self.reply(request_id, thread_response(params, "worker-session"))

    def write_tail_draft(self):
        # Only detach produces these edits. OCC must wait for them before inspecting the draft.
        (self.cwd / "src/worker.txt").write_text("saved during detach\n", encoding="utf-8")
        (self.cwd / "src/scratch.txt").touch()

    def stop_after_draft(self, _signal, _frame):
        self.write_tail_draft()
        sys.exit(0)

    def start_turn(self, method, request_id, params):
        prompt = json.loads(params["input"][0]["text"])
        attempt = prompt["round_id"]
        turn = {"id": attempt}
        if attempt == "r1" and self.interrupt_behavior != "ack":
            signal.signal(signal.SIGTERM, self.stop_after_draft)
        with self.log_path.open("a", encoding="utf-8") as log:
            event = {"event": "turn", "pid": os.getpid(), "method": self.thread_method}
            log.write(json.dumps(event) + "\n")
        self.reply(request_id, {"turn": turn})
        if attempt == "r2":
            assert prompt["expected_head_sha"] == prompt["base_sha"]
            (self.cwd / "src/scratch.txt").unlink()
            receipt = {"state": "completed", "summary": "Recovered the draft", "assumptions": [],
                       "deliverables": [{"path": "src/worker.txt", "op": "add", "from_path": None}]}
            turn.update(status="completed", items=[{"type": "agentMessage", "text": json.dumps(receipt)}])
            self.notice("turn/completed", threadId="worker-session", turn=turn)

    def interrupt(self, method, request_id, params):
        if self.interrupt_behavior == "ack":
            self.write_tail_draft()
            self.reply(request_id)
            self.notice("turn/completed", threadId=params["threadId"],
                        turn={"id": params["turnId"], "status": "interrupted"})
        elif self.interrupt_behavior == "reject":
            self.send(id=request_id, error={"code": -32603, "message": "Interrupt rejected"})


class QueuedLeaseTests(LiveRunnerTestBase, OccTestBase):
    def setUp(self):
        super().setUp()
        OccTestBase.setUp(self)
        with patch("assembly.container.CodexRunner", return_value=self.runner):
            self.runtime = build_runtime(config_dir=self.config, log_dir=self.root / "logs")
        self.occ = self.runtime.occ
        self.occ.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        # The runner receives an isolated fixture directory. No candidate should ever be exported.
        self.enterContext(patch.object(_jj_backend, "require_version"))
        self.enterContext(patch.object(_jj_backend, "_create_workspace", return_value={}))
        self.enterContext(patch.object(_jj_backend, "inspect_worker_binding", return_value=(self.cwd, self.root)))
        self.ticket, = self.occ.submit(
            self.repo, branch="delivery", request_id="queued",
            slices=[dict(slice_id="worker", scope={"allowed": ["src/**"]}, intent="Edit", verify_cmd="true")],
        ).tickets
        limits = replace(get_pool_policy(), max_active_write_turns=1)
        self.enterContext(patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits))
        self.queued = Event()
        admit = Pool._admit_waiters

        def observe(pool):
            admit(pool)
            if pool._waiting:
                self.queued.set()

        self.enterContext(patch.object(Pool, "_admit_waiters", observe))
        self.executor = self.enterContext(ThreadPoolExecutor(2))
        blocker = replace(self.request, prompt="Idle turn", role="worker", sandbox="worktree",
                          lease_id="blocker", generation=1, timeout_sec=10)
        self.active = self.executor.submit(self.runner.run_turn, blocker)
        self.blocker = self.wait_binding("blocker")
        self.addCleanup(self.release_slot)

    def release_slot(self):
        if not self.active.done():
            self.assertTrue(self.runner.interrupt_turn(**self.blocker).confirmed)
            self.active.result(5)

    def dispatch(self):
        job = self.executor.submit(self.occ.run_job, self.repo, lease_id=self.ticket.lease_id,
                                   generation=self.ticket.generation)
        self.assertTrue(self.queued.wait(5))
        self.assertEqual(self.item()["attempts_used"], 1)
        self.assertEqual(self.runner.read_pool_live_status().active_turns, 1)
        return job

    def item(self):
        return self.repo_state.run(self.ticket.run_id)["slices"]["worker"]

    def abort(self, lease_id=None):
        return self.occ.abort_lease(self.repo, branch="delivery", lease_id=lease_id or self.ticket.lease_id,
                                    confirm_stopped=self.runtime.confirm_stopped)

    def assert_refunded(self):
        self.assertEqual(self.abort()["state"], "ABORTED")
        self.assertFalse(self.occ.open_leases(self.repo, "delivery"))
        item = self.item()
        self.assertEqual(item["attempts_used"], 0)
        self.assertEqual(item["rounds"][-1]["attempt_states"], {self.ticket.attempt_id: "unused"})
        self.assertEqual(len(self.log("thread/start")), 1)
        self.assertEqual(len(self.log("turn/start")), 1)

    def test_abort_queued_lease_prevents_start_when_slot_reopens(self):
        job = self.dispatch()
        self.assertEqual(self.abort()["state"], "ABORTED")
        self.release_slot()
        with self.assertRaises(BbxError) as caught:
            job.result(5)
        self.assertIn(caught.exception.code, ("LEASE_MISMATCH", "ROUND_CONFLICT"))
        self.assert_refunded()

    def test_failed_withdrawal_receipt_never_reopens_the_slot_to_the_cancelled_worker(self):
        job = self.dispatch()
        replacement = Event()
        start = Pool._start_app

        async def observe(pool):
            await start(pool)
            replacement.set()

        with (patch("boxes.codex_runner._stops.write_private", side_effect=OSError("receipt unavailable")),
              patch.object(Pool, "_start_app", observe),
              self.assertLogs(level="ERROR")):
            self.assertEqual(self.abort()["state"], "UNKNOWN")
            self.release_slot()
            with self.assertRaises(BbxError):
                job.result(5)
            self.assertTrue(replacement.wait(5))
            self.assertEqual(self.abort()["state"], "UNKNOWN")
            self.assertEqual(self.item()["attempts_used"], 1)
            self.assertFalse(list((self.config / "turn-stops").glob("*.json")))
        self.assert_refunded()
        receipt, = (self.config / "turn-stops").glob("*.json")
        self.assertEqual(json.loads(receipt.read_bytes())["pool_instance_id"], self.blocker["pool_instance_id"])

    def disconnect(self, error, *, resume=False):
        read = LineReader.read

        def lose_host(stream, timeout=None, cancel_check=None):
            if timeout is None:
                self.assertTrue(self.queued.wait(5))
                raise error
            return read(stream, timeout, cancel_check)

        with patch.object(LineReader, "read", lose_host):
            if resume:
                return self.occ.run_slice(self.repo, self.ticket.run_id, "worker", continue_turn=True, expect_round=1)
            return self.dispatch().result(5)

    def test_interrupted_queued_host_recovers_only_with_durable_evidence(self):
        with self.assertRaises(KeyboardInterrupt):
            self.disconnect(KeyboardInterrupt)
        self.assertEqual(self.item()["lease"]["state"], "UNKNOWN")
        self.release_slot()
        self.assertTrue(self.runner.drain_pool(5))
        receipt, = (self.config / "turn-stops").glob("*.json")
        saved = receipt.read_bytes()
        for field, bad in (("request_id", "wrong"), ("attempt_id", "wrong"), ("lease_id", "wrong"),
                           ("generation", True), ("not_started", 1), ("turn_id", "started")):
            receipt.write_bytes(encode({**json.loads(saved), field: bad}))
            self.assertEqual(self.abort()["state"], "UNKNOWN", field)
            self.assertEqual(self.item()["attempts_used"], 1)
        receipt.write_bytes(saved)
        self.assert_refunded()
        replay = replace(self.request, role="worker", sandbox="worktree", lease_id=self.ticket.lease_id,
                         generation=self.ticket.generation, budget=BudgetEnvelope(attempt_id=self.ticket.attempt_id))
        self.assertEqual(self.runner.run_turn(replay, request_id=self.ticket.request_id).reason, "lease_busy")
        self.assertEqual(len(self.log("thread/start")), 1)

    def test_transport_loss_refunds_unknown_reservation_only_for_matching_proof(self):
        result = self.disconnect(ConnectionError)
        self.assertEqual(result["attempt_states"], {self.ticket.attempt_id: "unknown"})
        self.release_slot()
        self.assertTrue(self.runner.drain_pool(5))
        proof = self.runtime.confirm_stopped(self.item()["lease"])
        self.assertTrue(proof.confirmed)
        for wrong in (replace(proof, unstarted=None), replace(proof, thread_id="thread"),
                      replace(proof, unstarted=replace(proof.unstarted, attempt_id="different"))):
            parked = self.occ.abort_lease(self.repo, branch="delivery", lease_id=self.ticket.lease_id,
                                          confirm_stopped=lambda _: wrong)
            self.assertEqual(parked["state"], "UNKNOWN")
            self.assertEqual(self.item()["attempts_used"], 1)
        self.assert_refunded()

    def _finish_first_round(self):
        previous = TurnResult(False, 1, session_id="prior", started_attempt_ids=(self.ticket.attempt_id,))
        with patch.object(self.runner, "run_turn", return_value=previous):
            self.occ.run_job(self.repo, lease_id=self.ticket.lease_id, generation=self.ticket.generation)

    def test_stop_without_withdrawal_receipt_refunds_only_queued_resume_after_host_exit(self):
        self._finish_first_round()
        job = self.executor.submit(self.occ.run_slice, self.repo, self.ticket.run_id, "worker",
                                   continue_turn=True, expect_round=1)
        self.assertTrue(self.queued.wait(5))
        with (patch("boxes.codex_runner._stops.write_private", side_effect=OSError("receipt unavailable")) as write,
              self.assertLogs(level="ERROR")):
            self.assertTrue(control(self.transport, self.config, "stop")["stopping"])
            job.result(5)
            self.release_slot()
            self.assertTrue(self.runner.drain_pool(5))
            self.assertGreaterEqual(write.call_count, 2)  # Withdrawal and the final flush both fail.
        item = self.item()
        row = item["lease"]
        self.assertEqual(row["state"], "UNKNOWN")
        self.assertEqual((row["pool_instance_id"], row["thread_id"], row["turn_id"]), (None, None, None))
        self.assertEqual(item["rounds"][-1]["turn"]["reason"], "pool_draining")
        self.assertEqual(item["rounds"][-1]["attempt_states"], {row["attempt_id"]: "unknown"})
        self.assertFalse(self.log("thread/resume"))
        self.assertFalse(list((self.config / "turn-stops").glob("*.json")))

        self.assertEqual(self.abort(row["lease_id"])["state"], "UNKNOWN")
        self.assertEqual(self.item()["attempts_used"], 2)
        with patch("boxes.worktree_occ._leases._host_exited", return_value=True):
            self.assertEqual(self.abort(row["lease_id"])["state"], "ABORTED")
        identity = AttemptIdentity(row["request_id"], row["attempt_id"], row["lease_id"], row["generation"])
        self.assertTrue(self.runtime.confirm_stopped(row).proves_unstarted(identity))
        item = self.item()
        self.assertEqual(item["attempts_used"], 1)
        self.assertEqual(item["rounds"][0]["attempt_states"], {self.ticket.attempt_id: "started"})
        self.assertEqual(item["rounds"][1]["attempt_states"], {row["attempt_id"]: "unused"})

    def test_lost_queued_resume_refunds_only_the_new_reservation(self):
        self._finish_first_round()
        result = self.disconnect(ConnectionError, resume=True)
        self.assertEqual(result["session_id"], "prior")
        self.assertEqual(self.item()["attempts_used"], 2)
        self.release_slot()
        self.assertTrue(self.runner.drain_pool(5))
        lease = self.item()["lease"]
        self.assertIsNone(lease["thread_id"])
        self.assertEqual(self.abort(lease["lease_id"])["state"], "ABORTED")
        self.assertEqual(self.item()["attempts_used"], 1)
        self.assertFalse(self.log("thread/resume"))


class RunnerTimeoutSalvageTests(LiveRunnerTestBase, OccTestBase):
    def setUp(self) -> None:
        super().setUp()
        OccTestBase.setUp(self)

    def test_retry_disconnect_requires_both_receipts_and_refunds_only_tail(self):
        self.use_rejection_fixture()
        with patch("assembly.container.CodexRunner", return_value=self.runner):
            runtime = build_runtime(config_dir=self.config, log_dir=self.root / "logs")

        def worker(request):
            def disconnect(previous):
                request.reserve_attempt(previous)
                raise KeyboardInterrupt

            return self.runner.run_turn(replace(request, prompt="Fail completed ultrafast",
                                                reserve_attempt=disconnect), request_id="retry")

        engine = WorktreeOccEngine(worker)
        engine.branch_configure(self.repo, "delivery", BranchContract(goal="Delivery"))
        ticket, = engine.submit(self.repo, branch="delivery", request_id="retry", max_attempts=2,
                                slices=[dict(slice_id="worker", scope={"allowed": ["src/**"]},
                                             intent="Edit", verify_cmd="true")]).tickets
        with self.assertRaises(KeyboardInterrupt):
            engine.run_job(self.repo, lease_id=ticket.lease_id, generation=ticket.generation)
        self.wait_idle()
        first = ticket.attempt_id
        abort = dict(branch="delivery", lease_id=ticket.lease_id)

        def missing_first(binding):
            if binding["attempt_id"] == first:
                return StopConfirmation(False, "binding_unknown")
            return runtime.confirm_stopped(binding)

        self.assertFalse(engine.abort_lease(self.repo, **abort, confirm_stopped=missing_first)["ok"])
        self.assertEqual(self.repo_state.run(ticket.run_id)["slices"]["worker"]["attempts_used"], 2)
        result = engine.abort_lease(self.repo, **abort, confirm_stopped=runtime.confirm_stopped)
        self.assertEqual(result["state"], "ABORTED")
        item = self.repo_state.run(ticket.run_id)["slices"]["worker"]
        self.assertEqual(item["attempts_used"], 1)
        self.assertEqual(item["rounds"][-1]["attempt_states"], {first: "started", first + ":2": "unused"})

    def test_host_lost_after_start_can_abort_after_pool_detach(self) -> None:
        self.check_detached_stop("host_lost")

    def test_abort_before_binding_can_recheck_after_pool_detach(self) -> None:
        self.check_detached_stop("early_abort")

    def test_failed_binding_write_recovers_stop_identity_after_pool_detach(self) -> None:
        self.check_detached_stop("write_failed")

    def check_detached_stop(self, mode):
        self.write_fake_binary(SalvageFakeCodex, str(self.log_path), "ack")
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.path)}))

        def worker(request):
            def crash(attempt_id):
                request.confirm_start(attempt_id)
                raise KeyboardInterrupt

            def bind(binding):
                if mode == "early_abort":
                    parked = engine.abort_lease(self.repo, branch="delivery", lease_id=binding.lease_id)
                    self.assertEqual((parked["state"], parked["turn_id"]), ("UNKNOWN", None))
                    request.on_pool_binding(binding)
                else:
                    with patch.object(State, "save_run", side_effect=OSError("binding write failed")):
                        request.on_pool_binding(binding)

            if mode == "host_lost":
                return self.runner.run_turn(replace(request, confirm_start=crash))
            return self.runner.run_turn(replace(request, on_pool_binding=bind))

        engine = WorktreeOccEngine(worker)
        self.init(engine, "worker")
        if mode == "write_failed":
            result = engine.run_slice(self.repo, "batch", "worker")
            self.assertEqual(result["turn"]["reason"], "pool_unavailable")
            self.assertEqual(result["attempt_state"], "consumed")
        elif mode == "early_abort":
            with self.assertRaises(BbxError) as caught:
                engine.run_slice(self.repo, "batch", "worker")
            self.assertEqual(caught.exception.code, "LEASE_MISMATCH")
        else:
            with self.assertRaises(KeyboardInterrupt):
                engine.run_slice(self.repo, "batch", "worker")
        self.wait_idle()
        self.assertFalse(self.runner.read_pool_live_status().live_turns)
        lease, = engine.open_leases(self.repo, "delivery")
        self.assertEqual((lease.state, lease.thread_id, lease.turn_id), ("UNKNOWN", "worker-session", "r1"))
        self.assertTrue(lease.pool_instance_id)

        def verify(binding):
            return self.runner.interrupt_turn(**{key: binding[key] for key in (
                "pool_instance_id", "thread_id", "turn_id", "lease_id", "generation")})

        result = engine.abort_lease(self.repo, branch="delivery", lease_id=lease.lease_id, confirm_stopped=verify)
        self.assertEqual(result["state"], "ABORTED", result)

    def test_acknowledged_interrupt_allows_immediate_continuation_on_same_app_server(self) -> None:
        self.check_timeout_salvage("ack")

    def test_rejected_interrupt_waits_for_app_server_exit(self) -> None:
        self.check_timeout_salvage("reject")

    def test_interrupt_timeout_waits_for_app_server_exit(self) -> None:
        self.check_timeout_salvage("timeout")

    def check_timeout_salvage(self, interrupt: str) -> None:
        self.write_fake_binary(SalvageFakeCodex, str(self.log_path), interrupt)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.path)}))
        if interrupt == "timeout":
            self.enterContext(patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.25))

        events = Turn.events

        async def expire_first_turn(turn, deadline):
            # The app-server has acknowledged r1 and installed its SIGTERM handler.
            if turn.turn_id == "r1":
                snapshot = turn.snapshot()
                self.assertEqual((snapshot["instance_id"], snapshot["run_id"]), (run["instance_id"], "batch"))
                async with asyncio.timeout(0):
                    return await events(turn, deadline)
            return await events(turn, deadline)

        def worker(request):
            return self.runner.run_turn(replace(request, timeout_sec=15))

        engine = WorktreeOccEngine(worker)
        run = self.init(engine, "worker")
        with patch.object(Turn, "events", expire_first_turn):
            first = engine.run_slice(self.repo, "batch", "worker", auto_stage=True)
        self.assertEqual(first["turn"]["reason"], "turn_timeout", first)
        self.assertFalse(first["staged"])
        self.assertEqual(first["head_sha"], self.base, first)
        self.assertNotIn("pinned_oid", first)
        pid = self.log("turn")[0]["pid"]
        binding = dict(pool_instance_id=first["turn"]["pool_instance_id"], thread_id="worker-session",
                       turn_id="r1", lease_id=first["lease_id"], generation=first["generation"])
        if interrupt == "ack":
            self.assertTrue(self.runner.confirm_turn_stopped(**binding).confirmed)
            self.assertEqual(first["reason"], "turn_timeout", first)
            self.assertTrue(first["fence_ok"], first)
            self.assertEqual(first["dirty_paths"], ["src/scratch.txt", "src/worker.txt"])
        else:
            self.assertEqual(first["reason"], "RESULT_UNKNOWN")
            self.assertFalse(first["fence_ok"])
            self.assertNotIn("dirty_paths", first)
            lease, = engine.open_leases(self.repo, "delivery")
            self.assertEqual((lease.lease_id, lease.state), (binding["lease_id"], "UNKNOWN"))
            with self.assertRaises(BbxError) as caught:
                engine.run_slice(self.repo, "batch", "worker", continue_turn=True, expect_round=1)
            self.assertEqual(caught.exception.code, "LEASE_REQUIRED")
            abort = dict(branch="delivery", lease_id=lease.lease_id)
            proof = self.runner.confirm_turn_stopped(**binding)
            self.assertFalse(proof.confirmed)
            self.assertFalse(engine.abort_lease(self.repo, **abort, confirm_stopped=lambda _: proof)["ok"])

            self.assertTrue(first["turn"]["stop_unconfirmed"])
            self.assertFalse(first["turn"]["pool_exited"])
            os.kill(pid, 0)
            self.assertTrue(self.runner.drain_pool(10))

            def verify_exit(current):
                self.assertEqual({key: current[key] for key in binding}, binding)
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
                return StopConfirmation(True, "exited", lease.pool_instance_id, lease.thread_id, lease.turn_id)

            self.assertEqual(engine.abort_lease(self.repo, **abort, confirm_stopped=verify_exit)["state"], "ABORTED")

        resumed = engine.run_slice(self.repo, "batch", "worker", continue_turn=True, expect_round=1, auto_stage=True)
        self.assertTrue(resumed["staged"], resumed)
        oid = resumed["staged_oid"]
        self.assertEqual(command(self.repo, "rev-parse", f"{oid}^").stdout.strip(), self.base)
        self.assertEqual(resumed["touched_paths"], ["src/worker.txt"])
        self.assertEqual(command(self.repo, "show", f"{oid}:src/worker.txt").stdout, "saved during detach\n")
        initial, continuation = self.log("turn")
        self.assertEqual((initial["method"], continuation["method"]), ("thread/start", "thread/resume"))
        self.assertEqual(initial["pid"] == continuation["pid"], interrupt == "ack")
