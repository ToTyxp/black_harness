"""Runner settings, approvals, cancellation, and turn telemetry contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import unittest

from contracts.guard_contract import RpcApprovalDecision
from tests.contracts._codex_runner_test_base import APPROVALS, LiveRunnerTestBase


class RunnerTurnTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_thread_settings_update_overrides_resolved_model_and_tier(self) -> None:
        result = self.runner.run_turn(replace(
            self.request, prompt="Update thread settings", model="initial-model", service_tier="default",
        ))
        self.assertTrue(result.ok, result)
        self.assertEqual(result.metrics["model"], "updated-model")
        self.assertEqual(result.metrics["requested_tier"], "default")
        self.assertEqual(result.metrics["resolved_tier"], "fast")

    def test_multi_agent_toggle_is_forwarded_for_each_sandbox(self) -> None:
        for sandbox, enabled in (("readonly", True), ("readonly", False), ("cow", True), ("cow", False), ("worktree", True)):
            with self.subTest(sandbox=sandbox, enabled=enabled):
                result = self.runner.run_turn(replace(self.request, sandbox=sandbox, multi_agent=enabled))
                self.assertTrue(result.ok, result)
        self.assertEqual([entry["config"]["features"] for entry in self.log("thread/start")],
                         [{"multi_agent": enabled} for enabled in (True, False, True, False, False)])

    def test_command_loop_breaker_counts_distinct_completions_and_resets_on_other_commands(self) -> None:
        result = self.runner.run_turn(replace(self.request, prompt="Command breaker", timeout_sec=2))
        self.assertEqual((result.ok, result.exit_code, result.reason), (False, 1, "turn_loop_breaker"))
        self.assertEqual(result.metrics["step_count"], 12)
        self.assertEqual(result.metrics["last_tool_kind"], "commandExecution")
        self.wait_idle()
        self.assertEqual(len(self.log("turn/interrupt")), 1)

    def test_approval_loop_breaker_resets_on_acceptance(self) -> None:
        seen = []

        def policy(req):
            seen.append(req.method)
            return RpcApprovalDecision(req.method == APPROVALS[1])

        runner = self.make_runner(policy, self.config)
        result = runner.run_turn(replace(self.request, prompt="Approval breaker", timeout_sec=2))
        self.assertEqual((result.ok, result.exit_code, result.reason), (False, 1, "turn_loop_breaker"))
        self.assertEqual(seen, [*APPROVALS, APPROVALS[0], APPROVALS[2]])
        self.assertEqual((result.metrics["approval_green"], result.metrics["approval_red"]), (1, 4))
        self.wait_idle(runner)
        self.assertEqual(len(self.log("turn/interrupt")), 1)

    def test_cancellation_detaches_parent_and_children_while_approval_is_blocked(self) -> None:
        cancelled, ready, release = Event(), Event(), Event()

        def policy(req):
            if req.method == APPROVALS[2]:
                ready.set()
                release.wait(5)
            return RpcApprovalDecision(req.method == APPROVALS[0])

        runner = self.make_runner(policy, self.config)
        self.addCleanup(lambda: self.assertTrue(runner.drain_pool(5)))
        request = replace(self.request, session_id="resume", prompt="Hold children", multi_agent=True,
                          cancel_check=cancelled.is_set)
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(runner.run_turn, request)
            try:
                self.assertTrue(ready.wait(5))
                snapshot, = runner.read_pool_live_status().live_turns
                self.assertEqual(snapshot["session_id"], "resume")
                self.assertEqual(snapshot["step_count"], 3)
                self.assertEqual(snapshot["last_tool_kind"], "webSearch")
                self.assertEqual(snapshot["subagent_spawns"], 3)
                self.assertEqual(snapshot["compaction_count"], 1)
                self.assertEqual((snapshot["approval_green"], snapshot["approval_red"]), (1, 1))
                self.assertEqual(snapshot["effort"], "medium")
                self.assertIsInstance(snapshot["elapsed_sec"], float)
                self.assertGreater(snapshot["elapsed_sec"], 0.0)
                cancelled.set()
                result = task.result(1)
                self.assertEqual((result.ok, result.exit_code, result.session_id, result.reason),
                                 (False, 130, "resume", "turn_cancelled"))
                self.wait_idle(runner)
                live = runner.read_pool_live_status()
                self.assertEqual((live.running, live.stopping), (True, False))
            finally:
                cancelled.set()
                release.set()
        turn = snapshot["turn_id"]
        self.assertEqual({(entry["threadId"], entry["turnId"]) for entry in self.log("turn/interrupt")}, {
            ("resume", turn), (f"child-{turn}", f"child-turn-{turn}"), (f"other-{turn}", f"other-turn-{turn}"),
        })
        self.assertEqual({entry["threadId"] for entry in self.log("thread/unsubscribe")},
                         {"resume", f"child-{turn}", f"other-{turn}", f"done-{turn}"})
        self.assertEqual(self.log("thread/resume")[0]["config"]["features"], {"multi_agent": True})

    def test_completed_parent_detaches_active_children_and_reports_step_telemetry(self) -> None:
        result = self.runner.run_turn(replace(self.request, prompt="Parent completed", multi_agent=True))
        self.assertTrue(result.ok, result)
        turn = self.log("turn/start")[0]["turnId"]
        self.assertEqual({(entry["threadId"], entry["turnId"]) for entry in self.log("turn/interrupt")}, {
            (f"child-{turn}", f"child-turn-{turn}"), (f"other-{turn}", f"other-turn-{turn}"),
        })
        live = self.runner.read_pool_live_status()
        self.assertEqual((live.running, live.stopping), (True, False))
        expected = {"step_count": 3, "last_tool_kind": "webSearch", "subagent_spawns": 3, "compaction_count": 1,
                    "approval_green": 0, "approval_red": 0, "effort": "medium"}
        self.assertEqual({key: result.metrics[key] for key in expected}, expected)
        self.assertIsInstance(result.metrics["elapsed_sec"], float)
        self.assertGreater(result.metrics["elapsed_sec"], 0.0)


if __name__ == "__main__":
    unittest.main()
