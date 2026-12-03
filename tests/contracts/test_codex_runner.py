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
from boxes.codex_runner.daemon import Pool, SessionHandler
from boxes.codex_runner.home import inherited_effort, prepare_home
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
        if Path(params["cwd"]).name == "stall-open":
            continue
        if Path(params["cwd"]).name == "slow-open":
            time.sleep(0.35)
        broken_pipe = Path(params["cwd"]).name == "broken-pipe"
        if broken_pipe:
            os.close(sys.stdin.fileno())
        send(id=request_id, result={"thread": {"id": sid, "cwd": params["cwd"]}})
        if broken_pipe:
            time.sleep(5)
    elif method == "turn/start":
        sid, turn = params["threadId"], f"turn-{next(ids)}"
        prompt = params["input"][0]["text"]
        record(method, turnId=turn, **params)
        if prompt == "Unconfirmed start":
            notice("turn/started", threadId=sid, turn={"id": turn})
            continue
        if prompt == "Late start":
            time.sleep(0.35)
        send(id=request_id, result={"turn": {"id": turn}})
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
        self.assertNotIn("serviceTier", started[0])
        self.assertEqual(started[1]["developerInstructions"], custom.instructions)
        self.assertEqual(started[1]["model"], custom.model)
        self.assertEqual(started[1]["config"]["model_reasoning_effort"], "high")
        self.assertEqual(self.log("thread/resume")[0]["threadId"], written.session_id)
        turns_started = self.log("turn/start")
        self.assertNotIn("effort", turns_started[0])
        self.assertNotIn("serviceTier", turns_started[0])
        self.assertEqual(turns_started[1]["effort"], "high")
        self.assertEqual(turns_started[1]["outputSchema"], CUSTOM_SCHEMA)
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


if __name__ == "__main__":
    unittest.main()
