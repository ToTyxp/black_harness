"""Offline tests for bounded, local-only V8 runtime diagnostics."""

import asyncio
from contextlib import asynccontextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch


PLUGIN = Path(__file__).resolve().parents[1] / "plugin"
RUNTIME = PLUGIN / "runtime"
SCRIPTS = PLUGIN / "scripts"
sys.path[:0] = [str(RUNTIME), str(SCRIPTS)]

import bbx
import bbx_adapters as adapters
import bbx_codex_pool as pool
import bbx_ctl
import bbx_pool_bridge as bridge
from bbx_schema import set_workspace_autopilot, set_workspace_pause
from bbx_hook_events import SCRIPT_COMPONENTS, classify_bridge_outcome, classify_post_tool, parse_bbx_json_result, safe_model_name
from bbx_pool_home import lock_file
from bbx_pool_rpc import AppServer, RpcError, STDERR_LIMIT, STDERR_LOG, write_stderr_log
from bbx_pool_turn import Turn
import codex_net_gateway as gateway
from guards.defaults import (
    DEFAULT_SOL_MODEL, DEFAULT_WORKSPACE_AUTOPILOT, DEFAULT_WORKSPACE_PAUSED, resolve_entry_autopilot,
)
import plugin_hook
import telemetry_store
import triage_mailer


class Scratch:
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "codex-home"
        self.home.mkdir()
        for name, text in ((".env", ""), ("config.toml", ""), ("catalog_sanitized.json", "{}")):
            (self.home / name).write_text(text)
        self.logs = self.root / "logs"
        self.env = {
            "CODEX_BLACKBOX_CONFIG_DIR": str(self.root), "CODEX_BLACKBOX_LOG_DIR": str(self.logs),
            "CODEX_HOME": str(self.home), "TMPDIR_HOST": str(self.root), "TMPDIR": str(self.root),
        }
        self.enterContext(patch.dict(os.environ, self.env))

    def script(self, name, source):
        path = self.root / name
        path.write_text(f"#!{sys.executable}\n{source}")
        path.chmod(0o700)
        return path

    def run_cli(self, *args, payload=None):
        return subprocess.run(args, input=payload, cwd=self.root, text=True, capture_output=True, timeout=15)

    def local_events(self):
        files = sorted((self.logs / "events").glob("*.jsonl"))
        self.assertTrue(files)
        events = []
        for path in files:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600, path)
            with path.open("rb") as stream:
                events.extend(json.loads(line) for line in stream)
        return events


def provider_source(error=None, finish="sys.stdin.read()"):
    response = {"id": 1, "result": {}} if error is None else {"id": 1, "error": error}
    return (
        "import json, sys, time\n"
        "sys.stderr.buffer.write(b'A' * (300 * 1024) + ' 华文 stderr-root\\n'.encode())\n"
        "sys.stderr.buffer.flush()\n"
        "sys.stdin.readline()\n"
        f"print(json.dumps({response!r}), flush=True)\n"
        f"{finish}\n"
    )


class TestAppServerDiagnostics(Scratch, unittest.IsolatedAsyncioTestCase):
    async def test_rpc_error_response_keeps_dict_and_string_roots_with_character_bound(self):
        app = AppServer()
        for error, prefix in (({"code": -32001, "message": "provider " + "故" * 500}, "-32001: provider"),
                              ("upstream " + "x" * 500, "upstream")):
            future = asyncio.get_running_loop().create_future()
            app.waiting[4] = future
            app.dispatch({"id": 4, "error": error})
            with self.assertRaises(RpcError) as caught:
                await future
            self.assertTrue(str(caught.exception).startswith(prefix))
            self.assertEqual(len(str(caught.exception)), 300)

    async def test_stderr_pipe_drains_oversized_unterminated_line_and_retains_tail_after_close(self):
        executable = self.script("provider", provider_source())
        app = AppServer()
        self.addAsyncCleanup(app.close)
        await asyncio.wait_for(app.start(str(executable), self.home), 5)
        await app.close()
        tail = app.stderr_tail()
        self.assertEqual(len(tail.encode()), STDERR_LIMIT)
        self.assertTrue(tail.endswith("华文 stderr-root\n"))
        self.assertTrue(app.stderr_reader.done())
        self.assertFalse((self.root / STDERR_LOG).exists())

    async def test_pool_log_atomic_private_bounded_and_symlink_refused(self):
        log = self.root / STDERR_LOG
        log.write_text("previous")
        log.chmod(0o644)
        with log.open() as old:
            write_stderr_log(self.root, RpcError("initialize rejected"), "故" * STDERR_LIMIT + "\nroot")
            self.assertEqual(old.read(), "previous")
        self.assertLessEqual(log.stat().st_size, STDERR_LIMIT)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertTrue(log.read_text().startswith("initialize rejected\n"))
        self.assertTrue(log.read_text().endswith("\nroot"))
        victim = self.root / "victim"
        victim.write_text("untouched")
        log.unlink()
        log.symlink_to(victim)
        write_stderr_log(self.root, "rejected", "private")
        self.assertTrue(log.is_symlink())
        self.assertEqual(victim.read_text(), "untouched")

    async def run_broker(self, mode):
        finish = "sys.stdin.readline(); sys.exit(42)" if mode == "crash" else "sys.stdin.read()"
        executable = self.script("provider", provider_source(finish=finish))
        broker = pool.Broker(self.root, str(executable), self.home)
        broker.idle = 0 if mode == "idle" else 5

        @asynccontextmanager
        async def bound_server():
            yield

        async def bind(_session, path, **kwargs):
            path.touch()
            if mode == "stop":
                broker.request_stop()
            return bound_server()

        # Use the real app-server pipes with an offline listener that needs no socket permission.
        loop = asyncio.get_running_loop()
        with (patch.object(loop, "add_signal_handler"),
              patch.object(pool, "socket_location", return_value=self.root / pool.SOCKET_NAME),
              patch.object(pool.asyncio, "start_unix_server", side_effect=bind)):
            return await asyncio.wait_for(broker.run(), 6)

    async def test_idle_stop_and_lock_contention_leave_no_stderr_log(self):
        self.assertEqual(await self.run_broker("idle"), 0)
        self.assertEqual(await self.run_broker("stop"), 0)
        with lock_file(self.root / ".pool-daemon.lock", nonblocking=True):
            broker = pool.Broker(self.root, "unused", self.home)
            self.assertEqual(await broker.run(), 69)
        self.assertFalse((self.root / STDERR_LOG).exists())

    async def test_unexpected_app_server_exit_dumps_stderr(self):
        self.assertEqual(await self.run_broker("crash"), 69)
        log = self.root / STDERR_LOG
        self.assertLessEqual(log.stat().st_size, STDERR_LIMIT)
        self.assertEqual(stat.S_IMODE(log.stat().st_mode), 0o600)
        self.assertRegex(log.read_text(), r"Codex app-server (exited with code 42|closed its stream unexpectedly)")
        self.assertTrue(log.read_text().endswith("stderr-root\n"))

    async def test_runtime_timeout_records_after_close(self):
        broker = pool.Broker(self.root, "unused", self.home)
        loop = asyncio.get_running_loop()
        with (patch.object(loop, "add_signal_handler"),
              patch.object(pool, "socket_location", return_value=self.root / pool.SOCKET_NAME),
              patch.object(broker.rpc, "start", side_effect=TimeoutError("initialize timed out")),
              patch.object(broker.rpc, "close") as close):
            close.side_effect = lambda: broker.rpc._stderr.extend(b"final drained stderr")
            self.assertEqual(await broker.run(), 69)
        self.assertEqual((self.root / STDERR_LOG).read_text(), "initialize timed out\nfinal drained stderr")


class TestPoolStartup(Scratch, unittest.TestCase):
    def test_startup_failure_reaches_fallback_and_stale_stderr_is_discarded(self):
        executable = self.script("provider", provider_source({"code": -32000, "message": "provider bootstrap failed"}))
        launcher = self.script("daemon", (
            "import sys\n"
            f"sys.path.insert(0, {str(RUNTIME)!r})\n"
            "import bbx_codex_pool as pool\n"
            "pool.socket_location = lambda config: config / pool.SOCKET_NAME\n"
            "sys.exit(pool.main())\n"
        ))
        # Initialization fails before binding, so avoid a short-socket directory outside the fixture.
        with patch.object(pool, "__file__", str(launcher)):
            result = pool.run_request(self.root, str(executable), self.home, {})
        self.assertEqual(result["status"], 69)
        self.assertTrue(result["fallback"])
        self.assertEqual(result["anomaly_detail"], result["pool_error_detail"])
        for detail in ("-32000: provider bootstrap failed", "stderr-root"):
            self.assertIn(detail, result["pool_error_detail"])
        self.assertLessEqual(len(result["pool_error_detail"]), 2048)
        self.assertEqual(stat.S_IMODE((self.root / STDERR_LOG).stat().st_mode), 0o600)
        with patch.object(pool.subprocess, "Popen", return_value=Mock(poll=Mock(return_value=4))):
            result = pool.run_request(self.root, str(executable), self.home, {})
        self.assertEqual(result["pool_error_detail"], "Pool daemon exited with code 4")
        with patch.object(pool, "start_pool", return_value=None):
            self.assertEqual(pool.run_request(self.root, str(executable), self.home, {}), {
                "status": 69, "fallback": True, "anomaly_reason": "app_server_unavailable",
            })

    def test_launch_oserror_keeps_last_error(self):
        with patch.object(pool.subprocess, "Popen", side_effect=OSError("cannot spawn broker")):
            result = pool.run_request(self.root, "unused", self.home, {})
        self.assertEqual(result["pool_error_detail"], "cannot spawn broker")


