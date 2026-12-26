"""Runner deadlines and retryable app-server interruption contracts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import time
import unittest
from unittest.mock import patch

from boxes.codex_runner._admission import budget_deadline_expired
from boxes.codex_runner.daemon import Pool
from boxes.codex_runner.turn import Turn
from contracts.policies.model_policy import EffortTurnTimeout, get_pool_policy
from contracts.ports.guard_contract import RpcApprovalDecision
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase


class RunnerDeadlineTests(LiveRunnerTestBase):
    def test_partial_output_and_effort_deadlines(self):
        with (patch("boxes.codex_runner.turn.resolve_turn_timeouts", return_value=EffortTurnTimeout(.2, .6)) as limits,
              patch("boxes.codex_runner.turn.IDLE_TIMEOUT_SEC", 1),
              patch("boxes.codex_runner.turn.OVERTIME_IDLE_TIMEOUT_SEC", .4)):
            for prompt, minimum, maximum in (("Idle turn", .2, .35), ("Partial", .4, .7)):
                result = self.runner.run_turn(replace(self.request, prompt=prompt, effort="high", timeout_sec=None))
                self.assertEqual((result.exit_code, result.reason), (124, "turn_timeout"))
                self.assertGreaterEqual(result.metrics["elapsed_sec"], minimum)
                self.assertLess(result.metrics["elapsed_sec"], maximum)
            limits.assert_called_with("exec", "high")
            self.assertEqual(result.raw_text, "你好!")
            self.assertEqual(result.metrics["partial_output_bytes"], 7)
            self.assertGreaterEqual(result.metrics["idle_for_sec"], .39)

    def test_workspace_progress_extends_only_to_hard_limit(self):
        async def edit_then_stall(turn):
            (self.cwd / "edited").write_text("progress")
            await asyncio.Event().wait()

        with (patch.object(Turn, "_run_with_tiers", edit_then_stall),
              patch("boxes.codex_runner.turn.resolve_turn_timeouts", return_value=EffortTurnTimeout(.1, .3)),
              patch("boxes.codex_runner.turn.IDLE_TIMEOUT_SEC", 1),
              patch("boxes.codex_runner.turn.OVERTIME_IDLE_TIMEOUT_SEC", .5)):
            result = self.runner.run_turn(replace(self.request, sandbox="cow"))
        self.assertEqual(result.exit_code, 124)
        self.assertGreaterEqual(result.metrics["elapsed_sec"], .29)
        self.assertLess(result.metrics["elapsed_sec"], .5)

    def test_idle_does_not_override_explicit_timeout(self):
        with patch("boxes.codex_runner.turn.IDLE_TIMEOUT_SEC", .15):
            idle = self.runner.run_turn(replace(self.request, prompt="Idle turn"))
            self.assertEqual(idle.exit_code, 124)
            self.assertLess(idle.metrics["elapsed_sec"], .3)
            fixed = self.runner.run_turn(replace(self.request, prompt="Idle turn", timeout_sec=.3))
            self.assertGreaterEqual(fixed.metrics["elapsed_sec"], .29)

    def test_deadline_boundary_and_invalid_values(self):
        self.assertFalse(budget_deadline_expired(None))
        self.assertFalse(budget_deadline_expired(BudgetEnvelope()))
        self.assertFalse(budget_deadline_expired(BudgetEnvelope(deadline_ts=2), now=1))
        for value in (1, False, "2", float("nan"), float("inf")):
            self.assertTrue(budget_deadline_expired(BudgetEnvelope(deadline_ts=value), now=1))

    def test_queued_expiry_skips_stalled_open_and_releases_write_slot(self):
        limits = replace(get_pool_policy(), max_active_write_turns=1)
        self.enterContext(patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits))
        queued = [Event(), Event()]
        admit = Pool._admit_waiters

        def notify(pool):
            admit(pool)
            if pool._waiting:
                queued[len(pool._waiting) - 1].set()

        self.enterContext(patch.object(Pool, "_admit_waiters", notify))
        write = replace(self.request, sandbox="worktree", role="worker")
        first = replace(write, prompt="Idle turn", lease_id="first", generation=1, timeout_sec=6)
        stalled = self.path / "stall-open"
        stalled.mkdir()
        identity = AttemptIdentity("queued", "one", "second", 1)
        with ThreadPoolExecutor(max_workers=3) as executor:
            active = executor.submit(self.runner.run_turn, first)
            binding = self.wait_binding("first")
            deadline = time.time() + 60
            second = replace(write, cwd=str(stalled), lease_id="second", generation=1, timeout_sec=3,
                             budget=BudgetEnvelope(attempt_id="one", deadline_ts=deadline))
            expired_root = self.path / "expired-turns"
            with patch.object(self.runner, "turn_tmp_root", expired_root):
                expired = executor.submit(self.runner.run_turn, second, request_id="queued")
                self.assertTrue(queued[0].wait(2))
            successor = executor.submit(self.runner.run_turn, write)
            self.assertTrue(queued[1].wait(2))
            with patch("time.time", return_value=deadline):
                self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
                active.result(2)
                result = expired.result(2)
                self.assertEqual((result.exit_code, result.reason), (64, "budget_rejected"))
                self.assertEqual(result.started_attempt_ids, ())
                self.assertFalse(result.start_unknown or result.can_retry_salvage)
                self.assertFalse(expired_root.exists())
                stop = self.runner.recorded_stop("queued", "one", "second", 1, result.pool_instance_id, None, None)
                self.assertTrue(stop.proves_unstarted(identity))
                self.assertTrue(successor.result(2).ok)
        self.assertNotIn(str(stalled), [entry["cwd"] for entry in self.log("thread/start")])

    def test_resume_deadline_checked_before_and_after_rpc(self):
        deadline = time.time() + 60
        request = replace(self.request, session_id="existing",
                          budget=BudgetEnvelope(attempt_id="one", deadline_ts=deadline))
        pools = []
        execute = Pool._execute_turn

        async def capture(pool, *args):
            pools.append(pool)
            return await execute(pool, *args)

        self.enterContext(patch.object(Pool, "_execute_turn", capture))
        with patch("time.time", return_value=deadline):
            expired = self.runner.run_turn(request)
        self.assertEqual((expired.exit_code, expired.reason), (64, "budget_rejected"))
        self.assertFalse(self.log("thread/resume") or self.log("thread/unsubscribe") or pools[0].app.routes)
        open_thread = Turn.open_thread
        with patch("time.time", return_value=deadline - 1) as clock:
            async def resume(turn, params):
                clock.return_value = deadline
                return await open_thread(turn, params)

            with patch.object(Turn, "open_thread", resume):
                during = self.runner.run_turn(request)
        self.assertEqual((during.exit_code, during.reason), (64, "budget_rejected"))
        self.assertEqual(len(self.log("thread/resume")), 1)
        self.assertFalse(self.log("turn/start") or pools[0].app.routes)

    def test_cancel_receipt_deadline_preserves_confirmed_start_and_reports_pending_cleanup(self) -> None:
        cancelled = Event()
        bindings = []
        request = replace(
            self.request, prompt="Unconfirmed interrupt", sandbox="worktree", role="worker",
            lease_id="job", generation=1, budget=BudgetEnvelope(frozen_model="fixed", attempt_id="one"),
            on_pool_binding=bindings.append, confirm_start=lambda _: cancelled.set(), cancel_check=cancelled.is_set,
        )
        with (patch("boxes.codex_runner.runner._CANCEL_RECEIPT_TIMEOUT_SEC", 0.05),
              patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.5)):
            result = self.runner.run_turn(request)
            self.assertEqual((result.exit_code, result.reason), (130, "turn_cancelled"), result)
            self.assertIn("Stop unconfirmed", result.detail)
            self.assertEqual(result.started_attempt_ids, ("one",))
            self.assertEqual(result.turn_id, bindings[0].turn_id)
            self.assertTrue(result.metrics["turn_tmp_retained"])
            self.assertFalse(result.can_retry_salvage)
            self.assertTrue(self.runner.drain_pool(5))
        self.assertFalse(list((self.path / "turns").iterdir()))

    def test_rpc_handshake_timeout_preserves_late_start_for_detach(self):
        stalled = self.path / "stall-open"
        stalled.mkdir()
        with patch("boxes.codex_runner.turn.APP_RPC_TIMEOUT_SEC", 0.1):
            request = replace(self.request, timeout_sec=3, lease_id="opening", generation=1,
                              budget=BudgetEnvelope(attempt_id="a"))
            result = self.runner.run_turn(replace(request, cwd=str(stalled)), request_id="req")
            self.assertEqual(result.reason, "turn_timeout")
            self.assertLess(result.metrics["elapsed_sec"], 1)
            proof = self.runner.recorded_stop("req", "a", "opening", 1, result.pool_instance_id, None, None)
            self.assertTrue(proof.proves_unstarted(AttemptIdentity("req", "a", "opening", 1)))
            result = self.runner.run_turn(replace(request, prompt="Late start", lease_id="late"), request_id="req")
            self.assertEqual(result.reason, "turn_timeout")
            self.assertEqual(result.started_attempt_ids, ("a",))
            self.assertEqual([row["turnId"] for row in self.log("turn/interrupt")], [result.turn_id])
            self.assertFalse(result.stop_unconfirmed)

    def test_interrupt_waits_for_supervised_detach(self):
        release = asyncio.Event()
        detach = Pool._detach_turn

        async def delayed(pool, turn):
            await release.wait()
            return await detach(pool, turn)

        request = replace(self.request, lease_id="late", generation=1, budget=BudgetEnvelope(attempt_id="a"))
        with (patch.object(Pool, "_detach_turn", delayed),
              patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05),
              ThreadPoolExecutor(1) as executor):
            result = self.runner.run_turn(request, request_id="req")
            self.assertTrue(result.stop_unconfirmed)
            interrupt = executor.submit(self.runner.interrupt_turn, lease_id="late", generation=1,
                                        pool_instance_id=result.pool_instance_id,
                                        thread_id=result.session_id, turn_id=result.turn_id)
            try:
                with self.assertRaises(TimeoutError):
                    interrupt.result(0.1)
            finally:
                self.socket_loop.loop.call_soon_threadsafe(release.set)
            self.assertTrue(interrupt.result(2).confirmed)

    def test_deadline_bounds_open_thread_start_reply_and_event_waits(self) -> None:
        for directory in ("stall-open", "slow-open"):
            (self.path / directory).mkdir()
        cases = (
            (self.path / "stall-open", "Idle turn", 0.15),
            (self.path / "slow-open", "Late start", 0.55),
            (self.cwd, "Unconfirmed start", 0.15),
            (self.cwd, "Idle turn", 0.15),
        )
        for cwd, prompt, timeout in cases:
            with self.subTest(cwd=cwd, prompt=prompt):
                result = self.runner.run_turn(replace(
                    self.request, cwd=str(cwd), prompt=prompt, timeout_sec=timeout, sandbox="worktree", role="worker",
                    budget=BudgetEnvelope(frozen_model="fixed", attempt_id=prompt),
                ))
                self.assertEqual(result.started_attempt_ids, () if cwd.name == "stall-open" else (prompt,))
                self.assertEqual((result.ok, result.exit_code, result.reason), (False, 124, "turn_timeout"))
                self.assertGreaterEqual(result.metrics["elapsed_sec"], timeout)
                self.wait_idle()
                live = self.runner.read_pool_live_status()
                self.assertEqual((live.running, live.stopping), (True, False))
        starts = self.log("turn/start")
        self.assertEqual([entry["input"][0]["text"] for entry in starts], ["Late start", "Unconfirmed start", "Idle turn"])
        self.assertEqual({entry["turnId"] for entry in self.log("turn/interrupt")}, {entry["turnId"] for entry in starts})

    def test_deadline_and_app_server_eof_are_reported_during_a_blocked_approval(self) -> None:
        self.enterContext(patch("boxes.codex_runner.turn.IDLE_TIMEOUT_SEC", .2))
        for prompt, timeout, status, reason in (
            ("Hold approval", None, 124, "turn_timeout"),
            ("Hold approval", 0.25, 124, "turn_timeout"),
            ("Close during approval", 2, 75, "app_server_error"),
        ):
            with self.subTest(prompt=prompt):
                ready, release = Event(), Event()

                def policy(req):
                    ready.set()
                    release.wait(5)
                    return RpcApprovalDecision(True)

                runner = self.make_runner(policy, self.config)
                with ThreadPoolExecutor(max_workers=1) as executor:
                    task = executor.submit(runner.run_turn, replace(self.request, prompt=prompt, timeout_sec=timeout))
                    try:
                        self.assertTrue(ready.wait(5))
                        result = task.result(1)
                        self.assertEqual((result.ok, result.exit_code, result.reason), (False, status, reason))
                        self.assertEqual(result.raw_text, "draft")
                        self.assertEqual(result.metrics["partial_output_bytes"], 5)
                    finally:
                        release.set()
                self.wait_idle(runner)

    def test_late_retry_does_not_use_previous_completion_as_stop_evidence(self) -> None:
        self.use_rejection_fixture()
        result = self.runner.run_turn(replace(
            self.request, prompt="Late retry", lease_id="retry", generation=2, timeout_sec=0.2,
        ))
        first, second = self.log("turn/start")
        self.assertEqual(result.reason, "turn_timeout")
        self.assertEqual(result.turn_id, second["turnId"])
        self.assertEqual([entry["turnId"] for entry in self.log("turn/interrupt")], [result.turn_id])
        binding = dict(pool_instance_id=result.pool_instance_id, lease_id="retry", generation=2,
                       thread_id=result.session_id)
        self.assertFalse(self.runner.confirm_turn_stopped(**binding, turn_id=first["turnId"]).confirmed)
        self.assertTrue(self.runner.confirm_turn_stopped(**binding, turn_id=result.turn_id).confirmed)

    def test_interrupt_ack_without_completion_cannot_confirm_lease(self) -> None:
        request = replace(self.request, prompt="Unconfirmed interrupt", lease_id="job", generation=1, timeout_sec=6)
        with patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.15), ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(self.runner.run_turn, request)
            binding = self.wait_binding("job")
            self.assertFalse(self.runner.interrupt_turn(**binding).confirmed)
            result = task.result(2)
        self.assertTrue(result.stop_unconfirmed)
        self.assertFalse(result.pool_exited or result.can_retry_salvage)
        self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)

    def test_shared_exit_marks_all_leased_turns_unknown_even_after_start_confirmation(self) -> None:
        request = replace(self.request, prompt="Idle turn", lease_id="job", generation=1, timeout_sec=6,
                          sandbox="worktree", role="worker", budget=BudgetEnvelope(frozen_model="fixed", attempt_id="one"))
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(self.runner.run_turn, request)
            binding = self.wait_binding("job")
            closed = self.runner.run_turn(replace(self.request, prompt="Close stream", lease_id="other", generation=1))
            idle = task.result(2)
        self.assertEqual(idle.started_attempt_ids, ("one",))
        for result in (idle, closed):
            self.assertFalse(result.ok)
            self.assertEqual(result.pool_instance_id, binding["pool_instance_id"])
            self.assertTrue(result.turn_id)
            self.assertTrue(result.pool_exited and result.start_unknown)
            self.assertFalse(result.can_retry_salvage)
        self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)

    def test_unexpected_app_server_eof_while_waiting_for_events_is_retryable(self) -> None:
        result = self.runner.run_turn(replace(self.request, prompt="Close stream", timeout_sec=2))
        self.assertEqual((result.ok, result.exit_code, result.reason), (False, 75, "app_server_error"))
        self.assertTrue(result.can_retry_salvage)

    def test_app_server_broken_input_pipe_is_retryable(self) -> None:
        cwd = self.path / "broken-pipe"
        cwd.mkdir()
        result = self.runner.run_turn(replace(self.request, cwd=str(cwd), timeout_sec=2))
        self.assertEqual((result.ok, result.exit_code, result.reason), (False, 75, "app_server_error"))
        self.assertTrue(result.can_retry_salvage)


if __name__ == "__main__":
    unittest.main()
