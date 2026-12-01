"""Exercise the headless runner through its public port and real local sockets."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import os
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import patch

from boxes.codex_runner import CodexRunner, DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS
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

methods = __APPROVALS__
log = Path(__LOG__)
ids = itertools.count(1)
pending = {}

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
    if method in ("initialize", "thread/unsubscribe", "turn/interrupt"):
        send(id=request_id, result={})
    elif method in ("thread/start", "thread/resume"):
        sid = params["threadId"] if method == "thread/resume" else f"session-{next(ids)}"
        record(method, **params)
        send(id=request_id, result={"thread": {"id": sid, "cwd": params["cwd"]}})
    elif method == "turn/start":
        sid, turn = params["threadId"], f"turn-{next(ids)}"
        prompt = params["input"][0]["text"]
        record(method, **params)
        send(id=request_id, result={"turn": {"id": turn}})
        usage = {"inputTokens": 100, "cachedInputTokens": 75, "outputTokens": 20}
        notice("thread/tokenUsage/updated", threadId=sid, tokenUsage={"last": usage, "total": usage})
        notice("thread/tokenUsage/updated", threadId=sid, tokenUsage={"last": usage, "total": usage})
        for approval in methods:
            key = f"approval-{next(ids)}"
            pending[key] = (sid, turn, approval, prompt, "outputSchema" in params)
            send(id=key, method=approval, params={"threadId": sid, "turnId": turn,
                 "command": "pwd", "permissions": {"network": {"enabled": True}}})
    elif request_id in pending:
        sid, turn, approval, prompt, structured = pending.pop(request_id)
        record("approval", method=approval, result=message.get("result"), threadId=sid)
        if not any(entry[1] == turn for entry in pending.values()):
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


class OfflineRunnerTests(unittest.TestCase):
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


class LiveRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())).resolve()
        proxy = self.enterContext(socket.create_server(("127.0.0.1", 0)))
        self.log_path = self.path / "rpc.jsonl"
        binary = self.path / "codex"
        binary.write_text(FAKE_CODEX.replace("__LOG__", repr(str(self.log_path))).replace("__APPROVALS__", repr(APPROVALS)),
                          encoding="utf-8")
        binary.chmod(0o700)
        self.source_home = self.path / "user-codex-home"
        self.source_home.mkdir()
        (self.source_home / "auth.json").write_text('{"fake": true}', encoding="utf-8")
        self.config = self.path / "runtime"
        self.repo = self.path / "repo"
        self.cwd = self.path / "worktree"
        self.repo.mkdir()
        self.cwd.mkdir()
        self.proxy_port = str(proxy.getsockname()[1])
        self.enterContext(patch.dict(os.environ, {
            "BBX_PROXY_HOST": "127.0.0.1", "BBX_PROXY_PORT": self.proxy_port,
            "CODEX_BIN": str(binary), "CODEX_HOME": str(self.source_home), "CODEX_BLACKBOX_CONFIG_DIR": str(self.config),
            "HTTP_PROXY": "http://other.invalid:8080", "custom_proxy": "http://other.invalid:8081",
        }))
        self.runner = CodexRunner(snapshot_root="test-snapshot")
        self.addCleanup(lambda: self.assertTrue(self.runner.drain_pool(5)))
        self.request = TurnRequest(str(self.cwd), str(self.repo), "First turn")

    def log(self, event: str) -> list[dict]:
        with self.log_path.open(encoding="utf-8") as stream:
            return [message for line in stream if (message := json.loads(line))["event"] == event]

    def test_pool_reuses_app_server_and_bridges_each_callers_approvals(self) -> None:
        probe = self.runner.probe()
        self.assertTrue(probe.ok, probe)
        self.assertFalse(probe.pool.running)
        self.assertFalse(self.config.exists())
        seen = []

        def policy(req):
            seen.append(req)
            if req.method == APPROVALS[2] and not req.readonly:
                return RpcApprovalDecision(True, {"permissions": {}, "scope": "turn"})
            return RpcApprovalDecision(not req.readonly)

        runner = CodexRunner(policy, self.config, "test-snapshot")
        readonly = runner.run_turn(self.request)
        self.assertTrue(readonly.ok, readonly)
        self.assertEqual(readonly.raw_text, "First turn")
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
        self.assertEqual([entry["permissions"] for entry in started], ["bbx_readonly", "bbx_workspace"])
        self.assertEqual([entry["approvalPolicy"] for entry in started], ["on-request", "on-request"])
        self.assertEqual(started[0]["developerInstructions"], DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS)
        self.assertEqual(started[1]["developerInstructions"], custom.instructions)
        self.assertEqual(started[1]["model"], custom.model)
        self.assertEqual(self.log("thread/resume")[0]["threadId"], written.session_id)
        self.assertEqual(self.log("turn/start")[1]["outputSchema"], CUSTOM_SCHEMA)
        denied = [{"decision": "decline"}] * 2 + [{"permissions": {}, "scope": "turn"}] + [
            {"decision": {"denied": {"rejection": "BBX approval policy"}}},
        ] * 2
        allowed = [{"decision": "accept"}] * 2 + [{"permissions": {}, "scope": "turn"}] + [{"decision": "approved"}] * 2
        self.assertEqual([event["result"] for event in self.log("approval")], denied + allowed + denied)

        start, = self.log("start")
        self.assertIn("app-server", start["argv"])
        self.assertIn("system_proxy_fallback", start["argv"])
        home = self.config / "codex-home"
        self.assertEqual((start["home"], start["cwd"]), (str(home), str(home)))
        self.assertEqual((home / "auth.json").read_text(), '{"fake": true}')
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
        runner = CodexRunner(policy, config, "test-snapshot")
        self.addCleanup(lambda: self.assertTrue(runner.drain_pool(5)))

        def fingerprint():
            return {
                entry.relative_to(config): (entry.stat().st_mtime_ns, entry.read_bytes() if entry.is_file() else None)
                for entry in (config, *config.rglob("*"))
            }

        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(runner.run_turn, self.request)
            try:
                self.assertTrue(ready.wait(5), task.result() if task.done() else "Turn has not asked for approval")
                before = fingerprint()
                live = CodexRunner(config_dir=config).read_pool_live_status()
                self.assertEqual((live.running, live.active_turns, len(live.live_turns)), (True, 1, 1))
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

    def test_restarts_when_proxy_changes_and_rejects_invalid_structured_output(self) -> None:
        result = self.runner.run_turn(replace(self.request, output_schema=CUSTOM_SCHEMA, prompt="invalid JSON"))
        self.assertEqual((result.ok, result.reason), (False, "receipt_invalid"), result)
        previous = self.runner.read_pool_live_status().pid
        with socket.create_server(("127.0.0.1", 0)) as proxy:
            port = proxy.getsockname()[1]
            with patch.dict(os.environ, {"BBX_PROXY_PORT": str(port)}):
                result = self.runner.run_turn(self.request)
        self.assertTrue(result.ok, result)
        self.assertNotEqual(self.runner.read_pool_live_status().pid, previous)
        self.assertEqual([event["proxy"]["HTTP_PROXY"] for event in self.log("start")],
                         [f"http://127.0.0.1:{self.proxy_port}", f"http://127.0.0.1:{port}"])


if __name__ == "__main__":
    unittest.main()
