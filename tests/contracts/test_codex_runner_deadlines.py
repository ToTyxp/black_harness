"""Runner deadlines and retryable app-server interruption contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import unittest

from contracts.guard_contract import RpcApprovalDecision
from contracts.runner_contract import BudgetEnvelope
from tests.contracts._codex_runner_test_base import LiveRunnerTestBase


class RunnerDeadlineTests(LiveRunnerTestBase):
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
