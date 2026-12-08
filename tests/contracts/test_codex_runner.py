"""Exercise the headless runner through its public port and real local sockets."""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
import errno
from itertools import count
import json
import os
from pathlib import Path
import selectors
import socket
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import tomllib
import unittest
from unittest.mock import patch

from boxes.codex_runner import CodexRunner, DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS
from boxes.codex_runner.app_server import RpcRejected
from boxes.codex_runner.daemon import Pool, SessionHandler, parse_model_catalog
from boxes.codex_runner.home import inherited_effort, inherited_model, prepare_home
from boxes.codex_runner.turn import (
    normalize_service_tier, resolve_service_tier_candidates, should_fallback_service_tier,
    was_service_tier_silently_dropped,
)
from boxes.codex_runner.transport import LineReader, control, new_socket_path, remove_socket
from boxes.codex_runner.wire import MESSAGE_LIMIT, PoolProtocolError, encode, read_state
from contracts.guard_contract import RpcApprovalDecision
from contracts.runner_contract import PoolLiveSnapshot, TurnRequest


APPROVALS = (
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval",
    "execCommandApproval", "applyPatchApproval",
)

FAKE_CODEX = '''#!/usr/bin/env python3
import itertools
import json
import os
from pathlib import Path
import sys
import time

methods = __APPROVALS__
log = Path(__LOG__)
ids = itertools.count(1)
pending = {}
interrupt_groups = {}

def record(event, **data):
    with log.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"event": event, **data}) + "\\n")

def send(**message):
    print(json.dumps(message), flush=True)

def notice(method, **params):
    send(method=method, params=params)

record("start", pid=os.getpid(), argv=sys.argv[1:], cwd=os.getcwd(), home=os.environ["CODEX_HOME"],
       proxy={key: value for key, value in os.environ.items() if key.lower().endswith("_proxy")})
for line in sys.stdin:
    message = json.loads(line)
    method, request_id = message.get("method"), message.get("id")
    params = message.get("params", {})
    if method == "initialized":
        continue
    if method in ("initialize", "thread/unsubscribe"):
        record(method, **params)
        send(id=request_id, result={})
    elif method == "model/list":
        record(method, **params)
        catalog = os.environ.get("FAKE_CODEX_MODELS_JSON")
        if catalog:
            send(id=request_id, result={"data": json.loads(catalog), "nextCursor": None})
        else:
            send(id=request_id, error={"code": -32601, "message": "Unknown method"})
    elif method == "turn/interrupt":
        record(method, **params)
        group = interrupt_groups.pop(params["turnId"], None)
        if group is None:
            send(id=request_id, result={})
        else:
            expected, replies = group
            replies.append(request_id)
            if len(replies) == expected:
                for reply in replies:
                    send(id=reply, result={})
    elif method in ("thread/start", "thread/resume"):
        sid = params["threadId"] if method == "thread/resume" else f"session-{next(ids)}"
        record(method, **params)
        if params.get("serviceTier") == "ultrafast" and params.get("model") == "reject-thread-ultrafast":
            send(id=request_id, error={"code": -32602, "message": "service_tier ultrafast is not supported for this model"})
            continue
        if Path(params["cwd"]).name == "stall-open":
            continue
        if Path(params["cwd"]).name == "slow-open":
            time.sleep(0.35)
        broken_pipe = Path(params["cwd"]).name == "broken-pipe"
        if broken_pipe:
            os.close(sys.stdin.fileno())
        tier_reply = "priority" if params.get("serviceTier") == "fast" else params.get("serviceTier")
        result_payload = {"thread": {"id": sid, "cwd": params["cwd"]}}
        if params.get("model"):
            result_payload["model"] = params["model"]
        if params.get("model") == "silent-drop-ultrafast" and params.get("serviceTier") == "ultrafast":
            result_payload["serviceTier"] = None
        elif tier_reply:
            result_payload["serviceTier"] = tier_reply
        send(id=request_id, result=result_payload)
        if broken_pipe:
            time.sleep(5)
    elif method == "turn/start":
        sid, turn = params["threadId"], f"turn-{next(ids)}"
        prompt = params["input"][0]["text"]
        record(method, turnId=turn, **params)
        if params.get("serviceTier") == "ultrafast" and prompt == "Reject turn start ultrafast":
            send(id=request_id, error={"code": -32602, "message": "Invalid serviceTier: ultrafast unavailable"})
            continue
        if prompt == "Unconfirmed start":
            notice("turn/started", threadId=sid, turn={"id": turn})
            continue
        if prompt == "Late start":
            time.sleep(0.35)
        send(id=request_id, result={"turn": {"id": turn}})
        if prompt == "Fail completed ultrafast" and params.get("serviceTier") == "ultrafast":
            notice("turn/completed", threadId=sid, turn={
                "id": turn, "status": "failed",
                "error": {"message": "Requested service tier ultrafast is not available for this model"},
            })
            continue
        if prompt == "Fail completed non-tier":
            notice("turn/completed", threadId=sid, turn={
                "id": turn, "status": "failed",
                "error": {"message": "context window exceeded"},
            })
            continue
        if prompt in ("Idle turn", "Late start"):
            continue
        if prompt == "Close stream":
            sys.exit(0)
        if prompt == "Command breaker":
            commands = [("pwd", 1)] * 3 + [("ls", 1)] + [("pwd", 1)] * 3 + [("pwd", 0)] + [("pwd", 1)] * 4
            for command, exit_code in commands:
                item = {"id": f"command-{next(ids)}", "type": "commandExecution", "command": command}
                notice("item/started", threadId=sid, turnId=turn, item=item)
                item.update(status="completed", exitCode=exit_code)
                notice("item/completed", threadId=sid, turnId=turn, item=item)
                notice("item/completed", threadId=sid, turnId=turn, item=item)
            continue
        if prompt in ("Hold children", "Parent completed"):
            child, child_turn = f"child-{turn}", f"child-turn-{turn}"
            other, other_turn = f"other-{turn}", f"other-turn-{turn}"
            done, done_turn = f"done-{turn}", f"done-turn-{turn}"
            spawn = {"id": "spawn", "type": "collabAgentToolCall", "tool": "spawnAgent", "receiverThreadIds": [child]}
            notice("item/started", threadId=sid, turnId=turn, item=spawn)
            notice("item/completed", threadId=sid, turnId=turn, item=spawn)
            for worker in (other, done):
                source = {"subAgent": {"thread_spawn": {"parent_thread_id": sid}}}
                notice("thread/started", thread={"id": worker, "source": source})
            for worker, worker_turn in ((child, child_turn), (other, other_turn), (done, done_turn)):
                notice("turn/started", threadId=worker, turn={"id": worker_turn})
            notice("turn/completed", threadId=done, turn={"id": done_turn, "status": "completed"})
            group = (3 if prompt == "Hold children" else 2, [])
            for active in (turn, child_turn, other_turn):
                interrupt_groups[active] = group
            item = {"id": "compact", "type": "contextCompaction"}
            notice("item/started", threadId=child, turnId=child_turn, item=item)
            notice("thread/compacted", threadId=child, turnId=child_turn)
            notice("item/completed", threadId=child, turnId=child_turn, item=item)
            notice("item/completed", threadId=other, turnId=other_turn, item={"id": "search", "type": "webSearch"})
            if prompt == "Parent completed":
                notice("turn/completed", threadId=sid, turn={"id": turn, "status": "completed"})
                continue
        usage = {"inputTokens": 100, "cachedInputTokens": 75, "outputTokens": 20}
        notice("thread/tokenUsage/updated", threadId=sid, tokenUsage={"last": usage, "total": usage})
        notice("thread/tokenUsage/updated", threadId=sid, tokenUsage={"last": usage, "total": usage})
        selected = methods[:2]
        if prompt in ("Bridge approvals", "Custom turn", "Approval breaker", "Hold children"):
            selected = methods
        if prompt == "Approval breaker":
            selected += methods[:1]
        if prompt in ("Hold approval", "Close during approval"):
            selected = methods[:1]
        for approval in selected:
            key = f"approval-{next(ids)}"
            pending[key] = (sid, turn, approval, prompt, "outputSchema" in params)
            send(id=key, method=approval, params={"threadId": sid, "turnId": turn,
                 "command": "pwd", "permissions": {"network": {"enabled": True}}})
        if prompt == "Close during approval":
            time.sleep(0.25)
            sys.exit(0)
    elif request_id in pending:
        sid, turn, approval, prompt, structured = pending.pop(request_id)
        record("approval", method=approval, result=message.get("result"), threadId=sid)
        if prompt != "Approval breaker" and not any(entry[1] == turn for entry in pending.values()):
            if structured:
                text = json.dumps({"state": "completed", "summary": prompt, "assumptions": ["from Codex"]})
            else:
                text = prompt
            if prompt == "invalid JSON":
                text = "{"
            item = {"id": f"item-{turn}", "type": "agentMessage", "phase": "final_answer"}
            notice("item/agentMessage/delta", threadId=sid, turnId=turn, itemId=item["id"], delta=text)
            notice("item/completed", threadId=sid, turnId=turn, item=item)
            notice("turn/completed", threadId=sid, turn={"id": turn, "status": "completed"})
    else:
        send(id=request_id, error={"code": -32601, "message": "Unknown method"})
'''

