"""Shared runner stream framing, routing, approvals, and telemetry contracts."""

import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from boxes.codex_runner._frames import Envelope
from boxes.codex_runner.app_server import AppServer, RpcError
from boxes.codex_runner.wire import MESSAGE_LIMIT, PoolProtocolError, encode
from boxes.codex_runner.turn import Turn
from contracts.ports.guard_contract import TurnSandboxRequest
from tests.contracts._codex_runner_test_base import APPROVALS, sandbox_policy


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
