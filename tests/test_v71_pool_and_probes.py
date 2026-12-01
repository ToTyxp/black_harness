"""Offline V9 adapter and multiplexed app-server tests."""

import ast
import asyncio
import io
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, call, patch
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
RUNTIME = PLUGIN / "runtime"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "scripts"), str(RUNTIME)]

import bbx_codex_pool
from bbx_exec_supervisor import _ExecMetrics
from bbx_hook_events import classify_bridge_outcome, classify_post_tool
from bbx_pool_bridge import record
from bbx_pool_home import CACHE_MAX_AGE, clean_loopback_proxy_env, lock_file, prepare_home, worker_shell_env, worker_tmpdir
from bbx_pool_policy import SessionState, session_busy_lock
from bbx_pool_rpc import AppServer
from bbx_pool_turn import Turn
from guards.defaults import (
    DEFAULT_BBX_PROXY_HOST, DEFAULT_BBX_PROXY_PORT, DEFAULT_IDLE_TIMEOUT_SEC, DEFAULT_MAX_CONSEC_NET_ERRS,
    DEFAULT_MAX_WALL_SEC, DEFAULT_PROXY_TCP_TIMEOUT_MS, DEFAULT_TOOL_MAX_SEC,
    RELEASE_EXECUTABLE_FILES, RELEASE_REQUIRED_FILES, RELEASE_RULE_FILES, ROLE_DEFAULTS,
)
from guards.policy import BBX_LOG_ROOT, REVIEW_SANDBOX_PREFIX, workspace_log_dir
from guards.pool_approval import ApprovalPolicy, operation
from telemetry_store import get_log_dir, to_outbound_allowlist_record
from tests.pool_transport_fixture import Inbox, install

POOL_LAUNCHER = """
from contextlib import suppress
import importlib.util
import os
from pathlib import Path
import sys
import tempfile

real_pool = Path(os.environ["TEST_REAL_POOL"])
sys.path.insert(0, str(real_pool.parent))
sys.path.insert(0, os.environ["TEST_FIXTURES"])
from pool_transport_fixture import install

spec = importlib.util.spec_from_file_location("fixture_broker", real_pool)
pool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pool)
pool.__file__ = __file__
install(pool)
transport_root = Path(os.environ["TMPDIR_HOST"])
file_exchange = pool.socket_exchange

def fixture_socket_exchange(config, request, timeout, connect_timeout=None):
    return file_exchange(config, request, float("inf") if timeout is None else timeout)

def fixture_socket_location(config):
    # The file transport can keep its endpoint under the test's temporary root.
    directory = tempfile.mkdtemp(prefix="bbx-pool-", dir=transport_root)
    return Path(directory) / pool.SOCKET_NAME

def fixture_remove_socket(path, config):
    if path.parent.parent == transport_root and path.name == pool.SOCKET_NAME:
        path.unlink(missing_ok=True)
        with suppress(FileNotFoundError):
            path.parent.rmdir()

pool.socket_location = fixture_socket_location
pool.remove_socket = fixture_remove_socket
pool.socket_exchange = fixture_socket_exchange
control = pool.control
run_request = pool.run_request

if __name__ == "__main__":
    sys.exit(pool.main())
"""
FAKE_CLI = r"""
import os, sys
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(os.environ["TEST_FAKE_CODEX"]).parent))
import fake_codex as fake

def receipt(summary):
    return fake.json.dumps({"state": "completed", "summary": summary, "assumptions": []})

class WorkerReceiptServer(fake.FakeServer):
    def __init__(self, *args):
        super().__init__(*args)
        self.child_requests = {}

    def dispatch(self, msg):
        if msg.get("method") is None and msg.get("id") in self.child_requests:
            self.child_response(msg)
            return
        if msg.get("method") == "turn/start":
            params = msg["params"]
            prompt = params["input"][0]["text"]
            if prompt == "reject turn start":
                fake.send(id=msg["id"], error={"code": -32602, "message": "Invalid turn parameters"})
                return
            if prompt == "disconnect during turn start":
                return  # Keep the request pending for the client EOF test.
            self.threads[params["threadId"]]["fixtureOutputSchema"] = params.get("outputSchema")
        super().dispatch(msg)

    def legacy_turn(self, ctx, prompt, params):
        plan = "# Target Plan Document for Review\n\n"
        if prompt.startswith(plan + "approvals "):
            prompt = prompt.removeprefix(plan)
        if prompt == "child approvals":
            self.child_turns(ctx)
            return
        if prompt == "malformed notifications":
            fake.send(method="item/completed", params=["invalid"])
            self.note("item/completed", ctx, item=["invalid"])
            self.note("item/commandExecution/outputDelta", ctx, itemId={"invalid": True}, delta="ignored")
            self.note("item/commandExecution/outputDelta", ctx, itemId=[], delta="ignored")
            self.note("item/started", ctx, item={"type": "commandExecution", "id": ["invalid"]})
            self.note("thread/tokenUsage/updated", ctx, tokenUsage=["invalid"])
            self.note("thread/tokenUsage/updated", ctx, tokenUsage={"last": None, "total": {"totalTokens": 7}})
            self.note("thread/tokenUsage/updated", ctx, tokenUsage={"last": {"outputTokens": 5}, "total": None})
            self.note("thread/tokenUsage/updated", ctx, tokenUsage={
                "last": {"outputTokens": 2}, "total": {"totalTokens": 7},
            })
        super().legacy_turn(ctx, prompt, params)

    def child_turns(self, ctx):
        usage = {"last": {"outputTokens": 5, "inputTokens": 8}, "total": {"totalTokens": 13}}
        self.note("thread/tokenUsage/updated", ctx, tokenUsage=usage)
        self.note("item/completed", ctx, item={
            "type": "agentMessage", "id": "final", "phase": "final_answer", "text": "root review",
        })
        ctx["children_pending"] = 2
        for index, command in enumerate(("python3 -B -m unittest", f"touch {self.root}/outside-review")):
            sid = str(fake.uuid.uuid4())
            tid = str(fake.uuid.uuid4())
            child = {"sid": sid, "tid": tid}
            if index == 0:
                fake.send(method="thread/started", params={"thread": {"id": sid, "source": {
                    "subAgent": {"thread_spawn": {"parent_thread_id": ctx["sid"]}},
                }}})
            else:
                self.note("item/completed", ctx, item={
                    "type": "collabAgentToolCall", "tool": "spawnAgent", "id": "spawn", "receiverThreadIds": [sid],
                })
            self.note("item/started", child, item={"type": "commandExecution", "id": "cmd"})
            self.note("item/commandExecution/outputDelta", child, itemId="cmd", delta="child output")
            self.note("thread/tokenUsage/updated", child, tokenUsage=usage)
            self.note("thread/tokenUsage/updated", child, tokenUsage=usage)
            rid = f"child-{index}"
            self.child_requests[rid] = ctx, child
            fake.send(id=rid, method=fake.COMMAND_APPROVAL, params={
                "conversationId": sid, "turnId": tid, "itemId": "cmd", "cwd": ctx["cwd"], "command": command,
            })

    def child_response(self, msg):
        ctx, child = self.child_requests.pop(msg["id"])
        self.note("item/completed", child, item={"type": "commandExecution", "id": "cmd"})
        self.note("item/completed", child, item={
            "type": "agentMessage", "id": "final", "phase": "final_answer", "text": "child review",
        })
        self.note("turn/completed", child, turn={"id": ctx["tid"], "status": "failed", "items": []})
        ctx["children_pending"] -= 1
        if not ctx["children_pending"]:
            self.note("turn/completed", ctx, turn={"id": ctx["tid"], "status": "completed", "items": []})

    def finish(self, ctx, status="completed"):
        if self.root:
            with (self.root / "proxy_turns.jsonl").open("a", encoding="utf-8") as log:
                log.write(fake.json.dumps({"mode": "pool", "http_proxy": os.environ.get("HTTP_PROXY")}) + "\n")
        if self.threads[ctx["sid"]].get("fixtureOutputSchema") is not None and status == "completed":
            ctx["final"] = receipt(ctx["final"])
        super().finish(ctx, status)

original_fallback = fake.exec_fallback
def fallback(args, cli, root, scenario):
    if root:
        with (root / "proxy_turns.jsonl").open("a", encoding="utf-8") as log:
            log.write(fake.json.dumps({"mode": "exec", "http_proxy": os.environ.get("HTTP_PROXY")}) + "\n")
    rc = original_fallback(args, cli, root, scenario)
    if rc == 0 and cli.value("--output-schema"):
        output = Path(cli.value("-o", "--output-last-message"))
        output.write_text(receipt(output.read_text()))
    return rc

fake.FakeServer = WorkerReceiptServer
fake.exec_fallback = fallback
sys.exit(fake.main(sys.argv[1:]))
"""

ADAPTER_ENTRY = """
from contextlib import nullcontext
from dataclasses import asdict
import json, os, sys
from pathlib import Path
from unittest.mock import patch

plugin = Path(os.environ["TEST_PLUGIN"])
runtime = Path(os.environ["TEST_RUNTIME"])
sys.path[:0] = [str(runtime), str(plugin), str(plugin / "runtime"), str(plugin / "scripts")]
import bbx_adapters as adapters

def connect_proxy(address, *, timeout):
    root = Path(os.environ["FAKE_ROOT"])
    (root / "proxy-health").touch()
    if (root / "proxy-unhealthy").exists():
        raise ConnectionRefusedError("Fixture proxy unavailable")
    return nullcontext()

real_dispatch = adapters._dispatch_codex
interleaved = []

def maybe_interleave_dispatch(req, *args, **kwargs):
    interleave_port = os.environ.pop("TEST_INTERLEAVE_PORT", "")
    if interleave_port:
        with patch.dict(os.environ, BBX_PROXY_PORT=interleave_port):
            other = adapters.run_turn(adapters.TurnRequest(
                "codex", req.tier, req.cwd, req.repo, "interleaved request B", None))
        interleaved.append(asdict(other))
        os.environ["BBX_PROXY_PORT"] = interleave_port
    return real_dispatch(req, *args, **kwargs)

with (patch.object(adapters.socket, "create_connection", side_effect=connect_proxy),
      patch.object(adapters, "_dispatch_codex", side_effect=maybe_interleave_dispatch)):
    if sys.argv[1] == "worker":
        _, tier, cwd, repo, prompt, session = sys.argv[1:]
        turn = asdict(adapters.run_turn(adapters.TurnRequest(
            "codex", tier, cwd, repo, Path(prompt).read_text(), session or None)))
        if interleaved:
            turn["interleaved"] = interleaved
        print(json.dumps(turn))
    else:
        import bbx
        sys.exit(bbx.main(sys.argv[1:]))
"""

APPROVAL = "item/commandExecution/requestApproval"
PERMISSIONS = "item/permissions/requestApproval"
STREAM = "intermediate command output\n" * 500


def copy_pool_release(release, pool_script):
    runtime = release / "runtime"
    runtime.mkdir(parents=True)
    for source in RUNTIME.glob("bbx_pool*.py"):
        shutil.copyfile(source, runtime / source.name)
    shutil.copyfile(pool_script, runtime / "bbx_codex_pool.py")
    scripts = release / "scripts"
    scripts.mkdir()
    shutil.copyfile(PLUGIN / "scripts" / "bbx_schema.py", scripts / "bbx_schema.py")
    shutil.copytree(PLUGIN / "guards", release / "guards")
    return runtime