class TestTurnDiagnostics(Scratch, unittest.IsolatedAsyncioTestCase):
    def turn(self):
        return Turn(Mock(routes={}, call=AsyncMock()), self.root, {
            "cwd": str(self.root), "role": "reviewer", "prompt": "review", "max_consec_net_errs": 1,
        })

    async def test_notification_root_and_failed_completion_and_success(self):
        turn = self.turn()
        turn.handle({"method": "error", "params": {"willRetry": True, "error": {
            "message": "provider retry " + "故" * 400,
            "codexErrorInfo": {"responseStreamDisconnected": {}},
        }}})
        result = turn.result()
        self.assertEqual((result["status"], result["anomaly_reason"]), (75, "upstream_network_errors"))
        self.assertIn("provider retry", result["anomaly_detail"])
        self.assertIn("responseStreamDisconnected", result["anomaly_detail"])
        self.assertLessEqual(len(result["anomaly_detail"]), 300)
        for status in ("failed", "completed"):
            turn = self.turn()
            turn.turn_id = "turn"
            turn.handle({"method": "error", "params": {"error": {"message": "temporary warning"}}})
            turn.handle({"method": "turn/completed", "params": {"turn": {
                "id": "turn", "status": status, "error": {"message": "completed-event root"},
            }}})
            if status == "failed":
                self.assertEqual(turn.result()["anomaly_detail"], "completed-event root")
            else:
                self.assertNotIn("anomaly_detail", turn.result())

    async def test_run_exceptions_are_bounded(self):
        for error in (OSError("pipe closed"), RpcError("拒" * 400), KeyError("missing thread")):
            turn = self.turn()
            turn.rpc.call.side_effect = error
            result = await turn.run()
            self.assertEqual(result["status"], 69)
            self.assertTrue(result["fallback"])
            self.assertEqual(result["anomaly_detail"], str(error)[:300])


class TestFallbackDiagnostics(Scratch, unittest.TestCase):
    def supervise(self, code, *, deny_group_signal=False, **overrides):
        prompt, sid, metrics = (self.root / name for name in ("prompt", "sid", "fallback_metrics.json"))
        prompt.write_text("test")
        command = [sys.executable, "-B"]
        if deny_group_signal:
            command.extend(("-c", """
import os, runpy, sys

def denied(*args):
    raise PermissionError("process group is no longer signalable")

os.killpg = denied
sys.argv.pop(0)
sys.path.insert(0, os.path.dirname(sys.argv[0]))
runpy.run_path(sys.argv[0], run_name="__main__")
"""))
        with patch.dict(os.environ, {"BBX_FALLBACK_METRICS": str(metrics)}):
            for key in (
                "CODEX_MAX_WALL_SEC", "CODEX_IDLE_TIMEOUT_SEC", "CODEX_TOOL_MAX_SEC", "CODEX_MAX_CONSEC_NET_ERRS",
            ):
                os.environ.pop(key, None)
            os.environ.update(overrides)
            process = self.run_cli(*command, RUNTIME / "bbx_exec_supervisor.py",
                                   prompt, self.root, sid, "", sys.executable, "-c", code)
        self.assertTrue(metrics.is_file(), process.stderr)
        self.assertEqual(stat.S_IMODE(metrics.stat().st_mode), 0o600)
        return process.returncode, json.loads(metrics.read_text())

    def test_nonzero_keeps_last_stderr_lines_and_upstream_root_in_2k(self):
        rc, metrics = self.supervise(
            "import json, sys\n"
            "print(json.dumps({'type': 'error', 'message': 'warning'}), flush=True)\n"
            "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'upstream root',"
            " 'codexErrorInfo': 'responseStreamDisconnected'}}), flush=True)\n"
            "print('old stderr', file=sys.stderr)\n"
            "for i in range(6): print('故'*10000 + f' last {i}', file=sys.stderr)\n"
            "sys.exit(11)\n"
        )
        self.assertEqual(rc, 11)
        detail = metrics["error_detail"]
        self.assertLessEqual(len(detail.encode()), 2048)
        self.assertIn("last 5", detail)
        self.assertIn("upstream root", detail)
        self.assertIn("responseStreamDisconnected", detail)
        self.assertNotIn("old stderr", detail)
        self.assertNotIn("last 0", detail)

    def test_watchdog_includes_unterminated_pending_stderr_and_success_has_no_detail(self):
        code = (
            "import json, sys, time; print(json.dumps({'type': 'error', 'message': 'provider warning'}), flush=True); "
            "sys.stderr.write('waiting for upstream'); sys.stderr.flush(); time.sleep(5)"
        )
        with patch.dict(os.environ, {"CODEX_IDLE_TIMEOUT_SEC": "0.1"}):
            rc, metrics = self.supervise(code, CODEX_MAX_WALL_SEC="0.5")
        self.assertEqual((rc, metrics["anomaly_reason"]), (75, "wall_clock_exceeded"))
        self.assertIn("waiting for upstream", metrics["error_detail"])
        self.assertIn("provider warning", metrics["error_detail"])
        rc, metrics = self.supervise("import sys; print('unneeded', file=sys.stderr)")
        self.assertEqual(rc, 0)
        self.assertNotIn("error_detail", metrics)

    def test_watchdog_writes_metrics_when_process_group_cannot_be_signaled(self):
        rc, metrics = self.supervise(
            "import sys; print('ERROR: Reconnecting...', file=sys.stderr)",
            deny_group_signal=True, CODEX_MAX_CONSEC_NET_ERRS="1",
        )
        self.assertEqual((rc, metrics["anomaly_reason"]), (75, "upstream_network_errors"))
        self.assertIn("Reconnecting...", metrics["error_detail"])


