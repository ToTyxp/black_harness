"""Runner pool admission and app-server routing contracts."""

import asyncio
from dataclasses import replace
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import AsyncMock, Mock, patch

from boxes.codex_runner import CodexRunner
from boxes.codex_runner._diagnostics import LOG_LIMIT, drain_stderr
from boxes.codex_runner.app_server import AppServer, TurnRoute
from boxes.codex_runner.daemon import Pool, TurnConnection
from boxes.codex_runner.runner import _request, _result
from boxes.codex_runner.turn import Turn
from boxes.codex_runner.wire import encode
from contracts.ports.guard_contract import TurnSandboxRequest
from contracts.policies.model_policy import get_pool_policy
from contracts.ports.runner_contract import (
    AttemptIdentity, BudgetEnvelope, TurnRequest, WORKER_RECEIPT_SCHEMA,
)
from tests.contracts._codex_runner_test_base import (
    APPROVALS, sandbox_policy, thread_response,
)


class PoolAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        limits = replace(get_pool_policy(), max_active_turns=2, max_active_worker_turns=1)
        with patch("boxes.codex_runner.daemon.get_pool_policy", return_value=limits):
            self.pool = Pool(self.root, {}, {}, pid=os.getpid())
        self.pool.app.reader = asyncio.get_running_loop().create_future()
        self.addCleanup(self.pool.app.reader.cancel)
        self.pool._ensure_model_catalog = AsyncMock()
        self.started = asyncio.Queue()
        self.release = {}

        async def execute(turn):
            name = turn.request["prompt"]
            self.started.put_nowait(name)
            await self.release[name].wait()
            return turn.result(0)

        self.enterContext(patch.object(Turn, "_run_with_tiers", execute))

    async def submit(self, name, *, worker=True, timeout=5, identity=None):
        cwd = str(self.root)
        role = "worker" if worker else "exec"
        request = TurnRequest(cwd, cwd, name, role=role, timeout_sec=timeout)
        if identity:
            request = replace(request, lease_id=identity.lease_id, generation=identity.generation,
                              budget=BudgetEnvelope(attempt_id=identity.attempt_id))
        policy = sandbox_policy(TurnSandboxRequest(
            role, request.sandbox, cwd, cwd, profile_name="bbx_turn_test",
        ))
        self.release[name] = asyncio.Event()
        reader = asyncio.StreamReader()
        connection = TurnConnection(reader, Mock(drain=AsyncMock()))
        connection.send = AsyncMock()
        listening = asyncio.Event()

        async def receive():
            listening.set()
            return await TurnConnection.receive(connection)

        connection.receive = receive

        async def run():
            turn = {**_request(request), "sandbox_policy": policy.to_dict()}
            if identity:
                turn["request_id"] = identity.request_id
            await self.pool.run_turn({"identity": {}, "turn": turn}, connection)
            connection.send.assert_awaited_once()
            return connection.send.await_args.args[0]

        task = asyncio.create_task(run())
        await asyncio.wait_for(listening.wait(), 1)
        return task, reader

    async def assert_started(self, name):
        self.assertEqual(await asyncio.wait_for(self.started.get(), 1), name)

    def test_live_turn_identifiers_are_role_specific(self):
        cwd = str(self.root)
        ids = {"instance_id": "inst_123", "run_id": "repair", "slice_id": "one"}
        prompt = json.dumps({"branch": "feat/demo", **ids})
        for role, sandbox, branch, slice_id in (
            ("worker", "readonly", None, "one"),
            ("review", "cow", "feat/demo", None),
            ("exec", "readonly", None, None),
        ):
            with self.subTest(role=role):
                request = TurnRequest(cwd, cwd, prompt, role=role, sandbox=sandbox)
                policy = sandbox_policy(TurnSandboxRequest(role, sandbox, cwd, cwd, profile_name="bbx_turn_test"))
                turn = Turn(self.pool.app, {**_request(request), "sandbox_policy": policy.to_dict()}, Mock(), Mock())
                snapshot = turn.snapshot()
                self.assertEqual((snapshot["role"], snapshot["sandbox"], snapshot["is_worker"]),
                                 (role, sandbox, role == "worker"))
                self.assertEqual((snapshot["branch"], snapshot["slice_id"], snapshot["repo_name"]),
                                 (branch, slice_id, self.root.name))
                self.assertNotIn("prompt", snapshot)
                if role == "worker":
                    for public in (False, True):
                        with self.subTest(public=public):
                            view = turn.snapshot(public=public)
                            self.assertEqual({key: view[key] for key in ids}, ids)
                            self.assertNotIn("prompt", view)

    def test_observer_write_error_does_not_disable_control(self):
        self.pool.observer_path.mkdir()
        token = self.pool.token
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            self.pool._set_observer({"socket_path": str(self.root / "pool.sock")})
        self.assertIn("Cannot write pool observer credentials", errors.getvalue())
        self.assertEqual(self.pool.token, token)
        self.assertFalse(self.pool.stopping)

    async def test_stderr_rolls_with_both_edges_and_private_mode(self):
        path = self.root / "app-server.stderr.log"
        stream = asyncio.StreamReader()
        stream.feed_data(b"head" + b"x" * (2 * LOG_LIMIT) + b"tail")
        stream.feed_eof()
        await drain_stderr(stream, path)
        self.assertLessEqual(path.stat().st_size, LOG_LIMIT)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(path.read_bytes().startswith(b"head"))
        self.assertTrue(path.read_bytes().endswith(b"tail"))

    async def test_internal_reaping_admits_waiters_only_to_replacement(self):
        old = self.pool.pool_instance_id
        self.pool.phase = "DRAINING"
        queued, _ = await self.submit("queued")
        self.assertTrue(self.started.empty())
        self.assertTrue(self.pool._waiting)
        opening, release = asyncio.Event(), asyncio.Event()

        async def start():
            opening.set()
            await release.wait()
            self.pool.app.reader = asyncio.get_running_loop().create_future()
            self.addCleanup(self.pool.app.reader.cancel)

        self.pool._start_app = start
        rotate = asyncio.create_task(self.pool.supervise())
        await asyncio.wait_for(opening.wait(), 1)
        self.assertEqual(self.pool.phase, "REAPING")
        later, _ = await self.submit("later", worker=False)
        self.assertFalse(queued.done() or later.done())
        release.set()
        await rotate
        # The replacement fills its reserved non-worker slot first.
        for name, task in (("later", later), ("queued", queued)):
            await self.assert_started(name)
            self.release[name].set()
            result = await asyncio.wait_for(task, 1)
            self.assertNotEqual(result["pool_instance_id"], old)
            self.assertEqual(result["pool_instance_id"], self.pool.pool_instance_id)

    async def test_write_failure_retains_stop_without_resigning_across_generations(self):
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        task, _ = await self.submit("active", identity=identity)
        await self.assert_started("active")
        turn, = self.pool.turns
        turn.sid, turn.turn_id = "thread", "turn"
        turn.route.finished(turn.sid, turn.turn_id)
        old = self.pool.pool_instance_id
        with (patch("boxes.codex_runner._supervisor.record_stop", side_effect=OSError("write failed")),
              self.assertLogs(level="ERROR")):
            self.release["active"].set()
            await task
        self.assertEqual(self.pool.phase, "DRAINING")
        self.assertTrue(turn.final_settled.is_set())
        control = dict(action="confirm_stopped", pool_instance_id=old, lease_id="lease", generation=1,
                       thread_id="thread", turn_id="turn")
        self.assertTrue((await self.pool._turn_control(control)).confirmed)
        child = dict(request_id="req", attempt_id="attempt:ctx1", lease_id="lease", generation=1)
        abort = dict(child, action="interrupt", pool_instance_id=old, allow_unstarted_fence=True)
        self.assertFalse((await self.pool._turn_control(abort)).confirmed)
        connection = Mock(send=AsyncMock())
        request = dict(lease_id="lease", generation=1, request_id="req", budget={"attempt_id": child["attempt_id"]})
        await self.pool.run_turn(dict(identity={}, turn=request), connection)
        self.assertEqual(connection.send.await_args.args[0]["reason"], "lease_busy")
        self.pool.pool_instance_id = "replacement"
        self.pool._forget_persisted_stops()
        self.assertFalse((await self.pool._turn_control(dict(control, pool_instance_id="replacement"))).confirmed)
        self.assertEqual((await self.pool._turn_control(control)).pool_instance_id, old)

    async def test_replacement_failure_withdraws_pending_lease(self):
        self.pool.phase = "DRAINING"
        identity = AttemptIdentity("req", "attempt", "lease", 1)
        queued, _ = await self.submit("queued", identity=identity)
        self.pool._start_app = AsyncMock(side_effect=OSError("cannot start"))
        with self.assertRaises(OSError):
            await self.pool.supervise()
        result = await asyncio.wait_for(queued, 1)
        self.assertEqual(result["reason"], "app_server_error")
        proof = CodexRunner(config_dir=self.root).recorded_stop("req", "attempt", "lease", 1, None, None, None)
        self.assertTrue(proof.proves_unstarted(identity))

    async def test_online_fence_precedes_late_dispatch_and_prepared_is_optional(self):
        for attempt in ("late", "opening"):
            identity = AttemptIdentity("req", attempt, "lease", 1)
            control = dict(action="interrupt", pool_instance_id=None, request_id="req", attempt_id=attempt,
                           lease_id="lease", generation=1)
            if attempt == "opening":
                task, _ = await self.submit("opening", identity=identity)
                await self.assert_started("opening")
                self.assertFalse((await self.pool._turn_control(dict(control, attempt_id="wrong"))).confirmed)
            else:
                self.assertFalse((await self.pool._turn_control(control)).confirmed)
                control["allow_unstarted_fence"] = True
            proof = await self.pool._turn_control(control)
            self.assertTrue(proof.proves_unstarted(identity), proof)
            if attempt == "opening":
                self.assertEqual((await task)["status"], 130)
            else:
                connection = Mock(send=AsyncMock())
                turn = dict(lease_id="lease", generation=1, request_id="req", budget={"attempt_id": "late"})
                await self.pool.run_turn(dict(identity={}, turn=turn), connection)
                self.assertEqual(connection.send.await_args.args[0]["reason"], "lease_busy")

    async def test_rss_pressure_preserves_progress_and_resumes_on_poll(self):
        self.pool._limits = replace(self.pool._limits, max_active_turns=3, max_active_worker_turns=2,
                                    soft_max_rss_mb=1)
        high = 1024**2 + 1
        with patch.object(self.pool, "_app_rss_bytes", return_value=high) as rss:
            self.assertFalse(self.pool.status()["rss_backpressure"])
            first, _ = await self.submit("first")
            await self.assert_started("first")
            second, _ = await self.submit("second")
            other, _ = await self.submit("other", worker=False)
            await self.assert_started("other")
            status = self.pool.status(public=True)
            self.assertEqual(status["app_rss_bytes"], high)
            self.assertTrue(status["rss_backpressure"])
            self.assertEqual((status["active_worker_turns"], status["queued_worker_turns"]), (1, 1))
            self.assertFalse(second.done())
            rss.return_value = 1024**2 - 1
            await self.pool.supervise()
            await self.assert_started("second")
            self.assertFalse(self.pool.status()["rss_backpressure"])
            for name in ("first", "second", "other"):
                self.release[name].set()
            await asyncio.gather(first, second, other)

    async def test_sustained_rss_pressure_grants_one_worker_after_last_release(self):
        self.pool._limits = replace(self.pool._limits, max_active_worker_turns=2)
        high = self.pool._limits.soft_max_rss_mb * 1024**2 + 1
        with patch.object(self.pool, "_app_rss_bytes", return_value=high):
            first, _ = await self.submit("first")
            await self.assert_started("first")
            second, _ = await self.submit("second")
            third, _ = await self.submit("third")
            self.assertEqual(self.pool.status()["queued_worker_turns"], 2)
            self.release["first"].set()
            await self.assert_started("second")
            self.assertEqual(self.pool.status()["queued_worker_turns"], 1)
            self.release["second"].set()
            await self.assert_started("third")
            self.release["third"].set()
            await asyncio.gather(first, second, third)

    def test_pool_rss_counts_distinct_processes_and_reports_missing_samples(self):
        with patch("boxes.codex_runner._admission._rss_bytes", return_value=123) as sample:
            self.pool.app.process = Mock(pid=os.getpid())
            self.assertEqual(self.pool.status()["app_rss_bytes"], 123)
            sample.assert_called_once_with(os.getpid())
            self.pool.app.process.pid += 1
            self.assertEqual(self.pool.status()["app_rss_bytes"], 246)
            sample.return_value = None
            status = self.pool.status()
            self.assertIsNone(status["app_rss_bytes"])
            self.assertFalse(status["rss_backpressure"])

    async def test_worker_limit_allows_non_workers_and_total_limit_preserves_fifo(self):
        first, _ = await self.submit("first")
        await self.assert_started("first")
        second, _ = await self.submit("second")
        third, _ = await self.submit("third")
        read, _ = await self.submit("read", worker=False)
        await self.assert_started("read")
        extra, _ = await self.submit("extra", worker=False)
        status = self.pool.status()
        self.assertEqual((status["max_active_turns"], status["max_active_worker_turns"]), (2, 1))
        self.assertEqual((status["active_worker_turns"], status["active_read_turns"]), (1, 1))
        self.assertEqual((status["queued_worker_turns"], status["queued_read_turns"]), (2, 1))
        self.assertGreaterEqual(status["oldest_worker_queue_ms"], status["oldest_non_worker_queue_ms"])
        self.assertGreater(status["oldest_non_worker_queue_ms"], 0)
        self.release["first"].set()
        await self.assert_started("second")
        self.release["read"].set()
        await self.assert_started("extra")
        self.release["second"].set()
        await self.assert_started("third")
        self.release["third"].set()
        self.release["extra"].set()
        await asyncio.gather(first, second, third, read, extra)
        status = self.pool.status()
        self.assertEqual((status["active_worker_turns"], status["active_read_turns"],
                          status["queued_worker_turns"], status["queued_read_turns"]), (0, 0, 0, 0))
        self.assertEqual((status["oldest_worker_queue_ms"], status["oldest_non_worker_queue_ms"]), (0, 0))

    async def test_worker_slot_held_until_detach_finishes(self):
        detaching = asyncio.Event()
        finish = asyncio.Event()
        detach = self.pool._detach_turn

        async def hold_detach(turn):
            detaching.set()
            await finish.wait()
            return await detach(turn)

        with patch.object(self.pool, "_detach_turn", hold_detach):
            active, _ = await self.submit("active")
            await self.assert_started("active")
            self.release["active"].set()
            await asyncio.wait_for(detaching.wait(), 1)
            queued, _ = await self.submit("queued")
            read, _ = await self.submit("read", worker=False)
            await self.assert_started("read")
            finish.set()
            await self.assert_started("queued")
            self.release["queued"].set()
            self.release["read"].set()
            await asyncio.gather(active, queued, read)

    async def test_cancel_and_disconnect_leave_no_start_or_temporary_directory(self):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        for name in ("cancel", "disconnect"):
            task, reader = await self.submit(name)
            self.assertFalse((self.root / name).exists())
            if name == "cancel":
                reader.feed_data(encode({"action": "cancel"}))
            else:
                reader.feed_eof()
            result = await asyncio.wait_for(task, 1)
            self.assertEqual((result["status"], result["reason"]), (130, "turn_cancelled"))
            self.assertFalse(result["start_unknown"])
            self.assertEqual(result["started_attempt_ids"], [])
            self.assertTrue(self.started.empty())
        self.release["active"].set()
        await active

    async def test_interrupt_can_revoke_a_grant_before_execution_only_for_the_exact_attempt(self):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        identity = AttemptIdentity("request", "attempt", "lease", 1)
        queued, _ = await self.submit("queued", identity=identity)
        control = dict(action="interrupt", pool_instance_id=self.pool.pool_instance_id, lease_id="lease",
                       generation=1, request_id="request", attempt_id="attempt")
        for key, wrong in (("action", "confirm_stopped"), ("pool_instance_id", "old"), ("lease_id", "other"),
                           ("generation", 2), ("generation", True), ("request_id", "wrong"),
                           ("attempt_id", "wrong"), ("thread_id", "thread"), ("turn_id", "turn")):
            self.assertFalse((await self.pool._turn_control({**control, key: wrong})).confirmed, key)
        # Make the grant ready and interrupt in the same event-loop tick.
        self.pool._limits = replace(self.pool._limits, max_active_worker_turns=2)
        self.pool._admit_waiters()
        self.assertEqual(len(self.pool._slots), 2)
        proof = await self.pool._turn_control(control)
        self.assertTrue(proof.proves_unstarted(identity))
        self.assertEqual(len(self.pool._slots), 1)
        result = await asyncio.wait_for(queued, 1)
        self.assertEqual((result["status"], result["reason"]), (130, "turn_cancelled"))
        self.assertFalse(result["start_unknown"] or result["started_attempt_ids"])
        self.assertFalse((self.root / "queued").exists())
        self.assertTrue(self.started.empty())
        self.release["active"].set()
        await active

    async def check_queue_shutdown(self, close_stream):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        queued, _ = await self.submit("queued")
        if close_stream:
            self.pool.app.reader.set_result(None)
        else:
            self.pool.stop()
        result = await asyncio.wait_for(queued, 1)
        self.assertEqual(result["reason"], "app_server_error" if close_stream else "pool_draining")
        self.assertFalse(result["start_unknown"])
        self.assertEqual(result["started_attempt_ids"], [])
        self.assertTrue(self.started.empty())
        self.release["active"].set()
        await active

    async def test_queue_wakes_on_drain(self):
        await self.check_queue_shutdown(False)

    async def test_queue_wakes_on_stream_close(self):
        await self.check_queue_shutdown(True)

    async def test_queue_time_excluded_from_execution_deadline(self):
        active, _ = await self.submit("active")
        await self.assert_started("active")
        queued, _ = await self.submit("queued", timeout=0.05)
        await asyncio.sleep(0.1)
        self.assertFalse(queued.done())
        self.release["queued"].set()
        self.release["active"].set()
        await self.assert_started("queued")
        result = await queued
        self.assertEqual(result["status"], 0)
        self.assertGreaterEqual(result["metrics"]["queue_wait_ms"], 90)
        self.assertIsNone(result["metrics"]["ttft_ms"])
        self.assertIsNone(result["metrics"]["decode_ms"])
        self.assertIsNone(result["metrics"]["decode_tok_per_sec"])
        await active


class RunnerRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_callback_reply_must_match_pending_type(self):
        reader = asyncio.StreamReader()
        writer = Mock(drain=AsyncMock())
        connection = TurnConnection(reader, writer)
        await connection.confirm_start("a", None)
        self.assertEqual(json.loads(writer.write.call_args.args[0])["frame_type"], "started_attempt")
        task = asyncio.create_task(connection.reserve_attempt("a"))
        try:
            await asyncio.sleep(0)
            request = json.loads(writer.write.call_args.args[0])
            self.assertEqual(request["frame_type"], "reserve_attempt")
            reader.feed_data(encode({"frame_type": "approval", "approval_id": request["approval_id"],
                                     "result": {"attempt_id": "b"}}))
            reader.feed_eof()
            self.assertFalse(await connection.receive())
            await asyncio.sleep(0)
            self.assertFalse(task.done())
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def test_app_server_rejects_retired_and_unknown_approval_methods(self) -> None:
        app = AppServer()
        with patch.object(app, "send") as send:
            methods = ("execCommandApproval", "applyPatchApproval", "item/unknown/requestApproval")
            for request_id, method in enumerate(methods, 1):
                with self.subTest(method=method):
                    app.dispatch({"id": request_id, "method": method, "params": {"command": "pwd"}})
                    send.assert_called_with({
                        "id": request_id, "error": {"code": -32601, "message": "Unsupported app-server request"},
                    })

    def test_thread_parent_and_collab_receivers_route_children(self) -> None:
        app = AppServer()
        route = app.routes["parent"] = TurnRoute()
        other = app.routes["other"] = TurnRoute()
        cases = (
            ("thread/started", {"thread": {
                "id": "camel", "parentThreadId": "parent",
                "source": {"subAgent": {"thread_spawn": {"parent_thread_id": "other"}}},
            }}, "camel"),
            ("thread/started", {"thread": {"id": "snake", "parent_thread_id": "parent"}}, "snake"),
            ("item/completed", {"threadId": "parent", "item": {
                "type": "collabAgentToolCall", "tool": "sendInput",
                "receiverThreadIds": ["receiver", "parent", "other", "", None],
            }}, "receiver"),
        )
        for method, params, child in cases:
            with self.subTest(child=child):
                app.dispatch({"method": method, "params": params})
                self.assertIs(app.routes.get(child), route)
        self.assertEqual(route.children, {"camel", "snake", "receiver"})
        self.assertIs(app.routes["other"], other)
        self.assertEqual(other.children, set())

    async def test_subagent_activity_replay_detaches_before_retryable_timeout_receipt(self) -> None:
        cwd = str(Path(__file__).resolve().parent)
        request = TurnRequest(
            cwd, cwd, "Replay", session_id="parent", multi_agent=True, timeout_sec=0.25,
            output_schema=WORKER_RECEIPT_SCHEMA,
        )
        identity = {}
        pool = Pool(Path(cwd), identity, {})
        app = pool.app
        app.reader = asyncio.get_running_loop().create_future()
        self.addCleanup(app.reader.cancel)
        interrupted = set()
        unsubscribed = set()
        approval_params = {"threadId": "child", "turnId": "child-turn", "command": "pwd"}

        def notice(method, **params):
            app.dispatch({"method": method, "params": params})

        def send_rpc(message):
            method, params, request_id = message.get("method"), message.get("params", {}), message["id"]
            result = {}
            if method == "model/list":
                result = {"data": []}
            elif method == "thread/resume":
                result = thread_response(params, "parent")
            elif method == "turn/start":
                result = {"turn": {"id": "parent-turn"}}
                notice("turn/started", threadId="parent", turn=result["turn"])
                notice("item/started", threadId="parent", turnId="parent-turn",
                       item={"id": "activity", "type": "subAgentActivity", "agentThreadId": "child"})
                notice("turn/started", threadId="child", turn={"id": "child-turn"})
                app.dispatch({"id": "child-approval", "method": APPROVALS[0], "params": approval_params})
            elif request_id == "child-approval":
                notice("item/started", threadId="child", turnId="child-turn",
                       item={"id": "command", "type": "commandExecution", "command": "pwd"})
                return
            elif method == "turn/interrupt":
                interrupted.add((params["threadId"], params["turnId"]))
                notice("turn/completed", threadId=params["threadId"], turn={"id": params["turnId"], "status": "interrupted"})
            elif method == "thread/turns/list":
                result = {"data": []}
            elif method == "thread/unsubscribe":
                unsubscribed.add(params["threadId"])
            app.dispatch({"id": request_id, "result": result})

        async def receive_receipt(response):
            self.assertEqual(interrupted, {("parent", "parent-turn"), ("child", "child-turn")})
            self.assertEqual(unsubscribed, {"parent", "child"})
            self.assertFalse(app.routes)
            self.assertFalse(pool.turns)
            result = _result(request, response)
            self.assertEqual((result.ok, result.exit_code, result.reason), (False, 124, "turn_timeout"))
            self.assertTrue(result.can_retry_salvage)
            self.assertEqual(result.metrics["subagent_spawns"], 1)
            self.assertEqual(result.metrics["approval_green"], 1)
            self.assertEqual(result.metrics["last_tool_kind"], "commandExecution")

        connection = Mock(
            approve=AsyncMock(return_value=({"decision": "accept"}, True, "")),
            receive=AsyncMock(side_effect=asyncio.Event().wait),
            send=AsyncMock(side_effect=receive_receipt),
        )
        with patch.object(app, "send", side_effect=send_rpc), patch.object(app, "drain", new_callable=AsyncMock):
            policy = sandbox_policy(TurnSandboxRequest("exec", "readonly", cwd, cwd, profile_name="bbx_turn_replay"))
            await pool.run_turn({"identity": identity, "turn": {**_request(request), "sandbox_policy": policy.to_dict()}},
                                connection)
        connection.approve.assert_awaited_once_with(APPROVALS[0], approval_params)
        connection.send.assert_awaited_once()