class TestGuardPolicy(unittest.TestCase):
    def test_policy_has_no_approval_or_shell_guard_imports(self):
        source = PLUGIN / "guards" / "policy.py"
        imported = set()
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(alias.name.rsplit(".", 1)[-1] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add((node.module or "").rsplit(".", 1)[-1])
                imported.update(alias.name for alias in node.names)
        self.assertFalse(imported & {"pool_approval", "shell_guard"})


class TestTurnMetrics(unittest.TestCase):
    def setUp(self):
        self.clock = self.enterContext(patch("bbx_pool_turn.time"))
        self.clock.monotonic.return_value = 10
        self.turn = Turn(None, ROOT, {"cwd": ROOT, "role": "sol", "prompt": "Run checks"})
        self.turn.turn_id = "turn"

    def notify(self, at, method, **params):
        self.clock.monotonic.return_value = at
        self.turn.handle({"method": method, "params": {"turnId": self.turn.turn_id, **params}})

    def test_final_text_joins_its_deltas_and_prefers_completed_text(self):
        for at, item_id, delta in ((11, "final", "余"), (12, "other", "discarded"), (13, "final", "量")):
            self.notify(at, "item/agentMessage/delta", itemId=item_id, delta=delta)
        item = {"type": "agentMessage", "id": "final", "phase": "final_answer"}
        self.notify(14, "item/completed", item=item)
        self.assertEqual(self.turn.result()["final"], "余量")
        self.notify(15, "item/completed", item={**item, "text": "完整余量"})
        self.notify(16, "item/completed", item={**item, "phase": "commentary", "text": "comment"})
        self.assertEqual(self.turn.result()["final"], "完整余量")

    def test_pool_and_exec_metrics_match_for_overlapping_and_replayed_tools(self):
        first, second, third = (
            {"id": item_id, "type": "commandExecution"} for item_id in ("first", "second", "third")
        )
        first = {**first, "aggregatedOutput": "余量"}
        second = {**second, "aggregatedOutput": "a"}
        measured = _ExecMetrics()
        for at, phase, item in (
            (11, "started", first), (12, "started", second), (14, "completed", first),
            (15, "completed", second), (16, "started", third),
        ):
            self.notify(at, f"item/{phase}", item=item)
            measured.observe({"type": f"item.{phase}", "item": item}, at)
        for item, delta in ((first, "余"), (second, "ab"), (second, "cd")):
            self.notify(16, "item/commandExecution/outputDelta", itemId=item["id"], delta=delta)
            measured.observe({"type": "item.command_execution.output_delta", "item_id": item["id"], "delta": delta}, 16)
        usage = {"outputTokens": 30, "inputTokens": 80, "cachedInputTokens": 50}
        self.notify(17, "thread/tokenUsage/updated", tokenUsage={"last": usage})
        self.notify(17, "turn/completed", turn={
            "id": self.turn.turn_id, "status": "completed", "items": [first, second, third],
        })
        for item in (first, second, third):
            measured.observe({"type": "item.completed", "item": item}, 17)
        measured.observe({"type": "turn.completed", "usage": usage}, 17)
        self.clock.monotonic.return_value = 20
        result = self.turn.result()

        self.assertEqual(result["duration_ms"], 10_000)
        expected = {
            "tok_per_sec": 6.0, "output_tokens": 30, "input_tokens": 80, "cached_input_tokens": 50,
            "cache_hit_rate": 62.5, "suppressed_output_bytes": len("余量abcd".encode()),
        }
        self.assertEqual(measured.result(10, 20), expected)
        self.assertEqual({key: result["metrics"][key] for key in expected}, expected)

    def test_throughput_floors_generation_time_when_command_fills_turn(self):
        item = {"id": "command", "type": "commandExecution"}
        self.notify(10, "item/started", item=item)
        self.notify(12, "item/completed", item=item)
        self.notify(12, "thread/tokenUsage/updated", tokenUsage={"last": {"outputTokens": 2}})
        result = self.turn.result()

        self.assertEqual(result["duration_ms"], 2_000)
        self.assertEqual(result["metrics"]["tok_per_sec"], 2_000.0)

    def test_live_throughput_waits_for_quarter_second_of_generation(self):
        item = {"id": "command", "type": "commandExecution"}
        self.notify(10.125, "item/started", item=item)
        self.notify(11, "thread/tokenUsage/updated", tokenUsage={"last": {"outputTokens": 2}})
        snapshot = self.turn.snapshot()
        self.assertTrue(snapshot["in_tool"])
        self.assertEqual(snapshot["tok_per_sec"], 0.0)
        self.notify(11, "item/completed", item=item)
        self.clock.monotonic.return_value = 11.125
        self.assertEqual(self.turn.snapshot()["tok_per_sec"], 8.0)


class TestSessionState(unittest.TestCase):
    def test_corrupt_json_is_rejected_without_overwriting_it(self):
        with tempfile.TemporaryDirectory() as directory:
            config = cwd = Path(directory)
            for corrupt in ("null", "[]", "{"):
                with self.subTest(content=corrupt):
                    sid = str(uuid4())
                    state = SessionState(config, sid, cwd)
                    state.begin("sol", resume=False)
                    self.assertEqual(state.compact("sol"), 0)
                    state.path.write_text(corrupt)
                    with self.assertRaises(ValueError):
                        SessionState(config, sid, cwd)
                    for action, args in ((state.begin, ("sol", True)),
                                         (state.compact, ("sol",)), (state.resume_status, ("sol",))):
                        with self.assertRaises(ValueError):
                            action(*args)
                    self.assertEqual(state.path.read_text(), corrupt)

    def test_resuming_one_session_keeps_another_sessions_escalation(self):
        with tempfile.TemporaryDirectory() as directory:
            config = cwd = Path(directory)
            first, second = (SessionState(config, str(uuid4()), cwd) for _ in range(2))
            scratch = cwd / ".task-tmp"
            markers = [scratch / f"compaction-escalation-{state.session_id}.json" for state in (first, second)]
            for state in (first, second):
                state.begin("sol", resume=False)
                self.assertEqual([state.compact("sol"), state.compact("sol")], [0, 79])
            self.assertTrue(all(marker.is_file() for marker in markers))

            first.begin("sol", resume=True)
            self.assertFalse(markers[0].exists())
            self.assertEqual(json.loads(markers[1].read_text())["session_id"], second.session_id)
            legacy = scratch / "compaction-escalation.json"
            self.assertEqual(json.loads(legacy.read_text())["session_id"], second.session_id)

            second.begin("sol", resume=True)
            self.assertFalse(markers[1].exists())
            self.assertFalse(legacy.exists())


class TestSessionBusyLock(unittest.IsolatedAsyncioTestCase):
    async def test_resume_is_exclusive_before_the_reply_and_until_unsubscribed(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            sid = str(uuid4())
            request = {"cwd": config, "role": "sol", "prompt": "resume", "session_id": sid}
            rpc = AppServer()
            resume_started, reply_to_resume = asyncio.Event(), asyncio.Event()
            unsubscribe_started, reply_to_unsubscribe = asyncio.Event(), asyncio.Event()

            async def rpc_call(method, params, **_):
                if method == "thread/resume":
                    resume_started.set()
                    await reply_to_resume.wait()
                    return {"thread": {"id": sid}}
                if method == "turn/start":
                    rpc.dispatch({"method": "turn/completed", "params": {
                        "threadId": sid, "turn": {"id": "turn-1", "status": "completed"},
                    }})
                    return {"turn": {"id": "turn-1"}}
                self.assertEqual((method, params), ("thread/unsubscribe", {"threadId": sid}))
                unsubscribe_started.set()
                await reply_to_unsubscribe.wait()

            rpc.call = AsyncMock(side_effect=rpc_call)
            first = asyncio.create_task(Turn(rpc, config, request).run())
            try:
                for started, reply in ((resume_started, reply_to_resume),
                                       (unsubscribe_started, reply_to_unsubscribe)):
                    await asyncio.wait_for(started.wait(), 2)
                    second = await asyncio.wait_for(Turn(rpc, config, request).run(), 1)
                    self.assertEqual((second["status"], second["anomaly_reason"]), (74, "session_busy"))
                    reply.set()
            finally:
                reply_to_resume.set()
                reply_to_unsubscribe.set()
                result = await asyncio.wait_for(first, 2)

            self.assertEqual(result["status"], 0)
            self.assertEqual([request.args[0] for request in rpc.call.await_args_list],
                             ["thread/resume", "turn/start", "thread/unsubscribe"])
            with session_busy_lock(config, sid):
                self.assertEqual(rpc.routes, {})

    async def test_lost_turn_start_reply_without_turn_id_only_detaches(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            sid = str(uuid4())
            request = {"cwd": config, "role": "sol", "prompt": "resume", "session_id": sid}
            rpc = AppServer()

            async def rpc_call(method, params, **_):
                if method == "thread/resume":
                    return {"thread": {"id": sid}}
                if method == "turn/start":
                    raise TimeoutError

            rpc.call = AsyncMock(side_effect=rpc_call)
            rpc.close = AsyncMock()
            with patch("bbx_pool_turn.TURN_ID_GRACE_SEC", 0.01):
                result = await Turn(rpc, config, request).run()
            self.assertEqual((result["status"], result["fallback"], result["anomaly_reason"]),
                             (75, False, "app_server_timeout"))
            self.assertEqual([entry.args[0] for entry in rpc.call.await_args_list],
                             ["thread/resume", "turn/start", "thread/unsubscribe"])
            rpc.close.assert_not_awaited()
            with session_busy_lock(config, sid):
                self.assertEqual(rpc.routes, {})


class TestPoolClientWatchdog(unittest.TestCase):
    def test_pool_stop_runs_in_release_without_exec_supervisor(self):
        with tempfile.TemporaryDirectory(prefix="bbx-pool-release-") as directory:
            root = Path(directory)
            runtime = copy_pool_release(root / "plugin", RUNTIME / "bbx_codex_pool.py")
            self.assertFalse((runtime / "bbx_exec_supervisor.py").exists())
            config = root / "config"
            config.mkdir()
            result = subprocess.run(
                [sys.executable, "-E", "-B", str(runtime / "bbx_codex_pool.py"), "stop"],
                cwd=runtime, env=dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(config)),
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), {"running": False})

    def test_each_run_sends_current_thresholds_and_sets_response_timeout(self):
        defaults = {
            "max_wall_sec": DEFAULT_MAX_WALL_SEC, "idle_timeout_sec": DEFAULT_IDLE_TIMEOUT_SEC,
            "tool_max_sec": DEFAULT_TOOL_MAX_SEC, "max_consec_net_errs": DEFAULT_MAX_CONSEC_NET_ERRS,
        }
        for env, wanted, timeout in (
            ({}, defaults, None),
            ({"CODEX_MAX_WALL_SEC": ""}, defaults, None),
            ({"CODEX_MAX_WALL_SEC": "-1"}, defaults, None),
            ({"CODEX_MAX_WALL_SEC": "0"}, defaults, None),
            ({"CODEX_MAX_NET_ERRS": "2"}, defaults, None),
            ({"CODEX_MAX_CONSEC_NET_ERRS": "", "CODEX_MAX_NET_ERRS": "2"}, defaults, None),
            (
                {"CODEX_MAX_WALL_SEC": "7.5", "CODEX_IDLE_TIMEOUT_SEC": "4", "CODEX_TOOL_MAX_SEC": "10",
                 "CODEX_MAX_CONSEC_NET_ERRS": "2", "CODEX_MAX_NET_ERRS": "9"},
                {"max_wall_sec": 7.5, "idle_timeout_sec": 4, "tool_max_sec": 10, "max_consec_net_errs": 2},
                52.5,
            ),
        ):
            with (
                self.subTest(env=env),
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "argv", ["bbx_codex_pool.py", "run", "--home", str(ROOT)]),
                patch.object(sys, "stdin", io.StringIO('{"prompt":"check"}')),
                patch.object(sys, "stdout", io.StringIO()),
                patch.object(bbx_codex_pool, "get_config_dir", return_value=str(ROOT)),
                patch.object(bbx_codex_pool, "read_json", return_value={}),
                patch.object(bbx_codex_pool, "_canonical_executable", return_value="/bin/codex"),
                patch.object(bbx_codex_pool, "start_pool", return_value=True),
                patch.object(bbx_codex_pool, "socket_exchange", return_value={"status": 0}) as exchange,
            ):
                self.assertEqual(bbx_codex_pool.main(), 0)
                exchange.assert_called_once_with(ROOT, {
                    "action": "run", "prompt": "check", "codex": "/bin/codex", **wanted,
                }, timeout)
                turn = Turn(None, ROOT, {"cwd": ROOT, "role": "sol", "prompt": "check"})
                self.assertEqual(turn.limits, wanted)

    def test_run_request_classifies_pool_failures_and_preserves_hit_metrics(self):
        request = {"prompt": "check", "max_wall_sec": 0}
        for error, status, fallback, reason in (
            (bbx_codex_pool.PoolUnavailable, 75, False, "app_server_disconnect"),
            (TimeoutError, 75, False, "pool_response_timeout"),
            (OSError, 75, False, "app_server_disconnect"),
            (ValueError, 75, False, "app_server_disconnect"),
            (KeyError, 75, False, "app_server_disconnect"),
        ):
            with (
                self.subTest(error=error),
                tempfile.TemporaryDirectory() as directory,
                patch.object(bbx_codex_pool, "start_pool", return_value=True),
                patch.object(bbx_codex_pool, "socket_exchange", side_effect=error),
            ):
                self.assertEqual(bbx_codex_pool.run_request(Path(directory), "codex", ROOT, request), {
                    "status": status, "fallback": fallback, "anomaly_reason": reason, "metrics": {"pool_hit": True},
                })

        with (
            patch.object(bbx_codex_pool, "start_pool", side_effect=[None, False]),
            patch.object(bbx_codex_pool, "socket_exchange", return_value={"status": 0, "metrics": {"spawn_ms": 3}})
            as exchange,
        ):
            self.assertEqual(bbx_codex_pool.run_request(ROOT, "codex", ROOT, request), {
                "status": 69, "fallback": True, "anomaly_reason": "app_server_unavailable",
            })
            exchange.assert_not_called()
            self.assertEqual(bbx_codex_pool.run_request(ROOT, "codex", ROOT, request), {
                "status": 0, "metrics": {"spawn_ms": 3, "pool_hit": False},
            })

    def test_endpoint_disappearing_rechecks_launch_lock_stop_state_and_snapshot(self):
        pool = bbx_codex_pool
        with (tempfile.TemporaryDirectory() as directory,
              patch.object(pool, "start_pool", return_value=True),
              patch.object(pool, "socket_exchange", side_effect=pool.PoolUnavailable),
              patch.object(pool, "control", return_value={"running": False}) as control):
            config = Path(directory)

            def assert_retry(reason):
                result = pool.run_request(config, "codex", config, {})
                self.assertEqual((result["status"], result["fallback"], result["anomaly_reason"]), (75, False, reason))

            with lock_file(config / pool.LAUNCH_LOCK):
                assert_retry("pool_draining")
            control.return_value = {"running": True, "stopping": True, "snapshot_root": pool.SNAPSHOT_ROOT}
            assert_retry("pool_draining")
            (config / pool.STATE).write_text(json.dumps({"snapshot_root": "/releases/previous"}))
            assert_retry("pool_snapshot_stale")

    def test_socket_keeps_a_short_handshake_for_unlimited_runs_and_control(self):
        for action, timeout, calls in (
            ("run", None, [call(2), call(None)]),
            ("run", 50, [call(2), call(50)]),
            ("status", 2, [call(2)]),
            ("stop", 2, [call(2)]),
        ):
            with (
                self.subTest(action=action, timeout=timeout),
                patch.object(bbx_codex_pool, "read_json", return_value={"token": "token", "socket_path": "/pool"}),
                patch.object(Path, "lstat", return_value=type("Metadata", (), {
                    "st_uid": os.getuid(), "st_mode": stat.S_IFSOCK | 0o600,
                })()),
                patch.object(socket, "socket") as create_socket,
            ):
                client = create_socket.return_value.__enter__.return_value
                client.makefile.return_value.__enter__.return_value.readline.return_value = b'{"status":0}\n'
                self.assertEqual(bbx_codex_pool.socket_exchange(ROOT, {"action": action}, timeout), {"status": 0})
                self.assertEqual(client.settimeout.call_args_list, calls)
                self.assertEqual(client.mock_calls[1], call.connect("/pool"))
                self.assertEqual(client.mock_calls[2][0], "sendall")


