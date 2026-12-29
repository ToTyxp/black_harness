"""Local socket fixtures and fake Codex protocol for runner contracts."""

import asyncio
from concurrent.futures import CancelledError, Future, wait
from contextlib import asynccontextmanager, contextmanager, suppress
import errno
import fcntl
from functools import partial
from inspect import getfile
from itertools import count
import json
import os
from pathlib import Path
import signal
import socket
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
from typing import BinaryIO
import unittest
from unittest.mock import patch

from boxes.codex_runner import CodexRunner
from boxes.codex_runner._defaults import CANCEL_POLL_SEC
from boxes.codex_runner.app_server import AppServer
from boxes.codex_runner.daemon import Pool, SessionHandler
from boxes.codex_runner.model_tiers import resolve_service_tier_candidates
from boxes.codex_runner.transport import check_cancelled, control, new_socket_path, remove_socket
from boxes.codex_runner.wire import MESSAGE_LIMIT, encode
from contracts.policies.guard_policy import get_guard_policy
from contracts.ports.guard_contract import TurnSandboxPolicy, TurnSandboxRequest
from contracts.ports.runner_contract import CancelCheck, TurnRequest, WORKER_RECEIPT_SCHEMA
from tests._support.fake_codex_server import FakeCodex


APPROVALS = (
    "item/commandExecution/requestApproval", "item/fileChange/requestApproval", "item/permissions/requestApproval",
)


def sandbox_policy(req: TurnSandboxRequest) -> TurnSandboxPolicy:
    guard = get_guard_policy()
    role = guard.rpc_roles[req.role][req.sandbox]
    denied = [req.config_dir] if req.config_dir else []
    if req.codex_home:
        denied.extend(str(Path(req.codex_home) / name) for name in guard.paths.codex_home_sensitive_entries)
    fs = {":root": "read", **dict.fromkeys(denied, "none")}
    env = dict(guard.sandboxes[req.sandbox].env_set)
    if req.turn_tmp:
        fs[req.cwd] = fs[req.turn_tmp] = "write"
        fs[str(Path(req.cwd) / ".git")] = role.git_dir_access
        fs[str(Path(req.cwd) / ".jj")] = role.jj_dir_access
        env["TMPDIR"] = req.turn_tmp
    return TurnSandboxPolicy(
        req.profile_name, f"guard:rpc_roles.{req.role}.{req.sandbox}", req.role, req.sandbox, req.cwd, req.repo,
        turn_tmp=req.turn_tmp, filesystem=fs, env_set=env, denied_roots=tuple(denied),
        writable_roots=(req.cwd, req.turn_tmp) if req.turn_tmp else (),
        git_dir_access=role.git_dir_access, allow_git_write=role.allow_git_write,
    )


def thread_response(params, sid):
    config = params["config"]
    profile = config["default_permissions"]
    permissions = config["permissions"][profile]
    fs = permissions["filesystem"]
    sandbox = {"type": "readOnly", "networkAccess": permissions["network"]["enabled"]}
    if fs.get(params["cwd"]) == "write":
        sandbox.update(type="workspaceWrite", excludeSlashTmp=True, excludeTmpdirEnvVar=True,
                       writableRoots=[p for p, access in fs.items() if p != params["cwd"] and access == "write"])
    return {
        "thread": {"id": sid, "cwd": params["cwd"]}, "cwd": params["cwd"], "sandbox": sandbox,
        "approvalPolicy": params["approvalPolicy"], "approvalsReviewer": params["approvalsReviewer"],
        "activePermissionProfile": {"id": profile, "extends": None},
    }