CUSTOM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions"],
    "properties": {
        "state": {"const": "completed"}, "summary": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
    },
}


class SocketPairTransport:
    """Connect to a real Pool on a background event loop using socket pairs."""

    def __init__(self) -> None:
        self.listeners = {}
        self.endpoints = count(1)
        ready = Future()
        self.worker = Thread(target=asyncio.run, args=(self._run(ready),), daemon=True)
        self.worker.start()
        self.loop, self.shutdown = ready.result(5)

    async def _run(self, ready: Future) -> None:
        shutdown = asyncio.Event()
        ready.set_result((asyncio.get_running_loop(), shutdown))
        await shutdown.wait()

    def close(self) -> None:
        self.loop.call_soon_threadsafe(self.shutdown.set)
        self.worker.join(5)
        if self.worker.is_alive():
            raise TimeoutError("Socket pair listener did not exit")

    @asynccontextmanager
    async def listen(self, session: SessionHandler):
        endpoint = str(next(self.endpoints))
        self.listeners[endpoint] = session
        try:
            yield {"endpoint": endpoint}
        finally:
            del self.listeners[endpoint]

    async def serve(self, config: Path, lock: int, identity: dict, proxy: dict[str, str]) -> None:
        try:
            await Pool(config, identity, proxy).serve(self.listen)
        finally:
            os.close(lock)

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float) -> None:
        pool = asyncio.run_coroutine_threadsafe(self.serve(config, os.dup(lock), identity, proxy), self.loop)
        while time.monotonic() < deadline:
            if pool.done():
                pool.result()
                raise ConnectionError("Pool exited before publishing its endpoint")
            if control(self, config, "status").get("running"):
                return
            time.sleep(0.02)
        pool.cancel()
        raise TimeoutError("Pool did not publish its endpoint")

    async def accept(self, endpoint: str, server: socket.socket) -> None:
        session = self.listeners.get(endpoint)
        if session is None:
            raise ConnectionRefusedError("Pool listener has closed")
        reader, writer = await asyncio.open_connection(sock=server, limit=MESSAGE_LIMIT)
        asyncio.create_task(session(reader, writer))

    def connect(self, config: Path, state: dict, timeout: float) -> socket.socket:
        endpoint = state["endpoint"]
        client, server = socket.socketpair()
        accepted = asyncio.run_coroutine_threadsafe(self.accept(endpoint, server), self.loop)
        try:
            accepted.result(timeout)
        except BaseException:
            accepted.cancel()
            server.close()
            client.close()
            raise
        return client


class LoopbackPorts:
    def __init__(self) -> None:
        self.ports = set()
        self.next_port = count(19000)

    @contextmanager
    def open(self):
        port = next(self.next_port)
        self.ports.add(port)
        try:
            yield str(port)
        finally:
            self.ports.remove(port)

    def check(self, host: str, port: int, timeout: int) -> None:
        if host != "127.0.0.1" or port not in self.ports:
            raise ConnectionRefusedError(f"No listener at {host}:{port}")


@contextmanager
def tcp_port():
    with socket.create_server(("127.0.0.1", 0)) as proxy:
        yield str(proxy.getsockname()[1])


def check_unix_socket(config: Path) -> None:
    path = new_socket_path(config)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen()
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                client.connect(str(path))
    finally:
        remove_socket(config, path)


