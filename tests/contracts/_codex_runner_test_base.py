"""Local socket fixtures and fake Codex protocol for runner contracts."""

import asyncio
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager
import errno
from itertools import count
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import patch

from boxes.codex_runner import CodexRunner
from boxes.codex_runner.daemon import Pool, SessionHandler
from boxes.codex_runner.transport import control, new_socket_path, remove_socket
from boxes.codex_runner.wire import MESSAGE_LIMIT
from contracts.runner_contract import TurnRequest


APPROVALS = (
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval",
    "execCommandApproval", "applyPatchApproval",
)

FAKE_CODEX = '''#!/usr/bin/env python3
import itertools
import json
import os
from pathlib import Path
import signal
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
            # Keep stdout open after closing stdin so the next write hits EPIPE.
            signal.pause()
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
        self.pools = {}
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
        try:
            for config, pool in self.pools.items():
                if not pool.done():
                    control(self, config, "stop", timeout=1)
                pool.result(5)
        finally:
            self.loop.call_soon_threadsafe(self.shutdown.set)
            self.worker.join(5)
            if self.worker.is_alive():
                raise TimeoutError("Socket pair listener did not exit")

    async def serve(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], ready: Future) -> None:
        @asynccontextmanager
        async def listen(session: SessionHandler):
            endpoint = str(next(self.endpoints))
            self.listeners[endpoint] = session

            def published():
                if not ready.done():
                    ready.set_result(None)

            # Pool.serve publishes the endpoint before yielding to the event loop.
            self.loop.call_soon(published)
            try:
                yield {"endpoint": endpoint}
            finally:
                del self.listeners[endpoint]

        try:
            await Pool(config, identity, proxy).serve(listen)
        except BaseException as exc:
            if not ready.done():
                ready.set_exception(exc)
            raise
        finally:
            os.close(lock)

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float) -> None:
        ready = Future()
        pool = asyncio.run_coroutine_threadsafe(self.serve(config, os.dup(lock), identity, proxy, ready), self.loop)
        self.pools[config] = pool
        try:
            ready.result(max(0, deadline - time.monotonic()))
        except TimeoutError:
            pool.cancel()
            raise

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


class LiveRunnerTestBase(unittest.TestCase):
    unix_transport = False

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
        if not self.unix_transport or self.proxy_check is not None:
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
        if self.transport is None:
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
