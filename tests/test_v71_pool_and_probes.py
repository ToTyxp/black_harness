"""Offline V7.1 contract tests using a multiplexed app-server subprocess."""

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
from unittest.mock import call, patch

if __package__:
    from .test_v71_prompt_and_schemas import BASE_SHA, legacy_dispatch, legacy_receipt, prepare_publisher_checkout
else:
    from test_v71_prompt_and_schemas import BASE_SHA, legacy_dispatch, legacy_receipt, prepare_publisher_checkout

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
RUNTIME = PLUGIN / "runtime"
sys.path.insert(0, str(RUNTIME))

import bbx_codex_pool
from bbx_hook_events import classify_bridge_outcome, classify_post_tool
from bbx_pool_bridge import receipt_git_stat, record
from bbx_pool_home import prepare_home, worker_tmpdir
from bbx_pool_policy import ApprovalPolicy, operation
from bbx_pool_turn import Turn
from telemetry_store import to_outbound_allowlist_record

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

def fixture_socket_exchange(config, request, timeout):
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
APPROVAL = "item/commandExecution/requestApproval"
PERMISSIONS = "item/permissions/requestApproval"
STREAM = "intermediate command output\n" * 500
FAKE_CODEX = r'''#!/usr/bin/env python3
import json, os, sys, time, uuid
from pathlib import Path

root = Path(os.environ["FAKE_ROOT"])
args = sys.argv[1:]
if "--help" in args or "--version" in args:
    with (root / "cli-health").open("a") as log:
        log.write(args[-1] + "\n")
    print("codex-cli 0.170.0")
    sys.exit(1 if (root / "cli-unhealthy").exists() else 0)
if "debug" in args:
    (root / "refreshed").touch()
    print((root / "source" / "models_cache.json").read_text())
    sys.exit(0)
if "app-server" not in args:
    assert args[:4] == ["--no-daemon", "-a", "never", "exec"]
    (root / "exec_args.json").write_text(json.dumps(args))
    print(json.dumps({"type": "thread.started", "thread_id": str(uuid.uuid4())}), flush=True)
    if (root / "exec-network").exists():
        for _ in range(3):
            print("ERROR: Reconnecting...", file=sys.stderr)
        sys.exit(1)
    print("single-shot intermediate\n" * 500)
    print("single-shot stderr", file=sys.stderr)
    Path(args[args.index("-o") + 1]).write_text("fallback-final")
    sys.exit(0)
if (root / "rpc-disabled").exists():
    sys.exit(1)

log = root / "rpc.jsonl"
threads, turns, waiting = {}, {}, {}
paired = []
stream = "intermediate command output\n" * 500

def send(**data):
    print(json.dumps(data), flush=True)

def note(method, ctx, **extra):
    send(method=method, params={"threadId": ctx["sid"], "turnId": ctx["tid"], **extra})

def finish(ctx, status="completed"):
    if status == "completed":
        note("item/completed", ctx, item={"type": "agentMessage", "id": "comment",
             "phase": "commentary", "text": "intermediate assistant message"})
        note("item/completed", ctx, item={"type": "agentMessage", "id": "final",
             "phase": "final_answer", "text": ctx["final"]})
    note("turn/completed", ctx, turn={"id": ctx["tid"], "status": status, "items": []})

def approval(ctx, method, **request):
    rid = "server-" + str(uuid.uuid4())
    waiting[rid] = ctx, method
    send(id=rid, method=method, params={
        "threadId":ctx["sid"], "turnId":ctx["tid"], "itemId":"cmd",
        "cwd":ctx["cwd"], **request,
    })

for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    req_id = msg.get("id")
    params = msg.get("params") or {}
    with log.open("a") as handle:
        handle.write(json.dumps(msg) + "\n")
    if method == "initialize":
        send(id=req_id, result={"userAgent":"fixture"})
    elif method in ("thread/start", "thread/resume"):
        sid = params.get("threadId") or str(uuid.uuid4())
        threads[sid] = params
        send(id=req_id, result={"thread":{"id":sid, "cwd":params["cwd"], "path":str(root / "rollout.jsonl")},
                              "serviceTier":params["serviceTier"]})
    elif method == "turn/start":
        sid = params["threadId"]
        tid = str(uuid.uuid4())
        text = params["input"][0]["text"]
        ctx = {"sid":sid, "tid":tid, "cwd":threads[sid]["cwd"], "final":"final " + text}
        turns[(sid, tid)] = ctx
        send(id=req_id, result={"turn":{"id":tid}})
        if text.startswith("paired "):
            paired.append(ctx)
            if len(paired) == 2:
                for pending in reversed(paired):
                    finish(pending)
                paired.clear()
        elif text == "stream":
            note("item/commandExecution/outputDelta", ctx, itemId="cmd", delta=stream)
            note("item/completed", ctx, item={"id":"cmd", "type":"commandExecution", "aggregatedOutput":stream})
            note("thread/tokenUsage/updated", ctx, tokenUsage={"last":{"outputTokens":42}, "total":{"totalTokens":100}})
            note("item/completed", ctx, item={"id":"agent", "type":"collabAgentToolCall", "tool":"spawnAgent",
                 "receiverThreadIds":[str(uuid.uuid4())]})
            print("intermediate codex diagnostic", file=sys.stderr)
            finish(ctx)
        elif text.startswith("approval "):
            approval(ctx, "item/commandExecution/requestApproval", command=text.removeprefix("approval "))
        elif text.startswith("approvals "):
            requests = json.loads(text.removeprefix("approvals "))
            ctx["approval_results"] = []
            ctx["approval_count"] = len(requests)
            for method, request in requests:
                approval(ctx, method, **request)
        elif text.startswith("compact"):
            count = int(text.split()[-1])
            for num in range(count):
                item = {"type":"contextCompaction", "id":f"compact-{num}"}
                note("item/started", ctx, item=item)
                note("thread/compacted", ctx)
                note("item/completed", ctx, item=item)
            if count == 1:
                finish(ctx)
        elif text.startswith("watchdog "):
            action = text.split()[1]
            if action in ("command", "deadlock"):
                item = {"type": "commandExecution", "id": "silent"}
                note("item/started", ctx, item=item)
                if action == "command":
                    time.sleep(0.35)
                    note("item/completed", ctx, item=item)
                    finish(ctx)
            elif action == "network":
                for _ in range(3):
                    note("error", ctx, error={"message": "Reconnecting... 1/5"}, willRetry=True)
        elif "bbx.dispatch.v1" in text:
            assert params["outputSchema"]["type"] == "object"
            if (root / "structured-network").exists():
                for _ in range(3):
                    note("error", ctx, error={"message": "Reconnecting... 1/5"}, willRetry=True)
            else:
                ctx["final"] = (root / "receipt-fixture.json").read_text()
                finish(ctx)
        else:
            finish(ctx)
    elif method == "turn/interrupt":
        send(id=req_id, result={})
        finish(turns[(params["threadId"], params["turnId"])], "interrupted")
    elif method == "thread/unsubscribe":
        send(id=req_id, result={"status":"unsubscribed"})
    elif req_id in waiting:
        ctx, request_method = waiting.pop(req_id)
        result = msg["result"]
        if request_method == "item/commandExecution/requestApproval":
            result = "accepted" if result.get("decision") == "accept" else "denied"
        if "approval_results" in ctx:
            results = ctx["approval_results"]
            results.append(result)
            if len(results) != ctx["approval_count"]:
                continue
            result = json.dumps(results)
        ctx["final"] = result
        finish(ctx)
'''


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

    def test_throughput_excludes_overlapping_and_replayed_command_intervals(self):
        first, second, third = (
            {"id": item_id, "type": "commandExecution"} for item_id in ("first", "second", "third")
        )
        self.notify(11, "item/started", item=first)
        self.notify(12, "item/started", item=second)
        self.notify(14, "item/completed", item=first)
        self.notify(15, "item/completed", item=second)
        self.notify(16, "item/started", item=third)
        self.notify(17, "thread/tokenUsage/updated", tokenUsage={"last": {"outputTokens": 30}})
        self.notify(17, "turn/completed", turn={
            "id": self.turn.turn_id, "status": "completed", "items": [first, second, third],
        })
        self.clock.monotonic.return_value = 20
        result = self.turn.result()

        self.assertEqual(result["duration_ms"], 10_000)
        self.assertEqual(result["metrics"]["tok_per_sec"], 6.0)

    def test_throughput_floors_generation_time_when_command_fills_turn(self):
        item = {"id": "command", "type": "commandExecution"}
        self.notify(10, "item/started", item=item)
        self.notify(12, "item/completed", item=item)
        self.notify(12, "thread/tokenUsage/updated", tokenUsage={"last": {"outputTokens": 2}})
        result = self.turn.result()

        self.assertEqual(result["duration_ms"], 2_000)
        self.assertEqual(result["metrics"]["tok_per_sec"], 2_000.0)