class TestAutopilotHooks(Scratch, unittest.TestCase):
    def setUp(self):
        super().setUp()
        host_home = self.root / "host-home"
        host_home.mkdir()
        self.enterContext(patch.dict(os.environ, {"HOME": str(host_home)}))

    def hook(self, event, tool=None, args=None, identity="Root request", **session):
        payload = {
            "hookEventName": event, "cwd": str(self.root), "workspacePaths": [str(self.root)],
            "lastUserInput": identity, "toolCall": {"name": tool, "args": args or {}},
            **session,
        }
        result = self.run_cli(sys.executable, "-B", SCRIPTS / "plugin_hook.py", payload=json.dumps(payload))
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def enable_autopilot(self):
        set_workspace_pause(str(self.root), False)
        set_workspace_autopilot(str(self.root), True)

    def assert_autopilot_on(self, **session):
        result = self.hook("PreInvocation", **session)
        self.assertIn("injectSteps", result)
        message = result["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertTrue(message.startswith("[BBX Autopilot ON]"), message)

    def test_new_workspace_invocation_uses_the_configured_default(self):
        result = self.hook("PreInvocation")
        self.assertIs(bool(result.get("injectSteps")), DEFAULT_WORKSPACE_AUTOPILOT and not DEFAULT_WORKSPACE_PAUSED)

    def test_autopilot_resolver_uses_the_configured_default_for_null(self):
        self.assertIs(resolve_entry_autopilot({"autopilot": None}), DEFAULT_WORKSPACE_AUTOPILOT)

    def test_invocation_prompt_is_coordinator_only_and_respects_pause(self):
        hooks = json.loads((PLUGIN / "hooks.json").read_text())["codex-blackbox-lifecycle"]
        self.assertEqual(set(hooks), {"PreInvocation", "PreToolUse", "PostToolUse", "Stop"})
        self.assertEqual(hooks["PreInvocation"][0]["command"], "python3 -B ./scripts/plugin_hook.py")
        set_workspace_autopilot(str(self.root), False)
        self.assertEqual(self.hook("PreInvocation"), {})
        set_workspace_pause(str(self.root), False)
        set_workspace_autopilot(str(self.root), True)
        message = self.hook("PreInvocation")["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[BBX Autopilot ON]", message)
        self.assertIn("Proceed", message)
        self.assertIn("merge-main", message)
        self.assertEqual(self.hook("PreInvocation", identity=""), {})
        self.assertEqual(self.hook("PreInvocation", identity=f"[SUBAGENT_LOCK role=worker task=demo wt={self.root}]"), {})
        set_workspace_pause(str(self.root), True)
        self.assertEqual(self.hook("PreInvocation"), {})

    def test_invocation_deduplicates_a_conversation_across_hook_processes(self):
        self.enable_autopilot()
        session = {"conversationId": "session-one"}
        self.assertEqual(self.hook("PreInvocation", identity="", **session), {})
        self.assertFalse((self.root / "pre_invocation_state.json").exists())
        self.assert_autopilot_on(**session)
        self.assertEqual(self.hook("PreInvocation", **session), {})

    def test_invocation_injects_only_once_per_autopilot_transition(self):
        set_workspace_pause(str(self.root), False)
        set_workspace_autopilot(str(self.root), False)
        session = {"conversationId": "session-one"}
        self.assertEqual(self.hook("PreInvocation", **session), {})
        set_workspace_autopilot(str(self.root), True)
        self.assert_autopilot_on(**session)
        set_workspace_autopilot(str(self.root), False)
        self.assertEqual(self.hook("PreInvocation", **session), {
            "injectSteps": [{"systemMessage": {"systemMessage": (
                "[BBX Autopilot OFF] 全自动推荐模式已关闭；中间决策请正常调用 ask_question 交用户拍板。"
            )}}],
        })
        self.assertEqual(self.hook("PreInvocation", **session), {})
        set_workspace_autopilot(str(self.root), True)
        self.assert_autopilot_on(**session)
        self.assertEqual(self.hook("PreInvocation", **session), {})

    def test_invocation_pause_resets_the_cached_state(self):
        self.enable_autopilot()
        session = {"conversationId": "session-one"}
        self.assert_autopilot_on(**session)
        set_workspace_pause(str(self.root), True)
        self.assertEqual(self.hook("PreInvocation", **session), {})
        set_workspace_pause(str(self.root), False)
        self.assert_autopilot_on(**session)
        self.assertEqual(self.hook("PreInvocation", **session), {})

    def test_invocation_announces_off_after_pausing_an_on_session(self):
        self.enable_autopilot()
        session = {"conversationId": "session-one"}
        self.assert_autopilot_on(**session)
        set_workspace_pause(str(self.root), True)
        self.assertEqual(self.hook("PreInvocation", **session), {})
        set_workspace_autopilot(str(self.root), False)
        self.assertEqual(self.hook("PreInvocation", **session), {})
        set_workspace_pause(str(self.root), False)
        message = self.hook("PreInvocation", **session)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertTrue(message.startswith("[BBX Autopilot OFF]"), message)
        self.assertEqual(self.hook("PreInvocation", **session), {})

    def test_invocation_tracks_conversations_independently(self):
        self.enable_autopilot()
        self.assert_autopilot_on(conversationId="session-one")
        self.assert_autopilot_on(conversationId="session-two")
        self.assertEqual(self.hook("PreInvocation", conversationId="session-one"), {})
        self.assertEqual(self.hook("PreInvocation", conversationId="session-two"), {})

    def test_invocation_uses_transcript_path_when_conversation_id_is_missing(self):
        self.enable_autopilot()
        transcript = self.root / "session.jsonl"
        transcript.write_text(json.dumps({"type": "USER_INPUT", "content": "Root request"}) + "\n")
        session = {"transcriptPath": str(transcript)}
        self.assert_autopilot_on(**session)
        self.assertEqual(self.hook("PreInvocation", **session), {})
        self.assert_autopilot_on(conversationId="session-one", **session)
        self.assertEqual(self.hook("PreInvocation", conversationId="session-one", **session), {})

    def test_invocation_stays_stateless_without_a_session_key(self):
        self.enable_autopilot()
        self.assert_autopilot_on()
        self.assert_autopilot_on(conversationId="", transcriptPath="")
        set_workspace_autopilot(str(self.root), False)
        self.assertEqual(self.hook("PreInvocation"), {})
        self.assertFalse((self.root / "pre_invocation_state.json").exists())

    def test_invocation_evicts_the_least_recently_used_session(self):
        self.enable_autopilot()
        cache_path = self.root / "pre_invocation_state.json"
        cache_path.write_text(json.dumps({f"session-{index}": True for index in range(64)}))
        self.assertEqual(self.hook("PreInvocation", conversationId="session-0"), {})
        self.assert_autopilot_on(conversationId="new-session")

        state = json.loads(cache_path.read_text())
        self.assertEqual(len(state), 64)
        self.assertEqual(list(state)[-2:], ["session-0", "new-session"])
        self.assertNotIn("session-1", state)
        self.assert_autopilot_on(conversationId="session-1")

    def test_invocation_recovers_from_invalid_cache_json(self):
        self.enable_autopilot()
        cache_path = self.root / "pre_invocation_state.json"
        cache_path.write_text("{")
        self.assert_autopilot_on(conversationId="session-one")
        self.assertEqual(self.hook("PreInvocation", conversationId="session-one"), {})

    def test_invocation_falls_back_when_cache_cannot_be_replaced(self):
        self.enable_autopilot()
        (self.root / "pre_invocation_state.json").mkdir()
        self.assert_autopilot_on(conversationId="session-one")
        self.assert_autopilot_on(conversationId="session-one")

    def test_only_fully_recommended_questions_are_short_circuited(self):
        questions = [{"options": ["Other", "(Recommended) first"]},
                     {"options": ["(recommended) second"]}]
        set_workspace_autopilot(str(self.root), False)
        self.assertEqual(self.hook("PreToolUse", "ask_question", {"questions": questions}), {"decision": "allow"})
        set_workspace_pause(str(self.root), False)
        set_workspace_autopilot(str(self.root), True)
        self.assertEqual(self.hook("PreToolUse", "ask_question", {"questions": questions}), {"decision": "allow"})
        result = self.hook("PreToolUse", "ask_question", {"Questions": questions}, identity="Proceed")
        self.assertEqual(result["decision"], "deny")
        self.assertIn("BBX_AUTOPILOT_RECOMMENDED: ", result["reason"])
        self.assertIn("(Recommended) first；(recommended) second", result["reason"])
        for extra in (
            {"options": ["(Recommended) first", "(recommended) later"]},
            {"options": ["Manual selection", "suffix (Recommended)"]},
            {"options": "(Recommended)"},
            None,
        ):
            self.assertEqual(self.hook("PreToolUse", "ask_question", {"questions": [*questions, extra]},
                                       identity="Proceed"),
                             {"decision": "allow"})
        event, = self.local_events()
        self.assertEqual({key: event[key] for key in ("component", "action", "exit_code", "is_anomaly", "anomaly_type")},
                         {"component": "plugin_hook", "action": "autopilot_recommended", "exit_code": 0,
                          "is_anomaly": False, "anomaly_type": "NONE"})

    def test_autopilot_waits_for_current_execution_approval(self):
        self.enterContext(patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "config")))
        self.enable_autopilot()
        prefix = shlex.join(["python3", "-B", str(RUNTIME / "bbx.py")])
        questions = {"questions": [{"options": ["(Recommended) Markdown", "Plain text"]}]}
        transcript = self.root / "planning.jsonl"
        approval = {"type": "USER_INPUT", "content": "Proceed with the previous plan"}
        planning = {"type": "USER_INPUT", "content": "/grill-me 讨论新需求"}
        transcript.write_text(json.dumps(approval) + "\n" + json.dumps(planning) + "\n")
        session = {"conversationId": "conv-plan", "transcriptPath": str(transcript)}

        # Before entering BBX execution (initial, planning prompts, deferred release, rejection),
        # ask_question must never be short-circuited by Autopilot.
        for identity in (
            None, "/grill-me 请问报告格式", "/plan 梳理架构", "/bbx-plan-max 核验计划",
            "The new plan looks good", "I approve the design", "Proceed with planning",
            "Proceed with the plan only if approved",
        ):
            with self.subTest(locked_identity=identity):
                self.assertEqual(
                    self.hook("PreToolUse", "ask_question", questions, identity=identity, **session),
                    {"decision": "allow"},
                )

        # Normal read/edit/subagent/run_command autopilot behavior remains intact.
        for tool in ("write_file", "invoke_subagent", "swarm"):
            self.assertEqual(self.hook("PreToolUse", tool, **session), {"decision": "allow"})
        self.assertEqual(
            self.hook("PreToolUse", "run_command", {"CommandLine": f"{prefix} run . demo test"}, **session),
            {"decision": "allow"},
        )

        # Multi-turn planning interview after /grill-me stays locked on follow-up answers.
        self.hook("PreInvocation", identity="/grill-me 讨论接口", **session)
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity="用 Markdown 格式", **session),
            {"decision": "allow"},
        )

        # Explicit Proceed / userConfirmation unlocks (Recommended) auto-adoption and persists across turns.
        self.hook("PreInvocation", identity="Proceed", **session)
        denied = self.hook("PreToolUse", "ask_question", questions, identity="顺便处理剩余清理", **session)
        self.assertEqual(denied["decision"], "deny")
        self.assertIn("BBX_AUTOPILOT_RECOMMENDED: ", denied["reason"])
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, userConfirmation={"approved": True})["decision"],
            "deny",
        )
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity="Proceed", userConfirmation=False),
            {"decision": "allow"},
        )

        # Tail anchor merge-main completion re-locks the session even though transcript or the
        # same turn still carries Proceed / userConfirmation.
        self.hook(
            "PostToolUse", "run_command",
            {"CommandLine": f"{prefix} merge-main . feat/demo {'a' * 40}"},
            identity="Proceed", exitCode=0, toolResponse={"exitCode": 0, "stdout": "{}"}, **session,
        )
        for follow_identity, follow_conf in (
            (None, None), ("顺便看看文档", None), ("Proceed", None), ("Proceed", {"approved": True}),
        ):
            extra = {"userConfirmation": follow_conf} if follow_conf is not None else {}
            self.assertEqual(
                self.hook("PreToolUse", "ask_question", questions, identity=follow_identity, **extra, **session),
                {"decision": "allow"},
            )

        # A fresh next turn's PreInvocation clears the same-turn merge lock.
        self.hook("PreInvocation", identity="Proceed", **session)
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity=None, **session)["decision"],
            "deny",
        )
        self.hook("PreInvocation", identity="先别执行", **session)
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity=None, **session),
            {"decision": "allow"},
        )

        # Backslash-continued multiline BBX squad commands unlock mid-execution auto-adoption,
        # while bare newline or escaped-backslash newline never parse as trusted BBX commands.
        multiline_init = (
            f"{prefix} batch-init . \\\n"
            "  --branch feat/demo \\\n"
            "  --goal 'demo (2 items)' \\\n"
            "  --slices-file slices.json"
        )
        self.hook(
            "PostToolUse", "run_command",
            {"CommandLine": multiline_init},
            identity="开始编队", exitCode=0, toolResponse={"exitCode": 0, "stdout": "{}"}, **session,
        )
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity="继续执行", **session)["decision"],
            "deny",
        )
        self.assertEqual(plugin_hook.trusted_bbx_argv(f"{prefix} batch-init .\nrm -rf /", str(self.root)), [])
        self.assertEqual(plugin_hook.trusted_bbx_argv(f"{prefix} batch-init . \\\\\nrm -rf /", str(self.root)), [])

        # Re-entering /plan locks the session again.
        self.hook("PreInvocation", identity="/plan 规划下一阶段", **session)
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity="回答澄清问题", **session),
            {"decision": "allow"},
        )

        # Natural Chinese approval phrases unlock, while discussion/question variants stay locked.
        for phrase, expect_decision in (
            ("直接开始吧", "deny"),
            ("批准按当前方案启动 Codex 编队", "deny"),
            ("批准按当前 3 切片方案与验测命令启动 Codex 编队", "deny"),
            ("开始讨论吧", "allow"),
            ("批准按当前方案启动 Codex 编队？", "allow"),
        ):
            with self.subTest(chinese_phrase=phrase):
                cid = f"conv-zh-{abs(hash(phrase))}"
                zh_transcript = self.root / f"{cid}.jsonl"
                zh_transcript.write_text(json.dumps({"type": "USER_INPUT", "content": phrase}) + "\n", encoding="utf-8")
                zh_session = {"conversationId": cid, "transcriptPath": str(zh_transcript)}
                self.hook("PreInvocation", identity=phrase, **zh_session)
                self.assertEqual(
                    self.hook("PreToolUse", "ask_question", questions, identity=None, **zh_session)["decision"],
                    expect_decision,
                )

        # Native artifact approval in transcript unlocks a fresh session.
        plan = self.root / "implementation_plan.md"
        plan.write_text("# Implementation plan\n")
        fresh_transcript = self.root / "approved.jsonl"
        native = {"type": "USER_INPUT", "content": (
            f"Comments on artifact URI: {plan.as_uri()}\nThe user has approved this document.\n"
        )}
        fresh_transcript.write_text(json.dumps(native) + "\n", encoding="utf-8")
        self.assertEqual(
            self.hook("PreToolUse", "ask_question", questions, identity=None,
                      conversationId="conv-approved", transcriptPath=str(fresh_transcript))["decision"],
            "deny",
        )

    def test_bbx_help_returns_a_json_decision_for_authenticated_sessions(self):
        self.enterContext(patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(self.root / "config")))
        prefix = f'python3 -B "{RUNTIME / "bbx.py"}"'
        root_identity = "Root request"
        locks = [
            f"[SUBAGENT_LOCK role={role} task=demo wt={self.root / 'removed'}]"
            for role in ("worker", "reviewer", "squad_lead")
        ]
        help_args = ("--help", "run -h", "run --help", "merge-main --help")
        invalid_args = ("--help --extra", "run --help --extra", "unknown --help")
        set_workspace_pause(str(self.root), False)
        for autopilot in (False, True):
            set_workspace_autopilot(str(self.root), autopilot)
            identities = (root_identity, *locks, "") if autopilot else (root_identity,)
            for identity in identities:
                for invocation in (*help_args, *invalid_args):
                    with self.subTest(autopilot=autopilot, identity=identity, invocation=invocation):
                        result = self.hook("PreToolUse", "run_command", {"CommandLine": f"{prefix} {invocation}"},
                                           identity=identity)
                        if identity and invocation in help_args:
                            self.assertEqual(result, {"decision": "allow"})
                        else:
                            self.assertEqual(result["decision"], "ask" if identity == root_identity else "deny")

    def test_bbx_help_still_checks_protected_tool_paths(self):
        command = f'python3 -B "{RUNTIME / "bbx.py"}" --help'
        for tool_args in ({"cwd": "~/.ssh"}, {"path": "~/.ssh/id_rsa"}):
            with self.subTest(tool_args=tool_args):
                result = self.hook("PreToolUse", "run_command", {"CommandLine": command, **tool_args})
                self.assertEqual(result["decision"], "deny")

    def test_commands_keep_the_guard_and_manual_landing(self):
        prefix = f'python3 -B "{RUNTIME / "bbx.py"}"'
        batch = f"{prefix} batch-init . --branch feat/demo --goal demo --slices '[]'"
        set_workspace_autopilot(str(self.root), False)
        self.assertEqual(self.hook("PreToolUse", "run_command", {"CommandLine": batch}),
                         {"decision": "ask"})
        self.assertEqual(self.hook("PreToolUse", "run_command", {"CommandLine": "cat ~/.codex/.env"}),
                         {"decision": "ask"})
        set_workspace_pause(str(self.root), False)
        set_workspace_autopilot(str(self.root), True)
        for command, decision in (
            (batch, "allow"), (f"{prefix} update-spec . demo test --patch '{{}}'", "allow"),
            (f"""{prefix} run . demo test --findings '[{{"message":"`pwd` $(pwd)"}}]'""", "allow"),
            (f"{prefix} land-batch . demo", "allow"), (f"{prefix} gc .", "allow"),
            ("git status && python3 -B tests/test_example.py", "allow"),
            ("git -C . rev-parse HEAD | cat", "allow"),
            ("cd plugin && git diff", "allow"),
            (f"git status && {prefix} merge-main", "ask"), (f"{prefix} gc . --apply", "ask"),
            ("bash ./scripts/publish-plugin-release.sh", "ask"),
            (f"sh -c '{prefix} gc --apply'", "ask"),
            ("python3 -B -c 'print(1)'", "ask"), ("python3 -B -m unittest", "ask"),
            ("bash -lc 'echo ready'", "ask"), ("node --eval='1'", "ask"), ("node -pe '1'", "ask"),
            ("perl -we 'print 1'", "ask"), ("ruby -e 'puts 1'", "ask"),
            ('echo "$(pwd)"', "ask"), ("echo `pwd`", "ask"),
            ("git mystery", "ask"), ("git push origin main", "ask"), ("git --version", "ask"),
            ('cd "$HOME" && echo ready', "ask"), ("cd plugin*", "ask"), ("cd -", "ask"),
            ("   ", "ask"), ("echo ready | | cat", "ask"), ("X=1", "ask"),
            (f"{prefix} merge-main && cat ~/.ssh/id_example", "deny"),
            ("cat ~/.codex/.env", "deny"),
            ("echo $(pwd) && sudo -n true", "deny"), ("rm -rf /", "deny"),
        ):
            with self.subTest(command=command):
                self.assertEqual(self.hook("PreToolUse", "run_command", {"CommandLine": command},
                                           identity="Proceed")["decision"], decision)
        self.assertEqual(self.hook("PreToolUse", "read_file", {"path": "~/.codex/.env"})["decision"], "deny")
        self.assertEqual(self.hook("PreToolUse", "run_command", {"CommandLine": f"{prefix} update-spec"},
                                   identity=f"[SUBAGENT_LOCK role=worker task=demo wt={self.root}]")["decision"], "deny")


