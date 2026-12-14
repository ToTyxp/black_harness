"""Runner settings, approvals, cancellation, and turn telemetry contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
import json
import unittest
from unittest.mock import Mock

from boxes.codex_runner.runner import _result
from contracts.model_policy import resolve_role_turn_policy
from contracts.runner_contract import BudgetEnvelope, DeliverableItem, WORKER_RECEIPT_SCHEMA
from contracts.guard_contract import RpcApprovalDecision
from tests.contracts._codex_runner_test_base import APPROVALS, LiveRunnerTestBase


class RunnerTurnTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_worker_deliverables(self) -> None:
        req = replace(self.request, sandbox="worktree", role="worker", output_schema=WORKER_RECEIPT_SCHEMA)
        result = self.runner.run_turn(req)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.deliverables, (DeliverableItem("new", "rename", "old"),))

        def receipt(state, **fields):
            raw = json.dumps(dict(state=state, summary="", assumptions=[], **fields))
            return _result(req, {"status": 0, "final": raw})

        self.assertEqual(receipt("completed").reason, "DELIVERABLES_MISSING")
        schema = req.output_schema["properties"]["deliverables"]["items"]
        self.assertEqual(set(schema["required"]), set(schema["properties"]))
        self.assertEqual(schema["properties"]["from_path"]["type"], ["string", "null"])
        for op in ("add", "modify", "delete"):
            for fields in ({}, {"from_path": None}):
                parsed = receipt("completed", deliverables=[{"path": "x", "op": op, **fields}])
                self.assertEqual(parsed.deliverables, (DeliverableItem("x", op),))
        for invalid in ([], None, [{"path": "../x", "op": "add"}], [{"path": "x", "op": "rename"}],
                        [{"path": "x", "op": "rename", "from_path": None}],
                        [{"path": "x", "op": "add", "from_path": "other"}],
                        [{"path": "x", "op": "add", "extra": None}]):
            self.assertEqual(receipt("completed", deliverables=invalid).reason, "receipt_invalid")
        blocked = receipt("blocked", deliverables=[])
        self.assertTrue(blocked.ok)
        self.assertEqual(blocked.deliverables, ())

    def test_budget_blocks_drift_and_overrides_before_start(self) -> None:
        levels = resolve_role_turn_policy("worker").allowed_efforts
        budget = BudgetEnvelope(frozen_model="fixed", max_effort=levels[0], attempt_id="first")
        req = replace(self.request, sandbox="worktree", role="worker", model="fixed", effort=levels[0], budget=budget)
        invalid_requests = [
            replace(req, model="other"),
            replace(req, budget=replace(budget, deadline_ts=1)),
            replace(req, model="drifting-model", budget=replace(budget, frozen_model="drifting-model")),
        ]
        if len(levels) > 1:
            invalid_requests.append(replace(req, effort=levels[1]))
        for invalid in invalid_requests:
            result = self.runner.run_turn(invalid)
            self.assertEqual((result.reason, result.started_attempt_ids), ("budget_rejected", ()), result)
        self.assertFalse(self.log("turn/start"))
        result = self.runner.run_turn(replace(req, prompt="Update thread settings"))
        self.assertEqual((result.reason, result.started_attempt_ids), ("budget_rejected", ("first",)))

    def test_budget_counts_started_turns_only(self) -> None:
        self.use_rejection_fixture()
        for model, prompt, limit, grant, starts, ids in (
            ("refused", "Reject turn start ultrafast", 1, None, 2, ("a",)),
            ("limited", "Fail completed ultrafast", 1, None, 1, ("a",)),
            ("retry", "Fail completed ultrafast", 2, "b", 2, ("a", "b")),
            ("duplicate", "Fail completed ultrafast", 2, "a", 1, ("a",)),
            ("denied", "Fail completed ultrafast", 2, OSError("reservation failed"), 1, ("a",)),
        ):
            with self.subTest(model=model):
                reserve = Mock(side_effect=grant) if isinstance(grant, Exception) else Mock(return_value=grant)
                budget = BudgetEnvelope(frozen_model=model, max_attempts=limit, attempt_id="a")
                result = self.runner.run_turn(replace(
                    self.request, sandbox="worktree", role="worker", model=model, prompt=prompt,
                    budget=budget, reserve_attempt=reserve,
                ))
                self.assertEqual(result.started_attempt_ids, ids, result)
                self.assertEqual(result.reason, "" if starts == 2 else "budget_rejected")
                self.assertEqual(len([e for e in self.log("turn/start") if e.get("model") == model]), starts)
                if limit == 2:
                    reserve.assert_called_once_with("a")
                else:
                    reserve.assert_not_called()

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
                role = "worker" if sandbox == "worktree" else "exec"
                result = self.runner.run_turn(replace(self.request, sandbox=sandbox, role=role, multi_agent=enabled))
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
                self.assertEqual(snapshot["effort"], resolve_role_turn_policy("exec").effort or self.native_effort)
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
                    "approval_green": 0, "approval_red": 0,
                    "effort": resolve_role_turn_policy("exec").effort or self.native_effort}
        self.assertEqual({key: result.metrics[key] for key in expected}, expected)
        self.assertIsInstance(result.metrics["elapsed_sec"], float)
        self.assertGreater(result.metrics["elapsed_sec"], 0.0)


if __name__ == "__main__":
    unittest.main()