class ContractFakeCodex(FakeCodex):
    stdio = False

    def __init__(self, emit, log_path):
        super().__init__(emit)
        self.log_path = Path(log_path)
        self.pending = {}
        self.interrupt_groups = {}
        self.unconfirmed = set()
        self.catalog = os.environ.get("FAKE_CODEX_MODELS_JSON")

    def record(self, event, **data):
        with self.log_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event": event, **data}) + "\n")

    def record_start(self):
        self.record(
            "start", pid=os.getpid(), argv=sys.argv[1:], cwd=os.getcwd(), home=os.environ["CODEX_HOME"],
            proxy={key: value for key, value in os.environ.items() if key.lower().endswith("_proxy")},
        )

    def initialize(self, method, request_id, params):
        self.record(method, **params)
        self.reply(request_id)

    unsubscribe = clean = initialize

    def model_list(self, method, request_id, params):
        self.record(method, **params)
        if self.catalog:
            self.send(id=request_id, result={"data": json.loads(self.catalog), "nextCursor": None})
        else:
            super().model_list(method, request_id, params)

    def interrupt(self, method, request_id, params):
        self.record(method, **params)
        group = self.interrupt_groups.pop(params["turnId"], None)
        if group is None:
            self.reply(request_id)
            if params["turnId"] not in self.unconfirmed:
                self.notice("turn/completed", threadId=params["threadId"],
                            turn={"id": params["turnId"], "status": "interrupted"})
        else:
            expected, replies = group
            replies.append((request_id, params))
            if len(replies) == expected:
                for reply, target in replies:
                    self.reply(reply)
                    self.notice("turn/completed", threadId=target["threadId"],
                                turn={"id": target["turnId"], "status": "interrupted"})

    def open_thread(self, method, request_id, params):
        sid = params["threadId"] if method == "thread/resume" else f"session-{next(self.ids)}"
        self.record(method, **params)
        if params.get("serviceTier") == "ultrafast" and params.get("model") == "reject-thread-ultrafast":
            self.send(id=request_id, error={"code": -32602, "message": "service_tier ultrafast is not supported for this model"})
            return
        if Path(params["cwd"]).name == "stall-open":
            return
        if Path(params["cwd"]).name == "slow-open":
            assert self.stdio
            time.sleep(0.35)
        broken_pipe = Path(params["cwd"]).name == "broken-pipe"
        if broken_pipe:
            assert self.stdio
            os.close(sys.stdin.fileno())
        tier_reply = "priority" if params.get("serviceTier") == "fast" else params.get("serviceTier")
        result_payload = thread_response(params, sid)
        if params.get("model"):
            result_payload["model"] = params["model"]
        if params.get("model") == "drifting-model":
            result_payload["model"] = "other"
        if params.get("model") == "silent-drop-ultrafast" and params.get("serviceTier") == "ultrafast":
            result_payload["serviceTier"] = None
        elif tier_reply:
            result_payload["serviceTier"] = tier_reply
        self.send(id=request_id, result=result_payload)
        if broken_pipe:
            # Keep stdout open after closing stdin so the next write hits EPIPE.
            signal.pause()

    def start_turn(self, method, request_id, params):
        sid, turn = params["threadId"], f"turn-{next(self.ids)}"
        prompt = params["input"][0]["text"]
        self.record(method, turnId=turn, **params)
        if params.get("serviceTier") == "ultrafast" and prompt == "Reject turn start ultrafast":
            self.send(id=request_id, error={"code": -32602, "message": "Invalid serviceTier: ultrafast unavailable"})
            return
        if prompt == "Unconfirmed start":
            self.notice("turn/started", threadId=sid, turn={"id": turn})
            return
        if prompt == "Late retry" and params.get("serviceTier") != "ultrafast":
            assert self.stdio
            time.sleep(0.35)
            self.send(id=request_id, result={"turn": {"id": turn}})
            return
        if prompt == "Late start":
            assert self.stdio
            time.sleep(0.35)
        self.send(id=request_id, result={"turn": {"id": turn}})
        if prompt == "Update thread settings":
            self.notice("thread/settings/updated", threadId=sid,
                        threadSettings={"model": "  updated-model  ", "serviceTier": "priority"})
        if prompt == "Change reviewer":
            self.notice("thread/settings/updated", threadId=sid, threadSettings={"approvalsReviewer": "auto_review"})
        if prompt == "Change network":
            self.notice("thread/settings/updated", threadId=sid, sandboxPolicy={"type": "readOnly", "networkAccess": True})
        if prompt in ("Fail completed ultrafast", "Late retry") and params.get("serviceTier") == "ultrafast":
            self.notice("turn/completed", threadId=sid, turn={
                "id": turn, "status": "failed",
                "error": {"message": "Requested service tier ultrafast is not available for this model"},
            })
            return
        if prompt == "Fail completed non-tier":
            self.notice("turn/completed", threadId=sid, turn={
                "id": turn, "status": "failed",
                "error": {"message": "context window exceeded"},
            })
            return
        if prompt == "Unconfirmed interrupt":
            self.unconfirmed.add(turn)
            return
        if prompt in ("Change network", "Change reviewer", "Idle turn", "Late start", "Interruptible turn"):
            return
        if prompt == "Close stream":
            assert self.stdio
            sys.exit(0)
        if prompt in ("Partial", "interrupted", "turn_aborted", "Periodic"):
            for key, meta in (("note", {"phase": "commentary"}), ("side", {"delivery": "async"})):
                self.notice("item/started", threadId=sid, turnId=turn,
                            item={"id": key, "type": "agentMessage", "text": "", **meta})
            for key, text in (("a", "你"), ("note", "hidden"), ("b", "好"), ("side", "hidden"), ("a", "!")):
                self.notice("item/agentMessage/delta", threadId=sid, turnId=turn, itemId=key, delta=text)
            if prompt == "Periodic":
                for _ in range(2):
                    self.notice("item/agentMessage/delta", threadId=sid, turnId=turn, itemId="a", delta="ab" * 4096)
            elif prompt != "Partial":
                self.notice("turn/completed", threadId=sid, turn={"id": turn, "status": prompt, "items": []})
            return
        if prompt == "Command breaker":
            commands = [("pwd", 1)] * 3 + [("ls", 1)] + [("pwd", 1)] * 3 + [("pwd", 0)] + [("pwd", 1)] * 4
            for command, exit_code in commands:
                item = {"id": f"command-{next(self.ids)}", "type": "commandExecution", "command": command}
                self.notice("item/started", threadId=sid, turnId=turn, item=item)
                item.update(status="completed", exitCode=exit_code)
                self.notice("item/completed", threadId=sid, turnId=turn, item=item)
                self.notice("item/completed", threadId=sid, turnId=turn, item=item)
            return
        if prompt in ("Hold children", "Parent completed"):
            child, child_turn = f"child-{turn}", f"child-turn-{turn}"
            other, other_turn = f"other-{turn}", f"other-turn-{turn}"
            done, done_turn = f"done-{turn}", f"done-turn-{turn}"
            spawn = {"id": "spawn", "type": "collabAgentToolCall", "tool": "spawnAgent", "receiverThreadIds": [child]}
            self.notice("item/started", threadId=sid, turnId=turn, item=spawn)
            self.notice("item/completed", threadId=sid, turnId=turn, item=spawn)
            for worker in (other, done):
                source = {"subAgent": {"thread_spawn": {"parent_thread_id": sid}}}
                self.notice("thread/started", thread={"id": worker, "source": source})
            for worker, worker_turn in ((child, child_turn), (other, other_turn), (done, done_turn)):
                self.notice("turn/started", threadId=worker, turn={"id": worker_turn})
            self.notice("turn/completed", threadId=done, turn={"id": done_turn, "status": "completed"})
            group = (3 if prompt == "Hold children" else 2, [])
            for active in (turn, child_turn, other_turn):
                self.interrupt_groups[active] = group
            item = {"id": "compact", "type": "contextCompaction"}
            self.notice("item/started", threadId=child, turnId=child_turn, item=item)
            self.notice("item/completed", threadId=child, turnId=child_turn, item=item)
            self.notice("thread/compacted", threadId=other, turnId=other_turn)
            self.notice("item/completed", threadId=other, turnId=other_turn, item={"id": "search", "type": "webSearch"})
            if prompt == "Parent completed":
                self.notice("turn/completed", threadId=sid, turn={"id": turn, "status": "completed"})
                return
        usage = {"inputTokens": 100, "cachedInputTokens": 75, "outputTokens": 20}
        self.notice("thread/tokenUsage/updated", threadId=sid, tokenUsage={"last": usage, "total": usage})
        self.notice("thread/tokenUsage/updated", threadId=sid, tokenUsage={"last": usage, "total": usage})
        selected = APPROVALS[:2]
        if prompt in ("Bridge approvals", "Custom turn", "Approval breaker", "Hold children"):
            selected = APPROVALS
        if prompt == "Approval breaker":
            selected += (APPROVALS[0], APPROVALS[2])
        if prompt in ("Hold approval", "Close during approval"):
            self.notice("item/agentMessage/delta", threadId=sid, turnId=turn, itemId="draft", delta="draft")
            selected = APPROVALS[:1]
        for approval in selected:
            key = f"approval-{next(self.ids)}"
            self.pending[key] = (sid, turn, approval, prompt, params.get("outputSchema"))
            self.send(id=key, method=approval, params={"threadId": sid, "turnId": turn,
                 "command": "pwd", "permissions": {"network": {"enabled": True}}})
        if prompt == "Close during approval":
            assert self.stdio
            time.sleep(0.25)
            sys.exit(0)

    def receive_reply(self, request_id, message):
        if request_id not in self.pending:
            return
        sid, turn, approval, prompt, structured = self.pending.pop(request_id)
        self.record("approval", method=approval, result=message.get("result"), threadId=sid)
        if prompt not in ("Approval breaker", "Hold children") and not any(
            entry[1] == turn for entry in self.pending.values()
        ):
            if structured:
                receipt = {"state": "completed", "summary": prompt, "assumptions": ["from Codex"]}
                if structured == WORKER_RECEIPT_SCHEMA:
                    if prompt == "Request context":
                        receipt.update(state="need_context", edits=[], reads=[dict(path="old", start_line=1, end_line=3)])
                    else:
                        edit = dict(path="new", op="rename", from_path="old", old=None, new=None,
                                    start_line=None, end_line=None)
                        receipt.update(edits=[edit], reads=[])
                text = json.dumps(receipt)
            else:
                text = prompt
            if prompt == "invalid JSON":
                text = "{"
            item = {"id": f"item-{turn}", "type": "agentMessage", "phase": "final_answer"}
            self.notice("item/agentMessage/delta", threadId=sid, turnId=turn, itemId=item["id"], delta=text)
            self.notice("item/completed", threadId=sid, turnId=turn, item=item)
            self.notice("turn/completed", threadId=sid, turn={"id": turn, "status": "completed"})