class OfflineRunnerTests(unittest.TestCase):
    def test_cancellation_before_startup_skips_preflight(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "absent"
            runner = CodexRunner(config_dir=config, proxy_check=lambda *args: self.fail("Unexpected proxy check"))
            request = TurnRequest(temporary, temporary, "Example", session_id="existing", cancel_check=lambda: True)
            result = runner.run_turn(request)
            self.assertEqual((result.ok, result.exit_code, result.session_id, result.reason),
                             (False, 130, "existing", "turn_cancelled"))
            self.assertFalse(config.exists())

    def test_invalid_turn_timeouts_fail_before_preflight(self) -> None:
        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "absent"
            runner = CodexRunner(config_dir=config, proxy_check=lambda *args: self.fail("Unexpected proxy check"))
            for timeout in (0, -1, float("inf"), float("nan"), True, "10"):
                with self.subTest(timeout=timeout):
                    result = runner.run_turn(TurnRequest(temporary, temporary, "Example", timeout_sec=timeout))
                    self.assertEqual((result.exit_code, result.reason), (64, "invalid_codex_request"))
            self.assertFalse(config.exists())

    def test_socket_reader_preserves_partial_lines_and_buffered_frames_across_polls(self) -> None:
        polled_partial = Event()
        polls = 0
        reader_socket, writer_socket = socket.socketpair()
        with reader_socket, writer_socket, selectors.DefaultSelector() as selector:
            reader = LineReader(reader_socket, selector)
            writer_socket.sendall(b'{"first":')

            def check_cancel():
                nonlocal polls
                if reader.buffer:
                    polls += 1
                    if polls == 2:
                        polled_partial.set()
                return False

            with ThreadPoolExecutor(max_workers=1) as executor:
                reply = executor.submit(reader.read, 2, check_cancel)
                self.assertTrue(polled_partial.wait(1))
                writer_socket.sendall(b'1}\n{"second":2}\n')
                self.assertEqual(reply.result(2), {"first": 1})
            self.assertEqual(reader.read(1), {"second": 2})
            with patch("boxes.codex_runner.transport.MESSAGE_LIMIT", 16):
                writer_socket.sendall(b" " * 16)
                with self.assertRaisesRegex(PoolProtocolError, "size limit"):
                    reader.read(1)

    def test_offline_queries_and_nonliteral_proxy_leave_config_absent(self) -> None:
        with TemporaryDirectory() as temporary:
            path = Path(temporary)
            config = path / "absent"
            runner = CodexRunner(config_dir=config)
            self.assertEqual(runner.read_pool_live_status(), PoolLiveSnapshot(running=False))
            self.assertTrue(runner.drain_pool())
            for host in ("localhost", "192.0.2.1", "[::1%lo0]"):
                with self.subTest(host=host), patch.dict(os.environ, {"BBX_PROXY_HOST": host}):
                    result = runner.run_turn(TurnRequest(str(path), str(path), "Example"))
                    self.assertEqual((result.ok, result.phase, result.reason), (False, "preflight", "invalid_proxy_config"))
            self.assertFalse(config.exists())

    def test_proxy_callback_runs_only_after_validation_and_fails_closed(self) -> None:
        checks = []

        def unreachable(host, port, timeout):
            checks.append((host, port, timeout))
            raise ConnectionRefusedError("Proxy connection refused")

        with TemporaryDirectory() as temporary:
            config = Path(temporary) / "absent"
            runner = CodexRunner(config_dir=config, proxy_check=unreachable)
            request = TurnRequest(temporary, temporary, "Example")
            for host, port in (("localhost", "18795"), ("127.0.0.1", "65536")):
                with self.subTest(host=host, port=port), patch.dict(os.environ, {
                    "BBX_PROXY_HOST": host, "BBX_PROXY_PORT": port,
                }):
                    self.assertEqual(runner.run_turn(request).reason, "invalid_proxy_config")
            self.assertEqual(checks, [])
            with patch.dict(os.environ, {"BBX_PROXY_HOST": "[::1]", "BBX_PROXY_PORT": "18795"}):
                result = runner.run_turn(request)
                self.assertEqual((result.ok, result.exit_code, result.phase, result.reason),
                                 (False, 75, "preflight", "proxy_port_unreachable"))
                self.assertIn("Proxy connection refused", result.detail)
                self.assertFalse(runner.probe().proxy_ok)
            self.assertEqual(checks, [("::1", 18795, 1)] * 2)
            self.assertFalse(config.exists())

    def test_prepare_home_sets_default_permissions_and_never_blocks_codex_binary_target(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            source = root / ".codex"
            pkg_bin = source / "packages/standalone/current/bin/codex"
            pkg_bin.parent.mkdir(parents=True)
            pkg_bin.write_text("#!/bin/sh\n", encoding="utf-8")
            pkg_bin.chmod(0o700)
            local_bin = root / ".local/bin/codex"
            local_bin.parent.mkdir(parents=True)
            local_bin.symlink_to(pkg_bin)
            config = root / "runtime"
            with patch.dict(os.environ, {"CODEX_HOME": str(source)}):
                home = prepare_home(
                    config,
                    {"HTTP_PROXY": "http://127.0.0.1:18795"},
                    denied_paths=(str(source), str(local_bin.parent), str(root / ".ssh")),
                    codex_bin=str(local_bin),
                )
            settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
            self.assertEqual(settings["default_permissions"], "bbx_readonly")
            self.assertEqual(settings["agents"], {"max_threads": 4, "max_depth": 1})
            self.assertIsNone(inherited_effort(home))
            (source / "config.toml").write_text('model_reasoning_effort = "unsupported"\n', encoding="utf-8")
            with patch.dict(os.environ, {"CODEX_HOME": str(source)}):
                self.assertIsNone(inherited_effort(prepare_home(config, {})))
            fs_map = settings["permissions"]["bbx_readonly"]["filesystem"]
            self.assertNotIn(str(source), fs_map)
            self.assertNotIn(str(local_bin.parent), fs_map)
            self.assertEqual(fs_map.get(str(root / ".ssh")), "none")
            for name in ("auth.json", ".env", "config.toml", "proxy-switcher-backups"):
                self.assertEqual(fs_map.get(str(source / name)), "none")


class LiveRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.transport = self.proxy_check = None
        self.new_proxy_port = tcp_port
        try:
            self.proxy_port = self.enterContext(self.new_proxy_port())
            check_unix_socket(self.path)
        except PermissionError as exc:
            if exc.errno != errno.EPERM:
                raise
            ports = LoopbackPorts()
            self.proxy_check = ports.check
            self.new_proxy_port = ports.open
            self.proxy_port = self.enterContext(self.new_proxy_port())
            self.transport = SocketPairTransport()
            self.addCleanup(self.transport.close)
        self.log_path = self.path / "rpc.jsonl"
        binary = self.path / "codex"
        binary.write_text(FAKE_CODEX.replace("__LOG__", repr(str(self.log_path))).replace("__APPROVALS__", repr(APPROVALS)),
                          encoding="utf-8")
        binary.chmod(0o700)
        self.source_home = self.path / "user-codex-home"
        self.source_home.mkdir()
        (self.source_home / "config.toml").write_text(
            'model = "native-default-model"\n'
            'model_reasoning_effort = "medium"\n'
            'service_tier = "fast"\n'
            'notify = ["host-only-hook"]\n'
            '[agents]\nmax_threads = 99\nmax_depth = 7\n'
            '[model_providers.custom]\n'
            'name = "Custom"\n'
            'base_url = "https://api.example.invalid/v1"\n'
            '[mcp_servers.host_only]\n'
            'command = "ignored"\n',
            encoding="utf-8",
        )
        auth_file = self.source_home / "auth.json"
        auth_file.write_text('{"fake": true}', encoding="utf-8")
        try:
            auth_file.read_bytes()
        except PermissionError as exc:
            if exc.errno != errno.EPERM:
                raise
            self.auth_readable = False
        else:
            self.auth_readable = True
        self.config = self.path / "runtime"
        self.repo = self.path / "repo"
        self.cwd = self.path / "worktree"
        self.repo.mkdir()
        self.cwd.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "BBX_PROXY_HOST": "127.0.0.1", "BBX_PROXY_PORT": self.proxy_port,
            "CODEX_BIN": str(binary), "CODEX_HOME": str(self.source_home), "CODEX_BLACKBOX_CONFIG_DIR": str(self.config),
            "HTTP_PROXY": "http://other.invalid:8080", "custom_proxy": "http://other.invalid:8081",
        }))
        self.runner = self.make_runner()
        self.addCleanup(lambda: self.assertTrue(self.runner.drain_pool(5)))
        self.request = TurnRequest(str(self.cwd), str(self.repo), "First turn")

    def make_runner(self, policy=None, config=None) -> CodexRunner:
        return CodexRunner(policy, config, "test-snapshot", proxy_check=self.proxy_check, transport=self.transport)

    def log(self, event: str) -> list[dict]:
        with self.log_path.open(encoding="utf-8") as stream:
            return [message for line in stream if (message := json.loads(line))["event"] == event]

    def wait_idle(self, runner=None) -> None:
        runner = self.runner if runner is None else runner
        deadline = time.monotonic() + 5
        while runner.read_pool_live_status().active_turns:
            self.assertLess(time.monotonic(), deadline, "Turn did not detach")
            time.sleep(0.02)

    def test_pool_reuses_app_server_and_bridges_each_callers_approvals(self) -> None:
        probe = self.runner.probe()
        self.assertTrue(probe.ok, probe)
        self.assertFalse(probe.pool.running)
        self.assertFalse(self.config.exists())
        seen = []

        def policy(req):
            seen.append(req)
            if req.method == APPROVALS[2]:
                return RpcApprovalDecision(True, {"permissions": {}, "scope": "turn"})
            return RpcApprovalDecision(not req.readonly)

        runner = self.make_runner(policy, self.config)
        readonly = runner.run_turn(replace(self.request, prompt="Bridge approvals"))
        self.assertTrue(readonly.ok, readonly)
        self.assertEqual(readonly.raw_text, "Bridge approvals")
        self.assertEqual(readonly.metrics["effort"], "medium")
        self.assertEqual(readonly.metrics["sandbox"], "readonly")
        self.assertTrue(readonly.metrics.get("model"))
        self.assertEqual((readonly.metrics["step_count"], readonly.metrics["last_tool_kind"]), (0, "none"))
        live = runner.read_pool_live_status()
        self.assertTrue(live.running)
        self.assertEqual(live.snapshot_root, "test-snapshot")
        self.assertEqual(live.active_turns, 0)
        self.assertEqual(live.cache_hit_rate, 0.75)
        self.assertGreater(live.recent_tok_per_sec, 0)

        custom = replace(self.request, sandbox="worktree", prompt="Custom turn", model="example-model", effort="high",
                         instructions="Follow the custom instructions.", output_schema=CUSTOM_SCHEMA)
        written = runner.run_turn(custom)
        self.assertTrue(written.ok, written)
        self.assertEqual((written.worker_state, written.summary, written.assumptions),
                         ("completed", "Custom turn", ("from Codex",)))
        self.assertEqual(written.metrics["output_tokens"], 20)
        self.assertEqual(written.metrics["effort"], "high")
        self.assertEqual(written.metrics["sandbox"], "worktree")
        self.assertEqual(written.metrics["model"], "example-model")
        resumed = self.runner.run_turn(replace(custom, session_id=written.session_id, prompt="Resumed"))
        self.assertTrue(resumed.ok, resumed)
        self.assertEqual(resumed.session_id, written.session_id)
        self.assertEqual(runner.read_pool_live_status().pid, live.pid)
        for req, method in zip(seen, APPROVALS * 2, strict=True):
            self.assertEqual((req.method, req.cwd, req.repo, req.config_dir),
                             (method, str(self.cwd), str(self.repo), str(self.config)))
        self.assertEqual([req.readonly for req in seen], [True] * 5 + [False] * 5)
        self.assertEqual([req.params["command"] for req in seen], ["pwd"] * 10)
        started = self.log("thread/start")
        self.assertEqual(started[0].get("permissions"), "bbx_readonly")
        self.assertNotIn("sandbox", started[0])
        self.assertEqual(started[1].get("sandbox"), "danger-full-access")
        self.assertNotIn("permissions", started[1])
        self.assertEqual([entry["approvalPolicy"] for entry in started], ["on-request", "on-request"])
        self.assertEqual(started[0]["developerInstructions"], DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS)
        self.assertNotIn("model", started[0])
        self.assertEqual(started[0]["serviceTier"], "ultrafast")
        self.assertEqual(started[1]["developerInstructions"], custom.instructions)
        self.assertEqual(started[1]["model"], custom.model)
        self.assertEqual(started[1]["serviceTier"], "ultrafast")
        self.assertEqual(started[1]["config"]["model_reasoning_effort"], "high")
        self.assertEqual(self.log("thread/resume")[0]["threadId"], written.session_id)
        turns_started = self.log("turn/start")
        self.assertNotIn("effort", turns_started[0])
        self.assertEqual(turns_started[0]["serviceTier"], "ultrafast")
        self.assertEqual(turns_started[1]["effort"], "high")
        self.assertEqual(turns_started[1]["serviceTier"], "ultrafast")
        self.assertEqual(turns_started[1]["outputSchema"], CUSTOM_SCHEMA)
        self.assertEqual((readonly.metrics["requested_tier"], readonly.metrics["resolved_tier"]), ("ultrafast", "ultrafast"))
        denied = [{"decision": "decline"}] * 2 + [{"permissions": {}, "scope": "turn"}] + [
            {"decision": {"denied": {"rejection": "BBX approval policy"}}},
        ] * 2
        allowed = [{"decision": "accept"}] * 2 + [{"permissions": {}, "scope": "turn"}] + [{"decision": "approved"}] * 2
        self.assertEqual([event["result"] for event in self.log("approval")], denied + allowed + denied[:2])

        start, = self.log("start")
        self.assertIn("app-server", start["argv"])
        self.assertIn("system_proxy_fallback", start["argv"])
        home = self.config / "codex-home"
        self.assertEqual((start["home"], start["cwd"]), (str(home), str(home)))
        if self.auth_readable:
            self.assertEqual((home / "auth.json").read_text(), '{"fake": true}')
        settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(settings["default_permissions"], "bbx_readonly")
        self.assertEqual(settings["cli_auth_credentials_store"], "file")
        self.assertEqual(settings["agents"], {"max_threads": 4, "max_depth": 1})
        self.assertIn("bbx_readonly", settings["permissions"])
        self.assertNotIn("bbx_workspace", settings["permissions"])
        ro_fs = settings["permissions"]["bbx_readonly"]["filesystem"]
        self.assertNotIn(str(self.source_home), ro_fs)
        self.assertEqual(ro_fs.get(str(self.source_home / "auth.json")), "none")
        self.assertEqual(ro_fs.get(str(self.source_home / "config.toml")), "none")
        if self.auth_readable:
            self.assertEqual(settings["model"], "native-default-model")
            self.assertEqual(settings["service_tier"], "fast")
            self.assertEqual(settings["model_providers"]["custom"]["name"], "Custom")
        self.assertNotIn("notify", settings)
        self.assertNotIn("mcp_servers", settings)
        self.assertEqual(dict(line.split("=", 1) for line in (home / ".env").read_text().splitlines()), start["proxy"])
        self.assertEqual(start["proxy"]["HTTP_PROXY"], f"http://127.0.0.1:{self.proxy_port}")
        self.assertEqual(len(start["proxy"]), 8)
        self.assertTrue(runner.drain_pool())
        self.assertFalse(runner.read_pool_live_status().running)
        with self.assertRaises(ProcessLookupError):
            os.kill(start["pid"], 0)

    def test_live_status_is_read_only_and_drain_waits_for_active_turn(self) -> None:
        ready, release = Event(), Event()

        def policy(req):
            ready.set()
            release.wait(5)
            return RpcApprovalDecision(False)

        config = self.config / ("long-path-" * 12)
        runner = self.make_runner(policy, config)
        self.addCleanup(lambda: self.assertTrue(runner.drain_pool(5)))

        def fingerprint():
            return {
                entry.relative_to(self.path): (entry.stat().st_mtime_ns, entry.read_bytes() if entry.is_file() else None)
                for entry in (self.path, *self.path.rglob("*"))
                if self.auth_readable or entry.name != "auth.json"
            }

        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(runner.run_turn, self.request)
            try:
                self.assertTrue(ready.wait(5), task.result() if task.done() else "Turn has not asked for approval")
                before = fingerprint()
                state = read_state(config)
                with runner.transport.connect(config, state, 2) as client:
                    client.settimeout(2)
                    client.sendall(encode({"action": "stop", "token": "invalid-token"}))
                    self.assertEqual(client.recv(1), b"")
                live = self.make_runner(config=config).read_pool_live_status()
                self.assertEqual((live.running, live.active_turns, len(live.live_turns)), (True, 1, 1))
                self.assertFalse(live.stopping)
                self.assertGreater(live.live_turns[0]["tok_per_sec"], 0)
                self.assertEqual(live.live_turns[0]["cache_hit_rate"], 0.75)
                self.assertGreater(live.recent_tok_per_sec, 0)
                self.assertEqual(live.cache_hit_rate, 0.75)
                self.assertEqual(fingerprint(), before)
                self.assertFalse(runner.drain_pool(0.15))
                self.assertTrue(runner.read_pool_live_status().stopping)
            finally:
                release.set()
            result = task.result(timeout=5)
            self.assertTrue(result.ok, result)
        self.assertTrue(runner.drain_pool(5))
        self.assertEqual(runner.read_pool_live_status(), PoolLiveSnapshot(running=False))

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
        self.assertEqual(seen, list(APPROVALS))
        self.assertEqual((result.metrics["approval_green"], result.metrics["approval_red"]), (1, 4))
        self.wait_idle(runner)
        self.assertEqual(len(self.log("turn/interrupt")), 1)

    def test_cancellation_detaches_parent_and_children_while_approval_is_blocked(self) -> None:
        if self.transport is None:
            self.transport = SocketPairTransport()
            self.addCleanup(self.transport.close)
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
                result = self.runner.run_turn(replace(self.request, cwd=str(cwd), prompt=prompt, timeout_sec=timeout))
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

    def test_restarts_when_proxy_changes_and_rejects_invalid_structured_output(self) -> None:
        result = self.runner.run_turn(replace(self.request, output_schema=CUSTOM_SCHEMA, prompt="invalid JSON"))
        self.assertEqual((result.ok, result.reason), (False, "receipt_invalid"), result)
        previous = self.runner.read_pool_live_status().pid
        with self.new_proxy_port() as port:
            with patch.dict(os.environ, {"BBX_PROXY_PORT": str(port)}):
                result = self.runner.run_turn(self.request)
        self.assertTrue(result.ok, result)
        self.assertNotEqual(self.runner.read_pool_live_status().pid, previous)
        self.assertEqual([event["proxy"]["HTTP_PROXY"] for event in self.log("start")],
                         [f"http://127.0.0.1:{self.proxy_port}", f"http://127.0.0.1:{port}"])

    def test_service_tier_catalog_selection_and_runtime_fallback_to_fast(self) -> None:
        # Pure helper contracts: profile inheritance, catalog parsing, and fallback predicate.
        with TemporaryDirectory() as scratch:
            profile_home = Path(scratch)
            (profile_home / "config.toml").write_text(
                'model = "top-model"\n'
                'model_reasoning_effort = "medium"\n'
                'profile = "fastlane"\n'
                '[profiles.fastlane]\n'
                'model = "profile-model"\n'
                'model_reasoning_effort = "xhigh"\n',
                encoding="utf-8",
            )
            self.assertEqual(inherited_model(profile_home), "profile-model")
            self.assertEqual(inherited_effort(profile_home), "xhigh")

        tiers_map, catalog_default = parse_model_catalog([
            {
                "id": "m-ultra", "model": "m-ultra", "isDefault": False,
                "serviceTiers": [{"id": "ultrafast", "name": "Ultra", "description": ""}, {"id": "fast", "name": "Fast", "description": ""}],
            },
            {
                "id": "m-fast", "model": "m-fast", "isDefault": True,
                "serviceTiers": [{"id": "fast", "name": "Fast", "description": ""}],
            },
            {
                "id": "m-std", "model": "m-std", "isDefault": False,
                "serviceTiers": [{"id": "default", "name": "Default", "description": ""}],
            },
        ])
        self.assertEqual(catalog_default, "m-fast")
        self.assertEqual(resolve_service_tier_candidates(None, "m-ultra", tiers_map, {}), ("ultrafast", "fast"))
        self.assertEqual(resolve_service_tier_candidates(None, "m-fast", tiers_map, {}), ("fast",))
        self.assertEqual(resolve_service_tier_candidates(None, "m-std", tiers_map, {}), ())
        self.assertEqual(resolve_service_tier_candidates("default", "m-ultra", tiers_map, {}), ("default",))
        self.assertEqual(normalize_service_tier("priority"), "fast")
        self.assertTrue(should_fallback_service_tier("service_tier ultrafast unsupported", "ultrafast", ("fast",)))
        self.assertFalse(should_fallback_service_tier("context window exceeded", "ultrafast", ("fast",)))
        self.assertFalse(should_fallback_service_tier("service_tier fast unsupported", "fast", ()))
        self.assertTrue(was_service_tier_silently_dropped({"serviceTier": None}, "ultrafast", ("fast",)))
        self.assertFalse(was_service_tier_silently_dropped({}, "ultrafast", ("fast",)))
        self.assertFalse(was_service_tier_silently_dropped({"serviceTier": "ultrafast"}, "ultrafast", ("fast",)))

        # End-to-end runtime fallback across thread/start, turn/start, and turn/completed, plus warm-pool caching.
        first = self.runner.run_turn(replace(self.request, model="reject-thread-ultrafast", prompt="Thread fallback"))
        self.assertTrue(first.ok, first)
        self.assertEqual((first.metrics["requested_tier"], first.metrics["resolved_tier"]), ("fast", "fast"))
        second = self.runner.run_turn(replace(self.request, model="reject-thread-ultrafast", prompt="Cached fast"))
        self.assertTrue(second.ok, second)
        self.assertEqual((second.metrics["requested_tier"], second.metrics["resolved_tier"]), ("fast", "fast"))
        thread_starts = [e for e in self.log("thread/start") if e.get("model") == "reject-thread-ultrafast"]
        self.assertEqual([e.get("serviceTier") for e in thread_starts], ["ultrafast", "fast", "fast"])

        turn_start_fallback = self.runner.run_turn(
            replace(self.request, model="turn-start-model", prompt="Reject turn start ultrafast"),
        )
        self.assertTrue(turn_start_fallback.ok, turn_start_fallback)
        self.assertEqual(turn_start_fallback.metrics["requested_tier"], "fast")

        completed_fallback = self.runner.run_turn(
            replace(self.request, model="turn-complete-model", prompt="Fail completed ultrafast"),
        )
        self.assertTrue(completed_fallback.ok, completed_fallback)
        self.assertEqual(completed_fallback.metrics["requested_tier"], "fast")

        non_tier_failure = self.runner.run_turn(
            replace(self.request, model="non-tier-model", prompt="Fail completed non-tier"),
        )
        self.assertEqual((non_tier_failure.ok, non_tier_failure.reason), (False, "turn_failed"))
        non_tier_starts = [e for e in self.log("turn/start") if e["input"][0]["text"] == "Fail completed non-tier"]
        self.assertEqual([e.get("serviceTier") for e in non_tier_starts], ["ultrafast"])

        # Silent server drop of ultrafast (serviceTier: null on thread/start) immediately degrades turn/start to fast and caches it.
        silent_first = self.runner.run_turn(replace(self.request, model="silent-drop-ultrafast", prompt="Silent drop 1"))
        silent_second = self.runner.run_turn(replace(self.request, model="silent-drop-ultrafast", prompt="Silent drop 2"))
        self.assertTrue(silent_first.ok and silent_second.ok)
        self.assertEqual((silent_first.metrics["requested_tier"], silent_second.metrics["requested_tier"]), ("fast", "fast"))
        self.assertEqual(
            [e.get("serviceTier") for e in self.log("thread/start") if e.get("model") == "silent-drop-ultrafast"],
            ["ultrafast", "fast"],
        )
        self.assertEqual(
            [e.get("serviceTier") for e in self.log("turn/start") if e["input"][0]["text"].startswith("Silent drop ")],
            ["fast", "fast"],
        )

        # Catalog-driven pre-selection on a fresh pool: fast-only model never attempts ultrafast.
        self.assertTrue(self.runner.drain_pool(5))
        catalog_json = json.dumps([
            {"id": "cat-ultra", "model": "cat-ultra", "isDefault": False, "serviceTiers": [{"id": "ultrafast", "name": "U", "description": ""}]},
            {"id": "cat-fast", "model": "cat-fast", "isDefault": False, "serviceTiers": [{"id": "fast", "name": "F", "description": ""}]},
            {"id": "cat-default", "model": "cat-default", "isDefault": False, "serviceTiers": [{"id": "default", "name": "D", "description": ""}]},
        ])
        with patch.dict(os.environ, {"FAKE_CODEX_MODELS_JSON": catalog_json}):
            res_ultra = self.runner.run_turn(replace(self.request, model="cat-ultra", prompt="Cat ultra"))
            res_fast = self.runner.run_turn(replace(self.request, model="cat-fast", prompt="Cat fast"))
            res_std = self.runner.run_turn(replace(self.request, model="cat-default", prompt="Cat std"))
        self.assertTrue(res_ultra.ok and res_fast.ok and res_std.ok)
        self.assertEqual(res_ultra.metrics["requested_tier"], "ultrafast")
        self.assertEqual((res_fast.metrics["requested_tier"], res_fast.metrics["resolved_tier"]), ("fast", "fast"))
        self.assertNotIn("requested_tier", res_std.metrics)
        cat_starts = {
            e["model"]: [x.get("serviceTier") for x in self.log("thread/start") if x.get("model") == e["model"]]
            for e in self.log("thread/start")
            if e.get("model") in ("cat-ultra", "cat-fast", "cat-default")
        }
        self.assertEqual(cat_starts, {"cat-ultra": ["ultrafast"], "cat-fast": ["fast"], "cat-default": [None]})

    def test_pool_fallback_ttl_and_model_catalog_retry_recovery(self) -> None:
        pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool._record_unsupported_tier("gpt-6.2-sol", "ultrafast", now=100.0)
        self.assertEqual(pool.active_unsupported_tiers(now=219.0), {"gpt-6.2-sol": {"ultrafast"}})
        self.assertEqual(pool.active_unsupported_tiers(now=220.0), {})
        self.assertNotIn("gpt-6.2-sol", pool.unsupported_tiers)

        # Cold-start TimeoutError retries after cooldown and clears transient fallback for catalog-confirmed model.
        pool._record_unsupported_tier("gpt-6.2-sol", "ultrafast", now=time.monotonic())
        pool._record_unsupported_tier("other-model", "ultrafast", now=time.monotonic())
        calls: list[str] = []

        async def retry_success(method: str, _params: dict, timeout: float | None = None) -> dict:
            calls.append(method)
            if len(calls) == 1:
                raise TimeoutError("cold start catalog timeout")
            return {
                "data": [{
                    "id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                    "serviceTiers": [{"id": "ultrafast", "name": "U", "description": ""}, {"id": "fast", "name": "F", "description": ""}],
                }],
                "nextCursor": None,
            }

        async def exercise_retry() -> None:
            pool.app.call = retry_success
            await pool._ensure_model_catalog()
            self.assertFalse(pool._catalog_loaded)
            self.assertFalse(pool._catalog_unsupported)
            self.assertEqual(len(calls), 1)
            # Still within cooldown -> skips duplicate RPC.
            await pool._ensure_model_catalog()
            self.assertEqual(len(calls), 1)
            # Simulate cooldown elapsed -> retries, loads catalog, clears gpt-6.2-sol transient entry.
            pool._last_catalog_attempt = time.monotonic() - (pool.catalog_retry_cooldown_sec + 1.0)
            await pool._ensure_model_catalog()
            self.assertEqual(len(calls), 2)
            self.assertTrue(pool._catalog_loaded)
            self.assertEqual(pool.model_tiers["gpt-6.2-sol"], frozenset({"ultrafast", "fast"}))
            self.assertNotIn("gpt-6.2-sol", pool.unsupported_tiers)
            self.assertIn("other-model", pool.unsupported_tiers)

        asyncio.run(exercise_retry())

        # Method-not-found stops future model/list retries cleanly.
        unsupported_pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        rpc_calls: list[str] = []

        async def method_not_found(method: str, _params: dict, timeout: float | None = None) -> dict:
            rpc_calls.append(method)
            raise RpcRejected({"code": -32601, "message": "Unknown method"})

        async def exercise_unsupported() -> None:
            unsupported_pool.app.call = method_not_found
            await unsupported_pool._ensure_model_catalog()
            self.assertTrue(unsupported_pool._catalog_unsupported)
            self.assertFalse(unsupported_pool._catalog_loaded)
            unsupported_pool._last_catalog_attempt = 0.0
            await unsupported_pool._ensure_model_catalog()
            self.assertEqual(len(rpc_calls), 1)

        asyncio.run(exercise_unsupported())

    def test_degraded_model_catalog_refreshes_after_ttl_and_clears_stale_models_cache(self) -> None:
        stale_home = self.config / "codex-home"
        stale_home.mkdir(parents=True, exist_ok=True)
        cache_path = stale_home / "models_cache.json"
        # Healthy cache with ultrafast for the inherited default model is preserved across restarts.
        healthy_cache = json.dumps({
            "models": [
                {
                    "slug": "native-default-model",
                    "additional_speed_tiers": ["fast", "ultrafast"],
                    "service_tiers": [{"id": "priority"}, {"id": "ultrafast"}],
                },
                {
                    "slug": "gpt-6.2-sol",
                    "additional_speed_tiers": ["fast", "ultrafast"],
                    "service_tiers": [{"id": "priority"}, {"id": "ultrafast"}],
                },
            ],
        })
        cache_path.write_text(healthy_cache, encoding="utf-8")
        prepared = prepare_home(self.config, {}, ())
        self.assertEqual(prepared, stale_home)
        self.assertTrue(cache_path.exists())

        # Degraded cache (missing ultrafast for inherited model) is pruned on startup.
        cache_path.write_text('{"models":[{"slug":"native-default-model","additional_speed_tiers":["fast"]}]}', encoding="utf-8")
        prepare_home(self.config, {}, ())
        self.assertFalse(cache_path.exists())

        # Corrupt cache is also pruned on startup.
        cache_path.write_text("{broken-json", encoding="utf-8")
        prepare_home(self.config, {}, ())
        self.assertFalse(cache_path.exists())

        pool = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool.home = stale_home
        pool.catalog_retry_cooldown_sec = 10.0
        pool.catalog_refresh_ttl_sec = 60.0
        fetch_count = 0

        async def degraded_then_restored(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal fetch_count
            self.assertEqual(method, "model/list")
            fetch_count += 1
            if fetch_count == 1:
                cache_path.write_text('{"stale":true}', encoding="utf-8")
                return {
                    "data": [{
                        "id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                        "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}],
                        "additionalSpeedTiers": ["fast"],
                    }],
                    "nextCursor": None,
                }
            # Refresh must remove stale models_cache.json before calling app-server model/list.
            self.assertFalse(cache_path.exists())
            cache_path.write_text(healthy_cache, encoding="utf-8")
            return {
                "data": [{
                    "id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                    "serviceTiers": [
                        {"id": "priority", "name": "Fast", "description": ""},
                        {"id": "ultrafast", "name": "Ultrafast", "description": ""},
                    ],
                    "additionalSpeedTiers": ["fast", "ultrafast"],
                }],
                "nextCursor": None,
            }

        async def exercise_degraded_recovery() -> None:
            pool.app.call = degraded_then_restored
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 1)
            self.assertEqual(pool.model_tiers["gpt-6.2-sol"], frozenset({"priority", "fast"}))
            self.assertTrue(cache_path.exists())

            # Before TTL expires, do not re-fetch degraded catalog.
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 1)

            # Once TTL expires, unlink models_cache.json and refresh catalog -> ultrafast restored.
            past = time.monotonic() - (pool.catalog_refresh_ttl_sec + 1.0)
            pool._catalog_loaded_at = past
            pool._last_catalog_attempt = past
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 2)
            self.assertIn("ultrafast", pool.model_tiers["gpt-6.2-sol"])

            # Once preferred ultrafast tier is confirmed, TTL expiry must NOT trigger redundant refreshes.
            pool._catalog_loaded_at = past
            pool._last_catalog_attempt = past
            await pool._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(fetch_count, 2)

        asyncio.run(exercise_degraded_recovery())

    def test_offline_bundled_fallback_retries_once_on_cold_start_and_uses_short_cooldown(self) -> None:
        home = self.config / "offline-home"
        home.mkdir(parents=True, exist_ok=True)
        cache_path = home / "models_cache.json"

        # Case 1: cold-start hits offline bundled fallback (no models_cache.json), single immediate retry succeeds.
        pool1 = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool1.home = home
        pool1.catalog_offline_retry_delay_sec = 0.0
        calls1 = 0

        async def recover_on_cold_retry(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal calls1
            calls1 += 1
            if calls1 == 1:
                return {
                    "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                              "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}]}],
                    "nextCursor": None,
                }
            cache_path.write_text('{"models":[{"slug":"gpt-6.2-sol","additional_speed_tiers":["fast","ultrafast"]}]}', encoding="utf-8")
            return {
                "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                          "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""},
                                           {"id": "ultrafast", "name": "Ultrafast", "description": ""}]}],
                "nextCursor": None,
            }

        async def run_case1() -> None:
            pool1.app.call = recover_on_cold_retry
            await pool1._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(calls1, 2)
            self.assertTrue(pool1._catalog_loaded)
            self.assertIn("ultrafast", pool1.model_tiers["gpt-6.2-sol"])

        asyncio.run(run_case1())

        # Case 2: both initial and cold retry hit offline fallback -> stays unloaded and retries after 15s cooldown (not 120s TTL).
        cache_path.unlink(missing_ok=True)
        pool2 = Pool(self.config, {"codex": "codex", "snapshot_root": "s", "proxy_digest": "p"}, {})
        pool2.home = home
        pool2.catalog_offline_retry_delay_sec = 0.0
        pool2.catalog_retry_cooldown_sec = 15.0
        pool2.catalog_refresh_ttl_sec = 120.0
        calls2 = 0

        async def recover_after_short_cooldown(method: str, _params: dict, timeout: float | None = None) -> dict:
            nonlocal calls2
            calls2 += 1
            if calls2 <= 2:
                return {
                    "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                              "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""}]}],
                    "nextCursor": None,
                }
            cache_path.write_text('{"models":[{"slug":"gpt-6.2-sol","additional_speed_tiers":["fast","ultrafast"]}]}', encoding="utf-8")
            return {
                "data": [{"id": "gpt-6.2-sol", "model": "gpt-6.2-sol", "isDefault": True,
                          "serviceTiers": [{"id": "priority", "name": "Fast", "description": ""},
                                           {"id": "ultrafast", "name": "Ultrafast", "description": ""}]}],
                "nextCursor": None,
            }

        async def run_case2() -> None:
            pool2.app.call = recover_after_short_cooldown
            await pool2._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(calls2, 2)
            self.assertFalse(pool2._catalog_loaded)
            self.assertEqual(pool2.model_tiers["gpt-6.2-sol"], frozenset({"priority"}))
            # Advance only past 15s short cooldown (well under 120s TTL).
            pool2._last_catalog_attempt = time.monotonic() - 16.0
            await pool2._ensure_model_catalog(effective_model="gpt-6.2-sol")
            self.assertEqual(calls2, 3)
            self.assertTrue(pool2._catalog_loaded)
            self.assertIn("ultrafast", pool2.model_tiers["gpt-6.2-sol"])

        asyncio.run(run_case2())

    def test_pool_rotates_when_native_config_digest_changes(self) -> None:
        first = self.runner.run_turn(replace(self.request, prompt="Before config change"))
        self.assertTrue(first.ok, first)
        first_start_count = len(self.log("start"))
        codex_cfg = Path(os.environ["CODEX_HOME"]) / "config.toml"
        original = codex_cfg.read_text(encoding="utf-8")
        codex_cfg.write_text(original.replace('model = "native-default-model"', 'model = "rotated-model"'), encoding="utf-8")
        second = self.runner.run_turn(replace(self.request, prompt="After config change"))
        self.assertTrue(second.ok, second)
        self.assertEqual(second.metrics.get("model"), "rotated-model")
        self.assertEqual(len(self.log("start")), first_start_count + 1)


if __name__ == "__main__":
    unittest.main()
