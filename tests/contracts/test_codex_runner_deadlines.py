"""Runner deadlines and retryable app-server interruption contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import unittest
from unittest.mock import patch

from contracts.ports.guard_contract import RpcApprovalDecision
from contracts.ports.runner_contract import BudgetEnvelope
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase


class RunnerDeadlineTests(LiveRunnerTestBase):
    def test_cancel_receipt_deadline_preserves_confirmed_start_and_reports_pending_cleanup(self) -> None:
        cancelled = Event()
        bindings = []
        request = replace(
            self.request, prompt="Unconfirmed interrupt", sandbox="worktree", role="worker",
            lease_id="job", generation=1, budget=BudgetEnvelope(frozen_model="fixed", attempt_id="one"),
            on_pool_binding=bindings.append, confirm_start=lambda _: cancelled.set(), cancel_check=cancelled.is_set,
        )
        with (patch("boxes.codex_runner.runner._CANCEL_RECEIPT_TIMEOUT_SEC", 0.05),
              patch("boxes.codex_runner.turn.DETACH_TIMEOUT_SEC", 0.5)):
            result = self.runner.run_turn(request)
            self.assertEqual((result.exit_code, result.reason), (130, "turn_cancelled"), result)
            self.assertIn("Stop unconfirmed", result.detail)
            self.assertEqual(result.started_attempt_ids, ("one",))
            self.assertEqual(result.turn_id, bindings[0].turn_id)
            self.assertTrue(result.metrics["turn_tmp_retained"])
            self.assertFalse(result.can_retry_salvage)
            self.assertTrue(self.runner.drain_pool(5))
        self.assertFalse(list((self.path / "turns").iterdir()))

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
        for prompt, timeout, status, reason in (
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
        with patch("boxes.codex_runner.turn.DETACH_TIMEOUT_SEC", 0.15), ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(self.runner.run_turn, request)
            binding = self.wait_binding("job")
            self.assertFalse(self.runner.interrupt_turn(**binding).confirmed)
            result = task.result(2)
        self.assertTrue(result.pool_exited and result.start_unknown)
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