class StdioContractFakeCodex(ContractFakeCodex):
    stdio = True

    def __init__(self, emit, log_path):
        super().__init__(emit, log_path)
        self.record_start()


CUSTOM_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["state", "summary", "assumptions"],
    "properties": {
        "state": {"const": "completed"}, "summary": {"type": "string"},
        "assumptions": {"type": "array", "items": {"type": "string"}},
    },
}


class InProcessAppServer(AppServer):
    """Feed fake replies through the real app-server reader without a child process."""

    def __init__(self, log_path):
        super().__init__()
        self.log_path = log_path
        self.stdout = asyncio.StreamReader(limit=MESSAGE_LIMIT)
        self.fake = ContractFakeCodex(lambda message: self.stdout.feed_data(encode(message)), log_path)

    def replacement(self):
        return InProcessAppServer(self.log_path)

    async def start(self, codex, home, proxy):
        self.process = SimpleNamespace(stdout=self.stdout, pid=os.getpid())
        self.reader = asyncio.create_task(self.read())
        await self.call("initialize", {})

    def send(self, message):
        self.fake.dispatch(message)

    async def drain(self):
        pass

    async def close(self):
        self.stdout.feed_eof()
        await self.reader
        return True


class SocketPairLoop:
    """Reuse the background loop across the cases of one test class."""

    def __init__(self) -> None:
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