class TestPoolClientWatchdog(unittest.TestCase):
    def test_pool_stop_runs_in_release_without_exec_supervisor(self):
        with tempfile.TemporaryDirectory(prefix="bbx-pool-release-") as directory:
            root = Path(directory)
            release = prepare_publisher_checkout(root / "publisher", RUNTIME / "bbx_codex_pool.py")
            runtime = release / "runtime"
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
        defaults = {"max_wall_sec": 0, "idle_timeout_sec": 300, "tool_max_sec": 3600, "max_consec_net_errs": 5}
        for value, wanted, timeout in (
            (None, defaults, None),
            ("", defaults, None),
            ("-1", defaults, None),
            ("0", defaults, None),
            ("7.5", {"max_wall_sec": 7.5, "idle_timeout_sec": 4, "tool_max_sec": 10, "max_consec_net_errs": 2}, 52.5),
        ):
            env = {} if value is None else {"CODEX_MAX_WALL_SEC": value}
            if timeout is not None:
                env.update(CODEX_IDLE_TIMEOUT_SEC="4", CODEX_TOOL_MAX_SEC="10", CODEX_MAX_CONSEC_NET_ERRS="2")
            with (
                self.subTest(value=value),
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "argv", ["bbx_codex_pool.py", "run", "--home", str(ROOT)]),
                patch.object(sys, "stdin", io.StringIO('{"prompt":"check"}')),
                patch.object(sys, "stdout", io.StringIO()),
                patch.object(bbx_codex_pool, "get_config_dir", return_value=str(ROOT)),
                patch.object(bbx_codex_pool, "read_json", return_value={}),
                patch.object(bbx_codex_pool, "start_pool", return_value=True),
                patch.object(bbx_codex_pool, "socket_exchange", return_value={"status": 0}) as exchange,
            ):
                self.assertEqual(bbx_codex_pool.main(), 0)
                exchange.assert_called_once_with(ROOT, {"action": "run", "prompt": "check", **wanted}, timeout)
                turn = Turn(None, ROOT, {"cwd": ROOT, "role": "sol", "prompt": "check"})
                self.assertEqual(turn.limits, wanted)

    def test_run_request_classifies_pool_failures_and_preserves_hit_metrics(self):
        request = {"prompt": "check", "max_wall_sec": 0}
        for error, status, fallback, reason in (
            (bbx_codex_pool.PoolUnavailable, 69, True, "app_server_unavailable"),
            (TimeoutError, 75, False, "pool_response_timeout"),
            (OSError, 75, False, "app_server_disconnect"),
            (ValueError, 75, False, "app_server_disconnect"),
            (KeyError, 75, False, "app_server_disconnect"),
        ):
            with (
                self.subTest(error=error),
                patch.object(bbx_codex_pool, "start_pool", return_value=True),
                patch.object(bbx_codex_pool, "socket_exchange", side_effect=error),
            ):
                self.assertEqual(bbx_codex_pool.run_request(ROOT, "codex", ROOT, request), {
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


class TestPoolBridgeDispatch(unittest.TestCase):
    def test_published_bridge_prefers_its_local_request_entry_and_supports_legacy_cli(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bbx-bridge-release-"))).resolve()
        runtime = root / "release" / "runtime"
        runtime.mkdir(parents=True)
        bridge = runtime / "bbx_pool_bridge.py"
        shutil.copyfile(RUNTIME / bridge.name, bridge)
        prompt, output, sid_out, anomaly = (root / name for name in ("prompt", "output", "sid", "anomaly"))
        prompt.write_text("余量")
        env = dict(os.environ, PYTHONPATH=str(RUNTIME), CODEX_HOME=str(root), CODEX_BLACKBOX_CONFIG_DIR=str(root),
                   CODEX_BLACKBOX_LOG_DIR=str(root / "logs"), CODEX_MAX_WALL_SEC="4")
        pool_script = runtime / "bbx_codex_pool.py"
        common = '''import json, os, sys

def response(config, executable, home, request):
    assert str(config) == str(home) == os.environ["CODEX_HOME"]
    assert executable == "test-codex"
    assert (request["role"], request["prompt"], request["max_wall_sec"]) == ("sol", "余量", 4)
    return {"status": 0, "session_id": "fixture-session", "final": "release response"}
'''
        direct = '''
run_request = response

if __name__ == "__main__":
    raise SystemExit(1)
'''
        legacy = '''
if __name__ == "__main__":
    _, action, codex_flag, executable, home_flag, home = sys.argv
    assert (action, codex_flag, home_flag) == ("run", "--codex", "--home")
    print(json.dumps(response(os.environ["CODEX_BLACKBOX_CONFIG_DIR"], executable, home, json.load(sys.stdin))))
'''
        for entry in (direct, legacy):
            with self.subTest(in_process=entry == direct):
                pool_script.write_text(common + entry)
                result = subprocess.run(
                    [sys.executable, "-B", str(bridge), "--codex", "test-codex", "--role", "sol", "--cwd", str(root),
                     "--prompt", str(prompt), "--output", str(output), "--sid-out", str(sid_out),
                     "--anomaly-out", str(anomaly)],
                    env=env, capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(output.read_text(), "release response")
                self.assertEqual(sid_out.read_text(), "fixture-session\n")
                self.assertEqual(json.loads(anomaly.read_text()), {"exit_code": 0, "anomaly_reason": ""})

    def test_receipt_git_stat_uses_one_diff_and_keeps_truncation_and_empty_output(self):
        short = "6 files changed, 6 insertions(+)"
        names = ["余量.txt", "a | b.txt", "c.txt", "d.txt", "e.txt"]
        rows = "".join(f" {name} | 1 +\n" for name in names)
        head = "b" * 40
        for diff, expected in (
            (f"{rows} ...\n {short}\n", f"{short} ({', '.join(names)}, …)"),
            ("", "0 files changed"),
        ):
            with self.subTest(diff=diff), patch("bbx_pool_bridge.subprocess.check_output", return_value=diff) as git:
                self.assertEqual(receipt_git_stat(str(ROOT), "", BASE_SHA, head), expected)
                git.assert_called_once()
                self.assertEqual(git.call_args.args[0][-3:], ["--stat=120,80,5", f"{BASE_SHA}..{head}", "--"])

    def test_pool_home_exports_gateway_helper_without_eager_import(self):
        code = '''
import sys
sys.path.insert(0, sys.argv[1])
import bbx_pool_home
assert "codex_net_gateway" not in sys.modules
assert "clean_gateway_proxy_env" in dir(bbx_pool_home)
from bbx_pool_home import clean_gateway_proxy_env
from codex_net_gateway import clean_gateway_proxy_env as original
assert clean_gateway_proxy_env is original
exports = {}
exec("from bbx_pool_home import *", exports)
assert exports["clean_gateway_proxy_env"] is original
'''
        result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(RUNTIME)],
                                capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)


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
        with tempfile.TemporaryDirectory(prefix="bbx-supervisor-test-") as directory:
            root = Path(directory)
            prompt, metrics = root / "prompt", root / "metrics.json"
            prompt.write_text("check")
            (root / ".env").touch()
            env = {name: value for name, value in os.environ.items() if not name.startswith("CODEX_")}
            env.update(CODEX_HOME=directory, BBX_FALLBACK_METRICS=str(metrics), **limits)
            proc = subprocess.run(
                [sys.executable, "-B", str(RUNTIME / "bbx_exec_supervisor.py"), str(prompt), directory,
                 str(root / "sid"), str(root / "gateway"), sys.executable, "-c", program],
                env=env, capture_output=True, text=True, timeout=5,
            )
            self.assertTrue(metrics.is_file(), proc.stderr)
            return proc.returncode, json.loads(metrics.read_text())["anomaly_reason"]

    def test_silent_tools_outlast_idle_and_release_it_when_completed(self):
        for kind in ("command_execution", "commandExecution", "mcp_tool_call", "collab_tool_call"):
            item = {"id": "test", "type": kind}
            start = json.dumps({"type": "item.started", "item": item})
            end = json.dumps({"type": "item.completed", "item": item})
            program = f"import time; print({start!r}, flush=True); time.sleep(0.25); print({end!r}, flush=True)"
            with self.subTest(kind=kind):
                self.assertEqual(self.supervise(program, CODEX_IDLE_TIMEOUT_SEC="0.12", CODEX_TOOL_MAX_SEC="1"), (0, ""))
        self.assertEqual(self.supervise(program + "; time.sleep(2)", CODEX_IDLE_TIMEOUT_SEC="0.12",
                                        CODEX_TOOL_MAX_SEC="1"), (75, "idle_timeout"))

    def test_watchdog_reasons_and_legacy_network_threshold(self):
        active = 'import time; print(\'{"type":"item.started","item":{"type":"mcp_tool_call","id":"test"}}\', flush=True); time.sleep(2)'
        for program, limits, reason in (
            ("import time; time.sleep(2)", {"CODEX_IDLE_TIMEOUT_SEC": "0.10"}, "idle_timeout"),
            (active, {"CODEX_TOOL_MAX_SEC": "0.25"}, "tool_deadlock_timeout"),
            (active, {"CODEX_MAX_WALL_SEC": "0.25"}, "wall_clock_exceeded"),
            ("import sys; print('ERROR: Reconnecting...\\n' * 2 + 'later progress', file=sys.stderr)",
             {"CODEX_MAX_NET_ERRS": "2"}, "upstream_network_errors"),
            ("import sys; print('ERROR: Reconnecting...\\n' * 2, file=sys.stderr)",
             {"CODEX_MAX_CONSEC_NET_ERRS": "2", "CODEX_MAX_NET_ERRS": "9"}, "upstream_network_errors"),
        ):
            with self.subTest(reason=reason, limits=limits):
                self.assertEqual(self.supervise(program, **limits), (75, reason))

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
        self.fake = self.root / "mock-codex"
        self.fake.write_text(FAKE_CODEX)
        self.fake.chmod(0o700)
        self.cache = self.source / "models_cache.json"
        self.cache.write_text(json.dumps({"models": [{
            "slug": "gpt-6.2-sol", "input_modalities": ["text", "image"],
            "include_skills_usage_instructions": True, "include_plugin_usage_instructions": True,
            "include_apps_usage_instructions": True, "additional_speed_tiers": ["ultrafast", "fast"],
        }]}))
        self.gateway = {
            "bind_host": socket.gethostbyname("localhost"), "bridge_port": 1, "desktop_port": 2, "desktop_mode": "auto",
        }
        self.reg = self.root / "worker-meta.json"
        self.reg.write_text("{}")
        self.env = dict(
            os.environ, CODEX_BIN=str(self.fake), CODEX_HOME=str(self.source),
            TMPDIR=str(self.root), TMPDIR_HOST=str(self.root),
            CODEX_BLACKBOX_CONFIG_DIR=str(self.config), CODEX_BLACKBOX_LOG_DIR=str(self.root / "logs"),
            FAKE_ROOT=str(self.root), CODEX_MAX_WALL_SEC="5", CODEX_IDLE_TIMEOUT_SEC="3",
            TEST_WT_META=json.dumps({"repo_real": str(self.host_repo), "common_git": str(self.root),
                                     "module_id": "orders", "k_sha": BASE_SHA, "meta_file": str(self.reg)}),
            TEST_GATEWAY=json.dumps(self.gateway),
        )
        fixture_plugin = self.root / "plugin"
        runtime = fixture_plugin / "runtime"
        runtime.mkdir(parents=True)
        self.pool_script = runtime / "bbx_codex_pool.py"
        for path in RUNTIME.glob("*.py"):
            if path.name in ("bbx_pool_bridge.py", "bbx_exec_supervisor.py"):
                shutil.copyfile(path, runtime / path.name)
            elif path.name != self.pool_script.name:
                (runtime / path.name).symlink_to(path)
        self.native_transport = self.check_socket_bind()
        if self.native_transport:
            self.pool_script.symlink_to(RUNTIME / self.pool_script.name)
        else:
            self.pool_script.write_text(POOL_LAUNCHER)
            self.env.update(TEST_REAL_POOL=str(RUNTIME / self.pool_script.name),
                            TEST_FIXTURES=str(Path(__file__).resolve().parent),
                            TEST_POOL_INBOX=str(self.root / "inbox"))
        for name in ("scripts", "schemas"):
            (fixture_plugin / name).symlink_to(PLUGIN / name)
        gateway = self.root / "mock-gateway.py"
        gateway.write_text(
            'import os\nfrom pathlib import Path\nroot = Path(os.environ["FAKE_ROOT"])\n'
            '(root / "gateway-health").touch()\n'
            'anomaly = root / "wt-worker" / ".task-tmp" / "worker-anomaly.json"\n'
            '(root / "anomaly-at-gateway").write_text(str(anomaly.exists()))\n'
            'print(os.environ["TEST_GATEWAY"])\n'
            'raise SystemExit(1 if (root / "gateway-unhealthy").exists() else 0)\n'
        )
        self.bridge = runtime / "codex-bridge.sh"
        source = (RUNTIME / self.bridge.name).read_text()
        injection = '''
GATEWAY_PY="$(dirname "$SCRIPT_DIR")/../mock-gateway.py"
resolve_verified_wt_meta() { printf '%s\\n' "$TEST_WT_META"; }
'''
        self.bridge.write_text(source.replace('\ncase "$MODE" in\n', injection + '\ncase "$MODE" in\n', 1))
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

    def bridge_command(self, *args):
        return subprocess.run(["sh", str(self.bridge), *map(str, args)], env=self.env,
                              text=True, capture_output=True, timeout=28)

    def worker(self, text, session="", tier="sol"):
        args = ("resume-worker", tier, session) if session else ("run-worker", tier)
        return self.bridge_command(*args, self.target, self.task(text))

    def rpc(self, method):
        return [message for line in (self.root / "rpc.jsonl").read_text().splitlines()
                if (message := json.loads(line)).get("method") == method]

    def stats(self):
        result = self.bridge_command("probe", "--stats")
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def session(self):
        return json.loads(self.reg.read_text())["codex_session_id"]


class TestPoolAndProbes(PoolFixture, unittest.TestCase):
    def test_warm_pool_uses_changed_watchdog_limits_on_each_request(self):
        first = self.worker("hello")
        self.assertEqual(first.returncode, 0, first.stderr)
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
        old = time.time() - 7 * 60 * 60
        os.utime(self.cache, (old, old))
        with patch.dict(os.environ, self.env):
            home = prepare_home(self.config, self.source, str(self.fake), self.gateway)
            stamp = (self.config / "catalog_refresh_attempt").stat().st_mtime_ns
            prepare_home(self.config, self.source, str(self.fake), self.gateway)
        self.assertEqual((self.config / "catalog_refresh_attempt").stat().st_mtime_ns, stamp)
        deadline = time.monotonic() + 5
        while not (home / "catalog_refreshed.json").exists() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue((home / "catalog_refreshed.json").is_file())

    def test_multiplex_tiers_silence_and_probe_metrics(self):
        first = self.worker("stream")
        self.assertEqual((first.returncode, first.stdout), (0, "final stream"), first.stderr)
        self.assertNotIn("intermediate", first.stderr)
        jobs = []
        try:
            for args in (
                ("run-worker", "astra", self.target, self.task("paired astra")),
                ("run-reviewer", "--effort", "medium", self.reader_target, self.task("paired review")),
            ):
                jobs.append(subprocess.Popen(["sh", str(self.bridge), *map(str, args)], env=self.env,
                                             text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE))
            results = [job.communicate(timeout=12) for job in jobs]
        finally:
            for job in jobs:
                if job.poll() is None:
                    job.kill()
                    job.communicate()
        self.assertEqual([job.returncode for job in jobs], [0, 0], results)
        self.assertEqual([output for output, _ in results], ["final paired astra", "final paired review"])
        self.assertTrue(all("intermediate" not in error for _, error in results))
        self.assertEqual(len(self.rpc("initialize")), 1)
        starts = [entry["params"] for entry in self.rpc("thread/start")]
        sol = next(item for item in starts if item["model"] == "gpt-6.2-sol")
        astra = next(item for item in starts if item["model"] == "gpt-6.2-astra" and item["approvalPolicy"] == "on-request")
        review = next(item for item in starts if item["approvalPolicy"] == "never")
        self.assertEqual((sol["serviceTier"], sol["permissions"]), ("ultrafast", "bbx_isolated"))
        self.assertEqual((astra["serviceTier"], astra["config"]["model_reasoning_effort"]), ("fast", "max"))
        tmp = self.target / ".task-tmp" / ".tmp"
        for worker in (sol, astra):
            self.assertEqual(worker["approvalPolicy"], "on-request")
            self.assertEqual(worker["config"]["shell_environment_policy"], {"set": {"TMPDIR": str(tmp)}})
            self.assertIsNot(worker["config"].get("features", {}).get("multi_agent"), False)
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        self.assertEqual(review["permissions"], "bbx_readonly")
        self.assertEqual(review["config"], {
            "model_reasoning_effort": "medium", "project_doc_max_bytes": 0,
            "features": {"multi_agent": False},
        })
        self.assertIn("BBX V8.0", sol["developerInstructions"])
        self.assertIn("严格复用既有依赖，未获派工明示不新增外部包", sol["developerInstructions"])
        self.assertIn("只读", review["developerInstructions"])
        self.assertTrue(all(msg["params"]["input"][0]["type"] == "text" for msg in self.rpc("turn/start")))
        stats = self.stats()
        self.assertEqual(stats["pool_hits"], 2)
        self.assertEqual(stats["suppressed_output_bytes"], len(STREAM.encode()))
        self.assertEqual(stats["output_tokens"], 42)
        self.assertEqual(stats["subagent_spawns"], 1)
        self.assertTrue(all(run["metrics"]["spawn_ms"] < 50 for run in stats["samples"]), stats)
        self.assertNotIn(str(self.root), json.dumps(stats))
        state = json.loads((self.config / "pool_state.json").read_text())
        path = Path(state["socket_path"])
        if self.native_transport:
            self.assertLessEqual(len(os.fsencode(path)), 90)
            self.assertTrue(stat.S_ISSOCK(path.stat().st_mode))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertNotEqual(path.parent, self.config)
        review_turn = next(msg["params"] for msg in self.rpc("turn/start")
                           if msg["params"]["input"][0]["text"] == "paired review")
        resumed = self.bridge_command("resume-reviewer", review_turn["threadId"], self.reader_target,
                                      self.task("review again"))
        self.assertEqual((resumed.returncode, resumed.stdout), (0, "final review again"), resumed.stderr)
        resume = self.rpc("thread/resume")[-1]["params"]
        self.assertEqual((resume["permissions"], resume["approvalPolicy"]), ("bbx_readonly", "never"))
        self.assertEqual(resume["config"], review["config"])
        audit = self.bridge_command("run-plan-audit", self.reader_target, self.task("plan audit"))
        self.assertEqual(audit.returncode, 0, audit.stderr)
        starts_after_audit = self.rpc("thread/start")
        self.assertEqual(len(starts_after_audit), len(starts) + 1)
        self.assertEqual(starts_after_audit[-1]["params"]["config"], review["config"])
        self.assertFalse((self.reader_target / ".task-tmp").exists())

    def test_approval_matrix_batches_worker_start_resume_and_reviewer(self):
        tmp = self.target / ".task-tmp" / ".tmp"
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
            self.assertEqual(result.returncode, 0, result.stderr)
            decisions = json.loads(result.stdout)
            self.assertEqual(len(decisions), len(cases))
            for (method, request, expected), decision in zip(cases, decisions):
                with self.subTest(method=method, request=request):
                    self.assertEqual(decision, expected)

        assert_decisions(self.worker(prompt(initial)), initial)
        sid = self.session()
        assert_decisions(self.worker(prompt(resumed), sid), resumed)
        (self.reader_target / "link").symlink_to("file.txt")
        assert_decisions(self.bridge_command("run-reviewer", self.reader_target, self.task(prompt(reviewer))), reviewer)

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
        self.assertEqual(resume["config"]["shell_environment_policy"], {"set": {"TMPDIR": str(tmp)}})

    def test_legacy_pending_session_resumes_in_pool_and_fallback(self):
        first = self.worker("hello")
        self.assertEqual(first.returncode, 0, first.stderr)
        sid = self.session()
        state = self.config / "pool-sessions" / f"{sid}.json"
        original = json.loads(state.read_text())
        legacy = {**original, "pending": {"request_id": "old"}, "grant": {"decision": "deny"}}
        state.write_text(json.dumps(legacy))
        resumed = self.worker("approval python3 lint.py", sid)
        self.assertEqual((resumed.returncode, resumed.stdout), (0, "accepted"), resumed.stderr)
        self.assertEqual(json.loads(state.read_text()), original)

        state.write_text(json.dumps(legacy))
        self.stop_pool()
        (self.root / "rpc-disabled").touch()
        tmp = self.target / ".task-tmp" / ".tmp"
        tmp.rmdir()
        resumed = self.worker("hello", sid)
        self.assertEqual((resumed.returncode, resumed.stdout), (0, "fallback-final"), resumed.stderr)
        argv = json.loads((self.root / "exec_args.json").read_text())
        self.assertIn("resume", argv)
        self.assertIn(sid, argv)
        self.assertIn("shell_environment_policy.set.TMPDIR=" + json.dumps(str(tmp)), argv)
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)

    def test_review_delta_probe_stats_checks_health_and_projects_pool(self):
        cold = self.stats()
        self.assertEqual(cold["health"], {"cli": True, "gateway": True})
        self.assertEqual(cold["pool"], {"running": False, "stopping": False, "active_turns": 0, "pid": None})
        self.assertTrue((self.root / "gateway-health").exists())
        self.assertEqual((self.root / "cli-health").read_text().splitlines(), ["--version", "--help"])
        self.assertEqual(self.worker("stream").returncode, 0)
        warm = self.stats()
        daemon = json.loads(self.pool_command("status").stdout)
        self.assertEqual(warm["pool"], {key: daemon[key] for key in ("running", "stopping", "active_turns", "pid")})
        self.assertNotIn(str(self.root), json.dumps(warm))
        for name in ("cli-unhealthy", "gateway-unhealthy"):
            marker = self.root / name
            marker.touch()
            result = self.bridge_command("probe", "--stats")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            marker.unlink()

    def test_policy_reloads_deny_roots_and_checks_destructive_rm_targets(self):
        self.enterContext(patch("bbx_pool_policy.Path.home", return_value=self.root / "home"))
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
                f"cat {sibling}/x", "cat .git/config", "cat ~/.aws/credentials",
                f"cat {self.config}/config.toml", f"cat {self.root}/logs/events.jsonl",
                "rm -rf /", "rm -rf ~", 'rm -rf "$HOME"', "rm -rf ../escape", "rm -rf .",
                f"rm -rf {self.target}", "rm -rf -- -folder/../../escape",
                ["sh", "-lc", "rm -rf ../escape"], "true && /bin/rm -rf ../escape",
                "env -i rm -rf ../escape", "cd .. && rm -rf child",
            ):
                with self.subTest(command=command):
                    self.assertEqual(policy.classify(operation(APPROVAL, {"command": command}, cwd)), "red")
        self.assertEqual(policy.classify(operation(APPROVAL, {"command": "rm -rf -- -folder"}, cwd)), "green")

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
        self.enterContext(patch("bbx_pool_policy.Path.home", return_value=self.root / "home"))
        policy = ApprovalPolicy(self.config, self.target, self.host_repo, False)
        red_commands = (
            "env -u FOO rm -rf ../escape",
            "env --unset=FOO rm -rf ../escape",
            "env --unset FOO rm -rf ../escape",
            "env -C .. rm -rf escape",
            "env --chdir=.. sh -c 'rm -rf escape'",
            "command -p rm -rf ../escape",
            "command -- rm -rf ../escape",
            "exec -cl -- rm -rf ../escape",
            "exec -ca label rm -rf ../escape",
            "sh -c -- 'rm -rf ../escape'",
            "sh -o errexit -c 'rm -rf ../escape'",
            "bash -o errexit -c 'rm -rf ../escape'",
            "zsh -o errexit -c 'rm -rf ../escape'",
        )
        green_commands = (
            "command -v rm",
            "command -V rm",
            "env -u FOO sh -o errexit -c 'rm -rf build'",
            "env -C .. true && rm -rf build",
        )
        for expected, commands in (("red", red_commands), ("green", green_commands)):
            for command in commands:
                with self.subTest(command=command):
                    request = operation(APPROVAL, {"command": command}, self.target)
                    self.assertEqual(policy.classify(request), expected)

    def test_sol_second_compaction_interrupts_and_resume_raises_budget(self):
        first = self.worker("compact 1")
        self.assertEqual(first.returncode, 0, first.stderr)
        sid = self.session()
        second = self.worker("compact 1", sid)
        self.assertEqual(second.returncode, 79, second.stderr)
        escalation = json.loads((self.target / ".task-tmp" / "compaction-escalation.json").read_text())
        self.assertEqual((escalation["compaction_count"], escalation["allowed_compactions"]), (2, 1))
        self.assertEqual(escalation["session_id"], sid)
        resumed = self.worker("hello", sid)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        state = json.loads((self.config / "pool-sessions" / f"{sid}.json").read_text())
        self.assertEqual(state["allowed_compactions"], 2)
        self.assertEqual(state["compaction_count"], 2)
        still_sol = self.worker("compact 1", sid)
        self.assertEqual(still_sol.returncode, 79, still_sol.stderr)
        self.assertEqual(len(self.rpc("turn/interrupt")), 2)

    def test_restart_and_idle_exit_release_the_socket(self):
        self.assertEqual(self.worker("hello").returncode, 0)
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

    def test_worker_lock_and_dispatch_summary(self):
        running = subprocess.Popen(
            ["sh", str(self.bridge), "run-worker", "sol", str(self.target), self.task("paired held")],
            env=self.env, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            deadline = time.monotonic() + 3
            log = self.root / "rpc.jsonl"
            while time.monotonic() < deadline and not (log.exists() and "paired held" in log.read_text()):
                time.sleep(.02)
            self.assertEqual(self.worker("must be locked").returncode, 74)
            other = self.bridge_command("run-reviewer", self.reader_target, self.task("paired release"))
            self.assertEqual(other.returncode, 0, other.stderr)
            self.assertEqual(running.communicate(timeout=5)[0], "final paired held")
            self.assertEqual(running.returncode, 0)
        finally:
            if running.poll() is None:
                running.kill()
                running.communicate()

        dispatch_path = self.root / "dispatch.json"
        dispatch_path.write_text(json.dumps(legacy_dispatch()))
        receipt = {**legacy_receipt(), "state": "input-required", "head_sha": BASE_SHA, "commits": [],
                   "reason_code": "BLOCKED_ON_DEPENDENCY"}
        (self.root / "receipt-fixture.json").write_text(json.dumps(receipt))
        result = self.bridge_command("run-worker", "astra", self.target, dispatch_path)
        self.assertEqual(result.returncode, 0, result.stderr)
        worker_prompt = self.rpc("turn/start")[-1]["params"]["input"][0]["text"]
        self.assertIn("When the index is empty and committing only explicitly named tracked files", worker_prompt)
        self.assertIn("`./.task-tmp/bbx-step-git commit -m ... -- <paths>`", worker_prompt)
        summary = json.loads(result.stdout)
        self.assertEqual(set(summary), {"status", "head_sha", "session_id", "git_stat", "evidence", "assumptions", "board"})
        self.assertEqual(summary["status"], "input-required")
        self.assertEqual(summary["git_stat"], "0 files changed")
        self.assertEqual(summary["board"].splitlines()[2], "⚠️ 中文暗礁: 无；BLOCKED_ON_DEPENDENCY")
        self.assertEqual(json.loads((self.target / ".task-tmp" / "receipt.json").read_text()), receipt)

    def test_review_delta_native_exec_and_resume_help(self):
        from bbx_pool_bridge import exec_arguments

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

    def test_publisher_rules_permissions_and_daemon_rotation(self):
        self.assertEqual(self.worker("hello").returncode, 0)
        checkout = self.root / "publisher"
        release = prepare_publisher_checkout(checkout, self.pool_script)
        rules = release / "rules"
        for name in ("GEMINI.md", "WORKFLOWS.md"):
            (rules / name).touch()
        ctl = self.root / "launchctl"
        ctl.write_text("#!/bin/sh\nexit 1\n")
        ctl.chmod(0o700)
        env = dict(self.env, PATH=f"{self.root}{os.pathsep}{self.env['PATH']}")

        def git(*args):
            return subprocess.run(["git", "-C", str(checkout), *args], env=env, capture_output=True, check=True)

        def commit():
            git("add", "plugin")
            git("-c", "user.name=Release Test", "-c", "user.email=release@example.test", "commit", "-m", "fixture")

        git("init", "-b", "main")
        commit()
        link = self.root / "active-plugin"
        publish = ["sh", str(checkout / "scripts" / "publish-plugin-release.sh"),
                   "--plugin-link", str(link), "--releases-root", str(self.root / "releases"),
                   "--plist-dir", str(self.root / "plists")]

        def assert_rejected():
            rejected = subprocess.run(publish, env=env, text=True, capture_output=True)
            self.assertEqual(rejected.returncode, 72, rejected.stderr)
            self.assertIn("PUBLISH_REJECT: plugin/rules", rejected.stderr)
            self.assertFalse(link.exists())

        assert_rejected()
        (rules / "REPO_HYGIENE.md").touch()
        (rules / "extra.md").touch()
        commit()
        assert_rejected()
        (rules / "extra.md").unlink()
        commit()
        success = subprocess.run(publish, env=env, text=True, capture_output=True)
        self.assertEqual(success.returncode, 0, success.stderr)
        self.addCleanup(self.writable_release, link.resolve())
        self.assertEqual(
            {path.name for path in (link / "rules").iterdir()}, {"GEMINI.md", "WORKFLOWS.md", "REPO_HYGIENE.md"},
        )
        installed = link / "runtime" / "bbx_codex_pool.py"
        self.assertTrue(os.access(installed, os.X_OK))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and (self.config / "pool_state.json").exists():
            time.sleep(.02)
        self.assertFalse(json.loads(self.pool_command("status").stdout)["running"])

    @staticmethod
    def writable_release(root):
        for directory, directories, files in os.walk(root):
            Path(directory).chmod(0o700)
            for name in files:
                (Path(directory) / name).chmod(0o600)


class TestWorkerAnomaly(PoolFixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.task_tmp = self.target / ".task-tmp"
        self.task_tmp.mkdir()
        self.anomaly = self.task_tmp / "worker-anomaly.json"
        self.worktree_calls = self.root / "worktree-calls.jsonl"
        stub = self.bridge.with_name("worktree.sh")
        stub.write_text(r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

root = Path(os.environ["FAKE_ROOT"])
action, repo, wt, tail = sys.argv[1:]
with (root / "worktree-calls.jsonl").open("a") as log:
    row = {"action": action, "repo": repo, "wt": wt}
    if action == "salvage-steps":
        row["dispatch"] = json.loads(Path(tail).read_text())
        row["session"] = json.loads((root / "worker-meta.json").read_text()).get("codex_session_id")
    log.write(json.dumps(row) + "\n")
if action == "salvage-steps":
    print(os.environ.get("TEST_SALVAGE_RESULT", "USAGE"))
    rc = int(os.environ.get("TEST_SALVAGE_RC", "64"))
    if rc == 64:
        print("USAGE: old worktree helper", file=sys.stderr)
    sys.exit(rc)
if action == "import-steps" and "TEST_IMPORT_TIP" in os.environ:
    print(os.environ["TEST_IMPORT_TIP"])
    sys.exit(0)
sys.exit(64)
''')
        stub.chmod(0o700)

    def dispatch(self, **change):
        dispatch = {**legacy_dispatch(), "intent": "Recover worker progress", "verify_cmd": "true", **change}
        path = self.root / "dispatch.json"
        path.write_text(json.dumps(dispatch))
        return path, dispatch

    def assert_anomaly(self, dispatch_id="", phase="turn", reason="upstream_network_errors", sid=None, **salvage):
        self.assertEqual(json.loads(self.anomaly.read_text()), {
            "dispatch_id": dispatch_id, "phase": phase, "exit_code": 75, "anomaly_reason": reason,
            "codex_session_id": sid, "previous_head_sha": BASE_SHA, "salvaged_head_sha": BASE_SHA,
            "salvaged_commit_count": 0, "salvage_rejected_reason": "", **salvage,
        })
        self.assertFalse(self.anomaly.is_symlink())

    def test_preflight_removes_stale_record_before_running_and_binds_dispatch(self):
        old = self.root / "old-anomaly"
        old.write_text("stale")
        self.anomaly.symlink_to(old)
        path, dispatch = self.dispatch()
        (self.root / "gateway-unhealthy").touch()
        run = self.bridge_command("run-worker", "sol", self.target, path)
        self.assertEqual(run.returncode, 75, run.stderr)
        self.assertEqual((self.root / "anomaly-at-gateway").read_text(), "False")
        self.assert_anomaly(dispatch["dispatch_id"], "preflight", "gateway_preflight_failed")
        self.assertEqual(old.read_text(), "stale")
        self.assertFalse(self.worktree_calls.exists())
        reviewer = self.bridge_command("run-reviewer", self.reader_target, self.task("Check"))
        self.assertEqual(reviewer.returncode, 75, reviewer.stderr)
        self.assertFalse((self.reader_target / ".task-tmp").exists())

    def test_resume_preflight_records_bound_session_and_previous_head(self):
        sid = "04b1b4bd-6f40-47e5-a1f7-462a0f2678dc"
        expected = "b" * 40
        self.env["TEST_WT_META"] = json.dumps({
            **json.loads(self.env["TEST_WT_META"]), "expected_head_sha": expected, "codex_session_id": sid,
        })
        path, dispatch = self.dispatch(kind="continuation", codex_session_id=sid, expected_head_sha=expected)
        (self.root / "gateway-unhealthy").touch()
        run = self.bridge_command("resume-worker", "sol", sid, self.target, path)
        self.assertEqual(run.returncode, 75, run.stderr)
        self.assert_anomaly(dispatch["dispatch_id"], "preflight", "gateway_preflight_failed", sid,
                            previous_head_sha=expected, salvaged_head_sha=expected)

    def test_turn_persists_session_before_salvaging_and_accepts_both_output_contracts(self):
        path, dispatch = self.dispatch()
        (self.root / "structured-network").touch()
        self.env["CODEX_MAX_CONSEC_NET_ERRS"] = "2"
        head = "b" * 40
        for rc, payload, count, rejected in (
            (64, "USAGE", 0, "salvage_not_available"),
            (0, {"salvaged_count": 2, "salvaged_head_sha": head, "rejected_reason": ""}, 2, ""),
            (0, {"salvaged_commit_count": 1, "salvaged_head_sha": head, "salvage_rejected_reason": "scope"}, 1, "scope"),
        ):
            with self.subTest(rc=rc, payload=payload):
                self.env.update(TEST_SALVAGE_RC=str(rc), TEST_SALVAGE_RESULT=json.dumps(payload))
                run = self.bridge_command("run-worker", "sol", self.target, path)
                self.assertEqual(run.returncode, 75, run.stderr)
                self.assertNotIn("USAGE: old worktree helper", run.stderr)
                sid = self.session()
                self.assert_anomaly(dispatch["dispatch_id"], sid=sid, salvaged_commit_count=count,
                                    salvaged_head_sha=head if count else BASE_SHA, salvage_rejected_reason=rejected)
                invoked = json.loads(self.worktree_calls.read_text().splitlines()[-1])
                self.assertEqual((invoked["action"], invoked["session"]), ("salvage-steps", sid))
                self.assertEqual((invoked["repo"], invoked["wt"]), (str(self.host_repo), str(self.target)))
                self.assertEqual(invoked["dispatch"]["dispatch_id"], dispatch["dispatch_id"])

    def test_plain_turn_records_anomaly_without_salvage_and_success_clears_it(self):
        self.env["CODEX_IDLE_TIMEOUT_SEC"] = "0.2"
        run = self.worker("watchdog idle")
        self.assertEqual(run.returncode, 75, run.stderr)
        self.assert_anomaly(reason="idle_timeout", sid=self.session())
        self.assertFalse(self.worktree_calls.exists())
        run = self.worker("hello")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertFalse(self.anomaly.exists())

    def test_fallback_turn_propagates_supervisor_reason(self):
        (self.root / "rpc-disabled").touch()
        (self.root / "exec-network").touch()
        self.env["CODEX_MAX_CONSEC_NET_ERRS"] = "2"
        run = self.worker("check")
        self.assertEqual(run.returncode, 75, run.stderr)
        self.assert_anomaly(sid=self.session())
        self.assertFalse(self.worktree_calls.exists())

    def test_salvaged_tip_accepts_zero_delta_continuation_through_receipt_validation(self):
        repo = self.task_tmp / "step-repo.git"
        subprocess.run(["git", "init", "--bare", str(repo)], check=True, capture_output=True)

        def git(*args, input=None):
            return subprocess.check_output(
                ["git", f"--git-dir={repo}", "-c", "user.name=BBX Test", "-c", "user.email=bbx@example.test", *args],
                input=input, text=True,
            ).strip()

        tree = git("mktree", input="")
        expected = git("commit-tree", tree, "-m", "Salvaged step")
        git("update-ref", "refs/heads/step", expected)
        sid = "04b1b4bd-6f40-47e5-a1f7-462a0f2678dc"
        self.env["TEST_WT_META"] = json.dumps({
            **json.loads(self.env["TEST_WT_META"]), "expected_head_sha": expected, "codex_session_id": sid,
        })
        path, _ = self.dispatch(kind="continuation", codex_session_id=sid, expected_head_sha=expected)
        receipt = {**legacy_receipt(), "head_sha": expected, "commits": [], "evidence": "", "assumptions": []}
        del receipt["risks"]
        (self.root / "receipt-fixture.json").write_text(json.dumps(receipt))
        run = self.bridge_command("resume-worker", "sol", sid, self.target, path)
        self.assertEqual(run.returncode, 0, run.stderr)
        summary = json.loads(run.stdout)
        self.assertEqual((summary["status"], summary["head_sha"], summary["git_stat"]),
                         ("completed", expected, "0 files changed"))
        self.assertEqual(json.loads((self.task_tmp / "receipt.json").read_text()), receipt)
        self.assertFalse(self.worktree_calls.exists())

        git("update-ref", "-d", "refs/heads/step")
        run = self.bridge_command("resume-worker", "sol", sid, self.target, path)
        self.assertEqual(run.returncode, 64, run.stderr)
        self.assertEqual(json.loads(self.worktree_calls.read_text())["action"], "import-steps")

        advanced = git("commit-tree", tree, "-p", expected, "-m", "Complete remaining work")
        git("update-ref", "refs/heads/step", advanced)
        subprocess.run(["git", "-C", str(self.host_repo), "init", "--bare"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.host_repo), "fetch", str(repo), "refs/heads/step"],
                       check=True, capture_output=True)
        self.env["TEST_IMPORT_TIP"] = advanced
        receipt.update(head_sha=advanced, commits=[{"sha": advanced, "role": "worker", "summary": "Complete work"}])
        (self.root / "receipt-fixture.json").write_text(json.dumps(receipt))
        run = self.bridge_command("resume-worker", "sol", sid, self.target, path)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(json.loads(run.stdout)["head_sha"], advanced)
        self.assertEqual([json.loads(line)["action"] for line in self.worktree_calls.read_text().splitlines()],
                         ["import-steps", "import-steps"])


class TestBridgeLineBudget(unittest.TestCase):
    def test_pool_bridge_stays_within_300_lines(self):
        bridge = (RUNTIME / "bbx_pool_bridge.py").read_text(encoding="utf-8")
        self.assertLessEqual(len(bridge.splitlines()), 300)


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
    def test_bridge_outcomes_match_hook_events(self):
        bridge = 'TAG="audit run" env TAG2=verify sh "/opt/BBX Plugin/codex-bridge.sh"'
        cases = (
            ("run-worker sol", "sol_worker_run", 70, "exit status 70", "GATE_NONZERO_EXIT"),
            ("resume-worker sol", "sol_worker_run", 78, "exit code 78", "GATE_NONZERO_EXIT"),
            ("run-worker sol", "sol_worker_run", 1, "exit 1", "GATE_NONZERO_EXIT"),
            ("run-worker sol", "sol_worker_run", 75, "exit status 75", "CODEX_UPSTREAM_TIMEOUT"),
            ("run-worker sol", "sol_worker_run", 1, "CODEX_UPSTREAM_TIMEOUT", "CODEX_UPSTREAM_TIMEOUT"),
            ("resume-worker sol", "sol_worker_run", 79, "exit 79", "SOL_COMPACTION_ESCALATION"),
            ("run-worker astra", "astra_worker_run", 0, "exit 79 CODEX_UPSTREAM_TIMEOUT", "NONE"),
            ("resume-worker sol", "sol_worker_run", 0, "", "NONE"),
            ("resume-reviewer", "reviewer_run", 0, "", "NONE"),
            ("run-plan-audit", "plan_audit_run", 0, "", "NONE"),
            ("probe", "pool_probe", 0, "", "NONE"),
            ("probe", "pool_probe", 78, "last result was exit 0", "GATE_NONZERO_EXIT"),
        )
        with patch("bbx_pool_bridge.append_event") as append:
            for subcommand, action, rc, error, kind in cases:
                with self.subTest(subcommand=subcommand, rc=rc, error=error):
                    args = {"CommandLine": f"{bridge} {subcommand} task"}
                    event = classify_post_tool("run_command", args, error, reported_exit=rc)
                    expected = ("codex_bridge", action, rc, rc != 0, kind)
                    self.assertEqual(event, expected)
                    if error and rc and subcommand != "probe":
                        self.assertEqual(classify_post_tool("run_command", args, error), expected)
                    record(action, rc, 0, err_str=error)
                    row = append.call_args.kwargs
                    self.assertEqual(
                        tuple(row[key] for key in ("component", "action", "exit_code", "is_anomaly", "anomaly_type")),
                        expected,
                    )

    def test_shell_target_and_immediate_subcommand_control_classification(self):
        cases = (
            ("grep recast worktree.sh", "other", "run_command"),
            ('python3 -c "print(\'worktree.sh recast\')"', "other", "run_command"),
            ('sh -c "worktree.sh recast"', "other", "run_command"),
            ("echo recast && worktree.sh recast", "other", "run_command"),
            ("worktree.sh recast | cat", "other", "run_command"),
            ("worktree.sh recast\nprintf done", "other", "run_command"),
            ("bash worktree.sh recast", "worktree", "recast_worktree"),
            ("zsh worktree.sh land-agile", "worktree", "agile_land"),
            ("env -u FOO sh /path/codex-bridge.sh run-worker sol", "codex_bridge", "sol_worker_run"),
            ("env --unset=FOO sh /path/codex-bridge.sh run-worker sol", "codex_bridge", "sol_worker_run"),
            ('worktree.sh create "recast later"', "worktree", "run_command"),
            ('codex-bridge.sh run-worker other "run-worker sol"', "codex_bridge", "run_command"),
            ("verify-module.sh orders", "verify_module", "run_command"),
            ("assemble-candidate.sh orders", "assemble_candidate", "run_command"),
            ("prepare-candidate.sh orders", "prepare_candidate", "run_command"),
            ("promote-candidate.sh orders", "promote_candidate", "run_command"),
        )
        for cmd, component, action in cases:
            with self.subTest(command=cmd):
                result = classify_post_tool("run_command", {"CommandLine": cmd}, "exit code 1", reported_exit=0)
                self.assertEqual(result, (component, action, 0, False, "NONE"))
        notes = classify_post_tool("write_to_file", {"TargetFile": "task/recast-notes.md"}, "")
        self.assertEqual(notes, ("worktree", "recast_notes_written", 0, False, "NONE"))

    def test_error_text_with_exit_zero_requires_explicit_success(self):
        args = {"CommandLine": "sh codex-bridge.sh run-worker sol"}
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

    def test_only_known_other_tool_errors_are_suppressed(self):
        for error in ("File does not exist", "target content not found", "StartLine is greater than EndLine",
                      "Agent is mid-turn"):
            with self.subTest(error=error):
                self.assertEqual(classify_post_tool("read_file", {}, error), ("other", "read_tool", 1, False, "NONE"))
        self.assertEqual(
            classify_post_tool("read_file", {}, "exit code 2: connection reset"),
            ("other", "read_tool", 2, True, "TOOL_EXEC_ERROR"),
        )
        self.assertEqual(
            classify_post_tool("run_command", {"CommandLine": "verify-module.sh orders"}, "file does not exist"),
            ("verify_module", "run_command", 1, True, "GATE_NONZERO_EXIT"),
        )