class TestPoolExecutableIdentity(unittest.TestCase):
    def test_legacy_status_uses_the_executable_from_the_state_file(self):
        pool = bbx_codex_pool
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory).resolve()
            original = str(config / "codex-old")
            replacement = str(config / "codex-new")
            active = {"running": True, "stopping": False, "active_turns": 1,
                      "snapshot_root": pool.SNAPSHOT_ROOT, "config_revision": [1, 2, 3]}
            started = {**active, "active_turns": 0, "codex": replacement}
            (config / pool.STATE).write_text(json.dumps({"codex": original}))
            with (patch.object(pool, "control", side_effect=[active, active, active, started]) as control,
                  patch.object(pool, "config_revision", return_value=active["config_revision"]),
                  patch.object(pool, "wait_for_exit", return_value=True) as drained,
                  patch.object(pool.subprocess, "Popen") as spawn):
                self.assertIs(pool.start_pool(config, original, config), True)
                spawn.assert_not_called()
                self.assertIs(pool.start_pool(config, replacement, config), False)
                drained.assert_called_once_with(config, pool.STARTUP_SEC)
                spawn.assert_called_once()
                self.assertEqual(spawn.call_args.args[0][-4:], ["--codex", replacement, "--home", str(config)])
                self.assertEqual(control.call_args_list, [
                    call(config, "status"), call(config, "status"), call(config, "stop"), call(config, "status"),
                ])


class TestPoolDrain(unittest.IsolatedAsyncioTestCase):
    async def test_known_turn_that_does_not_complete_after_interrupt_closes_rpc(self):
        rpc = Mock(call=AsyncMock(), close=AsyncMock())
        turn = Turn(rpc, ROOT, {"cwd": ROOT, "role": "sol", "prompt": "Run", "session_id": "session"})
        turn.turn_id = "turn-1"
        with patch("bbx_pool_turn.INTERRUPT_TIMEOUT_SEC", 0.01):
            await turn.interrupt()
        rpc.call.assert_awaited_once_with("turn/interrupt", {"threadId": "session", "turnId": "turn-1"},
                                          timeout=0.01)
        rpc.close.assert_awaited_once()

    async def test_cancelled_start_drains_started_or_completed_notification(self):
        for method in ("turn/started", "turn/completed"):
            with self.subTest(method=method):
                config = Path(self.enterContext(tempfile.TemporaryDirectory()))
                sid, tid = str(uuid4()), "turn-1"
                cancelled = asyncio.Event()
                pending = asyncio.Event()
                with patch.object(bbx_codex_pool, "config_revision", return_value=[]):
                    broker = bbx_codex_pool.Broker(config, "codex", config)

                def notify(event):
                    broker.rpc.dispatch({"method": event, "params": {
                        "threadId": sid, "turn": {"id": tid, "status": "interrupted"},
                    }})

                async def rpc_call(name, params, **_):
                    if name == "thread/resume":
                        return {"thread": {"id": sid}}
                    if name == "turn/start":
                        pending.set()
                        try:
                            await asyncio.Future()
                        finally:
                            cancelled.set()
                    if name == "turn/interrupt":
                        self.assertEqual(params, {"threadId": sid, "turnId": tid})
                        notify("turn/completed")
                    return {}

                broker.rpc.call = AsyncMock(side_effect=rpc_call)
                broker.rpc.close = AsyncMock()
                reader = asyncio.StreamReader()
                request = {"cwd": config, "role": "sol", "prompt": "Check disconnect", "session_id": sid}
                running = asyncio.create_task(broker.run_turn(request, reader))
                try:
                    async with asyncio.timeout(2):
                        await pending.wait()
                        reader.feed_eof()
                        await cancelled.wait()
                        notify(method)
                        response = await running
                finally:
                    reader.feed_eof()
                    if not running.done():
                        await asyncio.wait_for(running, 2)
                self.assertEqual(response, {"status": 75, "anomaly_reason": "client_disconnect"})
                expected = ["thread/resume", "turn/start"]
                if method == "turn/started":
                    expected.append("turn/interrupt")
                self.assertEqual([entry.args[0] for entry in broker.rpc.call.await_args_list],
                                 [*expected, "thread/unsubscribe"])
                broker.rpc.close.assert_not_awaited()
                with session_busy_lock(config, sid):
                    self.assertEqual((broker.active, broker.turns, broker.rpc.routes), (0, set(), {}))

    async def test_client_eof_interrupts_the_turn_and_releases_broker_state(self):
        pool = bbx_codex_pool
        config = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with patch.object(pool, "config_revision", return_value=[]):
            broker = pool.Broker(config, "codex", config)
        sid, turn_id = str(uuid4()), "turn-1"
        request = {"cwd": config, "role": "sol", "prompt": "Check disconnect", "session_id": sid}
        turn_started = asyncio.Event()

        async def rpc_call(method, params, **_):
            if method == "thread/resume":
                return {"thread": {"id": sid}}
            if method == "turn/start":
                turn_started.set()
                return {"turn": {"id": turn_id}}
            if method == "turn/interrupt":
                broker.rpc.dispatch({"method": "turn/completed", "params": {
                    "threadId": sid, "turn": {"id": turn_id, "status": "interrupted"},
                }})
            return {}

        broker.rpc.call = AsyncMock(side_effect=rpc_call)
        reader = asyncio.StreamReader()
        running = asyncio.create_task(broker.run_turn(request, reader))
        try:
            await asyncio.wait_for(turn_started.wait(), 2)
            self.assertEqual(broker.active, 1)
        finally:
            reader.feed_eof()
            response = await asyncio.wait_for(running, 2)
        self.assertEqual(response, {"status": 75, "anomaly_reason": "client_disconnect"})
        self.assertEqual([entry.args[0] for entry in broker.rpc.call.await_args_list],
                         ["thread/resume", "turn/start", "turn/interrupt", "thread/unsubscribe"])
        with session_busy_lock(config, sid):
            self.assertEqual((broker.active, broker.turns, broker.rpc.routes), (0, set(), {}))

    async def test_status_stop_run_does_not_fall_back_while_active_turns_drain(self):
        pool = bbx_codex_pool
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory)
            with patch.object(pool, "config_revision", return_value=[]):
                broker = pool.Broker(config, "codex", config)
            broker.active = 1

            async def exchange(action, **params):
                reader = asyncio.StreamReader()
                reader.feed_data(json.dumps({"token": broker.token, "action": action, **params}).encode() + b"\n")
                writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
                await broker.session(reader, writer)
                return json.loads(writer.write.call_args.args[0])

            status = await exchange("status")
            self.assertEqual((status["stopping"], status["active_turns"]), (False, 1))
            self.assertEqual(status["proxy_digest"], "")
            broker.run_turn = AsyncMock()
            replaced = await exchange("run", codex=broker.executable + "-previous")
            self.assertEqual((replaced["status"], replaced["fallback"]), (75, False))
            broker.proxy_digest = "digest-b"
            mismatched_proxy = await exchange("run", proxy_digest="digest-a")
            self.assertEqual((mismatched_proxy["status"], mismatched_proxy["fallback"],
                              mismatched_proxy["anomaly_reason"]), (75, False, "pool_draining"))
            stopping = await exchange("stop")
            self.assertEqual((stopping["stopping"], stopping["active_turns"]), (True, 1))
            response = await exchange("run")
            broker.run_turn.assert_not_awaited()
            self.assertEqual((response["status"], response["fallback"], response["anomaly_reason"]),
                             (75, False, "pool_draining"))

            with (patch.object(pool, "control", return_value=stopping) as control,
                  patch.object(pool, "socket_exchange") as connect):
                self.assertEqual(pool.run_request(config, "codex", config, {}), response)
                control.assert_called_once_with(config, "status")
                connect.assert_not_called()