class SocketPairTransport:
    """Connect to an isolated Pool on the class loop using socket pairs."""

    def __init__(self, loop, fake_log=None):
        self.loop = loop
        self.fake_log = fake_log
        self.listeners = {}
        self.pools = {}
        self.endpoints = count(1)

    def close(self) -> None:
        for config, pool in self.pools.items():
            if not pool.done():
                control(self, config, "stop", timeout=1)
            with suppress(CancelledError):
                pool.result(5)

    async def serve(self, config: Path, lock: BinaryIO, identity: dict, proxy: dict[str, str], ready: Future,
                    denied_paths: tuple[str, ...]) -> None:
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

        with lock:
            try:
                pool = Pool(config, identity, proxy, denied_paths=denied_paths)
                if self.fake_log is not None:
                    pool.app = InProcessAppServer(self.fake_log)
                    # In-process fixtures have no daemon. Use a PID outside the host PID range.
                    pool.pid = 2**30
                await pool.serve(listen)
            except BaseException as exc:
                if not ready.done():
                    ready.set_exception(exc)
                raise

    def launch(self, config: Path, lock: int, identity: dict, proxy: dict[str, str], deadline: float,
               denied_paths: tuple[str, ...] = (), *, cancel_check: CancelCheck | None = None) -> None:
        check_cancelled(cancel_check)
        ready = Future()
        pool = asyncio.run_coroutine_threadsafe(
            self.serve(config, os.fdopen(os.dup(lock), "rb"), identity, proxy, ready, denied_paths), self.loop,
        )
        self.pools[config] = pool
        try:
            while not ready.done():
                check_cancelled(cancel_check)
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Socket pair pool startup timed out")
                wait((ready,), timeout=remaining if cancel_check is None else min(remaining, CANCEL_POLL_SEC))
        except BaseException:
            pool.cancel()
            raise
        ready.result()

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


