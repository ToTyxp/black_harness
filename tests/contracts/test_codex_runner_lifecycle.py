"""Runner pool lifecycle and rotation contracts."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import io
import os
from pathlib import Path
from threading import Event
import tomllib
import unittest
from unittest.mock import patch

from boxes.codex_runner import DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS
from boxes.codex_runner.transport import UnixPoolTransport
from boxes.codex_runner.wire import decode, encode, read_state
from contracts.ports.guard_contract import RpcApprovalDecision
from contracts.policies.model_policy import VALID_REASONING_EFFORTS, resolve_role_turn_policy
from contracts.ports.runner_contract import PoolLiveSnapshot
from tests.contracts._codex_runner_test_base import (
    APPROVALS, CUSTOM_SCHEMA, LiveRunnerTestBase, sandbox_policy,
)


class RunnerPoolTests(LiveRunnerTestBase):
    unix_transport = True

    def test_launcher_forwards_observer_write_error_from_daemon(self):
        if not isinstance(self.runner.transport, UnixPoolTransport):
            self.skipTest("Requires Unix socket access for a separate pool daemon")
        self.config.mkdir(mode=0o700)
        (self.config / "pool-observer.json").mkdir()
        with patch("sys.stderr", new_callable=io.StringIO) as errors:
            result = self.runner.run_turn(self.request)
        self.assertTrue(result.ok, result)
        self.assertIn("Cannot write pool observer credentials", errors.getvalue())
        self.assertTrue(self.runner.drain_pool(5))

    def test_interrupt_and_confirm_are_bound_to_the_live_pool_and_lease(self) -> None:
        request = replace(self.request, prompt="Interruptible turn", lease_id="job", generation=1, timeout_sec=8)
        with ThreadPoolExecutor(max_workers=1) as executor:
            task = executor.submit(self.runner.run_turn, request)
            binding = self.wait_binding("job")
            self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)
            self.assertEqual(self.runner.run_turn(request).reason, "lease_busy")
            for field, value in (("pool_instance_id", "old"), ("thread_id", "other"), ("turn_id", "other"),
                                 ("lease_id", "other"), ("generation", 2), ("generation", True)):
                with self.subTest(field=field, value=value):
                    self.assertFalse(self.runner.interrupt_turn(**{**binding, field: value}).confirmed)
            self.assertFalse(self.log("turn/interrupt"))
            self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
            result = task.result(2)
        self.assertEqual(result.reason, "turn_interrupted")
        self.assertEqual((result.pool_instance_id, result.session_id, result.turn_id),
                         (binding["pool_instance_id"], binding["thread_id"], binding["turn_id"]))
        self.assertFalse(result.pool_exited)
        self.assertTrue(self.runner.confirm_turn_stopped(**binding).confirmed)
        self.assertTrue(self.runner.interrupt_turn(**binding).confirmed)
        self.assertEqual(len(self.log("turn/interrupt")), 1)
        self.assertTrue(self.runner.drain_pool(5))
        self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)
        self.assertFalse(self.runner.read_pool_live_status().running)
        fresh = self.runner.run_turn(replace(request, prompt="First turn"))
        self.assertTrue(fresh.ok, fresh)
        self.assertNotEqual(fresh.pool_instance_id, result.pool_instance_id)
        self.assertFalse(self.runner.confirm_turn_stopped(**binding).confirmed)
        confirmed = self.runner.confirm_turn_stopped(pool_instance_id=fresh.pool_instance_id, lease_id="job", generation=1)
        self.assertTrue(confirmed.confirmed)
        self.assertEqual((confirmed.thread_id, confirmed.turn_id), (fresh.session_id, fresh.turn_id))

    def test_pool_reuses_app_server_and_bridges_each_callers_approvals(self) -> None:
        probe = self.runner.probe()
        self.assertTrue(probe.ok, probe)
        self.assertFalse(probe.pool.running)
        self.assertFalse(self.config.exists())
        seen = []

        def policy(req):
            seen.append(req)
            return RpcApprovalDecision(not req.readonly or req.method == APPROVALS[0])

        denied = str(self.path / "private")

        def resolve(req):
            frozen = sandbox_policy(req)
            return replace(frozen, denied_roots=(*frozen.denied_roots, denied),
                           filesystem={**frozen.filesystem, denied: "none"})

        runner = self.make_runner(policy)
        runner.sandbox_resolver = self.runner.sandbox_resolver = resolve
        runner.seatbelt_denied_paths = self.runner.seatbelt_denied_paths = lambda _: frozenset({denied})
        readonly = runner.run_turn(replace(self.request, prompt="Bridge approvals"))
        self.assertTrue(readonly.ok, readonly)
        settings = tomllib.loads((self.config / "codex-home/config.toml").read_text(encoding="utf-8"))
        self.assertEqual(settings["permissions"]["bbx_readonly"]["filesystem"][denied], "none")
        self.assertEqual(readonly.raw_text, "Bridge approvals")
        execution = resolve_role_turn_policy("exec")
        preferred = execution.service_tier_preference[0]
        self.assertEqual(readonly.metrics["effort"], execution.effort or self.native_effort)
        self.assertEqual(readonly.metrics["sandbox"], "readonly")
        self.assertTrue(readonly.metrics.get("model"))
        self.assertEqual((readonly.metrics["step_count"], readonly.metrics["last_tool_kind"]), (0, "none"))
        live = runner.read_pool_live_status()
        self.assertTrue(live.running)
        self.assertEqual(live.snapshot_root, "test-snapshot")
        self.assertEqual(live.active_turns, 0)
        self.assertEqual(live.cache_hit_rate, 0.75)
        self.assertGreater(live.recent_tok_per_sec, 0)

        custom = replace(self.request, sandbox="cow", prompt="Custom turn", model="example-model",
                         effort=execution.allowed_efforts[-1],
                         instructions="Follow the custom instructions.", output_schema=CUSTOM_SCHEMA)
        written = runner.run_turn(custom)
        self.assertTrue(written.ok, written)
        self.assertEqual((written.worker_state, written.summary, written.assumptions),
                         ("completed", "Custom turn", ("from Codex",)))
        self.assertEqual(written.metrics["output_tokens"], 20)
        self.assertGreaterEqual(written.metrics["queue_wait_ms"], 0)
        self.assertGreaterEqual(written.metrics["ttft_ms"], 0)
        self.assertGreater(written.metrics["decode_ms"], 0)
        self.assertGreater(written.metrics["decode_tok_per_sec"], 0)
        self.assertEqual(written.metrics["effort"], custom.effort)
        self.assertEqual(written.metrics["sandbox"], "cow")
        self.assertEqual(written.metrics["model"], "example-model")
        resumed = self.runner.run_turn(replace(custom, session_id=written.session_id, prompt="Resumed"))
        self.assertTrue(resumed.ok, resumed)
        self.assertEqual(resumed.session_id, written.session_id)
        self.assertEqual(runner.read_pool_live_status().pid, live.pid)
        for req, method in zip(seen, APPROVALS * 2, strict=True):
            self.assertEqual((req.method, req.cwd, req.repo, req.config_dir),
                             (method, str(self.cwd), str(self.repo), str(self.config)))
        self.assertEqual([req.readonly for req in seen], [True] * len(APPROVALS) + [False] * len(APPROVALS))
        self.assertEqual([req.params["command"] for req in seen], ["pwd"] * len(seen))
        started = self.log("thread/start")
        for entry, approval in zip(started, (seen[0], seen[3]), strict=True):
            self.assertNotIn("permissions", entry)
            self.assertNotIn("sandbox", entry)
            self.assertEqual(entry["approvalsReviewer"], "user")
            config = entry["config"]
            frozen = approval.sandbox_policy
            self.assertEqual(config["default_permissions"], frozen.profile_name)
            self.assertEqual(config["permissions"], {
                frozen.profile_name: {"filesystem": dict(frozen.filesystem), "network": {"enabled": False}},
            })
            self.assertEqual(config["shell_environment_policy"], {"inherit": "core", "set": dict(frozen.env_set)})
        self.assertEqual([entry["approvalPolicy"] for entry in started], ["on-request", "on-request"])
        self.assertEqual(started[0]["developerInstructions"], DEFAULT_NEUTRAL_WORKER_INSTRUCTIONS)
        self.assertEqual(started[0].get("model"), execution.model)
        self.assertEqual(started[0]["serviceTier"], preferred)
        self.assertEqual(started[1]["developerInstructions"], custom.instructions)
        self.assertEqual(started[1]["model"], custom.model)
        self.assertEqual(started[1]["serviceTier"], preferred)
        self.assertEqual(started[1]["config"]["model_reasoning_effort"], custom.effort)
        self.assertEqual(self.log("thread/resume")[0]["threadId"], written.session_id)
        turns_started = self.log("turn/start")
        self.assertEqual(turns_started[0].get("effort"), execution.effort)
        self.assertEqual(turns_started[0]["serviceTier"], preferred)
        self.assertEqual(turns_started[1]["effort"], custom.effort)
        self.assertEqual(turns_started[1]["serviceTier"], preferred)
        self.assertEqual(turns_started[1]["outputSchema"], CUSTOM_SCHEMA)
        self.assertEqual((readonly.metrics["requested_tier"], readonly.metrics["resolved_tier"]), (preferred, preferred))
        readonly_replies = [
            {"decision": "accept"}, {"decision": "decline"}, {"permissions": {}, "scope": "turn"},
        ]
        allowed = [{"decision": "accept"}] * 2 + [
            {"permissions": {"network": {"enabled": True}}, "scope": "turn"},
        ]
        self.assertEqual(
            [event["result"] for event in self.log("approval")], readonly_replies + allowed + [{"decision": "decline"}] * 2,
        )

        start, = self.log("start")
        self.assertIn("app-server", start["argv"])
        self.assertNotIn("--disable", start["argv"])
        home = self.config / "codex-home"
        self.assertEqual((start["home"], start["cwd"]), (str(home), str(home)))
        if self.auth_readable:
            self.assertEqual((home / "auth.json").read_text(), '{"fake": true}')
        settings = tomllib.loads((home / "config.toml").read_text(encoding="utf-8"))
        self.assertEqual(settings["default_permissions"], "bbx_readonly")
        self.assertEqual(settings["cli_auth_credentials_store"], "file")
        self.assertEqual(settings["agents"], {"max_threads": 12, "max_depth": 1})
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
                observer_path = config / "pool-observer.json"
                self.assertEqual(observer_path.stat().st_mode & 0o777, 0o600)
                observer = decode(observer_path.read_bytes())
                self.assertNotEqual(observer["token"], state["token"])
                self.assertEqual({**observer, "token": state["token"]}, state)
                for action in ("stop", "run", "interrupt", "confirm_stopped", "unknown", "Status", "status"):
                    with self.subTest(action=action), runner.transport.connect(config, observer, 2) as client:
                        client.settimeout(2)
                        client.sendall(encode({"action": action, "token": observer["token"]}))
                        with client.makefile("rb") as stream:
                            reply = stream.readline()
                        if action != "status":
                            self.assertEqual(reply, b"")
                            continue
                        public = decode(reply)
                        self.assertEqual(public["active_turns"], 1)
                        self.assertIn("queued_read_turns", public)
                        self.assertFalse({"pool_instance_id", "pid", "codex", "snapshot_root", "config_digest",
                                          "proxy_digest"}.intersection(public))
                        self.assertNotIn("pool_instance_id", public["live_turns"][0])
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


class RunnerRotationTests(LiveRunnerTestBase):
    def test_pool_rotates_on_approval_policy_or_guard_denials_change(self) -> None:
        first = self.runner.run_turn(self.request)
        self.assertTrue(first.ok, first)
        (self.config / "approval_policy.json").write_text('{"deny_roots": []}', encoding="utf-8")
        second = self.runner.run_turn(self.request)
        self.assertTrue(second.ok, second)
        self.assertNotEqual(first.pool_instance_id, second.pool_instance_id)
        denied = str(self.path / "protected")

        def resolve(req):
            policy = sandbox_policy(req)
            return replace(policy, denied_roots=(*policy.denied_roots, denied),
                           filesystem={**policy.filesystem, denied: "none"})

        self.runner.sandbox_resolver = resolve
        self.runner.seatbelt_denied_paths = lambda _: frozenset({denied})
        third = self.runner.run_turn(replace(self.request, session_id=second.session_id))
        self.assertTrue(third.ok, third)
        self.assertNotEqual(second.pool_instance_id, third.pool_instance_id)
        settings = tomllib.loads((self.config / "codex-home/config.toml").read_text())
        self.assertEqual(settings["permissions"]["bbx_readonly"]["filesystem"][denied], "none")
        config = self.log("thread/resume")[0]["config"]
        self.assertEqual(config["permissions"][config["default_permissions"]]["filesystem"][denied], "none")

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

    def test_pool_rotates_when_native_config_digest_changes(self) -> None:
        first = self.runner.run_turn(replace(self.request, prompt="Before config change"))
        self.assertTrue(first.ok, first)
        first_start_count = len(self.log("start"))
        codex_cfg = Path(os.environ["CODEX_HOME"]) / "config.toml"
        original = codex_cfg.read_text(encoding="utf-8")
        codex_cfg.write_text(original.replace('model = "native-default-model"', 'model = "rotated-model"'), encoding="utf-8")
        second = self.runner.run_turn(replace(self.request, prompt="After config change"))
        self.assertTrue(second.ok, second)
        self.assertEqual(second.metrics.get("model"), resolve_role_turn_policy("exec").model or "rotated-model")
        self.assertEqual(len(self.log("start")), first_start_count + 1)

    def test_worker_effort_default_and_cap(self) -> None:
        worker = resolve_role_turn_policy("worker")
        native = next(level for level in VALID_REASONING_EFFORTS if level != worker.effort)

        codex_cfg = Path(os.environ["CODEX_HOME"]) / "config.toml"
        codex_cfg.write_text(
            codex_cfg.read_text(encoding="utf-8").replace(
                f'model_reasoning_effort = "{self.native_effort}"', f'model_reasoning_effort = "{native}"'
            ),
            encoding="utf-8",
        )
        worker_req = replace(self.request, role="worker", prompt="Default worker effort")
        result = self.runner.run_turn(worker_req)
        self.assertTrue(result.ok, result)
        self.assertEqual(result.metrics["effort"], worker.effort)
        self.assertEqual(self.log("thread/start")[-1]["config"]["model_reasoning_effort"], worker.effort)
        self.assertEqual(self.log("turn/start")[-1]["effort"], worker.effort)
        self.assertEqual(self.log("thread/start")[-1].get("model"), worker.model)
        for bad in set(VALID_REASONING_EFFORTS) - set(worker.allowed_efforts):
            with self.subTest(bad=bad):
                rejected = self.runner.run_turn(replace(worker_req, effort=bad))
                self.assertEqual((rejected.ok, rejected.exit_code, rejected.phase, rejected.reason),
                                 (False, 64, "preflight", "invalid_codex_request"))


if __name__ == "__main__":
    unittest.main()