class TestPoolTransport(unittest.IsolatedAsyncioTestCase):
    async def test_inbox_exit_cancels_pending_handlers(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        started, cleaned = asyncio.Event(), asyncio.Event()

        async def handler(reader, _):
            await reader.readline()
            try:
                started.set()
                await asyncio.Future()
            finally:
                cleaned.set()

        async with asyncio.timeout(2):
            async with Inbox(directory, handler):
                (directory / "pending.request").write_text("{}\n")
                await started.wait()
        self.assertTrue(cleaned.is_set())

    async def test_file_exchange_timeout_feeds_eof_to_the_handler(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pool = Mock(STATE="state.json")
        pool.read_json.return_value = {"token": "test-token"}
        with patch.dict(os.environ, TEST_POOL_INBOX=str(directory)):
            install(pool)
        observed = asyncio.get_running_loop().create_future()

        async def handler(reader, _):
            request = json.loads(await reader.readline())
            observed.set_result((request, await reader.read()))

        async with Inbox(directory, handler):
            with self.assertRaises(TimeoutError):
                pool.socket_exchange(directory, {"action": "run"}, 0)
            self.assertEqual(await asyncio.wait_for(observed, 2), ({"action": "run", "token": "test-token"}, b""))


class TestPoolHome(unittest.TestCase):
    def test_fresh_invalid_source_does_not_hide_stale_valid_catalog(self):
        for catalog_name in ("catalog_refreshed.json", "catalog_sanitized.json"):
            with self.subTest(catalog=catalog_name), tempfile.TemporaryDirectory() as directory:
                config = Path(directory)
                source, home = config / "source", config / "codex-home"
                source.mkdir()
                home.mkdir()
                (source / "models_cache.json").write_text('{"models": []}')
                catalog = home / catalog_name
                expected = {"models": [{"slug": "test-model", "input_modalities": ["text"]}]}
                catalog.write_text(json.dumps(expected) + "\n")
                stale = time.time() - CACHE_MAX_AGE - 60
                os.utime(catalog, (stale, stale))

                with patch("bbx_pool_home.request_refresh") as refresh:
                    self.assertEqual(prepare_home(config, source, "test-codex", {
                        "bind_host": "127.0.0.1", "bridge_port": 1,
                    }), home)
                refresh.assert_called_once_with(config, "test-codex", home)
                self.assertIn("HTTP_PROXY=http://127.0.0.1:1\n", (home / ".env").read_text())
                self.assertEqual(json.loads((home / "catalog_sanitized.json").read_text()), expected)

    def test_loopback_proxy_environment_brackets_ipv6(self):
        port = 12345
        http = f"http://[::1]:{port}"
        socks = f"socks5h://[::1]:{port}"
        bypass = "localhost,127.0.0.1,::1"
        expected = {
            "HTTP_PROXY": http, "http_proxy": http,
            "HTTPS_PROXY": http, "https_proxy": http,
            "ALL_PROXY": socks, "all_proxy": socks,
            "NO_PROXY": bypass, "no_proxy": bypass,
        }
        for host in (" [::1] ", "0:0:0:0:0:0:0:1", "[0:0:0:0:0:0:0:1]"):
            with self.subTest(host=host):
                self.assertEqual(clean_loopback_proxy_env(host, port), expected)

    def test_loopback_proxy_environment_rejects_invalid_endpoints(self):
        for host, port in (("localhost", 1), ("192.0.2.1", 1), ("::1%lo0", 1),
                           ("[127.0.0.1]", 1), ("[::1", 1),
                           ("127.0.0.1", True), ("127.0.0.1", 0), ("127.0.0.1", 65536)):
            with self.subTest(host=host, port=port), self.assertRaises(ValueError):
                clean_loopback_proxy_env(host, port)

    def test_pool_home_cli_rejects_prepare(self):
        config = self.enterContext(tempfile.TemporaryDirectory())
        result = subprocess.run(
            [sys.executable, "-B", str(RUNTIME / "bbx_pool_home.py"), "prepare", "test-codex", config, "{}"],
            env=dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=config), capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 64, result.stderr)


class TestTurnWatchdog(unittest.IsolatedAsyncioTestCase):
    def turn(self, **limits):
        turn = Turn(None, ROOT, {
            "cwd": ROOT, "role": "sol", "prompt": "check", "max_wall_sec": 0,
            "idle_timeout_sec": 0.06, "tool_max_sec": 1, "max_consec_net_errs": 2, **limits,
        })
        turn.turn_id = "turn"
        return turn

    def notify(self, active_turn, method, **params):
        active_turn.queue.put_nowait({"method": method, "params": {"turnId": active_turn.turn_id, **params}})

    async def test_silent_tool_can_outlast_idle_and_complete(self):
        turn = self.turn()
        item = {"type": "commandExecution", "id": "test"}
        self.notify(turn, "item/started", item=item)
        running = asyncio.create_task(turn.events())
        await asyncio.sleep(0.15)
        self.assertFalse(running.done())
        self.notify(turn, "item/completed", item=item)
        self.notify(turn, "turn/completed", turn={"id": turn.turn_id, "status": "completed"})
        await running
        self.assertEqual((turn.rc, turn.result()["anomaly_reason"]), (0, ""))

    async def test_distinct_watchdog_deadlines(self):
        for active, limits, reason in (
            (False, {}, "idle_timeout"),
            (True, {"tool_max_sec": 0.12}, "tool_deadlock_timeout"),
            (True, {"max_wall_sec": 0.10}, "wall_clock_exceeded"),
        ):
            with self.subTest(reason=reason):
                turn = self.turn(**limits)
                if active:
                    self.notify(turn, "item/started", item={"type": "commandExecution", "id": "test"})
                await turn.events()
                self.assertEqual((turn.rc, turn.result()["anomaly_reason"]), (75, reason))

    async def test_network_retries_need_to_be_consecutive(self):
        turn = self.turn()
        error = {"message": "retrying", "codexErrorInfo": {"responseStreamDisconnected": {}}}
        self.notify(turn, "error", error=error, willRetry=True)
        self.notify(turn, "item/agentMessage/delta", itemId="message", delta="progress")
        self.notify(turn, "error", error=error, willRetry=True)
        self.notify(turn, "error", error=error, willRetry=True)
        await turn.events()
        self.assertEqual((turn.rc, turn.result()["anomaly_reason"]), (75, "upstream_network_errors"))
        self.assertEqual(turn.consec_net_errs, 2)

    async def test_will_retry_counts_without_a_recognized_error_message(self):
        turn = self.turn()
        self.notify(turn, "error", error={"message": "Reconnecting... 1/5"})
        self.notify(turn, "error", error={"message": "Transient upstream failure"}, willRetry=True)
        await turn.events()
        self.assertEqual((turn.rc, turn.result()["anomaly_reason"]), (75, "upstream_network_errors"))

    async def test_disconnect_and_failed_turn_are_distinct(self):
        turn = self.turn()
        turn.queue.put_nowait(None)
        await turn.events()
        self.assertEqual((turn.rc, turn.result()["anomaly_reason"]), (75, "app_server_disconnect"))
        turn = self.turn()
        self.notify(turn, "turn/completed", turn={"id": turn.turn_id, "status": "failed"})
        await turn.events()
        self.assertEqual((turn.rc, turn.result()["anomaly_reason"]), (1, "turn_failed"))


class TestExecSupervisorWatchdog(unittest.TestCase):
    def supervise(self, program, **limits):
        status, metrics = self.supervise_metrics(program, **limits)
        return status, metrics["anomaly_reason"]

    def supervise_metrics(self, program, **limits):
        with tempfile.TemporaryDirectory(prefix="bbx-supervisor-test-") as directory:
            root = Path(directory)
            prompt, metrics = root / "prompt", root / "metrics.json"
            prompt.write_text("check")
            (root / ".env").touch()
            env = {name: value for name, value in os.environ.items() if not name.startswith("CODEX_")}
            env.update(CODEX_HOME=directory, BBX_FALLBACK_METRICS=str(metrics), **limits)
            proc = subprocess.run(
                [sys.executable, "-B", str(RUNTIME / "bbx_exec_supervisor.py"), str(prompt), directory,
                 str(root / "sid"), sys.executable, "-c", program],
                env=env, capture_output=True, text=True, timeout=5,
            )
            self.assertTrue(metrics.is_file(), proc.stderr)
            return proc.returncode, json.loads(metrics.read_text())

    def test_only_tool_output_bytes_are_counted_and_usage_accepts_both_casings(self):
        agent = {"type": "agent_message", "id": "agent", "text": "answer", "aggregated_output": "answer"}
        command = {"type": "command_execution", "id": "cmd", "aggregated_output": "余量"}
        for items, usage, size in (
            ([agent], {"output_tokens": 2}, 0),
            ([agent, command, command], {"output_tokens": 2, "input_tokens": 10, "cached_input_tokens": 9},
             len("余量".encode())),
            ([agent, {"type": "commandExecution", "id": "cmd", "aggregatedOutput": "余量"}],
             {"outputTokens": 2, "inputTokens": 10, "cachedInputTokens": 9}, len("余量".encode())),
        ):
            with self.subTest(usage=usage):
                events = [{"type": "item.completed", "item": item} for item in items]
                events.append({"type": "turn.completed", "usage": usage})
                program = (
                    "import json, sys\n"
                    "print('plain stdout')\n"
                    "print('stderr diagnostic ' * 2048, file=sys.stderr, end='')\n"
                    f"for event in {events!r}: print(json.dumps(event))\n"
                )
                status, metrics = self.supervise_metrics(program)
                self.assertEqual((status, metrics["output_tokens"], metrics["suppressed_output_bytes"]), (0, 2, size))
                if len(usage) == 1:
                    self.assertEqual((metrics["input_tokens"], metrics["cached_input_tokens"]), (0, 0))
                    self.assertNotIn("cache_hit_rate", metrics)
                else:
                    self.assertEqual((metrics["input_tokens"], metrics["cached_input_tokens"], metrics["cache_hit_rate"]),
                                     (10, 9, 90.0))

    def test_silent_tools_outlast_idle_and_release_it_when_completed(self):
        limits = {"CODEX_IDLE_TIMEOUT_SEC": "0.50", "CODEX_TOOL_MAX_SEC": "3"}
        for kind in ("command_execution", "commandExecution", "mcp_tool_call", "collab_tool_call"):
            item = {"id": "test", "type": kind}
            start = json.dumps({"type": "item.started", "item": item})
            end = json.dumps({"type": "item.completed", "item": item})
            program = f"import time; print({start!r}, flush=True); time.sleep(0.8); print({end!r}, flush=True)"
            with self.subTest(kind=kind):
                self.assertEqual(self.supervise(program, **limits), (0, ""))
        self.assertEqual(self.supervise(program + "; time.sleep(2)", **limits), (75, "idle_timeout"))

    def test_distinct_watchdog_deadlines(self):
        active = 'import time; print(\'{"type":"item.started","item":{"type":"mcp_tool_call","id":"test"}}\', flush=True); time.sleep(2)'
        for program, limits, reason in (
            ("import time; time.sleep(2)", {"CODEX_IDLE_TIMEOUT_SEC": "0.10"}, "idle_timeout"),
            (active, {"CODEX_TOOL_MAX_SEC": "0.25"}, "tool_deadlock_timeout"),
            (active, {"CODEX_MAX_WALL_SEC": "0.25"}, "wall_clock_exceeded"),
        ):
            with self.subTest(reason=reason, limits=limits):
                self.assertEqual(self.supervise(program, **limits), (75, reason))

    def test_network_watchdog_uses_only_the_consecutive_error_limit(self):
        program = "import sys; print('ERROR: Reconnecting...\\n' * 2 + 'later progress', file=sys.stderr)"
        aborted = (75, "upstream_network_errors")
        for limits, expected in (
            ({"CODEX_MAX_NET_ERRS": "2"}, (0, "")),
            ({"CODEX_MAX_CONSEC_NET_ERRS": "", "CODEX_MAX_NET_ERRS": "2"}, (0, "")),
            ({"CODEX_MAX_CONSEC_NET_ERRS": "2"}, aborted),
            ({"CODEX_MAX_CONSEC_NET_ERRS": "2", "CODEX_MAX_NET_ERRS": "9"}, aborted),
        ):
            with self.subTest(limits=limits):
                self.assertEqual(self.supervise(program, **limits), expected)

    def test_rollout_growth_keeps_a_turn_alive_without_stdout(self):
        program = """
import json
from pathlib import Path
import time

sid = "04b1b4bd-6f40-47e5-a1f7-462a0f2678dc"
rollout = Path(f"sessions/2026/01/01/rollout-{sid}.jsonl")
rollout.parent.mkdir(parents=True)
rollout.touch()
print(json.dumps({"type": "thread.started", "thread_id": sid}), flush=True)
for _ in range(7):
    time.sleep(0.07)
    with rollout.open("a") as file:
        file.write("{}\\n")
"""
        self.assertEqual(self.supervise(program, CODEX_IDLE_TIMEOUT_SEC="0.25"), (0, ""))


class PoolFixture:
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="bbx-pool-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.config = self.root / ("config-" + "long" * 20)
        self.config.mkdir(mode=0o700)
        self.target = self.root / "wt-worker"
        self.target.mkdir()
        self.host_repo = self.root / "host-repo"
        self.host_repo.mkdir()
        self.reader_target = self.root / "review-target"
        self.reader_target.mkdir()
        self.source = self.root / "source"
        self.source.mkdir()
        self.fake = ROOT / "scripts" / "bbx_capture" / "fake_codex.py"
        self.cache = self.source / "models_cache.json"
        self.cache.write_text(json.dumps({"models": [{
            "slug": ROLE_DEFAULTS["sol"][0], "input_modalities": ["text", "image"],
            "include_skills_usage_instructions": True, "include_plugin_usage_instructions": True,
            "include_apps_usage_instructions": True, "additional_speed_tiers": ["ultrafast", "fast"],
        }]}))
        self.proxy = {"bind_host": DEFAULT_BBX_PROXY_HOST, "proxy_port": DEFAULT_BBX_PROXY_PORT}
        home = self.root / "home"
        home.mkdir()
        self.fake_cli = self.root / "codex"
        self.fake_cli.write_text(f"#!{sys.executable}\n" + FAKE_CLI)
        self.fake_cli.chmod(0o700)
        self.env = dict(
            os.environ, HOME=str(home), CODEX_BIN=str(self.fake_cli), CODEX_HOME=str(self.source),
            TMPDIR=str(self.root), TMPDIR_HOST=str(self.root),
            CODEX_BLACKBOX_CONFIG_DIR=str(self.config), CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"),
            FAKE_ROOT=str(self.root), CODEX_MAX_WALL_SEC="8", CODEX_IDLE_TIMEOUT_SEC="4",
            BBX_PROXY_HOST=self.proxy["bind_host"], BBX_PROXY_PORT=str(self.proxy["proxy_port"]),
            BBX_PROXY_TCP_TIMEOUT_MS=str(DEFAULT_PROXY_TCP_TIMEOUT_MS), TEST_FAKE_CODEX=str(self.fake),
        )
        for name in ("BBX_FAKE_SCENARIO", "CODEX_SOL_MODEL", "CODEX_ASTRA_MODEL"):
            self.env.pop(name, None)
        self.runtime = self.root / "plugin" / "runtime"
        self.runtime.mkdir(parents=True)
        self.pool_script = self.runtime / "bbx_codex_pool.py"
        self.native_transport = self.check_socket_bind()
        if self.native_transport:
            self.pool_script.symlink_to(RUNTIME / self.pool_script.name)
        else:
            self.pool_script.write_text(POOL_LAUNCHER)
            self.env.update(TEST_REAL_POOL=str(RUNTIME / self.pool_script.name),
                            TEST_FIXTURES=str(Path(__file__).resolve().parent),
                            TEST_POOL_INBOX=str(self.root / "inbox"))
        self.env.update(TEST_PLUGIN=str(PLUGIN), TEST_RUNTIME=str(self.runtime))
        subprocess.run(["git", "init", "--quiet", "--template=", str(self.reader_target)],
                       env=self.env, check=True, capture_output=True)
        self.addCleanup(self.stop_pool)

    def check_socket_bind(self):
        try:
            with tempfile.TemporaryDirectory(prefix="bbx-sock-", dir="/tmp") as directory:
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as test:
                    test.bind(str(Path(directory) / "probe.sock"))
            return True
        except OSError:
            return False

    def pool_command(self, *args, **kwargs):
        return subprocess.run([sys.executable, "-B", str(self.pool_script), *args],
                              env=self.env, text=True, capture_output=True, timeout=28, **kwargs)

    def stop_pool(self):
        self.pool_command("stop", "--wait", "5")

    def task(self, text):
        with tempfile.NamedTemporaryFile(dir=self.root, suffix=".md", mode="w", delete=False) as prompt:
            prompt.write(text)
        return prompt.name

    def command(self, *args):
        return [sys.executable, "-B", "-c", ADAPTER_ENTRY, *map(str, args)]

    def invoke(self, *args):
        return subprocess.run(self.command(*args), env=self.env, text=True, capture_output=True, timeout=28)

    def worker(self, text, session="", tier="sol"):
        result = self.invoke("worker", tier, self.target, self.host_repo, self.task(text), session)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def review_command(self, text, *options):
        return self.command("review", self.reader_target, "--prompt", self.task(text), *options)

    def review(self, text, *options):
        result = subprocess.run(self.review_command(text, *options), env=self.env, text=True,
                                capture_output=True, timeout=28)
        self.assertEqual(result.returncode, 0, result)
        return json.loads(result.stdout)

    def rpc(self, method):
        return [message for line in (self.root / "rpc.jsonl").read_text().splitlines()
                if (message := json.loads(line)).get("method") == method]

    def stats(self):
        result = self.invoke("probe", "--stats")
        self.assertEqual(result.returncode, 0, result)
        return json.loads(result.stdout)


class TestPoolAndProbes(PoolFixture, unittest.TestCase):
    def test_non_object_pool_state_is_replaced_on_start(self):
        path = self.config / bbx_codex_pool.STATE
        for value in ([], None, "invalid"):
            with self.subTest(value=value):
                path.write_text(json.dumps(value))
                with self.assertRaises(bbx_codex_pool.PoolUnavailable):
                    bbx_codex_pool.socket_exchange(self.config, {"action": "run"}, 1)
                status = subprocess.run(
                    [sys.executable, "-B", str(RUNTIME / self.pool_script.name), "status"],
                    env=self.env, check=True, capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(json.loads(status.stdout), {"running": False})
                self.assertEqual(json.loads(path.read_text()), value)
                # The file transport also reads pool state, so start the broker directly
                # for this case and exercise the production serve path on both transports.
                home = self.config / "codex-home"
                home.mkdir(exist_ok=True)
                for name in (".env", "config.toml", "catalog_sanitized.json"):
                    (home / name).touch()
                argv = [sys.executable, "-B", str(self.pool_script), "serve", "--codex", str(self.fake_cli)]
                with subprocess.Popen(argv, env=self.env, stderr=subprocess.PIPE, text=True) as broker:
                    try:
                        deadline = time.monotonic() + 5
                        while time.monotonic() < deadline and broker.poll() is None:
                            current = bbx_codex_pool.read_json(path)
                            if isinstance(current, dict):
                                break
                            time.sleep(.02)
                        current = bbx_codex_pool.read_json(path)
                        self.assertIsInstance(current, dict)
                        self.assertEqual(current["pid"], broker.pid)
                        self.assertEqual(json.loads(self.pool_command("status").stdout)["pid"], broker.pid)
                    finally:
                        if broker.poll() is None:
                            broker.terminate()
                        try:
                            broker.communicate(timeout=5)
                        except subprocess.TimeoutExpired:
                            broker.kill()
                            broker.communicate()
                            raise
                self.assertFalse(path.exists())

    def test_malformed_notifications_preserve_the_turn_and_valid_usage(self):
        result = self.worker("malformed notifications")
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["metrics"]["output_tokens"], 7)
        self.assertEqual(result["metrics"]["suppressed_output_bytes"], 0)
        self.assertTrue(self.worker("next turn")["metrics"]["pool_hit"])
        self.assertEqual(len(self.rpc("initialize")), 1)

    def test_disconnect_during_turn_start_keeps_concurrent_client_and_pool_alive(self):
        self.assertTrue(self.worker("warm up")["ok"])
        state = json.loads((self.config / bbx_codex_pool.STATE).read_text())
        argv = self.command("worker", "sol", self.target, self.host_repo, self.task("paired healthy"), "")
        prompt = "disconnect during turn start"
        request = {"action": "run", "token": state["token"], "cwd": str(self.target), "role": "sol", "prompt": prompt}
        payload = (json.dumps(request) + "\n").encode()

        def wait_for_rpc(method, matches):
            deadline = time.monotonic() + 7
            while time.monotonic() < deadline:
                for message in self.rpc(method):
                    if matches(message["params"]):
                        return message["params"]
                time.sleep(.02)
            self.fail(f"Timed out waiting for {method}")

        with subprocess.Popen(argv, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as job:
            try:
                wait_for_rpc("turn/start", lambda params: params["input"][0]["text"] == "paired healthy")
                if self.native_transport:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                        client.settimeout(2)
                        client.connect(state["socket_path"])
                        client.sendall(payload)
                        pending = wait_for_rpc("turn/start", lambda params: params["input"][0]["text"] == prompt)
                else:
                    request_path = Path(self.env["TEST_POOL_INBOX"]) / "disconnect.request"
                    temporary = request_path.with_suffix(".tmp")
                    temporary.write_bytes(payload)
                    temporary.replace(request_path)
                    try:
                        pending = wait_for_rpc("turn/start", lambda params: params["input"][0]["text"] == prompt)
                    finally:
                        request_path.with_suffix(".eof").touch()

                wait_for_rpc("thread/unsubscribe", lambda params: params["threadId"] == pending["threadId"])
                self.assertEqual(self.rpc("turn/interrupt"), [])
                self.assertEqual(json.loads(self.pool_command("status").stdout)["pid"], state["pid"])
                self.assertTrue(self.worker("paired release")["ok"])
                output, stderr = job.communicate(timeout=5)
                self.assertEqual(job.returncode, 0, stderr)
                self.assertEqual(json.loads(output)["exit_code"], 0, output)
            finally:
                if job.poll() is None:
                    job.kill()
                    job.communicate()
        self.assertEqual(json.loads(self.pool_command("status").stdout)["pid"], state["pid"])
        self.assertEqual(len(self.rpc("initialize")), 1)

    def test_warm_pool_restarts_for_a_different_canonical_executable(self):
        self.assertTrue(self.worker("warm up")["ok"])
        first = json.loads(self.pool_command("status").stdout)
        self.assertEqual(first["codex"], str(self.fake_cli.resolve()))

        alias = self.root / "codex-alias"
        alias.symlink_to(self.fake_cli)
        self.env["CODEX_BIN"] = str(alias)
        self.assertTrue(self.worker("same executable")["metrics"]["pool_hit"])

        replacement = self.root / "codex-replacement"
        shutil.copy2(self.fake_cli, replacement)
        alias.unlink()
        alias.symlink_to(replacement)
        result = self.worker("different executable")
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["metrics"]["pool_hit"])
        second = json.loads(self.pool_command("status").stdout)
        self.assertEqual(second["codex"], str(replacement.resolve()))
        self.assertNotEqual(first["pid"], second["pid"])
        self.assertEqual(len(self.rpc("initialize")), 2)

    def test_proxy_change_rejects_new_turn_while_active_and_restarts_when_idle(self):
        self.assertTrue(self.worker("warm up")["ok"])
        first = json.loads(self.pool_command("status").stdout)
        home = self.config / "codex-home"
        self.assertEqual(first["proxy_digest"], bbx_codex_pool.proxy_digest(home))
        self.assertTrue(first["proxy_digest"])
        old_port = self.env["BBX_PROXY_PORT"]
        new_port = str(int(old_port) + 1)
        argv = self.command("worker", "sol", self.target, self.host_repo, self.task("paired held"), "")
        with subprocess.Popen(argv, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as job:
            try:
                log = self.root / "rpc.jsonl"
                deadline = time.monotonic() + 4
                while "paired held" not in log.read_text() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertIn("paired held", log.read_text())

                self.env["BBX_PROXY_PORT"] = new_port
                result = self.worker("new proxy")
                self.assertEqual((result["exit_code"], result["reason"]), (75, "pool_draining"), result)
                self.assertIn("proxy endpoint changed", result["detail"])
                active = json.loads(self.pool_command("status").stdout)
                self.assertEqual((active["pid"], active["proxy_digest"], active["stopping"]),
                                 (first["pid"], first["proxy_digest"], False))
                self.assertNotEqual(active["proxy_digest"], bbx_codex_pool.proxy_digest(home))

                self.env["BBX_PROXY_PORT"] = old_port
                self.assertTrue(self.worker("paired release")["ok"])
                output, stderr = job.communicate(timeout=5)
                self.assertEqual(job.returncode, 0, stderr)
                self.assertTrue(json.loads(output)["ok"])
            finally:
                if job.poll() is None:
                    job.kill()
                    job.communicate()

        self.env["BBX_PROXY_PORT"] = new_port
        restarted = self.worker("new proxy")
        self.assertTrue(restarted["ok"], restarted)
        self.assertFalse(restarted["metrics"]["pool_hit"])
        second = json.loads(self.pool_command("status").stdout)
        self.assertNotEqual(second["pid"], first["pid"])
        self.assertEqual(second["proxy_digest"], bbx_codex_pool.proxy_digest(home))
        self.assertNotEqual(second["proxy_digest"], first["proxy_digest"])

    def test_warm_pool_uses_client_models_and_tiers(self):
        self.assertTrue(self.worker("warm up")["ok"])
        self.env.update(CODEX_SOL_MODEL="custom-worker", CODEX_ASTRA_MODEL="custom-sol-preview")
        astra = self.worker("astra override", tier="astra")
        sol = self.review("sol alias override", "--model", "sol")
        explicit_request = {"role": "reviewer", "cwd": str(self.reader_target), "readonly": True,
                            "prompt": "explicit tier", "model": "custom-model", "service_tier": "flex"}
        explicit = json.loads(self.pool_command("run", input=json.dumps(explicit_request)).stdout)
        self.assertEqual(explicit["status"], 0, explicit)
        for result, thread, turn, model, tier in zip(
            (astra, sol, explicit), self.rpc("thread/start")[-3:], self.rpc("turn/start")[-3:],
            ("custom-sol-preview", "custom-worker", "custom-model"),
            (ROLE_DEFAULTS["astra"][2], ROLE_DEFAULTS["sol"][2], "flex"), strict=True,
        ):
            metrics = result["metrics"]
            self.assertTrue(metrics["pool_hit"], result)
            self.assertEqual((metrics["model"], metrics["requested_tier"]), (model, tier))
            self.assertEqual((thread["params"]["model"], thread["params"]["serviceTier"]), (model, tier))
            self.assertEqual(turn["params"]["serviceTier"], tier)
        self.assertEqual(len(self.rpc("initialize")), 1)

    def test_rejected_turn_start_keeps_a_concurrent_turn_and_server_alive(self):
        self.assertTrue(self.worker("warm up")["ok"])
        before = json.loads(self.pool_command("status").stdout)
        argv = self.command("worker", "sol", self.target, self.host_repo, self.task("paired healthy"), "")
        with subprocess.Popen(argv, env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as job:
            try:
                log = self.root / "rpc.jsonl"
                deadline = time.monotonic() + 4
                while "paired healthy" not in log.read_text() and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertIn("paired healthy", log.read_text())

                rejected = self.worker("reject turn start")
                self.assertEqual((rejected["exit_code"], rejected["reason"]), (75, "turn_failed"), rejected)
                self.assertIn("-32602: Invalid turn parameters", rejected["detail"])
                self.assertEqual(self.rpc("turn/interrupt"), [])
                self.assertTrue(self.worker("paired release")["ok"])
                output, stderr = job.communicate(timeout=5)
                self.assertEqual(job.returncode, 0, stderr)
                self.assertEqual(json.loads(output)["exit_code"], 0, output)
            finally:
                if job.poll() is None:
                    job.kill()
                    job.communicate()
        after = json.loads(self.pool_command("status").stdout)
        self.assertEqual(after["pid"], before["pid"])
        self.assertEqual(len(self.rpc("initialize")), 1)

    def test_warm_pool_uses_changed_watchdog_limits_on_each_request(self):
        first = self.worker("hello")
        self.assertTrue(first["ok"], first)
        pid = json.loads(self.pool_command("status").stdout)["pid"]
        self.env.update(CODEX_MAX_WALL_SEC="", CODEX_IDLE_TIMEOUT_SEC="0.14",
                        CODEX_TOOL_MAX_SEC="0.8", CODEX_MAX_CONSEC_NET_ERRS="2")

        def run_case(prompt, status, reason):
            request = {"cwd": str(self.target), "role": "sol", "prompt": "watchdog " + prompt}
            run = self.pool_command("run", input=json.dumps(request))
            self.assertEqual(run.returncode, 0, run.stderr)
            response = json.loads(run.stdout)
            self.assertTrue(response["metrics"]["pool_hit"])
            self.assertEqual((response["status"], response["anomaly_reason"]), (status, reason))

        run_case("command", 0, "")
        run_case("idle", 75, "idle_timeout")
        run_case("network", 75, "upstream_network_errors")
        self.env["CODEX_TOOL_MAX_SEC"] = "0.24"
        run_case("deadlock", 75, "tool_deadlock_timeout")
        self.env["CODEX_MAX_WALL_SEC"] = "0.12"
        run_case("deadlock", 75, "wall_clock_exceeded")
        self.assertEqual(json.loads(self.pool_command("status").stdout)["pid"], pid)

    def test_stale_catalog_schedules_one_background_refresh(self):
        old = time.time() - CACHE_MAX_AGE - 60
        os.utime(self.cache, (old, old))
        with patch.dict(os.environ, self.env):
            home = prepare_home(self.config, self.source, str(self.fake), self.proxy)
            stamp = (self.config / "catalog_refresh_attempt").stat().st_mtime_ns
            prepare_home(self.config, self.source, str(self.fake), self.proxy)
        self.assertEqual((self.config / "catalog_refresh_attempt").stat().st_mtime_ns, stamp)
        deadline = time.monotonic() + 5
        while not (home / "catalog_refreshed.json").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((home / "catalog_refreshed.json").is_file())

    def test_multiplex_tiers_silence_and_probe_metrics(self):
        sol_model, _, sol_tier = ROLE_DEFAULTS["sol"]
        astra_model, astra_effort, astra_tier = ROLE_DEFAULTS["astra"]
        review_effort = ROLE_DEFAULTS["reviewer"][1]
        audit_effort = ROLE_DEFAULTS["plan-audit"][1]
        first = self.worker("stream")
        self.assertEqual((first["ok"], first["summary"]), (True, "final stream"), first)
        self.assertNotIn("intermediate", first["raw_text"])
        jobs = []
        try:
            for argv in (
                self.command("worker", "astra", self.target, self.host_repo, self.task("paired astra"), ""),
                self.review_command("paired review", "--effort", review_effort, "--model", "sol"),
            ):
                jobs.append(subprocess.Popen(argv, env=self.env, text=True,
                                             stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            results = [job.communicate(timeout=12) for job in jobs]
        finally:
            for job in jobs:
                if job.poll() is None:
                    job.kill()
                    job.communicate()
        self.assertEqual([job.returncode for job in jobs], [0, 0], results)
        worker, review_result = [json.loads(output) for output, _ in results]
        self.assertTrue(worker["ok"], worker)
        self.assertEqual((worker["summary"], review_result["raw_text"]), ("final paired astra", "final paired review"))
        self.assertTrue(all("intermediate" not in error for _, error in results))
        initializes = self.rpc("initialize")
        self.assertEqual(len(initializes), 1)
        version = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))["version"]
        self.assertEqual(initializes[0]["params"]["clientInfo"]["version"], version)
        starts = [entry["params"] for entry in self.rpc("thread/start")]
        sol, astra = (next(item for item in starts if item["cwd"] == str(self.target) and item["model"] == model)
                      for model in (sol_model, astra_model))
        review = next(item for item in starts if item["cwd"] != str(self.target))
        self.assertEqual((sol["serviceTier"], sol["permissions"]), (sol_tier, "bbx_isolated"))
        self.assertEqual((astra["serviceTier"], astra["config"]["model_reasoning_effort"]), (astra_tier, astra_effort))
        tmp = self.target / ".task-tmp" / ".tmp"
        worker_env = worker_shell_env(self.target)
        for worker in (sol, astra, review):
            self.assertEqual(worker["approvalPolicy"], "on-request")
            worker_tmp = Path(worker["cwd"]) / ".task-tmp" / ".tmp"
            expected = {key: value.replace(str(tmp), str(worker_tmp), 1)
                        for key, value in worker_env.items()}
            self.assertEqual(worker["config"]["shell_environment_policy"], {"set": expected})
            self.assertIsNot(worker["config"].get("features", {}).get("multi_agent"), False)
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        self.assertEqual((review["model"], review["serviceTier"], review["permissions"]),
                         (sol_model, sol_tier, "bbx_isolated"))
        self.assertEqual(review_result["metrics"]["model"], sol_model)
        self.assertEqual(review["config"]["project_doc_max_bytes"], 0)
        review_path = Path(review["cwd"])
        self.assertEqual(review_path.parent.parent, self.root)
        self.assertFalse(review_path.parent.exists())
        self.assertIn("BBX V9.0", sol["developerInstructions"])
        self.assertIn("仅在派工明确授权时新增外部依赖", sol["developerInstructions"])
        self.assertIn("一次性隔离副本", review["developerInstructions"])
        self.assertTrue(all(msg["params"]["input"][0]["type"] == "text" for msg in self.rpc("turn/start")))
        stats = self.stats()
        self.assertEqual(stats["pool_hits"], 2)
        self.assertEqual(stats["suppressed_output_bytes"], len(STREAM.encode()))
        self.assertEqual(stats["output_tokens"], 42)
        self.assertEqual(stats["subagent_spawns"], 1)
        self.assertTrue(stats["samples"], stats)
        for run in stats["samples"]:
            self.assertIn("spawn_ms", run["metrics"])
            self.assertGreaterEqual(run["metrics"]["spawn_ms"], 0)
        self.assertNotIn(str(self.root), json.dumps(stats))
        state = json.loads((self.config / "pool_state.json").read_text())
        path = Path(state["socket_path"])
        if self.native_transport:
            self.assertLessEqual(len(os.fsencode(path)), 90)
            self.assertTrue(stat.S_ISSOCK(path.stat().st_mode))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertNotEqual(path.parent, self.config)
        resumed = self.review("review again", "--session", review_result["session_id"],
                              "--effort", review_effort, "--model", "custom:review-v1")
        self.assertEqual(resumed["raw_text"], "final review again")
        resume = self.rpc("thread/resume")[-1]["params"]
        self.assertEqual((resume["permissions"], resume["approvalPolicy"]), ("bbx_isolated", "on-request"))
        self.assertEqual(resume["cwd"], review["cwd"])
        self.assertEqual(resume["config"], review["config"])
        self.assertEqual((resume["model"], resume["serviceTier"], resumed["metrics"]["model"]),
                         ("custom:review-v1", astra_tier, "custom:review-v1"))
        self.assertFalse(review_path.parent.exists())
        audit = self.review("plan audit", "--mode", "plan-audit")
        self.assertIn("Target Plan Document", audit["raw_text"])
        starts_after_audit = self.rpc("thread/start")
        self.assertEqual(len(starts_after_audit), len(starts) + 1)
        audit_start = starts_after_audit[-1]["params"]
        self.assertEqual((audit_start["cwd"], audit_start["permissions"], audit_start["approvalPolicy"]),
                         (str(self.reader_target), "bbx_readonly", "never"))
        self.assertIn("只读", audit_start["developerInstructions"])
        self.assertEqual(audit_start["config"], {
            "model_reasoning_effort": audit_effort, "project_doc_max_bytes": 0, "features": {"multi_agent": False},
        })
        self.assertFalse((self.reader_target / ".task-tmp").exists())

    def test_approval_matrix_batches_worker_start_resume_and_reviewer(self):
        red_commands = (
            "git push origin main", "sudo true", f"cat {self.host_repo}/settings",
            "cat ../wt-other/file.txt", f"rm -rf {self.root}/outside", 'rm -rf "$HOME/foo"',
        )
        allowed = {"network": {"enabled": True}, "fileSystem": {"write": [str(self.target / "output")]}}
        initial = (
            (APPROVAL, {"command": "python3 lint.py"}, "accepted"),
            (PERMISSIONS, {"permissions": allowed}, {"permissions": allowed}),
            (PERMISSIONS, {"permissions": {"fileSystem": {"read": [str(self.host_repo / "README.md")]}}},
             {"permissions": {}}),
            (PERMISSIONS, {"permissions": {"fileSystem": {"entries": [
                {"path": {"type": "path", "path": str(self.target / ".git")}, "access": "read"},
            ]}}}, {"permissions": {}}),
        )
        resumed = (
            (APPROVAL, {"command": "python3 -m unittest"}, "accepted"),
            (APPROVAL, {"command": "rm -rf build/test-output"}, "accepted"),
            *((APPROVAL, {"command": command}, "denied") for command in red_commands),
        )
        reviewer = (
            (APPROVAL, {"command": "cat file.txt"}, "denied"),
            (PERMISSIONS, {"permissions": allowed}, {"permissions": {}}),
        )

        def prompt(cases):
            return "approvals " + json.dumps([(method, request) for method, request, _ in cases])

        def assert_decisions(result, cases):
            self.assertTrue(result["ok"], result)
            decisions = json.loads(result.get("summary") or result["raw_text"])
            self.assertEqual(len(decisions), len(cases))
            for (method, request, expected), decision in zip(cases, decisions):
                with self.subTest(method=method, request=request):
                    self.assertEqual(decision, expected)

        started = self.worker(prompt(initial))
        assert_decisions(started, initial)
        sid = started["session_id"]
        assert_decisions(self.worker(prompt(resumed), sid), resumed)
        (self.reader_target / "link").symlink_to("file.txt")
        assert_decisions(self.review(prompt(reviewer), "--mode", "plan-audit"), reviewer)

        stats = self.stats()
        self.assertEqual((stats["approval_green"], stats["approval_red"]), (4, len(red_commands) + 4))
        self.assertCountEqual(
            [(sample["metrics"]["approval_green"], sample["metrics"]["approval_red"]) for sample in stats["samples"]],
            [(2, 2), (2, len(red_commands)), (0, 2)],
        )
        self.assertFalse(self.rpc("turn/interrupt"))
        self.assertEqual(len(self.rpc("thread/start")), 2)
        resume_call, = self.rpc("thread/resume")
        resume = resume_call["params"]
        self.assertEqual(resume["threadId"], sid)
        self.assertEqual((resume["permissions"], resume["approvalPolicy"]), ("bbx_isolated", "on-request"))
        self.assertEqual(resume["config"]["shell_environment_policy"], {"set": worker_shell_env(self.target)})

    def test_legacy_pending_session_resumes_in_pool_and_fallback(self):
        first = self.worker("hello")
        self.assertTrue(first["ok"], first)
        sid = first["session_id"]
        state = self.config / "pool-sessions" / f"{sid}.json"
        original = json.loads(state.read_text())
        legacy = {**original, "pending": {"request_id": "old"}, "grant": {"decision": "deny"}}
        state.write_text(json.dumps(legacy))
        resumed = self.worker("approval python3 lint.py", sid)
        self.assertEqual((resumed["ok"], resumed["summary"]), (True, "accepted"), resumed)
        self.assertEqual(json.loads(state.read_text()), original)

        state.write_text(json.dumps(legacy))
        self.stop_pool()
        (self.root / "rpc-disabled").touch()
        tmp = self.target / ".task-tmp" / ".tmp"
        shutil.rmtree(tmp)
        resumed = self.worker("hello", sid)
        self.assertEqual((resumed["ok"], resumed["summary"]), (True, "fallback-final"), resumed)
        argv = json.loads((self.root / "exec_args.json").read_text())
        self.assertIn("resume", argv)
        self.assertIn(sid, argv)
        overrides = dict(arg.removeprefix("shell_environment_policy.set.").split("=", 1)
                         for arg in argv if arg.startswith("shell_environment_policy.set."))
        self.assertEqual({key: json.loads(value) for key, value in overrides.items()}, worker_shell_env(self.target))
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)

    def test_review_delta_probe_stats_checks_health_and_projects_pool(self):
        cold = self.stats()
        self.assertEqual(cold["health"], {"cli": True, "proxy": True})
        self.assertEqual(cold["pool"], {"running": False, "stopping": False, "active_turns": 0, "pid": None})
        self.assertTrue((self.root / "proxy-health").exists())
        self.assertEqual((self.root / "cli-health").read_text().splitlines(), ["--help"])
        self.assertTrue(self.worker("stream")["ok"])
        warm = self.stats()
        daemon = json.loads(self.pool_command("status").stdout)
        self.assertEqual(warm["pool"], {key: daemon[key] for key in ("running", "stopping", "active_turns", "pid")})
        self.assertNotIn(str(self.root), json.dumps(warm))
        for name in ("cli-unhealthy", "proxy-unhealthy"):
            marker = self.root / name
            marker.touch()
            result = self.invoke("probe", "--stats")
            self.assertEqual(result.returncode, 1, result)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["phase"], "preflight")
            self.assertEqual(payload["health"], {"cli": name == "proxy-unhealthy", "proxy": False})
            marker.unlink()

    def test_executable_review_fallback_uses_selected_model_and_disposable_checkout(self):
        (self.root / "rpc-disabled").touch()
        result = self.review("fallback review", "--model", "custom-sol:local")
        self.assertEqual(result["raw_text"], "fallback-final")
        self.assertEqual((result["metrics"]["model"], result["metrics"]["requested_tier"]),
                         ("custom-sol:local", ROLE_DEFAULTS["sol"][2]))
        argv = json.loads((self.root / "exec_args.json").read_text())
        cwd = Path(argv[argv.index("--cd") + 1])
        self.assertEqual(cwd.parent.parent, self.root)
        self.assertFalse(cwd.parent.exists())
        self.assertFalse((self.reader_target / ".task-tmp").exists())
        self.assertEqual(argv[argv.index("-m") + 1], "custom-sol:local")
        self.assertIn('default_permissions="bbx_isolated"', argv)
        self.assertIn("project_doc_max_bytes=0", argv)
        self.assertNotIn("--output-schema", argv)
        self.assertNotIn("multi_agent", argv)

    def test_review_subagents_share_root_approvals_metrics_and_cleanup(self):
        result = self.review("child approvals")
        self.assertEqual(result["raw_text"], "root review")
        metrics = result["metrics"]
        self.assertEqual((metrics["approval_green"], metrics["approval_red"], metrics["subagent_spawns"]), (1, 1, 2))
        self.assertEqual((metrics["input_tokens"], metrics["output_tokens"], metrics["suppressed_output_bytes"]),
                         (24, 15, 2 * len("child output")))
        log = [json.loads(line) for line in (self.root / "rpc.jsonl").read_text().splitlines()]
        decisions = {entry["id"]: entry["result"]["decision"] for entry in log
                     if str(entry.get("id", "")).startswith("child-")}
        self.assertEqual(decisions, {"child-0": "accept", "child-1": "decline"})
        unsubscribed = {entry["params"]["threadId"] for entry in self.rpc("thread/unsubscribe")}
        self.assertEqual(len(unsubscribed), 3)
        self.assertIn(result["session_id"], unsubscribed)

    def test_policy_reloads_deny_roots_and_checks_destructive_rm_targets(self):
        self.enterContext(patch("guards.pool_approval.Path.home", return_value=self.root / "home"))
        policy = ApprovalPolicy(self.config, self.target, self.host_repo, False)
        cwd = str(self.target)
        outside = self.root / "cache"
        outside.mkdir()
        cmd = operation(APPROVAL, {"command": f"cat {outside}/index"}, cwd)
        self.assertEqual(policy.classify(cmd), "green")
        settings = self.config / "approval_policy.json"
        settings.write_text(json.dumps({"deny_roots": [str(outside)]}))
        self.assertEqual(policy.classify(cmd), "red")
        net = operation(PERMISSIONS, {"permissions": {"network": {"enabled": True}}}, cwd)
        self.assertEqual(policy.classify(net), "green")
        sibling = self.root / "wt-other"
        sibling.mkdir()
        with patch.dict(os.environ, CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs")):
            for command in (
                f"cat {sibling}/x", "cat .git/config", "cat ~/.aws/credentials", "cat nested/auth.json",
                f"cat {self.config}/config.toml", f"cat {self.root}/logs/events.jsonl",
                "rm -rf /", "rm -rf ~", 'rm -rf "$HOME"', "rm -rf ../escape", "rm -rf .",
                f"rm -rf {self.target}", "rm -rf -- -folder/../../escape",
                ["sh", "-lc", "rm -rf ../escape"], "true && /bin/rm -rf ../escape",
                "env -i rm -rf ../escape", "cd .. && rm -rf child",
            ):
                with self.subTest(command=command):
                    self.assertEqual(policy.classify(operation(APPROVAL, {"command": command}, cwd)), "red")
        self.assertEqual(policy.classify(operation(APPROVAL, {"command": "rm -rf -- -folder"}, cwd)), "green")

    def test_review_approval_checks_paths_from_each_cd_destination(self):
        work = self.root / f"{REVIEW_SANDBOX_PREFIX}paths" / "work"
        nested = work / "one" / "two"
        nested.mkdir(parents=True)
        (work / "link").symlink_to(nested, target_is_directory=True)
        with patch.object(tempfile, "gettempdir", return_value=str(self.root)):
            policy = ApprovalPolicy(self.config, work, self.host_repo, False)
            for cwd, command, expected in (
                (work, "cd one && cd two && cat ../../README.md", "green"),
                (nested, "cd .. && cd .. && cat ../outside.txt", "red"),
                (work, "cd missing; cat ../outside.txt", "red"),
                (work, "python3 tool/cd one && cat ../outside.txt", "red"),
                (work, "cd link && cd .. && cat ../outside.txt", "red"),
                (work, "cd one/* && ls", "red"),
                (work, 'cd "$DIRECTORY" && ls', "red"),
                (work, "cat $(pwd)", "red"),
                (work, "cat `pwd`", "red"),
            ):
                with self.subTest(command=command):
                    op = operation(APPROVAL, {"cwd": str(cwd), "command": command}, work)
                    self.assertEqual(policy.classify(op, home=self.root / "home"), expected)

    def test_review_approval_checks_requested_file_change_paths(self):
        work = self.root / f"{REVIEW_SANDBOX_PREFIX}files" / "work"
        work.mkdir(parents=True)
        policy = ApprovalPolicy(self.config, work, self.host_repo, False)
        with patch.object(tempfile, "gettempdir", return_value=str(self.root)):
            for path, expected in (("local.txt", "green"), ("../outside.txt", "red")):
                with self.subTest(path=path):
                    op = operation("item/fileChange/requestApproval", {"fileChanges": {path: {}}}, work)
                    self.assertEqual(policy.classify(op, home=self.root / "home"), expected)

    def test_worker_tmpdir_rejects_symlinks_at_both_levels(self):
        scratch = self.target / ".task-tmp"
        scratch.symlink_to(self.reader_target, target_is_directory=True)
        with self.assertRaises(OSError):
            worker_tmpdir(self.target)
        self.assertFalse((self.reader_target / ".tmp").exists())
        scratch.unlink()
        scratch.mkdir()
        (scratch / ".tmp").symlink_to(self.reader_target, target_is_directory=True)
        with self.assertRaises(OSError):
            worker_tmpdir(self.target)

    def test_rm_policy_checks_wrapped_commands(self):
        self.enterContext(patch("guards.pool_approval.Path.home", return_value=self.root / "home"))
        policy = ApprovalPolicy(self.config, self.target, self.host_repo, False)
        red_commands = (
            "env -u FOO rm -rf ../escape",
            "env --unset=FOO rm -rf ../escape",
            "env --unset FOO rm -rf ../escape",
            "command -p rm -rf ../escape",
            "command -- rm -rf ../escape",
            "exec -cl -- rm -rf ../escape",
            "exec -ca label rm -rf ../escape",
        )
        green_commands = (
            "command -v rm",
            "command -V rm",
            "env -u FOO rm -rf build",
            "echo 'sudo && git push'",
        )
        for expected, commands in (("red", red_commands), ("green", green_commands)):
            for command in commands:
                with self.subTest(command=command):
                    request = operation(APPROVAL, {"command": command}, self.target)
                    self.assertEqual(policy.classify(request), expected)

    def test_sol_second_compaction_interrupts_and_resume_raises_budget(self):
        first = self.worker("compact 1")
        self.assertTrue(first["ok"], first)
        sid = first["session_id"]
        second = self.worker("compact 1", sid)
        self.assertEqual(second["exit_code"], 79, second)
        self.assertTrue(second["compaction_exhausted"])
        marker = self.target / ".task-tmp" / f"compaction-escalation-{sid}.json"
        escalation = json.loads(marker.read_text())
        self.assertEqual((escalation["compaction_count"], escalation["allowed_compactions"]), (2, 1))
        self.assertEqual(escalation["session_id"], sid)
        resumed = self.worker("hello", sid)
        self.assertTrue(resumed["ok"], resumed)
        self.assertFalse(marker.exists())
        self.assertEqual(resumed["metrics"]["compaction_extensions"], 1)
        state = json.loads((self.config / "pool-sessions" / f"{sid}.json").read_text())
        self.assertEqual(state["allowed_compactions"], 2)
        self.assertEqual(state["compaction_count"], 2)
        still_sol = self.worker("compact 1", sid)
        self.assertEqual(still_sol["exit_code"], 79, still_sol)
        self.assertEqual(len(self.rpc("turn/interrupt")), 2)

    def test_restart_and_idle_exit_release_the_socket(self):
        self.assertTrue(self.worker("hello")["ok"])
        first = json.loads(self.pool_command("status").stdout)
        original_socket = Path(json.loads((self.config / "pool_state.json").read_text())["socket_path"])
        self.env["BBX_POOL_IDLE_SEC"] = "0.6"
        restarted = self.pool_command("restart")
        self.assertEqual(restarted.returncode, 0, restarted.stderr)
        self.assertNotEqual(first["pid"], json.loads(restarted.stdout)["pid"])
        self.assertFalse(original_socket.exists())
        deadline = time.monotonic() + 4
        while (self.config / "pool_state.json").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertFalse(json.loads(self.pool_command("status").stdout)["running"])

    def test_worker_session_stays_locked_while_reviewer_runs(self):
        first = self.worker("hello")
        sid = first["session_id"]
        running = subprocess.Popen(self.command("worker", "sol", self.target, self.host_repo,
                                               self.task("paired held"), sid),
                                   env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 5
            log = self.root / "rpc.jsonl"
            while time.monotonic() < deadline and "paired held" not in log.read_text():
                time.sleep(.02)
            self.assertIn("paired held", log.read_text())
            self.assertEqual(self.worker("must be locked", sid)["exit_code"], 74)
            self.assertTrue(self.review("paired release")["ok"])
            output, stderr = running.communicate(timeout=5)
            self.assertEqual(running.returncode, 0, stderr)
            result = json.loads(output)
            self.assertEqual((result["summary"], result["session_id"]), ("final paired held", sid))
            schema = self.rpc("turn/start")[-2]["params"]["outputSchema"]
            self.assertEqual(set(schema["required"]), {"state", "summary", "assumptions"})
        finally:
            if running.poll() is None:
                running.kill()
                running.communicate()

    def test_review_delta_native_exec_and_resume_help(self):
        from bbx_exec_supervisor import exec_arguments

        codex = shutil.which("codex")
        if not codex:
            self.skipTest("Codex CLI is unavailable")
        env = dict(self.env, CODEX_HOME=str(self.source))
        version = subprocess.run([codex, "--version"], cwd=self.root, env=env,
                                 capture_output=True, text=True, check=True)
        if version.stdout.strip() != "codex-cli 0.170.0":
            self.skipTest("This parser contract targets Codex CLI 0.170.0")

        for role in ("sol", "reviewer"):
            for sid in ("", "04b1b4bd-6f40-47e5-a1f7-462a0f2678dc"):
                with self.subTest(role=role, resume=bool(sid)):
                    args = exec_arguments(codex, self.source, str(self.target), role, None, sid,
                                          self.root / "final", None)
                    help_text = subprocess.run([*args, "--help"], cwd=self.root, env=env,
                                               capture_output=True, text=True, timeout=10)
                    self.assertEqual(help_text.returncode, 0, help_text.stderr)
                    usage = "Usage: codex exec resume [OPTIONS]" if sid else "Usage: codex exec [OPTIONS]"
                    self.assertIn(usage, help_text.stdout)

    def test_outbound_projection_drops_paths_and_raw_values(self):
        secret = str(self.root / "secret")
        projected = to_outbound_allowlist_record({
            "event_id": secret, "ts_minute": secret, "repo_hash": secret, "component": {},
            "local_only": {"codex_rollout": secret}, "exit_code": secret, "action": "pool_probe",
            "metrics": {"effort": secret, "requested_tier": ["unexpected"], "output_tokens": secret,
                        "raw_diag": secret, "pool_hit": True, "spawn_ms": 3.1},
        })
        self.assertNotIn(secret, json.dumps(projected))
        self.assertEqual(projected["metrics"], {"pool_hit": True, "spawn_ms": 3.1})

    def test_publisher_validates_rules_before_draining_the_warm_pool(self):
        self.assertTrue(self.worker("hello")["ok"])
        checkout = self.root / "publisher"
        release = checkout / "plugin"
        copy_pool_release(release, self.pool_script)
        (release / "scripts/triage_mailer.py").write_text(
            "from bbx_schema import get_config_dir\ndef ensure_triage_env_template(path): return path\n")
        for name in RELEASE_REQUIRED_FILES:
            entry = release / name
            if not entry.exists():
                entry.parent.mkdir(parents=True, exist_ok=True)
                entry.write_text("{}" if entry.suffix == ".json" else "")
        for name in RELEASE_EXECUTABLE_FILES:
            (release / name).chmod(0o700)
        rules = release / "rules"
        rules.mkdir()
        for name in (*RELEASE_RULE_FILES, "extra.md"):
            (rules / name).touch()
        publisher = checkout / "scripts/publish-plugin-release.sh"
        publisher.parent.mkdir()
        shutil.copyfile(ROOT / "scripts" / publisher.name, publisher)
        launchctl = self.root / "launchctl"
        launchctl.write_text("#!/bin/sh\nexit 1\n")
        launchctl.chmod(0o700)
        env = dict(self.env, PATH=f"{self.root}{os.pathsep}{self.env['PATH']}", GIT_CONFIG_GLOBAL=os.devnull)
        link = self.root / "active-plugin"
        publish = ["/bin/sh", publisher, "--plugin-link", link, "--releases-root", self.root / "releases",
                   "--plist-dir", self.root / "plists"]

        def git(*args):
            subprocess.run(["git", "-C", checkout, "-c", "user.name=Fixture", "-c",
                            "user.email=fixture@example.test", *args], env=env, check=True, capture_output=True)

        git("init", "--template=", "--initial-branch=main")
        git("add", "plugin")
        git("commit", "-qm", "Invalid rules")
        rejected = subprocess.run(publish, env=env, text=True, capture_output=True, timeout=15)
        self.assertEqual(rejected.returncode, 72, rejected)
        self.assertIn("plugin/rules", rejected.stderr)
        self.assertFalse(link.is_symlink())
        self.assertTrue(self.stats()["pool"]["running"])

        (rules / "extra.md").unlink()
        git("commit", "-qam", "Keep the three V9 rules")
        published = subprocess.run(publish, env=env, text=True, capture_output=True, timeout=15)
        if link.is_symlink():
            self.addCleanup(self.make_release_writable, link.resolve())
        self.assertEqual(published.returncode, 0, published)
        installed = link / "runtime/bbx_codex_pool.py"
        self.assertTrue(os.access(installed, os.X_OK))
        self.assertFalse(installed.stat().st_mode & 0o222)
        self.assertFalse(self.stats()["pool"]["running"])

    @staticmethod
    def make_release_writable(root):
        root.chmod(0o700)
        for entry in root.rglob("*"):
            entry.chmod(0o700 if entry.is_dir() else 0o600)


class TestReleaseRollback(unittest.TestCase):
    def test_publish_split_release_and_roll_back_to_pre_split_snapshot(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        checkout, releases, link = root / "checkout", root / "releases", root / "active-plugin"
        scripts = checkout / "scripts"
        scripts.mkdir(parents=True)
        publisher = scripts / "publish-plugin-release.sh"
        shutil.copy2(ROOT / "scripts" / publisher.name, publisher)
        plugin = checkout / "plugin"
        shutil.copytree(PLUGIN, plugin)
        for entry in (plugin, *plugin.rglob("*")):
            entry.chmod(entry.stat().st_mode | stat.S_IWUSR)

        launchctl = root / "launchctl"
        launchctl.write_text("#!/bin/sh\nexit 1\n")
        launchctl.chmod(0o700)
        env = dict(os.environ, PATH=f"{root}{os.pathsep}{os.environ['PATH']}", TMPDIR=str(root),
                   CODEX_BLACKBOX_CONFIG_DIR=str(root / "config"), GIT_CONFIG_GLOBAL=os.devnull,
                   GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_COUNT="0")
        env.pop("BBX_RELEASE_LOCK_FD", None)
        publish = ["/bin/sh", publisher, "--plugin-link", link, "--releases-root", releases,
                   "--plist-dir", root / "plists"]

        def git(*args):
            result = subprocess.run(
                ["git", "-C", checkout, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", *args],
                env=env, check=True, capture_output=True, text=True, timeout=15,
            )
            return result.stdout.strip()

        def install(*args):
            result = subprocess.run([*publish, *args], env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            return link.resolve()

        def commit_release(message):
            git("add", "plugin")
            git("commit", "-qm", message)
            sha = git("rev-parse", "HEAD")
            self.addCleanup(TestPoolAndProbes.make_release_writable, releases / sha)
            return sha

        split_modules = (
            "runtime/bbx_errors.py", "runtime/bbx_rounds.py", "runtime/bbx_delivery.py", "runtime/bbx_review.py",
        )
        defaults_path = plugin / "guards/defaults.py"
        new_defaults = defaults_path.read_text()
        old_defaults = new_defaults
        for name in split_modules:
            old_defaults = old_defaults.replace(f'    "{name}",\n', "")
            (plugin / name).unlink()
        defaults_path.write_text(old_defaults)

        git("init", "--template=", "--initial-branch=main")
        old = commit_release("Pre-split release")
        self.assertEqual(install(), releases / old)

        defaults_path.write_text(new_defaults)
        for name in split_modules:
            shutil.copy2(PLUGIN / name, plugin / name)
        new = commit_release("Split release")
        self.assertEqual(install(), releases / new)
        self.assertTrue(all((link / name).is_file() for name in split_modules))

        self.assertEqual(install("--rollback", old), releases / old)
        self.assertTrue(all(not (link / name).exists() for name in split_modules))
        self.assertFalse((releases / old).stat().st_mode & 0o222)


class TestWorkerAnomaly(PoolFixture, unittest.TestCase):
    def test_resume_preflight_returns_bound_session_without_starting_turn(self):
        first = self.worker("hello")
        self.assertTrue(first["ok"], first)
        sid = first["session_id"]
        (self.root / "proxy-unhealthy").touch()
        result = self.worker("unavailable", sid)
        self.assertEqual((result["phase"], result["exit_code"], result["reason"], result["session_id"]),
                         ("preflight", 75, "proxy_port_unreachable", sid))
        self.assertFalse(result["can_retry_salvage"])
        self.assertEqual(len(self.rpc("turn/start")), 1)

    def test_pool_interruption_preserves_session_and_allows_resume(self):
        self.env.update(CODEX_IDLE_TIMEOUT_SEC="0.3")
        run = self.worker("watchdog idle")
        self.assertEqual((run["exit_code"], run["reason"]), (75, "idle_timeout"), run)
        self.assertTrue(run["can_retry_salvage"])
        sid = run["session_id"]
        self.assertTrue(sid)
        self.env["CODEX_IDLE_TIMEOUT_SEC"] = "4"
        resumed = self.worker("hello", sid)
        self.assertTrue(resumed["ok"], resumed)
        self.assertEqual(resumed["session_id"], sid)

    def test_fallback_turn_propagates_supervisor_reason(self):
        (self.root / "rpc-disabled").touch()
        (self.root / "exec-network").touch()
        self.env["CODEX_MAX_CONSEC_NET_ERRS"] = "2"
        run = self.worker("check")
        self.assertEqual((run["exit_code"], run["reason"]), (75, "upstream_network_errors"), run)
        self.assertTrue(run["session_id"])
        self.assertTrue(run["can_retry_salvage"])

    def test_interleaved_proxy_port_requests_bind_preflight_endpoint_in_pool_and_fallback(self):
        proxy_log = self.root / "proxy_turns.jsonl"
        for mode in ("pool", "exec"):
            with self.subTest(mode=mode):
                self.stop_pool()
                proxy_log.unlink(missing_ok=True)
                rpc_disabled = self.root / "rpc-disabled"
                if mode == "exec":
                    rpc_disabled.touch()
                else:
                    rpc_disabled.unlink(missing_ok=True)
                self.env["BBX_PROXY_PORT"] = "18795"
                self.env["TEST_INTERLEAVE_PORT"] = "18796"
                try:
                    outer = self.worker("outer request A")
                finally:
                    self.env.pop("TEST_INTERLEAVE_PORT", None)
                self.assertTrue(outer["ok"], outer)
                self.assertEqual(len(outer.get("interleaved", [])), 1, outer)
                inner = outer["interleaved"][0]
                self.assertTrue(inner["ok"], inner)
                self.assertIs(outer["metrics"]["pool_hit"], False)
                self.assertIs(inner["metrics"]["pool_hit"], False)
                observed = [json.loads(line) for line in proxy_log.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(observed, [
                    {"mode": mode, "http_proxy": "http://127.0.0.1:18796"},
                    {"mode": mode, "http_proxy": "http://127.0.0.1:18795"},
                ])


class TestSocketProbe(unittest.TestCase):
    def test_probe_uses_short_tmp_path_and_cleans_up_on_socket_errors(self):
        pool = TestPoolAndProbes()
        pool.root = Path("/tmp") / ("long" * 40)
        for error in (None, PermissionError("bind denied"), OSError("bind failed")):
            with (
                self.subTest(error=error),
                patch.object(tempfile, "TemporaryDirectory") as directory,
                patch.object(socket, "socket") as create_socket,
            ):
                temp = directory.return_value
                temp.__enter__.return_value = "/tmp/bbx-probe-fixture"
                bind = create_socket.return_value.__enter__.return_value.bind
                bind.side_effect = error
                self.assertIs(pool.check_socket_bind(), error is None)
                self.assertEqual(directory.call_args.kwargs["dir"], "/tmp")
                create_socket.assert_called_once_with(socket.AF_UNIX, socket.SOCK_STREAM)
                self.assertEqual(Path(bind.call_args.args[0]).parent, Path("/tmp/bbx-probe-fixture"))
                temp.__exit__.assert_called_once()


class TestTelemetryClassification(unittest.TestCase):
    def test_telemetry_log_dir_matches_workspace_policy(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        logs = root / "logs"
        for override, expected in (
            ("  ", os.path.expanduser(BBX_LOG_ROOT)),
            (f"  {logs}  ", str(logs)),
            (os.path.relpath(logs), str(logs)),
        ):
            with self.subTest(override=override), patch.dict(os.environ, CODEX_BLACKBOX_LOG_DIR=override):
                self.assertEqual(workspace_log_dir(), expected)
                self.assertEqual(get_log_dir(), expected)
        self.assertFalse(logs.exists())

    def test_bridge_outcomes_match_hook_events(self):
        cli = 'TAG="audit run" env TAG2=verify python3 -B "/opt/BBX Plugin/bbx.py"'
        cases = (
            ("run repo r1 s1", "sol_worker_run", 70, "exit status 70", "GATE_NONZERO_EXIT"),
            ("run repo r1 s1 --continue", "sol_worker_run", 78, "exit code 78", "GATE_NONZERO_EXIT"),
            ("run repo r1 s1 --tier sol", "sol_worker_run", 1, "exit 1", "GATE_NONZERO_EXIT"),
            ("run repo r1 s1 --backend codex", "sol_worker_run", 75, "exit status 75", "CODEX_UPSTREAM_TIMEOUT"),
            ("run repo r1 s1", "sol_worker_run", 1, "CODEX_UPSTREAM_TIMEOUT", "CODEX_UPSTREAM_TIMEOUT"),
            ("run repo r1 s1 --continue", "sol_worker_run", 79, "exit 79", "SOL_COMPACTION_ESCALATION"),
            ("run repo r1 s1 --tier astra", "astra_worker_run", 0, "exit 79 CODEX_UPSTREAM_TIMEOUT", "NONE"),
            ("run repo r1 s1 --continue", "sol_worker_run", 0, "", "NONE"),
            ("review repo --prompt p.md", "reviewer_run", 0, "", "NONE"),
            ("review repo --prompt p.md --mode plan-audit", "plan_audit_run", 0, "", "NONE"),
            ("probe", "pool_probe", 0, "", "NONE"),
            ("probe --stats", "pool_probe", 78, "last result was exit 0", "GATE_NONZERO_EXIT"),
        )
        with patch("bbx_pool_bridge.append_event") as append:
            for subcommand, action, rc, error, kind in cases:
                with self.subTest(subcommand=subcommand, rc=rc, error=error):
                    args = {"CommandLine": f"{cli} {subcommand}"}
                    event = classify_post_tool("run_command", args, error, reported_exit=rc)
                    expected = ("codex_bridge", action, rc, rc != 0, kind)
                    self.assertEqual(event, expected)
                    if error and rc and not subcommand.startswith("probe"):
                        self.assertEqual(classify_post_tool("run_command", args, error), expected)
                    record(action, rc, 0, err_str=error)
                    row = append.call_args.kwargs
                    self.assertEqual(
                        tuple(row[key] for key in ("component", "action", "exit_code", "is_anomaly", "anomaly_type")),
                        expected,
                    )

    def test_shell_target_and_immediate_subcommand_control_classification(self):
        cases = (
            ("grep recast bbx.py", "other", "run_command"),
            ('python3 -c "print(\'bbx.py recast repo r1 s1\')"', "other", "run_command"),
            ('sh -c "python3 -B bbx.py recast repo r1 s1"', "other", "run_command"),
            ("echo recast && python3 -B bbx.py recast repo r1 s1", "other", "run_command"),
            ("python3 -B bbx.py recast repo r1 s1 | cat", "other", "run_command"),
            ("python3 -B bbx.py recast repo r1 s1\nprintf done", "other", "run_command"),
            ("python3 -B bbx.py recast repo r1 s1", "worktree", "recast_worktree"),
            ("env -u FOO python3 -B /path/bbx.py run repo r1 s1 --tier sol", "codex_bridge", "sol_worker_run"),
            ("env --unset=FOO python3 -B /path/bbx.py run repo r1 s1 --tier astra", "codex_bridge", "astra_worker_run"),
            ('python3 -B bbx.py status repo "recast later"', "worktree", "run_command"),
            ("sh publish-plugin-release.sh", "publish_release", "run_command"),
            ("bash worktree.sh recast", "other", "run_command"),
            ("sh /path/codex-bridge.sh run-worker sol", "other", "run_command"),
            ("verify-module.sh orders", "other", "run_command"),
            ("assemble-candidate.sh orders", "other", "run_command"),
            ("prepare-candidate.sh orders", "other", "run_command"),
            ("promote-candidate.sh orders", "other", "run_command"),
        )
        for cmd, component, action in cases:
            with self.subTest(command=cmd):
                result = classify_post_tool("run_command", {"CommandLine": cmd}, "exit code 1", reported_exit=0)
                self.assertEqual(result, (component, action, 0, False, "NONE"))
        notes = classify_post_tool("write_to_file", {"TargetFile": "task/recast-notes.md"}, "")
        self.assertEqual(notes, ("worktree", "recast_notes_written", 0, False, "NONE"))

    def test_error_text_with_exit_zero_requires_explicit_success(self):
        args = {"CommandLine": "python3 -B bbx.py run repo r1 s1 --tier sol"}
        for error in ("expected exit 0, got crash", "expected exit code 0, got crash"):
            with self.subTest(error=error):
                self.assertEqual(
                    classify_post_tool("run_command", args, error),
                    ("codex_bridge", "sol_worker_run", 1, True, "GATE_NONZERO_EXIT"),
                )
                self.assertEqual(
                    classify_post_tool("run_command", args, error, reported_exit=0),
                    ("codex_bridge", "sol_worker_run", 0, False, "NONE"),
                )
        self.assertEqual(classify_bridge_outcome(1, None), (True, "GATE_NONZERO_EXIT"))

    def test_other_tool_errors_are_suppressed_with_exit_codes_preserved(self):
        for tool, action, error, reported_exit, expected_exit in (
            ("read_file", "read_tool", "File does not exist", None, 1),
            ("read_file", "read_tool", "exit code 2: connection reset", None, 2),
            ("webview_browser", "other_tool", "OP_TIMEOUT", 14, 14),
            ("run_command", "run_command", "", 7, 7),
        ):
            with self.subTest(tool=tool, error=error):
                self.assertEqual(
                    classify_post_tool(tool, {}, error, reported_exit=reported_exit),
                    ("other", action, expected_exit, False, "NONE"),
                )
        self.assertEqual(
            classify_post_tool("run_command", {"CommandLine": "sh publish-plugin-release.sh"}, "file does not exist"),
            ("publish_release", "run_command", 1, True, "GATE_NONZERO_EXIT"),
        )