def hold_detached_pool():
    """Run a real pool and stdio child on the socket-pair fixture until the scheduler reaps them."""
    config = Path(os.environ["BBX_CONFIG_DIR"])
    with (config / "pool.lock").open("wb") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        loop = SocketPairLoop()
        transport = SocketPairTransport(loop.loop)
        try:
            transport.launch(config, lock.fileno(), {"codex": os.environ["CODEX_BIN"]}, {}, time.monotonic() + 10)
            status = control(transport, config, "status")
            print(status["pid"], flush=True)
            time.sleep(30)
        finally:
            transport.close()
            loop.close()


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
    subprocess_app_server = True
    native_effort = "medium"

    def use_rejection_fixture(self):
        # The fake server rejects ultrafast. Supply an explicit retry order for these scenarios.
        self.enterContext(patch(
            "boxes.codex_runner.daemon.resolve_service_tier_candidates",
            partial(resolve_service_tier_candidates, preference=("ultrafast", "fast")),
        ))

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.socket_loop = None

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
        self.log_path = self.path / "rpc.jsonl"
        if not self.unix_transport or self.proxy_check is not None:
            cls = type(self)
            if cls.socket_loop is None:
                cls.socket_loop = SocketPairLoop()
                cls.addClassCleanup(cls.socket_loop.close)
            fake_log = None if self.unix_transport or self.subprocess_app_server else self.log_path
            self.transport = SocketPairTransport(cls.socket_loop.loop, fake_log)
        binary = self.path / "codex"
        self.write_fake_binary(StdioContractFakeCodex, str(self.log_path))
        self.source_home = self.path / "user-codex-home"
        self.source_home.mkdir()
        (self.source_home / "config.toml").write_text(
            'model = "native-default-model"\n'
            f'model_reasoning_effort = "{self.native_effort}"\n'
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
        self.cwd = self.path / "cwd"
        self.repo.mkdir()
        self.cwd.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "BBX_PROXY_HOST": "127.0.0.1", "BBX_PROXY_PORT": self.proxy_port,
            "CODEX_BIN": str(binary), "CODEX_HOME": str(self.source_home), "BBX_CONFIG_DIR": str(self.config),
            "HTTP_PROXY": "http://other.invalid:8080", "custom_proxy": "http://other.invalid:8081",
        }))
        self.runner = self.make_runner()
        if self.transport is not None:
            self.addCleanup(self.transport.close)
        else:
            self.addCleanup(lambda: self.assertTrue(self.runner.drain_pool(5)))
        self.request = TurnRequest(str(self.cwd), str(self.repo), "First turn")

    def write_fake_binary(self, server, *args):
        binary = self.path / "codex"
        repo = Path(__file__).resolve().parents[2]
        module = ".".join(Path(getfile(server)).resolve().relative_to(repo).with_suffix("").parts)
        binary.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "sys.dont_write_bytecode = True\n"
            f"sys.path.insert(0, {str(repo)!r})\n"
            "from tests._support.fake_codex_server import serve_stdio\n"
            f"from {module} import {server.__name__}\n"
            f"serve_stdio({server.__name__}, *{args!r})\n",
            encoding="utf-8",
        )
        binary.chmod(0o700)

    def make_runner(self, policy=None, config=None) -> CodexRunner:
        return CodexRunner(policy, config, "test-snapshot", proxy_check=self.proxy_check, transport=self.transport,
                           sandbox_resolver=sandbox_policy, turn_tmp_root=self.path / "turns")

    def log(self, event: str) -> list[dict]:
        with self.log_path.open(encoding="utf-8") as stream:
            return [message for line in stream if (message := json.loads(line))["event"] == event]

    def wait_binding(self, lease_id: str) -> dict:
        deadline = time.monotonic() + 5
        while True:
            for live in self.runner.read_pool_live_status().live_turns:
                if live["lease_id"] == lease_id and live["turn_id"]:
                    return dict(pool_instance_id=live["pool_instance_id"], thread_id=live["session_id"],
                                turn_id=live["turn_id"], lease_id=live["lease_id"], generation=live["generation"])
            self.assertLess(time.monotonic(), deadline, "Leased turn did not start")
            time.sleep(0.02)

    def wait_idle(self, runner=None) -> None:
        runner = self.runner if runner is None else runner
        deadline = time.monotonic() + 5
        while runner.read_pool_live_status().active_turns:
            self.assertLess(time.monotonic(), deadline, "Turn did not detach")
            time.sleep(0.02)