class TestHookIntentAndMergeTelemetry(Scratch, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"CODEX_BLACKBOX_CONFIG_DIR": str(self.root / "config")}))
        set_workspace_pause(str(self.root), False)
        set_workspace_autopilot(str(self.root), False)
        self.repo = self.root / "repo"
        result = self.run_cli("git", "init", "--template=", self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.branch = "feat/passive-intent"
        self.target = f"refs/heads/{self.branch}"
        self.key = hashlib.sha256(self.target.encode()).hexdigest()[:16]
        self.instances = self.repo / ".git" / "bbx" / "instances"
        self.marker = self.instances / self.key
        self.sidecar = self.instances / f"{self.key}.intent.json"
        self.instance = "b4b5a807-4c51-41f2-8c11-b4137387d2c7"

    def hook(self, event, **fields):
        data = {"hookEventName": event, "conversationId": "coordinator-session", "cwd": str(self.root),
                "lastUserInput": "Root request", **fields}
        result = self.run_cli(sys.executable, "-B", SCRIPTS / "plugin_hook.py", payload=json.dumps(data))
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertEqual(json.loads(result.stdout), {})

    def post(self, subcommand, result, *, rc=0, script=RUNTIME / "bbx.py", extra=(), **fields):
        command = shlex.join(["python3", "-B", str(script), subcommand, str(self.repo), *extra])
        self.hook("PostToolUse", toolCall={"name": "run_command", "args": {"CommandLine": command}},
                  toolResponse={"exitCode": rc, "stdout": json.dumps(result)}, **fields)

    def create(self, *, instance=None, **fields):
        result = {"ok": True, "target_ref": self.target, "base_sha": "a" * 40}
        if instance is not None:
            result["instance_id"] = instance
        self.post("child-create", result, extra=(self.branch,), **fields)

    def test_zero_run_binds_approval_and_records_an_explicit_revision(self):
        first = "Proceed with the direct change. " + "界" * 1200
        self.hook("PreInvocation", lastUserInput=first)
        self.create(instance=self.instance, lastUserInput=None)
        original = json.loads(self.sidecar.read_text())
        self.assertEqual(original, {
            "schema": "bbx.intent_source.v1", "target_ref": self.target, "instance_id": self.instance,
            "kind": "user_confirmed", "ref": "user_input", "digest": hashlib.sha256(first.encode()).hexdigest(),
            "excerpt": first[:1200], "updated_at": original["updated_at"], "revisions": [],
        })
        self.assertEqual(stat.S_IMODE(self.sidecar.stat().st_mode), 0o600)
        self.assertFalse((self.repo / ".git" / "bbx" / "runs").exists())

        self.hook("PreInvocation", userConfirmation={"approved": True, "message": "Use the revised plan"})
        self.create(instance=self.instance)
        revised = json.loads(self.sidecar.read_text())
        self.assertEqual(revised["excerpt"], "Use the revised plan")
        self.assertEqual(revised["revisions"], [{key: original[key] for key in (
            "kind", "ref", "digest", "excerpt", "updated_at",
        )}])
        self.hook("PreInvocation", userConfirmationMessage="Use the revised plan")
        self.create(instance=self.instance)
        self.assertEqual(json.loads(self.sidecar.read_text()), revised)

    def test_batch_uses_worktree_common_marker_and_latest_transcript_user_turn(self):
        git = ("git", "-C", self.repo)
        worktree = self.root / "linked"
        for args in (("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit",
                      "--allow-empty", "-qm", "Initial"), ("worktree", "add", "-qb", self.branch, worktree)):
            result = self.run_cli(*git, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        self.instances.mkdir(parents=True)
        self.marker.write_text(json.dumps({"target_ref": self.target, "instance_id": self.instance}))
        transcript = self.root / "session.jsonl"
        confirmation = "批准按修订方案执行"
        earlier = {"type": "USER_INPUT", "content": "Proceed with the original plan"}
        later = {"type": "message", "message": {"role": "user", "content": [
            {"type": "text", "text": confirmation},
        ]}}
        assistant = {"role": "assistant", "content": "Proceed with a third plan"}
        first_line = json.dumps(earlier) + "\n"
        transcript.write_text(first_line + "\n".join(map(json.dumps, (later, assistant))) + "\n")
        session = {"conversationId": "", "transcriptPath": str(transcript)}
        self.hook("PreInvocation", **session)
        self.repo = worktree
        self.post("batch-init", {"ok": True, "run": {"target_ref": self.target}},
                  extra=("--branch", self.branch, "--goal", "Fixture", "--slices", '["code"]'), **session)
        record = json.loads(self.sidecar.read_text())
        self.assertEqual(record["ref"], f"{transcript}#{len(first_line.encode())}")
        self.assertEqual(record["excerpt"], confirmation)
        self.assertEqual(record["instance_id"], self.instance)

    def test_identical_proceed_text_in_distinct_turns_binds_distinct_branch_instances(self):
        transcript = self.root / "session.jsonl"
        proceed = json.dumps({"type": "USER_INPUT", "content": "Proceed"}) + "\n"
        transcript.write_text(proceed)
        turn = {"lastUserInput": "Proceed", "transcriptPath": str(transcript)}
        self.hook("PreInvocation", **turn)
        self.create(instance=self.instance, **turn)
        first = json.loads(self.sidecar.read_text())
        self.assertEqual(first["instance_id"], self.instance)

        next_instance = "replacement-instance"
        self.marker.write_text(next_instance + "\n")
        self.hook("PreInvocation", **turn)
        self.create(instance=next_instance, **turn)
        self.assertEqual(json.loads(self.sidecar.read_text()), first)

        with transcript.open("a") as stream:
            stream.write(proceed)
        self.hook("PreInvocation", **turn)
        self.create(instance=next_instance, **turn)
        second = json.loads(self.sidecar.read_text())
        self.assertEqual((second["instance_id"], second["digest"], second["revisions"]),
                         (next_instance, first["digest"], []))

    def test_withdrawal_clears_pending_intent_without_replaying_transcript(self):
        proceed = json.dumps({"type": "USER_INPUT", "content": "Proceed"}) + "\n"
        for index, withdrawal in enumerate((
            {"userConfirmation": False}, {"approved": False}, {"userConfirmation": {"approved": False}},
            {"lastUserInput": "/plan Revise the plan"}, {"lastUserInput": "Do not proceed"},
        )):
            with self.subTest(withdrawal=withdrawal):
                transcript = self.root / f"withdrawal-{index}.jsonl"
                transcript.write_text(proceed)
                session = {"conversationId": f"withdrawal-{index}", "transcriptPath": str(transcript)}
                self.hook("PreInvocation", lastUserInput="Proceed", **session)
                self.hook("PreInvocation", **({"lastUserInput": "Proceed"} | session | withdrawal))
                self.create(instance=self.instance, **session)
                self.hook("PreInvocation", **session)
                self.hook("PreInvocation", lastUserInput="Proceed", **session)
                self.create(instance=self.instance, **session)
                self.assertFalse(self.sidecar.exists())

        with transcript.open("a") as stream:
            stream.write(proceed)
        self.hook("PreInvocation", **session)
        self.create(instance=self.instance, **session)
        record = json.loads(self.sidecar.read_text())
        self.assertEqual(record["ref"], f"{transcript}#{len(proceed.encode())}")

    def test_post_tool_rejection_discards_cached_confirmation(self):
        self.hook("PreInvocation", lastUserInput="Proceed")
        self.create(instance=self.instance, lastUserInput=None, userConfirmation=False)
        self.create(instance=self.instance)
        self.assertFalse(self.sidecar.exists())

    def test_confirmation_and_withdrawal_survive_intent_state_lock_contention(self):
        config = Path(os.environ["CODEX_BLACKBOX_CONFIG_DIR"])
        payload = {"conversationId": "coordinator-session", "lastUserInput": "Proceed"}
        key = plugin_hook._intent_session_key(payload)
        for approved in (True, False):
            with self.subTest(approved=approved), lock_file(config / ".intent_source_state.lock") as held:
                clock = Mock(monotonic=Mock(return_value=0), sleep=Mock(side_effect=lambda _: held.close()))
                with patch.object(plugin_hook, "time", clock):
                    plugin_hook._capture_intent_source({**payload, "userConfirmation": approved}, str(self.root))
                clock.sleep.assert_called_once()
                record = json.loads((config / "intent_source_state.json").read_text())[key]
                if approved:
                    self.assertEqual(record["kind"], "user_confirmed")
                else:
                    self.assertTrue(record["withdrawn"])
        self.create(instance=self.instance, lastUserInput=None)
        self.assertFalse(self.sidecar.exists())

    def test_intent_state_lock_retry_stops_at_deadline(self):
        config = Path(os.environ["CODEX_BLACKBOX_CONFIG_DIR"])
        clock = Mock(monotonic=Mock(side_effect=[10.0, 10.25, 10.5]), sleep=Mock())
        with (lock_file(config / ".intent_source_state.lock"),
              patch.object(plugin_hook, "time", clock),
              self.assertRaises(BlockingIOError)):
            with plugin_hook._intent_state():
                self.fail("State opened while the lock was held")
        clock.sleep.assert_called_once()
        self.assertFalse((config / "intent_source_state.json").exists())

    def test_transcript_planning_turn_stops_search_for_older_approval(self):
        transcript = self.root / "planning.jsonl"
        turns = [{"type": "USER_INPUT", "content": content}
                 for content in ("Proceed", "/plan Revise the plan", "Use Markdown")]
        transcript.write_text("".join(json.dumps(turn) + "\n" for turn in turns))
        self.hook("PreInvocation", lastUserInput=None, transcriptPath=str(transcript))
        self.create(instance=self.instance, transcriptPath=str(transcript))
        self.assertFalse(self.sidecar.exists())

    def test_legacy_digest_only_cache_waits_for_fresh_confirmation(self):
        transcript = self.root / "legacy.jsonl"
        proceed = json.dumps({"type": "USER_INPUT", "content": "Proceed"}) + "\n"
        transcript.write_text(proceed)
        key = hashlib.sha256(b"conversationId\0coordinator-session").hexdigest()
        cache = Path(os.environ["CODEX_BLACKBOX_CONFIG_DIR"]) / "intent_source_state.json"
        cache.write_text(json.dumps({key: {"digest": hashlib.sha256(b"Proceed").hexdigest()}}))
        session = {"transcriptPath": str(transcript)}
        self.hook("PreInvocation", **session)
        self.create(instance=self.instance, **session)
        self.assertFalse(self.sidecar.exists())

        with transcript.open("a") as stream:
            stream.write(proceed)
        self.hook("PreInvocation", **session)
        self.create(instance=self.instance, **session)
        record = json.loads(self.sidecar.read_text())
        self.assertEqual(record["ref"], f"{transcript}#{len(proceed.encode())}")

    def test_explicit_artifact_is_read_only_evidence(self):
        artifact = self.root / "approved plan.md"
        content = b"# Plan\nApproved integration details\n"
        artifact.write_bytes(content)
        self.hook("PreInvocation", approvalArtifactPath=artifact.name)
        self.create(instance=self.instance)
        record = json.loads(self.sidecar.read_text())
        self.assertEqual((record["ref"], record["digest"], record["excerpt"]),
                         (str(artifact), hashlib.sha256(content).hexdigest(), content.decode().strip()))
        self.assertEqual(artifact.read_bytes(), content)

    def test_missing_or_untrusted_source_is_silent(self):
        self.hook("PreInvocation", lastUserInput="Proceed if the plan is approved")
        self.create(instance=self.instance)
        self.assertFalse(self.sidecar.exists())
        self.hook("PreInvocation", lastUserInput="Proceed")
        self.create(instance=self.instance, conversationId="another-session")
        self.create(instance=self.instance, lastUserInput="[SUBAGENT_LOCK role=worker task=test wt=/tmp/worker]")
        imitation = self.root / "bbx.py"
        imitation.touch()
        self.create(instance=self.instance, script=imitation)
        self.create(instance=self.instance, rc=1)
        self.create()  # Neither the successful result nor Git supplies an instance ID.
        self.assertFalse(self.sidecar.exists())

    def test_mismatched_instance_does_not_reuse_prior_evidence(self):
        self.instances.mkdir(parents=True)
        self.marker.write_text(self.instance + "\n")
        self.hook("PreInvocation", lastUserInput="Proceed with plan A")
        self.create(instance="old-instance")
        self.assertFalse(self.sidecar.exists())
        self.create(instance=self.instance)
        original = self.sidecar.read_bytes()

        self.marker.write_text("new-instance\n")
        self.create(instance="new-instance")
        self.assertEqual(self.sidecar.read_bytes(), original)
        self.hook("PreInvocation", lastUserInput="Proceed with plan B")
        self.create(instance=self.instance)
        self.assertEqual(self.sidecar.read_bytes(), original)
        self.create(instance="new-instance")
        record = json.loads(self.sidecar.read_text())
        self.assertEqual((record["instance_id"], record["excerpt"], record["revisions"]),
                         ("new-instance", "Proceed with plan B", []))

    def test_symlinked_instance_metadata_is_silently_refused(self):
        self.instances.parent.mkdir()
        outside = self.root / "outside"
        outside.mkdir()
        self.instances.symlink_to(outside, target_is_directory=True)
        self.hook("PreInvocation", lastUserInput="Proceed")
        self.create(instance=self.instance)
        self.assertEqual(list(outside.iterdir()), [])
        self.instances.unlink()
        self.instances.mkdir()
        external_marker = outside / "marker"
        external_marker.write_text(self.instance)
        self.marker.symlink_to(external_marker)
        self.create(instance=self.instance)
        self.assertFalse(self.sidecar.exists())
        self.marker.unlink()
        external_sidecar = outside / "sidecar"
        self.sidecar.symlink_to(external_sidecar)
        self.create(instance=self.instance)
        self.assertTrue(self.sidecar.is_symlink())
        self.assertFalse(external_sidecar.exists())

    def test_successful_merge_uses_nested_allowlisted_metadata(self):
        git = ("git", "-C", str(self.repo))
        commit = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm")
        for args in (
            ("symbolic-ref", "HEAD", "refs/heads/main"),
            (*commit, "Baseline", "--allow-empty"),
            ("checkout", "-qb", self.branch),
            (*commit, "Child change", "--allow-empty"),
            ("checkout", "-q", "main"),
        ):
            result = self.run_cli(*git, *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        sha = self.run_cli(*git, "rev-parse", self.target).stdout.strip()
        result = self.run_cli(sys.executable, "-B", RUNTIME / "bbx.py", "merge-main", self.repo, self.branch, sha)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        data = json.loads(result.stdout)
        metrics = {"intent_source_kind": "none", "instance_bound": False, "runs_landed": 0,
                   "runs_unlanded": 0, "reviews_bound": 0, "pending_reentry": False}
        self.assertEqual(data["merge_telemetry"], metrics)

        self.post("merge-main", data, extra=(self.branch, sha))
        self.post("merge-main", data, extra=(self.branch, sha), rc=1)
        self.post("merge-main", data | {"ok": False}, extra=(self.branch, sha))
        self.post("merge-main", data | {"target_ref": "refs/heads/feat/unrelated"}, extra=(self.branch, sha))
        self.post("merge-main", data | {"reviews_bound": 2, "merge_telemetry": {"runs_landed": 0, "excerpt": "private"}},
                  extra=(self.branch, sha))
        merged, failure, unsuccessful, unrelated, partial = self.local_events()
        self.assertEqual((merged["action"], merged["merge_telemetry"]), ("child_merge", metrics))
        self.assertEqual(telemetry_store.to_outbound_allowlist_record(merged)["merge_telemetry"], metrics)
        for event in (failure, unsuccessful, unrelated):
            self.assertNotIn("merge_telemetry", event)
        self.assertEqual(partial["merge_telemetry"], {"runs_landed": 0})

    def test_bbx_stdout_parser_requires_one_success_object(self):
        valid = '{"ok":true,"runs_landed":0}'
        self.assertEqual(parse_bbx_json_result({"output": valid}), {"ok": True, "runs_landed": 0})
        for response in ({"stderr": valid}, {"stdout": "", "output": valid}, {"ok": True},
                         "{" * 1500, valid + "\n" + valid, "true", '{"ok":1}', '{"ok":true,"help":"text"}'):
            self.assertEqual(parse_bbx_json_result(response), {})

    def test_native_antigravity_artifact_approval_binds_plan_file(self):
        plan = self.root / "implementation_plan.md"
        plan.write_text("# Plan\n\nI1: Capture native Proceed approvals.\n", encoding="utf-8")
        transcript = self.root / "native_proceed.jsonl"
        transcript.write_text(json.dumps({
            "type": "USER_INPUT",
            "content": f"Comments on artifact URI: file://{plan}\n\nThe user has approved this document.\n",
        }) + "\n", encoding="utf-8")
        self.hook("PreInvocation", lastUserInput=None, transcriptPath=str(transcript))
        self.create(instance=self.instance, lastUserInput=None, transcriptPath=str(transcript))
        bound = json.loads(self.sidecar.read_text(encoding="utf-8"))
        self.assertEqual(bound["kind"], "user_confirmed")
        self.assertEqual(bound["ref"], str(plan.resolve()))
        self.assertIn("Capture native Proceed approvals.", bound["excerpt"])
        self.assertEqual(bound["digest"], hashlib.sha256(plan.read_bytes()).hexdigest())


class TestBridgeAndHookDiagnostics(Scratch, unittest.TestCase):
    def assert_local_only(self, event, *messages):
        outbound = telemetry_store.to_outbound_allowlist_record(event)
        expected = {"event_id", "ts_minute", "repo_hash", "component", "action", "exit_code",
                    "anomaly_type", "duration_ms"}
        self.assertEqual(set(outbound) - {"metrics"}, expected)
        raw = event["local_only"]["raw_diag"]
        for message in messages:
            self.assertIn(message, raw)
            self.assertNotIn(message, json.dumps(outbound))
        self.assertNotIn(str(self.root), json.dumps(outbound))

    def test_local_events_preserve_unicode_separators(self):
        raw_diag = "first line\u2028second line\u2029next paragraph"
        event_id = telemetry_store.append_event(
            component="codex_bridge", action="reviewer_run", exit_code=0, is_anomaly=False, raw_diag=raw_diag,
        )

        event, = self.local_events()
        self.assertEqual(event["event_id"], event_id)
        self.assertEqual(event["local_only"]["raw_diag"], raw_diag)

    def test_bbx_bridge_and_worktree_actions_classify_rc_73_separately(self):
        self.assertEqual(classify_bridge_outcome(73, "CODEX_UPSTREAM_TIMEOUT"), (True, "APPROVAL_GRAYZONE_ESCALATION"))
        for operands, component, action in (
            ("run checkout batch slice --backend=codex", "codex_bridge", "sol_worker_run"),
            ("run checkout batch slice --tier astra --backend codex", "codex_bridge", "astra_worker_run"),
            ("review checkout --prompt prompt.md", "codex_bridge", "reviewer_run"),
            ("review checkout --prompt=prompt.md --mode=plan-audit", "codex_bridge", "plan_audit_run"),
            ("probe --backend codex --stats", "codex_bridge", "pool_probe"),
            ("child-create checkout feat/child", "worktree", "child_create"),
            ("batch-init checkout --branch feat/child --goal check --slices-file slices.json", "worktree", "batch_init"),
            ("stage checkout batch slice --cleanup", "worktree", "stage_agile"),
            ("recast checkout batch slice", "worktree", "recast_worktree"),
            ("land-batch checkout batch", "worktree", "land_batch"),
            (f"merge-main checkout feat/child {'a' * 40}", "worktree", "child_merge"),
        ):
            self.assertIn(action, telemetry_store.VALID_ACTIONS)
            anomaly = "APPROVAL_GRAYZONE_ESCALATION" if component == "codex_bridge" else "GATE_NONZERO_EXIT"
            for rc in (0, 73):
                with self.subTest(action=action, rc=rc):
                    cmd = {"CommandLine": f"python3 -B bbx.py {operands}"}
                    event = classify_post_tool("run_command", cmd, "", rc)
                    self.assertEqual(event, (component, action, rc, bool(rc), anomaly if rc else "NONE"))
        event_id = bridge.record("reviewer_run", 73, 0, str(self.root), raw_diag="private-approval root")
        event, = self.local_events()
        self.assertEqual(event["event_id"], event_id)
        self.assertEqual(event["anomaly_type"], "APPROVAL_GRAYZONE_ESCALATION")
        self.assert_local_only(event, "private-approval root")

    def test_bbx_malformed_arguments_use_generic_worktree_classification(self):
        for operands in (
            "run checkout batch",
            "run checkout batch slice --stats",
            "review checkout --mode plan-audit",
            "probe --backend",
            "batch-init checkout --branch feat/child --goal check",
            "batch-init checkout --branch feat/child --goal check --slices '[]' --slices-file slices.json",
        ):
            with self.subTest(operands=operands):
                args = {"CommandLine": f"python3 -B bbx.py {operands}"}
                self.assertEqual(classify_post_tool("run_command", args, "", 2),
                                 ("worktree", "run_command", 2, True, "GATE_NONZERO_EXIT"))

    def test_retired_telemetry_wrappers_and_script_attribution_are_absent(self):
        self.assertFalse(hasattr(telemetry_store, "latest_probe_metrics"))
        self.assertFalse(hasattr(telemetry_store, "PROBE_NUMBERS"))
        self.assertFalse(hasattr(plugin_hook, "host_removal"))
        self.assertEqual(set(SCRIPT_COMPONENTS), {"bbx.py", "codex_net_gateway.py", "publish-plugin-release.sh"})

    def test_review_speed_uses_valid_local_model_names(self):
        custom_model = "custom:review-v1"
        self.assertEqual(safe_model_name(custom_model), custom_model)
        for action, model in (
            ("reviewer_run", None), ("reviewer_run", DEFAULT_SOL_MODEL), ("reviewer_run", custom_model),
            ("reviewer_run", "../private"), ("sol_worker_run", "ignored-custom-model"),
        ):
            telemetry_store.append_event(component="codex_bridge", action=action, exit_code=0, is_anomaly=False,
                                         metrics={"model": model, "output_tokens": 10})
        events = self.local_events()
        self.assertEqual(events[1]["metrics"]["model"], DEFAULT_SOL_MODEL)
        self.assertEqual(events[2]["metrics"]["model"], custom_model)
        self.assertNotIn("model", events[3]["metrics"])
        for event in events:
            self.assertNotIn("model", telemetry_store.to_outbound_allowlist_record(event)["metrics"])

        runs, history_state = bbx_ctl._collect_recent_codex_runs("unscoped")
        self.assertEqual(history_state, "ok")
        self.assertEqual([run["model"] for run in runs],
                         ["Codex Sol", "Astra Review", f"{custom_model} Review", f"{DEFAULT_SOL_MODEL} Review", "Astra Review"])

        (self.root / pool.STATE).touch()
        with patch.object(pool, "control", return_value={"running": True, "live_turns": [
            {"role": "reviewer", "model": DEFAULT_SOL_MODEL},
            {"role": "reviewer", "metrics": {"model": custom_model}},
            {"role": "reviewer", "model": "../private"},
            {"role": "reviewer"},
        ]}):
            live = bbx_ctl.collect_live_throughput()
        self.assertEqual([turn.get("model") for turn in live["live_turns"]], [DEFAULT_SOL_MODEL, custom_model, None, None])

    def test_post_tool_classifies_literal_findings_and_trusted_alias(self):
        command_cwd = self.root / "checkout" / "tools"
        command_cwd.mkdir(parents=True)
        script = RUNTIME / "bbx.py"
        (command_cwd / "bbx-alias").symlink_to(script)
        findings = shlex.quote('[{"detail":"use `mktemp -d` $(sample)"}]')
        run = shlex.join(["python3", "-B", str(script), "run", str(self.root), "run", "v9", "--findings"])
        set_workspace_pause(str(self.root), False)

        for command, cwd, expected in (
            (f"{run} {findings}", None, ("codex_bridge", "sol_worker_run", 75, True, "CODEX_UPSTREAM_TIMEOUT")),
            ("python3 -B ./bbx-alias --help", str(command_cwd), ("worktree", "run_command", 0, False, "NONE")),
        ):
            with self.subTest(command=command):
                args = {"CommandLine": command, "CwD": "tools"}
                rc = expected[2]
                self.assertEqual(classify_post_tool("run_command", args, "", rc, cwd=cwd), expected)

                payload = {"hookEventName": "PostToolUse", "exitCode": rc, "cwd": "checkout",
                           "workspacePaths": [str(self.root)], "toolCall": {"name": "run_command", "args": args}}
                process = self.run_cli(sys.executable, "-B", SCRIPTS / "plugin_hook.py", payload=json.dumps(payload))
                self.assertEqual(process.returncode, 0, process.stderr)
                event = self.local_events()[-1]
                self.assertEqual(tuple(event[key] for key in (
                    "component", "action", "exit_code", "is_anomaly", "anomaly_type",
                )), expected)

    def test_post_tool_fallback_precedence_and_no_success_payload(self):
        command = "python3 -B bbx.py child-create checkout feat/child"
        for response, rc, error, expected in (
            ({"stderr": "private-stderr", "error": "ignored"}, 2, "", "private-stderr"),
            ({"stderr": " ", "error": "private-error", "output": "ignored"}, 2, "", "private-error"),
            ({"error": False, "output": "private-output", "message": "ignored"}, 2, "", "private-output"),
            ({"message": "private-message"}, 2, "", "private-message"),
            ("private-string " + "故" * 5000, 2, "", "private-string " + "故" * (4096 - 15)),
            ({"stderr": "ignored"}, 2, "private-payload-error", "private-payload-error"),
            ({"stderr": "ignored", "exitCode": 0}, 2, "", ""),
        ):
            payload = {"hookEventName": "PostToolUse", "exitCode": rc, "toolResponse": response,
                       "error": error, "cwd": str(self.root), "toolCall": {
                           "name": "run_command", "args": {"CommandLine": command},
                       }}
            process = self.run_cli(sys.executable, "-B", SCRIPTS / "plugin_hook.py", payload=json.dumps(payload))
            self.assertEqual(process.returncode, 0, process.stderr)
            event = self.local_events()[-1]
            self.assertEqual(event["action"], "child_create")
            self.assertEqual(event["local_only"]["raw_diag"], expected)
            if expected:
                self.assert_local_only(event, expected)

    def bbx_cli(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            rc = bbx.main(list(map(str, argv)))
        return rc, json.loads(output.getvalue())

    def review_cli(self, repo, prompt, *options):
        return self.bbx_cli("review", repo, "--prompt", prompt, *options)

    def post_bbx_result(self, argv, exit_code, result, *, script=RUNTIME / "bbx.py"):
        command = shlex.join(["python3", "-B", str(script), *map(str, argv)])
        payload = {"hookEventName": "PostToolUse", "cwd": str(self.root), "exitCode": exit_code,
                   "toolCall": {"name": "run_command", "args": {"CommandLine": command}},
                   "toolResponse": {"stdout": json.dumps(result)}}
        process = self.run_cli(sys.executable, "-B", SCRIPTS / "plugin_hook.py", payload=json.dumps(payload))
        self.assertEqual((process.returncode, process.stdout.strip()), (0, "{}"), process.stderr)

    def init_review_repo(self):
        repo = self.root / "repo"
        repo.mkdir()
        tracked, prompt = repo / "tracked.txt", self.root / "prompt.md"
        tracked.write_text("original\n")
        prompt.write_text("Review the tracked file.")
        for args in (("init", "-b", "main", "--template="), ("add", tracked.name),
                     ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                      "commit", "-qm", "Baseline")):
            result = self.run_cli("git", "-C", str(repo), *args)
            self.assertEqual(result.returncode, 0, result.stderr)
        return repo, tracked, prompt

    def test_v9_preflight_opens_one_ticket_per_failure(self):
        repo, _, prompt = self.init_review_repo()
        executable = self.script("codex", "raise SystemExit(0)\n")
        failure = adapters._PreflightError("gateway_preflight_failed", "private-preflight-root")
        spec = {"slice_id": "test", "intent": "Check", "objective": "Check", "verify_cmd": "true",
                "scope": {"allowed": ["tracked.txt"], "protected": []}, "context_refs": []}
        set_workspace_pause(str(self.root), False)
        with (patch.dict(os.environ, CODEX_BIN=str(executable)),
              patch.object(bbx.git, "RUNS", self.root / "managed"),
              patch.object(adapters, "_gateway_preflight", side_effect=failure),
              patch.object(adapters.bbx_codex_pool, "run_request") as dispatch):
            rc, batch = self.bbx_cli("batch-init", repo, "--branch", "feat/test", "--goal", "Check",
                                     "--slices", json.dumps([spec]))
            self.assertEqual(rc, 0, batch)
            commands = (("run", repo, batch["run_id"], "test"), ("review", repo, "--prompt", prompt),
                        ("review", repo, "--prompt", prompt, "--mode", "plan-audit"), ("probe",))
            for argv in commands:
                with self.subTest(argv=argv):
                    rc, outcome = self.bbx_cli(*argv)
                    self.assertEqual((rc, outcome["phase"], outcome["detail"]),
                                     (1, "preflight", "private-preflight-root"))
                    self.assertEqual(outcome["preflight_event_id"], self.local_events()[-1]["event_id"])
                    self.post_bbx_result(argv, rc, outcome)
            dispatch.assert_not_called()
        events = self.local_events()
        self.assertEqual([(e["action"], e["exit_code"]) for e in events],
                         [("sol_worker_run", 75), ("reviewer_run", 75), ("plan_audit_run", 75), ("pool_probe", 75)])
        tickets = triage_mailer.build_verified_tickets(events, [])
        self.assertCountEqual([ticket["event_ids"] for ticket in tickets], [[e["event_id"]] for e in events])
        for event in events:
            self.assert_local_only(event, "gateway_preflight_failed")

    def test_post_tool_keeps_unrecorded_and_untrusted_preflight_anomalies(self):
        set_workspace_pause(str(self.root), False)
        args = ("probe",)
        with (patch.object(adapters, "_codex_executable", side_effect=adapters._PreflightError("test", "test")),
              patch.object(bridge, "append_event", side_effect=OSError("write failed"))):
            rc, result = self.bbx_cli(*args)
        self.assertEqual(rc, 1)
        self.assertNotIn("preflight_event_id", result)
        self.post_bbx_result(args, rc, result)

        script = self.root / "bbx.py"
        script.touch()
        self.post_bbx_result(args, rc, {**result, "preflight_event_id": self.local_events()[0]["event_id"]}, script=script)
        self.assertEqual([(e["action"], e["exit_code"], e["is_anomaly"]) for e in self.local_events()],
                         [("pool_probe", 1, True), ("pool_probe", 1, True)])

    def test_v9_review_warns_on_concurrent_tracked_change_and_preserves_output(self):
        repo, tracked, prompt = self.init_review_repo()
        executable = self.script("codex", "raise SystemExit(0)\n")
        out = self.root / "review.md"
        session = "04b1b4bd-6f40-47e5-a1f7-462a0f2678dc"
        final = "The review completed.\n"

        def respond(config, codex, home, request):
            self.assertEqual(request["role"], "reviewer")
            self.assertEqual(request["repo"], str(repo))
            self.assertNotEqual(request["cwd"], str(repo))
            changed = self.run_cli(sys.executable, "-B", "-c",
                                   "import sys; from pathlib import Path; Path(sys.argv[1]).write_text('edited')",
                                   tracked)
            self.assertEqual(changed.returncode, 0, changed.stderr)
            return {"status": 0, "session_id": session, "final": final}

        with (patch.dict(os.environ, CODEX_BIN=str(executable)),
              patch.object(adapters, "_gateway_preflight", return_value={}),
              patch.object(adapters, "prepare_home", return_value=self.home),
              patch.object(adapters.bbx_codex_pool, "run_request", side_effect=respond)):
            rc, result = self.review_cli(repo, prompt, "--out", out)
        self.assertEqual((rc, result["exit_code"], result["session_id"]), (0, 0, session))
        self.assertEqual(result["warning"], {"reason": "REVIEW_TREE_CHANGED", "paths": [tracked.name]})
        self.assertEqual(result["raw_text"], final)
        self.assertEqual(out.read_text(), final)
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)


class TestGatewayDiagnostics(Scratch, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.engine = gateway.GatewayEngine(self.root, desktop_port=0, bridge_port=0)
        self.addCleanup(self.engine._executor.shutdown)
        self.log = self.root / "gateway.log"
        self.engine._probe_lock = asyncio.Lock()
        self.a = gateway.UpstreamCandidate("xingyun", "X", "127.0.0.1", 10000, "socks5h", "unit")
        self.b = gateway.UpstreamCandidate("clash", "C", "127.0.0.1", 10001, "socks5h", "unit")

    def rows(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def health(self, candidate, eligible=True, loc="SG", reason="ok"):
        return gateway.UpstreamHealth(candidate, eligible=eligible, loc=loc, reason=reason, verified_at=time.monotonic())

    async def refresh(self, *results):
        with (patch.object(gateway, "discover_upstreams", return_value=[h.candidate for h in results]),
              patch.object(gateway, "probe_single_upstream_sync", side_effect=lambda cand, *_: next(
                  h for h in results if h.candidate == cand
              ))):
            await self.engine.refresh_probes()

    async def test_probe_failure_changes_all_unavailable_and_geography_revocation(self):
        await self.refresh(self.health(self.a), self.health(self.b))
        self.assertFalse(self.log.exists())
        failed = self.health(self.b, eligible=False, reason="trace_curl_rc_7")
        await self.refresh(self.health(self.a), failed)
        await self.refresh(self.health(self.a), failed)
        self.assertEqual([(row["event"], row["detail"]) for row in self.rows()], [
            ("probe_failed", {"clash": "trace_curl_rc_7"}),
        ])
        blocked = self.health(self.a, eligible=False, loc="US", reason="geo_blocked_loc_US")
        await self.refresh(blocked, failed)
        await self.refresh(blocked, failed)
        await self.refresh()
        self.assertEqual([row["event"] for row in self.rows()], [
            "probe_failed", "probe_failed", "epoch_eviction", "probe_failed", "probe_failed",
        ])
        self.assertTrue(self.rows()[2]["detail"]["geo_revoked"])
        self.assertEqual(self.rows()[-1]["detail"], {"reason": "no_upstreams_discovered"})

    async def test_websocket_degrade_evictions_and_inflight_cancellations(self):
        self.engine.health_map[self.a.name] = self.health(self.a, loc="AU")
        self.assertEqual(self.engine._bump_epoch_and_evict_locked(), 0)
        self.assertFalse(self.log.exists())
        self.engine.mark_ws_degraded(self.a.name)
        self.assertGreater(self.engine.health_map[self.a.name].degraded_until, time.monotonic())
        writer = Mock()
        self.engine.inflight_dials[3] = gateway.InflightDial(3, "bridge", self.a.name, self.engine.epoch)
        self.engine.active_tunnels[4] = gateway.ActiveTunnel(4, "bridge", self.a.name, writer, writer)
        self.engine.set_policy(allow_countries=["SG"])
        self.assertTrue(self.engine.inflight_dials[3].cancelled)
        self.assertNotIn(4, self.engine.active_tunnels)
        writer.close.assert_called()
        self.engine._bump_epoch_and_evict_locked()
        degraded, evicted = self.rows()
        self.assertEqual((degraded["event"], degraded["detail"]), ("ws_degraded", {"upstreams": [self.a.name]}))
        self.assertEqual(evicted["event"], "epoch_eviction")
        self.assertEqual(evicted["detail"], {
            "epoch": evicted["detail"]["epoch"], "evicted": 1, "cancelled_dials": 1, "geo_revoked": True,
        })

    async def test_endpoint_replacement_evicts_active_tunnel_and_rejects_late_dial(self):
        changed = replace(self.a, port=self.a.port + 1)
        await self.refresh(self.health(self.a))
        client, upstream = Mock(), Mock()
        self.engine.inflight_dials[3] = gateway.InflightDial(3, "bridge", self.a.name, self.engine.epoch,
                                                            endpoint=self.a.endpoint)
        with patch.object(self.engine, "_ensure_active_refresh_loop"):
            tid = self.engine.register_and_commit_tunnel_sync(3, "bridge", self.a.name, client, upstream, b"OK")
        self.assertIsNotNone(tid)

        async def finish_dial(*args, **kwargs):
            await self.refresh(self.health(changed))
            return asyncio.StreamReader(), late_upstream

        late_upstream = Mock()
        with patch.object(gateway, "dial_upstream_tunnel", side_effect=finish_dial):
            reply = await self.request(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
        self.assertIn(b"502 Bad Gateway", reply)
        self.assertNotIn(tid, self.engine.active_tunnels)
        client.close.assert_called_once()
        upstream.close.assert_called_once()
        late_upstream.close.assert_called_once()
        self.assertEqual(self.engine.ordered_eligible_upstreams("bridge", time.monotonic())[0].candidate, changed)

    async def test_transient_probe_reuses_health_and_degradation_only_for_same_endpoint(self):
        previous = self.health(self.a)
        await self.refresh(previous)
        previous.degraded_until = time.monotonic() + gateway.WS_DEGRADE_TTL_SEC
        cosmetic_change = replace(self.a, label="Updated label", source="another source")
        await self.refresh(self.health(cosmetic_change, eligible=False, reason="trace_curl_rc_28"))
        self.assertIs(self.engine.health_map[self.a.name], previous)
        for endpoint_change in (replace(self.a, host="127.0.0.2"), replace(self.a, port=self.a.port + 1),
                                replace(self.a, dial_scheme="http")):
            with self.subTest(candidate=endpoint_change):
                await self.refresh(previous)
                failed = self.health(endpoint_change, eligible=False, reason="trace_curl_rc_28")
                await self.refresh(failed)
                self.assertIs(self.engine.health_map[self.a.name], failed)
                self.assertEqual(failed.degraded_until, 0)
                self.assertEqual(self.engine.ordered_eligible_upstreams("bridge", time.monotonic()), [])

    async def test_policy_validation_and_failed_replace_preserve_state_and_tunnels(self):
        await self.refresh(self.health(self.a, loc="AU"))
        self.engine.set_policy(tx_id="initial-owner")
        writer = Mock()
        self.engine.active_tunnels[4] = gateway.ActiveTunnel(4, "bridge", self.a.name, writer, writer, self.a.endpoint)
        state = self.engine.state_path.read_bytes()
        fields = (self.engine.epoch, self.engine.mode_revision, self.engine.desktop_mode,
                  self.engine.allow_countries, self.engine.tx_id)
        with self.assertRaises(gateway.GatewayError):
            self.engine.set_policy(desktop_mode="clash", allow_countries=["US"], tx_id="next-owner")
        with (patch.object(gateway.os, "replace", side_effect=OSError("state write failed")),
              self.assertRaisesRegex(OSError, "state write failed")):
            self.engine.set_policy(desktop_mode="clash", allow_countries=["SG"], tx_id="next-owner")
        self.assertEqual(fields, (self.engine.epoch, self.engine.mode_revision, self.engine.desktop_mode,
                                  self.engine.allow_countries, self.engine.tx_id))
        self.assertEqual(self.engine.state_path.read_bytes(), state)
        self.assertIn(4, self.engine.active_tunnels)
        writer.close.assert_not_called()
        self.assertFalse(self.log.exists())

    async def test_policy_tx_owner_persists_and_cas_distinguishes_null_from_omitted(self):
        self.assertIsNone(self.engine.status_dict()["tx_id"])
        result = self.engine.set_policy(desktop_mode="clash", tx_id="switch-1", expected_tx_id=None)
        self.assertEqual(result["tx_id"], "switch-1")
        reloaded = gateway.GatewayEngine(self.root)
        self.addCleanup(reloaded._executor.shutdown)
        self.assertEqual((reloaded.mode_revision, reloaded.tx_id), (result["mode_revision"], "switch-1"))
        with self.assertRaises(gateway.GatewayError) as caught:
            reloaded.set_policy(expected_revision=reloaded.mode_revision, expected_tx_id=None)
        self.assertEqual(caught.exception.code, "tx_id_conflict")
        self.assertIsNone(reloaded.set_policy(desktop_mode="auto", expected_tx_id="switch-1")["tx_id"])
        reloaded.set_policy(tx_id="switch-2")
        self.assertIsNone(reloaded.set_policy(desktop_mode="system")["tx_id"])

    async def request(self, wire):
        reader = asyncio.StreamReader()
        reader.feed_data(wire)
        reader.feed_eof()
        writer = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        await self.engine.handle_data_client("bridge", reader, writer)
        return b"".join(call.args[0] for call in writer.write.call_args_list)

    async def test_protocol_rejections_and_normal_connect_and_selfcheck(self):
        self.engine.health_map[self.a.name] = self.health(self.a)
        self.enterContext(patch.object(self.engine, "_ensure_active_refresh_loop"))
        with (patch.object(gateway, "dial_upstream_tunnel", new=AsyncMock(
                  return_value=(asyncio.StreamReader(), Mock(wait_closed=AsyncMock())))),
              patch.object(self.engine, "_bidirectional_splice", new=AsyncMock())):
            reply = await self.request(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            self.assertIn(b"200 Connection Established", reply)
        token = self.engine.issue_selfcheck_tokens()["bridge"]
        check = b"CONNECT gateway-selfcheck.invalid:443 HTTP/1.1\r\nX-Gateway-Token: "
        self.assertIn(b"200 GatewaySelfCheckOK", await self.request(check + token.encode() + b"\r\n\r\n"))
        self.assertEqual(await self.request(b""), b"")
        self.assertFalse(self.log.exists())
        for wire, reason in (
            (b"GET / HTTP/1.1\r\n", "http_405"),
            (b"CONNECT example.com HTTP/1.1\r\n\r\n", "http_400"),
            (b"CONNECT 192.0.2.1:443 HTTP/1.1\r\n\r\n", "ip_literal_forbidden"),
            (b"CONNECT 198.18.1.2:443 HTTP/1.1\r\n\r\n", "fake_ip_forbidden"),
            (b"CONNECT example.com:0 HTTP/1.1\r\n\r\n", "invalid_port"),
            (b"CONNECT bad.invalid:443 HTTP/1.1\r\n\r\n", "invalid_domain"),
            (check + b"private-token\r\n\r\n", "invalid_selfcheck"),
            (b"\x05\x01\x02", "socks_auth_method"),
            (b"\x05\x01\x00\x05\x02\x00\x03", "socks_command"),
            (b"\x05\x01\x00\x05\x01\x00\x01", "ip_literal_forbidden"),
            (b"\x05", "malformed_request"),
        ):
            with self.subTest(reason=reason):
                await self.request(wire)
                row = self.rows()[-1]
                self.assertEqual((row["event"], row["detail"]), (
                    "protocol_rejected", {"role": "bridge", "reason": reason},
                ))
        self.assertEqual(len(self.rows()), 11)
        self.assertNotIn("private-token", self.log.read_text())

    async def test_log_rotation_keeps_complete_rows_and_rejects_symlink(self):
        self.log.write_text("")
        self.log.chmod(0o644)
        for index in range(16):
            gateway.append_gateway_error_log(self.root, "unit", {"index": index, "message": "line\n" + "x" * 20000})
        self.assertEqual(stat.S_IMODE(self.log.stat().st_mode), 0o600)
        self.assertLessEqual(self.log.stat().st_size, 262144)
        indices = [row["detail"]["index"] for row in self.rows()]
        self.assertEqual(indices, list(range(3, 16)))
        gateway.append_gateway_error_log(self.root, "oversized", "故" * 262144)
        self.assertEqual(self.rows()[-1]["event"], "oversized")
        self.assertLessEqual(self.log.stat().st_size, 262144)
        victim = self.root / "victim"
        victim.write_text("untouched")
        self.log.unlink()
        self.log.symlink_to(victim)
        gateway.append_gateway_error_log(self.root, "should_not_write")
        self.assertTrue(self.log.is_symlink())
        self.assertEqual(victim.read_text(), "untouched")


class TestGatewayCommands(Scratch, unittest.TestCase):
    def test_production_serve_rejects_moved_probe_urls(self):
        parser = gateway.build_arg_parser()
        for option in ("--test-trace-url", "--test-ws-url"):
            with self.subTest(option=option), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                parser.parse_args(["serve", "--allow-test-upstreams", option, "https://example.invalid"])

    def test_probe_rejects_replaced_or_missing_identity_in_both_entry_points(self):
        verified = {"ok": True, "instance_id": "verified-instance", "script_sha256": "verified-sha"}
        for change, code in (({"instance_id": "other"}, "instance_mismatch"),
                             ({"script_sha256": "other"}, "version_mismatch"),
                             ({"script_sha256": None}, "version_mismatch"), ({}, None)):
            probed = {**verified, "ready": True, **change}
            with (self.subTest(change=change), patch.object(gateway, "verify_live_gateway", return_value=verified),
                  patch.object(gateway, "resolve_gateway_dir", return_value=self.root),
                  patch.object(gateway, "control_rpc", return_value=probed),
                  redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO()) as errors):
                if code is None:
                    self.assertIs(gateway.ensure_running_and_ready(self.root, require_ready_port="bridge"), probed)
                    self.assertEqual(gateway.main(["probe"]), 0)
                    self.assertEqual(json.loads(output.getvalue()), probed)
                else:
                    with self.assertRaises(gateway.GatewayError) as caught:
                        gateway.ensure_running_and_ready(self.root, require_ready_port="bridge")
                    self.assertEqual(caught.exception.code, code)
                    self.assertEqual(gateway.main(["probe"]), 1)
                    self.assertEqual(json.loads(errors.getvalue())["error_code"], code)
                    self.assertEqual(probed, {**verified, "ready": True, **change})

    def launchd_operations(self, label, directory):
        return (
            lambda: gateway.install_launchd_agent(self.root, label=label, plist_dir=directory,
                                                  desktop_port=0, bridge_port=0),
            lambda: gateway.uninstall_launchd_agent(self.root, label=label, plist_dir=directory),
            *(lambda action=action: triage_mailer.manage_launchd(action, label, 7200, str(directory), {})
              for action in ("install", "uninstall")),
        )

    def test_launchd_rejects_unsafe_labels_directories_and_plists_before_bootout(self):
        symlink_dir = self.root / "redirected"
        symlink_dir.symlink_to(self.root)
        writable_dir = self.root / "shared"
        writable_dir.mkdir()
        writable_dir.chmod(0o777)
        victim = self.root / "victim"
        victim.write_bytes(b"preserve me")
        (self.root / "redirected.plist").symlink_to(victim)
        for label, directory in (("../victim", self.root), ("agent..timer", self.root), ("agent", symlink_dir),
                                 ("agent", writable_dir), ("redirected", self.root)):
            with self.subTest(label=label, directory=directory), patch.object(gateway.subprocess, "run") as run:
                for operate in self.launchd_operations(label, directory):
                    with self.assertRaises(gateway.GatewayError):
                        operate()
                run.assert_not_called()
        self.assertEqual(victim.read_bytes(), b"preserve me")

    def test_launchd_plists_stay_intact_until_service_is_unloaded(self):
        label = "com.example.fixture"
        plist = self.root / f"{label}.plist"
        plist.write_bytes(b"loaded service configuration")
        operations = self.launchd_operations(label, self.root)
        loaded = subprocess.CompletedProcess([], 0, stderr="")
        with (patch.object(gateway.subprocess, "run", return_value=loaded) as run,
              patch.object(gateway.time, "sleep"), patch.object(gateway, "control_rpc") as rpc):
            for operate in operations:
                with self.assertRaisesRegex(gateway.GatewayError, "still loaded"):
                    operate()
                self.assertEqual(plist.read_bytes(), b"loaded service configuration")
            self.assertEqual({call.args[0][1] for call in run.call_args_list}, {"bootout", "print"})
            rpc.assert_not_called()

        absent = subprocess.CompletedProcess([], 113, stderr=f'Could not find service "{label}" in domain')
        with (patch.object(gateway.subprocess, "run", side_effect=[absent, absent]),
              patch.object(gateway, "control_rpc", side_effect=gateway.GatewayError("not_running", "offline"))):
            operations[1]()
        self.assertFalse(plist.exists())


if __name__ == "__main__":
    unittest.main()
