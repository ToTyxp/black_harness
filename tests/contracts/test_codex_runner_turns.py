"""Runner settings, approvals, cancellation, and turn telemetry contracts."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event
import json
import unittest
from unittest.mock import AsyncMock, Mock, patch

from boxes.codex_runner._client_session import ClientSession, _StartReport
from boxes.codex_runner._frames import Envelope
from boxes.codex_runner.app_server import AppServer, RpcError, RpcRejected
from boxes.codex_runner.wire import MESSAGE_LIMIT, PoolProtocolError, encode
from boxes.codex_runner.runner import _request, _result
from boxes.codex_runner.turn import Turn
from contracts.policies.model_policy import resolve_role_turn_policy
from contracts.ports.runner_contract import AttemptIdentity, BudgetEnvelope, WORKER_RECEIPT_SCHEMA
from contracts.primitives.batch_edits import BatchEdit, ContextRead
from contracts.ports.guard_contract import RpcApprovalDecision, TurnSandboxRequest
from tests.contracts._codex_runner_test_base import (
    APPROVALS, InProcessAppServer, LiveRunnerTestBase, sandbox_policy, thread_response,
)


class SharedStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.app = AppServer()
        self.stdout = asyncio.StreamReader(limit=MESSAGE_LIMIT - 1)
        self.app.process = Mock(stdout=self.stdout)
        self.app.send = Mock()
        self.app.drain = AsyncMock()
        self.app.reader = asyncio.create_task(self.app.read())
        policy = sandbox_policy(TurnSandboxRequest("exec", "readonly", "/", "/", profile_name="test"))
        self.approve = AsyncMock(return_value=({"decision": "accept"}, True, ""))
        self.turn = Turn(self.app, dict(sandbox_policy=policy.to_dict(), cwd="/", repo="/", role="exec",
                                       sandbox="readonly", session_id="s", prompt=""), self.approve)
        self.turn.turn_id = "t"
        self.turn.deadline = float("inf")
        self.app.routes["s"] = self.turn.route
        self.turn.route.started("s", "t")
        self.params = dict(threadId="s", turnId="t", itemId="i")

    async def asyncTearDown(self):
        self.stdout.feed_eof()
        await self.app.reader

    async def oversized(self, suffix):
        self.stdout.feed_data(b'{"body":"')
        for _ in range(MESSAGE_LIMIT // 65536):
            self.stdout.feed_data(b"x" * 65536)
        await asyncio.sleep(0)
        self.stdout.feed_data(b'\\"}[]\\\\",'+ suffix + b'}\n')

    async def test_consecutive_oversized_frames_preserve_shared_block_prefix_and_order(self):
        self.app.dispatch = Mock(wraps=self.app.dispatch)
        replies = [asyncio.create_task(self.app.call(method, {})) for method in ("one", "two", "three")]
        await asyncio.sleep(0)
        # Buffer all three before the reader runs. Each overrun reads past its newline.
        for request_id in (1, 2):
            self.stdout.feed_data(b'{"id":%d,"result":{"body":"' % request_id)
            self.stdout.feed_data(b"x" * (MESSAGE_LIMIT + 65536))
            self.stdout.feed_data(b'"}}\n')
        normal = {"id": 3, "result": {"ok": True}}
        self.stdout.feed_data(encode(normal))
        first, second, last = await asyncio.wait_for(asyncio.gather(*replies, return_exceptions=True), 5)
        for error in (first, second):
            self.assertIsInstance(error, RpcError)
            self.assertIn("Oversized", str(error))
        self.assertEqual(last, normal["result"])
        self.assertEqual([call.args[0] for call in self.app.dispatch.call_args_list], [
            {"id": 1, "result": {}, "_oversized": True},
            {"id": 2, "result": {}, "_oversized": True},
            normal,
        ])
        self.assertFalse(self.app.reader.done())

    async def test_oversized_response_approval_and_completion_preserve_sibling(self):
        failed = asyncio.create_task(self.app.call("one", {}))
        sibling = asyncio.create_task(self.app.call("two", {}))
        await asyncio.sleep(0)
        await self.oversized(b'"result":{},"id":1')
        self.stdout.feed_data(encode({"id": 2, "result": {"ok": True}}))
        with self.assertRaisesRegex(RpcError, "Oversized"):
            await failed
        self.assertEqual(await sibling, {"ok": True})
        answer = dict(id="answer", type="agentMessage", text="answer")
        self.stdout.feed_data(encode(dict(method="item/completed", params=dict(self.params, item=answer))))
        await self.oversized(b'"id":7,"method":"item/fileChange/requestApproval","params":{"threadId":"s"}')
        await self.oversized(b'"method":"item/completed","params":{"threadId":"s","turnId":"t",'
                             b'"item":{"id":"cmd","type":"commandExecution","exitCode":0}}')
        await self.oversized(b'"params":{"turn":{"items":[{"id":"wrong"}],"id":"t","status":"completed"},'
                             b'"threadId":"s"},"method":"turn/completed"')
        result = await asyncio.wait_for(self.turn.events(), 2)
        self.assertEqual((result["status"], result["final"]), (0, "answer"))
        self.assertEqual(result["metrics"]["approval_red"], 1)
        self.assertEqual(result["metrics"]["last_denial_rule"], "guard:rpc.oversized_request")
        self.assertEqual(result["metrics"]["step_count"], 1)
        self.app.send.assert_called_with({"id": 7, "result": {"decision": "decline"}})
        self.approve.assert_not_called()
        self.assertIn(("s", "t"), self.turn.route.completed)
        self.assertFalse(self.app.reader.done())

    async def test_oversized_terminal_cannot_confirm_partial_deltas(self):
        self.stdout.feed_data(encode(dict(method="item/agentMessage/delta", params=dict(self.params, delta="part"))))
        await self.oversized(b'"method":"turn/completed","params":{"threadId":"s","turn":{"id":"t",'
                             b'"status":"completed","items":[{"type":"agentMessage","text":"whole"}]}}')
        result = await asyncio.wait_for(self.turn.events(), 2)
        self.assertNotEqual(result["status"], 0)
        self.assertIn("Oversized", result["detail"])
        self.assertEqual(result["final"], "part")
        self.assertIn(("s", "t"), self.turn.route.completed)
        self.assertFalse(self.app.reader.done())

    async def test_oversized_child_start_routes_nested_spawn(self):
        await self.oversized(b'"method":"thread/started","params":{"thread":{"id":"child",'
                             b'"source":{"subAgent":{"thread_spawn":{"parent_thread_id":"s","depth":1}}}}}')
        self.stdout.feed_data(encode(dict(method="turn/completed", params=dict(
            threadId="s", turn=dict(id="t", status="completed")))))
        result = await asyncio.wait_for(self.turn.events(), 2)
        self.assertIs(self.app.routes["child"], self.turn.route)
        self.assertEqual(result["metrics"]["subagent_spawns"], 1)

    def projected(self, method, **params):
        envelope = Envelope()
        envelope.feed(encode(dict(method=method, params=dict(self.params, **params))).rstrip(b"\n"))
        self.app.dispatch(envelope.finish())

    async def test_projected_starts_exclude_progress_from_interrupted_output(self):
        for key, meta in (("note", dict(phase="commentary")), ("side", dict(delivery="async"))):
            self.projected("item/started", item=dict(id=key, type="agentMessage", **meta))
            self.app.dispatch(dict(method="item/agentMessage/delta", params=dict(self.params, itemId=key, delta=key)))
        self.app.dispatch(dict(method="item/agentMessage/delta", params=dict(self.params, delta="draft")))
        self.projected("turn/completed", turn=dict(id="t", status="interrupted"))
        result = await self.turn.events()
        self.assertEqual((result["status"], result["final"]), (130, "draft"))

    async def test_projected_progress_completions_preserve_confirmed_answer(self):
        answer = dict(id="answer", type="agentMessage", text="done")
        self.app.dispatch(dict(method="item/completed", params=dict(self.params, item=answer)))
        for key, meta in (("note", dict(phase="commentary")), ("side", dict(delivery="async"))):
            self.app.dispatch(dict(method="item/agentMessage/delta", params=dict(self.params, itemId=key, delta=key)))
            self.projected("item/completed", item=dict(id=key, type="agentMessage", **meta))
        self.projected("turn/completed", turn=dict(id="t", status="completed"))
        result = await self.turn.events()
        self.assertEqual((result["status"], result["final"]), (0, "done"))

    async def test_projected_answer_completion_does_not_promote_partial_deltas(self):
        self.app.dispatch(dict(method="item/agentMessage/delta", params=dict(self.params, delta="part")))
        self.projected("item/completed", item=dict(id="i", type="agentMessage", text="whole"))
        self.projected("turn/completed", turn=dict(id="t", status="completed"))
        result = await self.turn.events()
        self.assertNotEqual(result["status"], 0)
        self.assertIn("Oversized", result["detail"])

    async def test_async_item_does_not_start_foreground_timing(self):
        usage = self.turn.usage
        method = "item/agentMessage/delta"
        with patch("boxes.codex_runner._turn_usage.time") as clock:
            clock.monotonic.return_value = 10.0
            usage.start_attempt()
            side = dict(id="i", type="agentMessage", delivery="async")
            self.turn._item_event("s", "item/started", dict(self.params, item=side), True, False)
            self.turn._item_event("s", method, dict(self.params, delta="side"), True, False)
            usage.update("s", {"last": {"outputTokens": 10}})
            clock.monotonic.return_value = 10.25
            metrics = usage.snapshot()
            for key in ("ttft_ms", "decode_ms", "decode_tok_per_sec"):
                self.assertIsNone(metrics[key])
            self.turn._item_event("s", method, dict(self.params, itemId="front", delta="answer"), True, False)
            clock.monotonic.return_value = 10.75
            metrics = usage.snapshot()
            self.assertEqual((metrics["ttft_ms"], metrics["decode_ms"], metrics["decode_tok_per_sec"]),
                             (250, 500, 20))

    async def test_stream_timing_tracks_root_attempt_and_freezes_at_completion(self):
        usage = self.turn.usage
        message = "item/agentMessage/delta"
        params = dict(self.params, delta="answer")
        with patch("boxes.codex_runner._turn_usage.time") as clock:
            clock.monotonic.return_value = 10.0
            usage.start_attempt()
            self.turn._item_event("child", message, params, False, False)
            self.turn._item_event("s", message, dict(params, delivery="async"), True, False)
            self.turn._item_event("s", message, dict(params, delta=""), True, False)
            self.assertIsNone(usage.snapshot()["ttft_ms"])
            clock.monotonic.return_value = 10.25
            self.turn._item_event("s", "item/reasoning/textDelta", params, True, False)
            self.assertEqual(usage.snapshot()["ttft_ms"], 250)
            self.assertIsNone(usage.snapshot()["decode_ms"])
            clock.monotonic.return_value = 10.5
            self.turn._item_event("s", message, params, True, False)
            clock.monotonic.return_value = 10.75
            self.turn._item_event("s", message, params, True, False)
            usage.update("s", {"last": {"outputTokens": 20}})
            clock.monotonic.return_value = 11.0
            metrics = self.turn.result(0)["metrics"]
            self.assertEqual((metrics["ttft_ms"], metrics["decode_ms"], metrics["decode_tok_per_sec"]),
                             (250, 500, 40))
            clock.monotonic.return_value = 12.0
            self.assertEqual(usage.snapshot()["decode_ms"], 500)
            usage.start_attempt()
            self.assertIsNone(usage.snapshot()["ttft_ms"])
            clock.monotonic.return_value = 12.125
            self.turn._item_event("s", message, params, True, False)
            self.assertIsNone(usage.snapshot()["decode_tok_per_sec"])
            usage.update("s", {"last": {"outputTokens": 5}})
            clock.monotonic.return_value = 12.375
            metrics = self.turn.result(0)["metrics"]
            self.assertEqual((metrics["ttft_ms"], metrics["decode_ms"], metrics["decode_tok_per_sec"]),
                             (125, 250, 20))
            self.assertEqual(metrics["output_tokens"], 25)

    async def test_child_usage_counts_toward_total_but_not_root_decode_rate(self):
        usage = self.turn.usage
        method = "thread/tokenUsage/updated"
        child = dict(threadId="child", turnId="ct", tokenUsage={"total": {"outputTokens": 80}})
        root = dict(threadId="s", turnId="t", tokenUsage={"last": {"outputTokens": 20}})
        with patch("boxes.codex_runner._turn_usage.time") as clock:
            clock.monotonic.return_value = 10.0
            usage.start_attempt()
            usage.children.add("child")
            clock.monotonic.return_value = 10.5
            self.turn._item_event("s", "item/agentMessage/delta", dict(self.params, delta="answer"), True, False)
            clock.monotonic.return_value = 10.75
            self.turn._notification("child", method, child, False, False)
            self.assertIsNone(usage.snapshot()["decode_tok_per_sec"])
            self.turn._notification("s", method, root, True, False)
            clock.monotonic.return_value = 11.0
            metrics = self.turn.result(0)["metrics"]
            self.assertEqual(metrics["output_tokens"], 100)
            self.assertEqual((metrics["decode_ms"], metrics["decode_tok_per_sec"]), (500, 40))

    async def test_unknown_request_bypasses_route_and_unknown_status_is_not_stop_evidence(self):
        self.app.dispatch(dict(id=1, method="unsupported", params=self.params))
        self.assertEqual(self.app.send.call_args.args[0]["error"]["code"], -32601)
        self.assertTrue(self.turn.route.queue.empty())
        self.app.dispatch(dict(method="turn/completed", params=dict(threadId="s", turn=dict(id="t", status="new"))))
        with self.assertRaises(RpcError):
            await self.turn.events()
        self.assertNotIn(("s", "t"), self.turn.route.completed)

    async def test_oversized_start_result_preserves_interrupt_target_without_accepting_payload(self):
        self.app.send.side_effect = lambda request: self.app.dispatch({
            "id": request["id"], "result": {"turn": {"id": "late"}}, "_oversized": True,
        })
        with self.assertRaisesRegex(RpcError, "Oversized"):
            await self.app.call("turn/start", {"threadId": "s"})
        self.assertIn(("s", "late"), self.turn.route.active)
        self.assertIs(self.app.roots["late"], self.turn.route)

    async def test_oversized_list_cannot_replace_an_exact_terminal(self):
        inspected = asyncio.Event()

        def reply(request):
            oversized = request["method"] == "thread/turns/list"
            if oversized:
                inspected.set()
            self.app.dispatch(dict(id=request["id"], result={}, _oversized=oversized))

        self.app.send.side_effect = reply
        self.turn.route.finished("s", "old")
        cleanup = asyncio.create_task(self.turn.detach())
        await asyncio.wait_for(inspected.wait(), 1)
        self.assertIn(("s", "t"), self.turn.route.active)
        self.assertFalse(cleanup.done())
        self.app.dispatch(dict(method="turn/completed", params=dict(threadId="s", turn=dict(id="t", status="failed"))))
        await asyncio.wait_for(cleanup, 1)
        self.assertFalse(self.app.routes)

    async def test_pathless_approval_uses_only_latest_matching_valid_snapshot(self):
        def change(path):
            return dict(path=path, kind=dict(type="update", move_path="target"), diff="private")

        def approve(**fields):
            self.app.dispatch(dict(id=1, method=APPROVALS[1], params={**self.params, **fields}))

        def patch_update(changes, oversized=False):
            self.app.dispatch(dict(method="item/fileChange/patchUpdated", _oversized=oversized,
                                   params=dict(self.params, changes=changes)))

        item = dict(type="fileChange", id="i", changes=[change("first")])
        self.app.dispatch(dict(method="item/started", params=dict(self.params, item=item)))
        approve()
        patch_update([change("next")])
        approve()
        approve(itemId="other")
        approve(changes=[])
        patch_update([change("ok"), {}])
        approve()
        patch_update([change("next")])
        patch_update([], oversized=True)
        approve()
        patch_update([change("next")])
        self.app.dispatch(dict(method="item/completed", params=dict(self.params, item=item)))
        approve()
        self.app.dispatch(dict(method="turn/completed", params=dict(threadId="s", turn=dict(id="t", status="completed"))))
        await self.turn.events()
        calls = [args.args[1] for args in self.approve.await_args_list]
        self.assertEqual([params["changes"][0]["path"] for params in calls[:2]], ["first", "next"])
        self.assertEqual(calls[1]["changes"][0]["kind"]["move_path"], "target")
        self.assertNotIn("diff", calls[1]["changes"][0])
        self.assertEqual([params.get("changes") for params in calls[2:]], [None, [], None, None, None])

    def test_split_escapes_and_malformed_oversized_json(self):
        envelope = Envelope()
        raw = b'{"method":"test\\u002fmsg","params":{"item":{"receiverThreadIds":["a","b"]}}}'
        for byte in raw:
            envelope.feed(bytes([byte]))
        msg = envelope.finish()
        self.assertEqual(msg["method"], "test/msg")
        self.assertEqual(msg["params"]["item"]["receiverThreadIds"], ["a", "b"])
        for raw in (b'{"method":"bad\\q"}', b'{"a":1,}', b'{"a":[}', b'{"a":"partial', b'{"a":01}'):
            with self.subTest(raw=raw), self.assertRaises((ValueError, PoolProtocolError)):
                envelope = Envelope()
                envelope.feed(raw)
                envelope.finish()


class RunnerTurnTests(LiveRunnerTestBase):
    subprocess_app_server = False

    def test_oversized_rejection_and_terminal_list_detach_on_the_same_pool(self):
        send = InProcessAppServer.send

        def oversized(app, message):
            method = message.get("method")
            if method != target:
                return send(app, message)
            app.stdout.feed_data(b'{"id":%d,' % message["id"])
            if method == "turn/start":
                app.stdout.feed_data(b'"error":{"code":-32602,"message":"')
            else:
                app.stdout.feed_data(b'"result":{"data":[],"body":"')
            app.stdout.feed_data(b"x" * MESSAGE_LIMIT)
            app.stdout.feed_data(b'"}}\n')

        request = replace(self.request, lease_id="lease", generation=1, budget=BudgetEnvelope(attempt_id="a"))
        target = "turn/start"
        with patch.object(InProcessAppServer, "send", oversized):
            failed = self.runner.run_turn(request, request_id="request")
            self.assertEqual(failed.reason, "app_server_error")
            self.assertIn("-32602", failed.detail)
            self.assertFalse(failed.start_unknown or failed.stop_unconfirmed or failed.started_attempt_ids)
            pool = failed.pool_instance_id
            proof = self.runner.recorded_stop("request", "a", "lease", 1, pool, None, None)
            self.assertTrue(proof.proves_unstarted(AttemptIdentity("request", "a", "lease", 1)))
            self.assertFalse(list((self.config / "turn-starts").glob("*.json")))
            target = "thread/turns/list"
            completed = self.runner.run_turn(replace(request, generation=2), request_id="request")
            self.assertTrue(completed.ok, completed)
            self.assertFalse(completed.stop_unconfirmed)
            self.assertEqual(completed.pool_instance_id, pool)
            self.assertTrue(self.runner.recorded_stop("request", "a", "lease", 2, pool,
                                                      completed.session_id, completed.turn_id).confirmed)
        for method in ("thread/backgroundTerminals/clean", "thread/unsubscribe"):
            self.assertEqual([row["threadId"] for row in self.log(method)], [failed.session_id, completed.session_id])
        self.assertEqual(self.runner.run_turn(self.request).pool_instance_id, pool)
        self.assertEqual(len(self.log("initialize")), 1)

    def test_failure_diagnostics_preserve_both_ends(self):
        error = "头" + "中" * 500 + "尾"
        turn = Mock()
        Turn.complete(turn, {"status": "failed", "error": error})
        for message in (str(RpcRejected(error)), turn.result.call_args.args[2]):
            self.assertRegex(message, r"(?s)^头中+.*elided.*中+尾$")
            self.assertLessEqual(len(message.encode()), 500)

    def test_cancel_racing_success_discards_complete_answer(self):
        session = ClientSession(Mock(), self.runner, 1)
        stream = Mock()
        stream.read.return_value = dict(frame_type="result", status=0, final="done", turn_id="t",
                                        metrics={"partial_output_bytes": 4, "idle_for_sec": .1})
        reply = session._cancel_turn(stream, self.request, _StartReport(), Mock())
        self.assertEqual((reply["status"], reply["reason"], reply["turn_id"]), (130, "turn_cancelled", "t"))
        self.assertEqual((reply["final"], reply["metrics"]["partial_output_bytes"]), ("", 0))

    def test_invalid_receipt_keeps_completion_metrics(self):
        req = replace(self.request, output_schema=WORKER_RECEIPT_SCHEMA)
        result = self.runner.run_turn(replace(req, prompt="invalid JSON"))
        self.assertEqual((result.exit_code, result.reason, result.raw_text), (70, "receipt_invalid", "{"))
        self.assertEqual(result.metrics["partial_output_bytes"], 1)
        self.assertGreaterEqual(result.metrics["idle_for_sec"], 0)
        for request in (req, self.request):
            result = self.runner.run_turn(request)
            self.assertTrue(result.ok, result)
            self.assertNotIn("partial_output_bytes", result.metrics)
            self.assertNotIn("idle_for_sec", result.metrics)

    def test_resolver_is_required_and_must_bind_the_turn(self) -> None:
        for resolver in (None, lambda req: replace(sandbox_policy(req), profile_name="stale")):
            self.runner.sandbox_resolver = resolver
            result = self.runner.run_turn(self.request)
            self.assertEqual((result.ok, result.phase), (False, "preflight"))
        self.assertFalse(self.config.exists())

    def test_start_and_resume_share_one_frozen_policy_per_turn_with_approvals(self) -> None:
        issued, approvals = [], []

        def resolve(req):
            policy = sandbox_policy(req)
            issued.append((req, policy))
            return policy

        def approve(req):
            approvals.append((req, Path(req.turn_tmp).stat().st_mode & 0o777))
            return RpcApprovalDecision(False, rule="guard:rpc.outside_turn_sandbox")

        runner = self.make_runner(approve)
        runner.sandbox_resolver = resolve
        request = replace(self.request, sandbox="cow")
        for index in range(2):
            result = runner.run_turn(request)
            self.assertTrue(result.ok, result)
            self.assertEqual(len(issued), index + 1)
            source, policy = issued[-1]
            self.assertEqual((source.codex_home, source.codex_bin), (str(self.source_home), str(self.path / "codex")))
            token = policy.profile_name.removeprefix("bbx_turn_")
            self.assertEqual(Path(policy.turn_tmp), self.path / "turns" / f"turn-{token}")
            self.assertFalse(Path(policy.turn_tmp).exists())
            self.assertEqual(len(approvals), 2)
            for approval, mode in approvals:
                self.assertEqual(mode, 0o700)
                self.assertIs(approval.sandbox_policy, policy)
                self.assertEqual((approval.role, approval.sandbox, approval.turn_tmp),
                                 ("exec", "cow", policy.turn_tmp))
            self.assertEqual(result.metrics["policy_id"], policy.policy_id)
            self.assertEqual(result.metrics["denial_rules"], ["guard:rpc.outside_turn_sandbox"])
            self.assertEqual(result.metrics["last_denial_rule"], "guard:rpc.outside_turn_sandbox")
            approvals.clear()
            request = replace(request, session_id=result.session_id)
        self.assertNotEqual(issued[0][1].turn_tmp, issued[1][1].turn_tmp)
        for entry, (_, policy) in zip(self.log("thread/start") + self.log("thread/resume"), issued, strict=True):
            self.assertEqual(entry["config"]["default_permissions"], policy.profile_name)
            self.assertEqual(entry["config"]["shell_environment_policy"]["set"]["TMPDIR"], policy.turn_tmp)
        self.assertEqual([entry["result"] for entry in self.log("approval")], [{"decision": "decline"}] * 4)

    def test_callback_errors_and_absent_handlers_fail_closed_with_rule(self) -> None:
        for handler, rule in ((None, "guard:rpc.no_handler"), (Mock(side_effect=ValueError), "guard:rpc.callback_error")):
            result = self.make_runner(handler).run_turn(replace(self.request, prompt="Bridge approvals"))
            self.assertEqual(result.metrics["denial_rules"], [rule])
            self.assertEqual(result.metrics["last_denial_rule"], rule)
            self.assertEqual(self.log("approval")[-1]["result"], {"permissions": {}, "scope": "turn"})

    def test_resume_accepts_canonical_aliases_for_cwd_and_writable_roots(self):
        alias = self.path / "alias"
        alias.symlink_to(self.path, target_is_directory=True)

        def response(params, sid):
            settings = thread_response(params, sid)
            settings["thread"]["cwd"] = str(alias / self.cwd.relative_to(self.path))
            roots = settings["sandbox"]["writableRoots"]
            roots[:] = [str(alias / Path(root).relative_to(self.path)) for root in roots]
            return settings

        with patch("tests.contracts._codex_runner_test_base.thread_response", response):
            result = self.runner.run_turn(replace(self.request, sandbox="cow", session_id="resume"))
        self.assertTrue(result.ok, result)

    def test_open_rejects_security_drift_before_turn_start(self) -> None:
        cases = (
            ("readonly", lambda r: r.pop("approvalPolicy")),
            ("readonly", lambda r: r.pop("approvalsReviewer")),
            ("readonly", lambda r: r.update(approvalsReviewer="auto_review")),
            ("readonly", lambda r: r["thread"].update(cwd="/")),
            ("readonly", lambda r: r.update(cwd="/")),
            ("readonly", lambda r: r["sandbox"].update(networkAccess=True)),
            ("readonly", lambda r: r["sandbox"].pop("networkAccess")),
            ("readonly", lambda r: r["sandbox"].update(type="dangerFullAccess")),
            ("cow", lambda r: r["sandbox"].update(excludeSlashTmp=False)),
            ("cow", lambda r: r["sandbox"].pop("excludeTmpdirEnvVar")),
            ("cow", lambda r: r["sandbox"].update(writableRoots=[])),
            ("cow", lambda r: r["sandbox"]["writableRoots"].append("/private/tmp")),
            ("cow", lambda r: r.pop("activePermissionProfile")),
            ("cow", lambda r: r["activePermissionProfile"].update(id="stale")),
        )
        for session in (None, "resume"):
            for index, (sandbox, mutate) in enumerate(cases):
                def drift(params, sid):
                    response = thread_response(params, sid)
                    mutate(response)
                    return response

                with self.subTest(session=session, case=index), patch(
                    "tests.contracts._codex_runner_test_base.thread_response", drift,
                ):
                    result = self.runner.run_turn(replace(self.request, session_id=session, sandbox=sandbox))
                    self.assertEqual(result.reason, "sandbox_mismatch", result)
                    self.assertFalse(result.can_retry_salvage)
        self.assertFalse(self.log("turn/start"))
        self.assertFalse(list((self.path / "turns").iterdir()))

    def test_settings_updates_cannot_change_reviewer_or_network(self) -> None:
        for prompt in ("Change reviewer", "Change network"):
            result = self.runner.run_turn(replace(self.request, prompt=prompt))
            self.assertEqual(result.reason, "sandbox_mismatch", result)
        self.assertEqual(len(self.log("turn/interrupt")), 2)

    def test_turn_tmp_collision_never_reuses_or_deletes_the_existing_directory(self) -> None:
        existing = []

        def resolve(req):
            path = Path(req.turn_tmp)
            path.mkdir(parents=True)
            existing.append(path)
            return sandbox_policy(req)

        self.runner.sandbox_resolver = resolve
        result = self.runner.run_turn(replace(self.request, sandbox="cow"))
        self.assertEqual(result.reason, "turn_tmp_unavailable")
        self.assertTrue(existing[0].is_dir())
        self.assertFalse(self.log("thread/start"))

    def test_unconfirmed_nonleased_stop_retains_turn_tmp(self) -> None:
        close = InProcessAppServer.close
        waiting = Event()
        exited = asyncio.Event()
        self.addCleanup(self.socket_loop.loop.call_soon_threadsafe, exited.set)

        async def wait_for_exit():
            waiting.set()
            await exited.wait()
            return 0

        async def unconfirmed(app):
            if exited.is_set():
                return True
            app.process.wait = wait_for_exit
            await close(app)
            return False

        self.enterContext(patch.object(InProcessAppServer, "close", unconfirmed))
        with patch("boxes.codex_runner._supervisor.DETACH_TIMEOUT_SEC", 0.05):
            result = self.runner.run_turn(replace(self.request, sandbox="cow", prompt="Unconfirmed interrupt",
                                                  timeout_sec=0.1))
        self.assertFalse(result.pool_exited)
        self.assertTrue(result.stop_unconfirmed)
        self.assertFalse(result.can_retry_salvage)
        self.assertTrue(result.metrics["turn_tmp_retained"])
        self.assertFalse(self.runner.drain_pool(0.1))
        self.assertTrue(waiting.wait(2))
        self.assertTrue(self.runner.read_pool_live_status().stopping)
        self.assertFalse(self.runner.drain_pool(0.1))
        swap = Mock()
        with self.assertRaises(RuntimeError):
            self.runner.drain_under_launch_lock(swap, 0.1)
        swap.assert_not_called()
        self.socket_loop.loop.call_soon_threadsafe(exited.set)
        self.assertTrue(self.runner.drain_pool(2))
        tmp = self.log("thread/start")[0]["config"]["shell_environment_policy"]["set"]["TMPDIR"]
        self.assertFalse(Path(tmp).exists())

    def test_worker_snapshot_exposes_instance_and_run_ids(self) -> None:
        ids = {"instance_id": "inst_123", "run_id": "repair", "slice_id": "one"}
        req = replace(self.request, role="worker", prompt=json.dumps(ids))
        policy = sandbox_policy(TurnSandboxRequest(
            req.role, req.sandbox, req.cwd, req.repo, profile_name="bbx_turn_test",
        ))
        turn = Turn(Mock(), {**_request(req), "sandbox_policy": policy.to_dict()}, Mock())
        for public in (False, True):
            snapshot = turn.snapshot(public=public)
            self.assertEqual({key: snapshot[key] for key in ids}, ids)

    def test_worker_receipt_requires_state_specific_payload(self) -> None:
        req = replace(self.request, role="worker", output_schema=WORKER_RECEIPT_SCHEMA)

        def receipt(state, **fields):
            raw = json.dumps({"state": state, "summary": "", "assumptions": [], **fields})
            return _result(req, {"status": 0, "final": raw})

        unused = dict(from_path=None, start_line=None, end_line=None)
        edits = [dict(op="create", path="new", old=None, new="text", **unused),
                 dict(op="edit", path="file", old="before", new="after", **unused),
                 dict(op="delete", path="old", old=None, new=None, **unused),
                 dict(op="replace", path="empty", old=None, new="content", **unused),
                 dict(op="edit", path="lines", old=None, new="line", from_path=None, start_line=1, end_line=2)]
        reads = [dict(path="file", start_line=1, end_line=1)]
        for state, needs_edits, needs_reads in (
            ("completed", True, False), ("need_context", False, True),
            ("blocked", False, False), ("failed", False, False),
        ):
            for batch in ([], edits):
                for ranges in ([], reads):
                    with self.subTest(state=state, edits=batch, reads=ranges):
                        result = receipt(state, edits=batch, reads=ranges)
                        if (bool(batch), bool(ranges)) != (needs_edits, needs_reads):
                            self.assertEqual((result.exit_code, result.reason), (70, "receipt_invalid"))
                            continue
                        self.assertTrue(result.ok, result)
                        self.assertEqual(result.worker_state, state)
                        self.assertEqual(result.edits, tuple(BatchEdit(**row) for row in batch))
                        self.assertEqual(result.reads, tuple(ContextRead(**row) for row in ranges))
        for fields in (dict(deliverables=[]), dict(edits=[]), dict(reads=[]), dict(edits=None, reads=[]),
                       dict(edits=[], reads=None), dict(edits=[], reads=[], extra=True),
                       dict(edits=[], reads=[], assumptions=[1]), dict(edits=[], reads=[], summary=None)):
            self.assertEqual(receipt("blocked", **fields).reason, "receipt_invalid")
        self.assertEqual(receipt("unknown", edits=[], reads=[]).reason, "receipt_invalid")
        for invalid in ([dict(op="create", path="x", new="")], [dict(edits[0], extra=None)],
                        [dict(edits[1], old="")], [dict(edits[2], path="../x")], edits * 2):
            self.assertEqual(receipt("completed", edits=invalid, reads=[]).reason, "receipt_invalid")
        for invalid in (dict(start_line=True), dict(start_line=2), dict(path="../x"), dict(extra=None)):
            self.assertEqual(receipt("need_context", edits=[], reads=[dict(reads[0], **invalid)]).reason,
                             "receipt_invalid")

    def _context_request(self):
        return replace(self.request, role="worker", output_schema=WORKER_RECEIPT_SCHEMA,
                       prompt="Request context", lease_id="lease", generation=1,
                       budget=BudgetEnvelope(attempt_id="a"))

    def test_worker_context_resume_tracks_each_turn_in_the_same_lease(self) -> None:
        bindings = []
        approvals = []

        def deny(req):
            approvals.append(req)
            return RpcApprovalDecision(False)

        self.runner.approval_handler = deny
        request = replace(self._context_request(), multi_agent=True, on_pool_binding=bindings.append)
        first = self.runner.run_turn(request, request_id="req")
        self.assertTrue(first.ok, first)
        self.assertEqual((first.worker_state, first.edits, first.reads),
                         ("need_context", (), (ContextRead("old", 1, 3),)))
        resume = replace(request, session_id=first.session_id, prompt="Context supplied",
                         budget=replace(request.budget, attempt_id="a:ctx1"))
        second = self.runner.run_turn(resume, request_id="req")
        self.assertTrue(second.ok, second)
        self.assertEqual((second.worker_state, second.edits, second.reads),
                         ("completed", (BatchEdit("rename", "new", from_path="old"),), ()))
        self.assertEqual((first.session_id, first.pool_instance_id), (second.session_id, second.pool_instance_id))
        self.assertNotEqual(first.turn_id, second.turn_id)
        for req, result, binding in zip((request, resume), (first, second), bindings, strict=True):
            attempt = req.budget.attempt_id
            self.assertEqual(result.started_attempt_ids, (attempt,))
            self.assertEqual((binding.pool_instance_id, binding.thread_id, binding.turn_id),
                             (result.pool_instance_id, result.session_id, result.turn_id))
            proof = self.runner.recorded_stop("req", attempt, "lease", 1, binding.pool_instance_id,
                                              binding.thread_id, binding.turn_id)
            self.assertTrue(proof.confirmed, proof)
            self.assertEqual(self.runner.run_turn(req, request_id="req").reason, "lease_busy")
        control = dict(pool_instance_id=first.pool_instance_id, thread_id=first.session_id,
                       lease_id="lease", generation=1)
        self.assertFalse(self.runner.confirm_turn_stopped(**control, turn_id=first.turn_id).confirmed)
        self.assertTrue(self.runner.confirm_turn_stopped(**control, turn_id=second.turn_id).confirmed)
        self.assertEqual({approval.params["turnId"] for approval in approvals}, {first.turn_id, second.turn_id})
        for approval in approvals:
            self.assertEqual((approval.role, approval.sandbox, approval.readonly, approval.turn_tmp),
                             ("worker", "readonly", True, ""))
        for method in ("thread/start", "thread/resume"):
            entry, = self.log(method)
            config = entry["config"]
            self.assertEqual(config["project_doc_max_bytes"], 0)
            self.assertEqual(config["features"], dict(shell_tool=False, unified_exec=False, unified_exec_tty=False,
                                                       shell_snapshot=False, multi_agent=False, multi_agent_v2=False))
            self.assertNotIn("TMPDIR", config["shell_environment_policy"]["set"])

    def test_previous_ticket_cannot_interrupt_running_context_turn(self) -> None:
        request = self._context_request()
        first = self.runner.run_turn(request, request_id="req")
        self.assertEqual(first.worker_state, "need_context")
        resume = replace(request, session_id=first.session_id, prompt="Idle turn", timeout_sec=5,
                         budget=BudgetEnvelope(attempt_id="a:ctx1"))
        with ThreadPoolExecutor(1) as executor:
            task = executor.submit(self.runner.run_turn, resume, request_id="req")
            binding = self.wait_binding("lease")
            self.assertFalse(self.runner.interrupt_turn(**binding, request_id="req", attempt_id="a").confirmed)
            self.assertFalse(self.runner.interrupt_turn(**binding, request_id="other", attempt_id="a:ctx1").confirmed)
            proof = self.runner.interrupt_turn(**binding, request_id="req", attempt_id="a:ctx1")
            self.assertTrue(proof.confirmed, proof)
            self.assertEqual(proof.turn_id, binding["turn_id"])
            self.assertEqual(task.result(2).reason, "turn_interrupted")

    def test_abort_fences_context_ticket_before_resume(self) -> None:
        request = self._context_request()
        first = self.runner.run_turn(request, request_id="req")
        self.assertEqual(first.worker_state, "need_context")
        child = AttemptIdentity("req", "a:ctx1", "lease", 1)
        control = dict(request_id="req", attempt_id=child.attempt_id, lease_id="lease", generation=1,
                       pool_instance_id=first.pool_instance_id)
        self.assertFalse(self.runner.interrupt_turn(**control).confirmed)
        proof = self.runner.interrupt_turn(**control, allow_unstarted_fence=True)
        self.assertTrue(proof.proves_unstarted(child), proof)
        late = replace(request, session_id=first.session_id, budget=BudgetEnvelope(attempt_id=child.attempt_id))
        self.assertEqual(self.runner.run_turn(late, request_id="req").reason, "lease_busy")
        self.assertFalse(self.log("thread/resume"))
        self.assertTrue(self.runner.recorded_stop("req", "a", "lease", 1, first.pool_instance_id,
                                                  first.session_id, first.turn_id).confirmed)

    def test_budget_blocks_drift_and_overrides_before_start(self) -> None:
        levels = resolve_role_turn_policy("worker").allowed_efforts
        budget = BudgetEnvelope(frozen_model="fixed", max_effort=levels[0], attempt_id="first")
        req = replace(self.request, role="worker", model="fixed", effort=levels[0], budget=budget)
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
                    self.request, role="worker", model=model, prompt=prompt,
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

    def test_exec_multi_agent_toggle_is_forwarded_for_each_sandbox(self) -> None:
        for sandbox, enabled in (("readonly", True), ("readonly", False), ("cow", True), ("cow", False)):
            with self.subTest(sandbox=sandbox, enabled=enabled):
                result = self.runner.run_turn(replace(self.request, sandbox=sandbox, multi_agent=enabled))
                self.assertTrue(result.ok, result)
        self.assertEqual([entry["config"]["features"] for entry in self.log("thread/start")],
                         [{"multi_agent": enabled, "multi_agent_v2": enabled} for enabled in (True, False, True, False)])

    def test_stream_breaker_and_partial_interruptions(self):
        for status in ("interrupted", "turn_aborted"):
            result = self.runner.run_turn(replace(self.request, prompt=status, timeout_sec=2))
            self.assertEqual((result.exit_code, result.reason, result.raw_text), (130, "turn_interrupted", "你好!"))
        result = self.runner.run_turn(replace(self.request, prompt="Periodic", timeout_sec=2))
        self.assertEqual((result.exit_code, result.reason), (1, "turn_loop_breaker"))

    def _make_turn(self) -> Turn:
        request = _request(self.request)
        policy = sandbox_policy(TurnSandboxRequest(
            "exec", "readonly", request["cwd"], request["repo"], profile_name="bbx_test",
        ))
        return Turn(Mock(), dict(request, sandbox_policy=policy.to_dict()), None)

    def test_completion_accepts_inline_final_without_id(self):
        turn = self._make_turn()
        result = turn.complete({"status": "completed", "items": [
            {"type": "agentMessage", "text": "receipt"},
            {"type": "agentMessage", "text": "progress", "phase": "commentary"},
            {"type": "agentMessage", "text": "notification", "delivery": "async"},
            {"type": "agentMessage", "text": ""},
        ]})
        self.assertEqual(result["final"], "receipt")

    def test_completion_uses_only_eligible_matching_deltas(self):
        turn = self._make_turn()
        turn.record_message({"type": "agentMessage", "id": "note", "phase": "commentary"})
        turn.deltas.extend([("answer", "one"), ("note", "aside"), ("answer", "two")])
        result = turn.complete({"status": "completed", "items": [
            {"type": "agentMessage", "id": "answer"},
            {"type": "agentMessage", "id": "note"},
        ]})
        self.assertEqual(result["final"], "onetwo")

    def test_success_breaker_requires_eight_identical_nonempty_outputs(self):
        turn = self._make_turn()
        outputs = [""] * 9 + ["a"] * 7 + ["b"] * 8
        for index, output in enumerate(outputs):
            item = {"type": "commandExecution", "command": "pwd", "id": str(index),
                    "exitCode": 0, "aggregatedOutput": output}
            self.assertEqual(turn.command_repeated("sid", item), index == len(outputs) - 1)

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
            return RpcApprovalDecision(req.method == APPROVALS[1], rule=f"rule-{APPROVALS.index(req.method)}")

        runner = self.make_runner(policy, self.config)
        result = runner.run_turn(replace(self.request, prompt="Approval breaker", timeout_sec=2))
        self.assertEqual((result.ok, result.exit_code, result.reason), (False, 1, "turn_loop_breaker"))
        self.assertEqual(seen, [*APPROVALS, APPROVALS[0], APPROVALS[2]])
        self.assertEqual((result.metrics["approval_green"], result.metrics["approval_red"]), (1, 4))
        self.assertEqual(result.metrics["denial_rules"], ["rule-0", "rule-2"])
        self.assertEqual(result.metrics["last_denial_rule"], "rule-2")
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
        request = replace(self.request, session_id="resume", prompt="Hold children", multi_agent=True, sandbox="cow",
                          cancel_check=cancelled.is_set)
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(runner.run_turn, request)
            try:
                self.assertTrue(ready.wait(5))
                snapshot, = runner.read_pool_live_status().live_turns
                self.assertEqual(snapshot["repo"], request.repo)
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
                self.assertFalse(list((self.path / "turns").iterdir()))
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
        self.assertEqual(self.log("thread/resume")[0]["config"]["features"], {"multi_agent": True, "multi_agent_v2": True})

    def test_completed_parent_detaches_active_children_and_reports_step_telemetry(self) -> None:
        result = self.runner.run_turn(replace(self.request, prompt="Parent completed", multi_agent=True, sandbox="cow"))
        self.assertTrue(result.ok, result)
        self.assertFalse(list((self.path / "turns").iterdir()))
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
