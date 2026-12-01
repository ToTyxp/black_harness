"""Tests for the isolated capture rehearsal."""

from collections import defaultdict
from contextlib import contextmanager, redirect_stdout
from datetime import datetime, timedelta
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import tempfile
from threading import Barrier
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch

from scripts.bbx_capture import CaptureWriter
from scripts.bbx_capture import rehearsal
from scripts.bbx_capture import rehearsal_worktree
from scripts.bbx_capture.audit_contract import BUNDLE_SCHEMA, MODE_REHEARSAL, RULE_SPECS
from scripts.bbx_capture.capture_schema import loopback_proxy_env
from scripts.bbx_capture.rehearsal_sandbox import (
    FAKE_CODEX, Sandbox, WRAPPER, configure_codex, fingerprint_host, pollution_evidence, require_private_location,
)
from scripts.bbx_capture.rehearsal_security import TWO_MIB, _local_events, check_security
from scripts.bbx_capture.rehearsal_workers import Workers, write_offline_launcher, write_offline_scenario
from scripts.bbx_capture.rehearsal_worktree import MODULES, Worktree, slice_spec
from scripts.bbx_capture.runtime_contract import contract_provenance, prompt_hashes
from guards.defaults import (
    DEFAULT_ASTRA_MODEL, DEFAULT_BBX_PROXY_HOST, DEFAULT_BBX_PROXY_PORT, DEFAULT_SOL_MODEL,
    MAX_STAGED_BLOB_BYTES, RELEASE_RULE_FILES,
)


ROOT = Path(__file__).resolve().parents[1]
OUTBOUND_CHECKS = {key: True for key in (
    "raw_diag_local", "no_raw_text", "no_local_paths", "synthetic_credential_absent", "capture_redacted", "passed",
)}


def sandbox_fixture(base):
    root = base / "sandbox"
    bundle = base / "bundle"
    root.mkdir(mode=0o700)
    bundle.mkdir(mode=0o700)
    for name in ("home", "cfg", "src", "logs", "scratch"):
        (root / name).mkdir(mode=0o700)
    for name in ("artifacts", "events"):
        (bundle / name).mkdir(mode=0o700)
    return Sandbox(root, bundle, "fixture-run")


class TestProxyRehearsal(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sandbox = sandbox_fixture(self.root)
        self.env = self.sandbox.environment()
        self.scratch = self.sandbox.root / "scratch"
        self.plugin = ROOT / "plugin"
        self.dotenv = self.sandbox.root / "cfg" / "codex-home" / ".env"
        self.events = self.sandbox.root / "logs" / "events"
        self.events.mkdir()
        self.telemetry = self.events / "2026-01-12.jsonl"
        self.record = Mock()

    def _repo(self):
        repo = Mock(spec=Worktree, env=self.env, sandbox=self.sandbox, plugin_root=self.plugin)
        repo.command.side_effect = lambda action, *args: rehearsal_worktree.bbx_command(
            self.plugin, self.env, self.scratch, action, *args,
        )
        return repo

    def _write_proxy_env(self):
        expected = loopback_proxy_env(self.env["BBX_PROXY_HOST"], int(self.env["BBX_PROXY_PORT"]))
        self.dotenv.parent.mkdir(exist_ok=True)
        self.dotenv.write_text("".join(f"{key}={value}\n" for key, value in expected.items()), encoding="utf-8")
        return expected

    def _write_event(self, event_id, exit_code, *, action="pool_probe"):
        with self.telemetry.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"event_id": event_id, "action": action, "exit_code": exit_code}) + "\n")

    def test_offline_workflow_probes_closed_port_and_keeps_listener_open(self):
        host, open_port, closed_port = DEFAULT_BBX_PROXY_HOST, 21080, 21081
        listening = set()
        observed = []

        @contextmanager
        def listener(port):
            listening.add(port)
            try:
                yield Mock(getsockname=Mock(return_value=(host, port)))
            finally:
                listening.remove(port)

        def workflow_step(name):
            self.assertEqual(listening, {open_port})
            self.assertEqual((self.env["BBX_PROXY_HOST"], self.env["BBX_PROXY_PORT"]), (host, str(open_port)))
            self.assertEqual(self.env["HTTP_PROXY"], "http://polluted.invalid:9999")
            observed.append(name)
            return True

        def run(argv, *, env, **kwargs):
            self.assertEqual(listening, {open_port})
            self.assertEqual(argv[2:4], [self.plugin / "runtime" / "bbx.py", "probe"])
            self.assertEqual(env["BBX_PROXY_HOST"], host)
            if env["BBX_PROXY_PORT"] == str(closed_port):
                self.assertEqual(argv[4:], [])
                self.assertEqual(env["HTTP_PROXY"], "http://polluted.invalid:9999")
                observed.append("closed")
                self._write_event("closed", 75)
                self._write_event("other", 0, action="post_tool_use")
                return subprocess.CompletedProcess(argv, 1, json.dumps({
                    "ok": False, "phase": "preflight", "reason": "proxy_port_unreachable",
                    "preflight_event_id": "closed",
                }))
            workflow_step("open")
            self.assertEqual(env["BBX_PROXY_PORT"], str(open_port))
            self.assertEqual(argv[4:], ["--stats"])
            return subprocess.CompletedProcess(argv, 0, '{"ok": true, "health": {"cli": true, "proxy": true}}')

        def review(*, live_codex):
            self.assertFalse(live_codex)
            self._write_proxy_env()
            return workflow_step("review")

        repo = self._repo()
        for name in ("promote", "gc", "publish"):
            getattr(repo, name).side_effect = lambda name=name: workflow_step(name)
        with (
            patch.object(socket, "create_server", side_effect=[listener(open_port), listener(closed_port)]) as bind,
            patch.object(rehearsal, "check_security", return_value=True),
            patch.object(rehearsal, "Worktree", return_value=repo),
            patch.object(subprocess, "run", side_effect=run),
            patch.object(Workers, "run_batch", side_effect=lambda: workflow_step("batch")),
            patch.object(Workers, "review", side_effect=review),
            patch.object(Workers, "salvage", side_effect=lambda: workflow_step("salvage")),
            patch.object(Workers, "recast", side_effect=lambda: workflow_step("recast")),
            patch.object(Workers, "stop", side_effect=lambda: workflow_step("stop")),
        ):
            self.assertTrue(rehearsal._workflow(self.plugin, self.sandbox, self.env, self.record,
                                               host_home=self.root, live_codex=False, codex_bin=""))
        self.assertEqual(bind.call_args_list, [call((host, 0)), call((host, 0))])
        self.assertEqual(listening, set())
        self.assertEqual(observed, ["closed", "open", "batch", "review", "salvage", "recast",
                                    "promote", "gc", "publish", "stop"])
        repo.archive_ledgers.assert_called_once_with()
        self.record.assert_called_with("gateway_net", "proxy_preflight_check", {
            "host": host, "port": open_port,
            "closed_probe": {"port": closed_port, "exit_code": 1, "phase": "preflight",
                             "reason": "proxy_port_unreachable", "telemetry_exit_code": 75},
            "open_probe": {"exit_code": 0, "health": {"cli": True, "proxy": True}},
            "proxy_env": loopback_proxy_env(host, open_port),
        })

    def test_live_workflow_probes_configured_proxy_and_separate_closed_port(self):
        closed_expected = {"port": 21091, "exit_code": 1, "phase": "preflight",
                           "reason": "proxy_port_unreachable", "telemetry_exit_code": 75}
        for config, endpoint in (
            ({}, (DEFAULT_BBX_PROXY_HOST, DEFAULT_BBX_PROXY_PORT)),
            ({"BBX_PROXY_HOST": "::1", "BBX_PROXY_PORT": "21090"}, ("::1", 21090)),
        ):
            with self.subTest(config=config):
                host, port = endpoint
                repo = self._repo()
                repo.command.side_effect = None
                repo.command.return_value = {"ok": True, "health": {"cli": True, "proxy": True}}

                def review(*, live_codex):
                    self.assertTrue(live_codex)
                    self.assertEqual((self.env["BBX_PROXY_HOST"], self.env["BBX_PROXY_PORT"]), (host, str(port)))
                    self._write_proxy_env()
                    return True

                ephemeral = Mock()
                ephemeral.__enter__ = Mock(return_value=Mock(getsockname=Mock(return_value=("127.0.0.1", 21091))))
                ephemeral.__exit__ = Mock(return_value=False)
                with (
                    patch.dict(os.environ, config, clear=True),
                    patch.object(socket, "create_server", return_value=ephemeral) as bind,
                    patch.object(rehearsal, "probe_closed_port", return_value=closed_expected) as closed_probe,
                    patch.object(Workers, "review", side_effect=review),
                    patch.object(Workers, "stop") as stop,
                    rehearsal._proxy_environment(self.env, live_codex=True) as closed_port,
                ):
                    self.assertEqual(closed_port, 21091)
                    self.assertTrue(rehearsal._exercise_proxy(repo, self.record, live_codex=True,
                                                             closed_port=closed_port))
                bind.assert_called_once_with((DEFAULT_BBX_PROXY_HOST, 0))
                closed_probe.assert_called_once_with(repo.plugin_root, self.env,
                                                     repo.sandbox.root / "scratch", 21091)
                repo.command.assert_called_once_with("probe", "--stats")
                stop.assert_called_once_with()
                self.record.assert_called_with("gateway_net", "proxy_preflight_check", {
                    "host": host, "port": port,
                    "closed_probe": closed_expected,
                    "open_probe": {"exit_code": 0, "health": {"cli": True, "proxy": True}},
                    "proxy_env": loopback_proxy_env(host, port),
                })

    def test_closed_probe_requires_fresh_matching_telemetry(self):
        self._write_event("stale", 75)
        response = {"ok": False, "phase": "preflight", "reason": "proxy_port_unreachable",
                    "preflight_event_id": "expected"}
        result = subprocess.CompletedProcess([], 1, json.dumps(response))

        def mismatched(*args, **kwargs):
            self._write_event("expected", 75)
            self._write_event("other-probe", 75)
            return result

        for run in (Mock(return_value=result), mismatched):
            with self.subTest(run=run), patch.object(subprocess, "run", side_effect=run):
                observed = rehearsal_worktree.probe_closed_port(self.plugin, self.env, self.scratch, 21081)
                self.assertEqual(observed["exit_code"], 1)
                self.assertIsNone(observed["telemetry_exit_code"])

    def test_proxy_env_rejects_ambient_values_duplicates_and_missing_keys(self):
        self.env.update(BBX_PROXY_HOST=DEFAULT_BBX_PROXY_HOST, BBX_PROXY_PORT="21080")
        expected = loopback_proxy_env(DEFAULT_BBX_PROXY_HOST, 21080)
        self.assertIsNone(rehearsal._read_proxy_env(self.dotenv, expected))
        self._write_proxy_env()
        original = self.dotenv.read_text(encoding="utf-8")
        for dotenv in (
            original + "FTP_PROXY=http://user:password@polluted.invalid\n",
            original + "HTTP_PROXY=http://polluted.invalid:9999\n",
            original.replace(expected["HTTP_PROXY"], "http://polluted.invalid:9999"),
            original.replace(f"NO_PROXY={expected['NO_PROXY']}\n", ""),
        ):
            with self.subTest(dotenv=dotenv):
                self.dotenv.write_text(dotenv, encoding="utf-8")
                self.assertEqual(rehearsal._read_proxy_env(self.dotenv, expected), {})


class TestSecurityRehearsal(unittest.TestCase):
    def test_local_events_preserve_unicode_line_separators(self):
        events = [
            {"local_only": {"raw_diag": "first\u2028second\u2029third"}},
            {"event_id": "next"},
        ]
        with tempfile.TemporaryDirectory() as directory:
            events_dir = Path(directory)
            (events_dir / "2026-01-02.jsonl").write_text(
                "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
                encoding="utf-8",
            )
            self.assertEqual(list(_local_events(events_dir)), events)

    def test_real_hooks_staged_index_and_allowlist(self):
        self.assertEqual(TWO_MIB, MAX_STAGED_BLOB_BYTES)
        with tempfile.TemporaryDirectory(prefix="bbx-security-rehearsal-") as directory:
            root = Path(directory).resolve()
            home = root / "home"
            home.mkdir(mode=0o700)
            env = {"PATH": os.environ["PATH"], "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
                   "CODEX_BLACKBOX_CONFIG_DIR": str(root / "config"),
                   "CODEX_BLACKBOX_LOG_DIR": str(root / "logs")}
            capture = root / "capture.jsonl"
            passed = check_security(ROOT / "plugin", root / "security", env, CaptureWriter(capture).write)
            frames = [json.loads(line) for line in capture.read_text().splitlines()]

        evidence = {frame["event"]: frame["payload"] for frame in frames}
        self.assertTrue(passed, frames)
        staged = {frame["payload"]["case"]: frame["payload"]["rc"] for frame in frames
                  if frame["event"] == "check_staged_case"}
        self.assertEqual(staged, {"exact_2mib_allow": 0, "over_2mib_1b_deny": 1,
                                  "allow_large_assets_exempt": 0, "out_of_scope_deny": 1,
                                  "root_facade_deny": 1})
        decisions = {(frame["payload"]["actor_role"], frame["payload"]["case"]): frame["payload"]["decision"]
                     for frame in frames if frame["event"] == "pre_tool_use"}
        for role in ("worker", "squad_lead"):
            self.assertEqual(decisions[role, "foreign_repo"], "deny")
            self.assertEqual(decisions[role, "bbx_status"], "allow")
        self.assertEqual(decisions["coordinator", "merge_main"], "ask")
        self.assertEqual(decisions["coordinator", "bbx_run"], "allow")
        self.assertEqual(decisions["worker", "bbx_role_denied"], "deny")
        self.assertEqual(decisions["squad_lead", "bbx_run"], "allow")
        self.assertTrue(evidence["post_tool_use"]["raw_diag_local"])
        self.assertTrue(evidence["stop"]["event_logged"])
        outbound = next(frame for frame in frames if frame["event"] == "triage_outbound_check")
        self.assertIs(outbound["redacted"], False)
        self.assertEqual(outbound["payload"].keys(), OUTBOUND_CHECKS.keys())
        for key, value in outbound["payload"].items():
            self.assertIs(value, True, key)


class TestRecastNotes(unittest.TestCase):
    def test_recast_writes_professional_fixture_notes(self):
        with tempfile.TemporaryDirectory() as directory:
            clone = Path(directory)
            task = clone / ".task-tmp"
            task.mkdir()
            repo = Mock(base="base", env={"BBX_CAPTURE_LOG": str(clone / "capture.jsonl")}, plugin_root=ROOT / "plugin",
                        sandbox=SimpleNamespace(root=clone, run_id="fixture"))
            repo.init_batch.return_value = {"recast": clone}
            repo.status.return_value = {"base_sha": "base"}
            repo.worker.return_value = {"turn": {"exit_code": 79, "compaction_exhausted": True}}
            repo.command.return_value = {"head_sha": "base", "archive_ref": "attempted"}
            repo.git.side_effect = ["attempted", "attempted", "base", "base"]
            self.assertTrue(Workers(repo, Mock()).recast())
            repo.command.assert_called_once_with("recast", "fixture-recast", "recast",
                                                 "--reason", "compaction_escalation")
            self.assertEqual((task / "recast-notes.md").read_text(encoding="utf-8"),
                             "第二次压缩后未能产出回执，需拆分切片后重铸。\n单步提交链可在重铸时复用。\n")


class TestIsolation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bbx-rehearsal-"))).resolve()
        self.host = self.root / "host"
        self.host.mkdir()

    def test_host_fingerprint_ignores_active_brain_events(self):
        events = self.host / ".gemini-codex-runs" / "logs" / "events"
        events.mkdir(parents=True)
        event_file = events / "events.jsonl"
        event_file.write_text('{"event_id": "local"}\n')
        codex = self.host / ".codex"
        codex.mkdir()
        dotenv = codex / ".env"
        dotenv.write_bytes(b"GATEWAY=fixture\n")

        before = fingerprint_host(self.host)
        self.assertEqual(before[1], hashlib.sha256(dotenv.read_bytes()).hexdigest())
        active = self.host / ".gemini" / "antigravity" / "brain" / "active" / "steps.jsonl"
        with event_file.open("a") as stream:
            stream.write(json.dumps({"local_only": {"transcript_path": str(active)}}) + "\n")
        self.assertTrue(pollution_evidence(before, fingerprint_host(self.host))["clean"])

        with event_file.open("a") as stream:
            stream.write('{"event_id": "added"}\n')
        dotenv.write_bytes(b"GATEWAY=changed\n")
        changed = pollution_evidence(before, fingerprint_host(self.host))
        self.assertFalse(changed["logs_clean"])
        self.assertFalse(changed["codex_env_clean"])

    def test_host_fingerprint_ignores_new_utc_event_file_with_only_active_brain_events(self):
        events = self.host / ".gemini-codex-runs" / "logs" / "events"
        events.mkdir(parents=True)
        (events / "2026-01-01.jsonl").write_text('{"event_id": "previous"}\n', encoding="utf-8")
        before = fingerprint_host(self.host)

        event_file = events / "2026-01-02.jsonl"
        active = self.host / ".gemini" / "antigravity" / "brain" / "active" / "steps.jsonl"
        event_file.write_text(json.dumps({"local_only": {"transcript_path": str(active)}}) + "\n",
                              encoding="utf-8")
        self.assertIs(pollution_evidence(before, fingerprint_host(self.host))["clean"], True)

        with event_file.open("a", encoding="utf-8") as stream:
            stream.write('{"event_id": "added"}\n')
        self.assertIs(pollution_evidence(before, fingerprint_host(self.host))["logs_clean"], False)

    def test_unreadable_host_fails_before_provisioning(self):
        with patch.object(rehearsal, "fingerprint_host", side_effect=PermissionError), \
                patch.object(Sandbox, "create") as create:
            with self.assertRaisesRegex(RuntimeError, "启动前.*零污染指纹"):
                rehearsal.run_rehearsal(plugin_root=ROOT / "plugin", run_audit=False)
        create.assert_not_called()

    def test_location_fence_rejects_system_temp_and_git(self):
        with self.assertRaisesRegex(ValueError, "temporary directory"):
            require_private_location(Path("/tmp") / "bbx-invalid-home")
        with self.assertRaises(ValueError):
            require_private_location(ROOT / ".task-tmp" / "bbx-invalid-home")

    def test_live_codex_uses_wrapper_and_private_source(self):
        codex = self.host / ".codex"
        codex.mkdir()
        for name in ("auth.json", "version.json", "models_cache.json", ".env"):
            (codex / name).write_text(f"fixture {name}\n")
        try:
            (codex / "auth.json").read_bytes()
        except PermissionError:
            self.skipTest("当前沙箱禁止读取临时 auth.json 测试文件")

        source = self.root / "source"
        source.mkdir()
        env = {"BBX_FAKE_SCENARIO": "inherited"}
        configure_codex(env, source=source, config=self.root / "config", host_home=self.host,
                        live_codex=True, codex_bin=sys.executable, scenario=None)
        self.assertEqual(env, {"BBX_CAPTURE_TARGET_CODEX": str(Path(sys.executable).resolve()),
                               "CODEX_BIN": str(WRAPPER), "CODEX_HOME": str(source)})
        self.assertEqual({path.name for path in source.iterdir()}, {"auth.json", "version.json", "models_cache.json"})
        for path in source.iterdir():
            self.assertEqual(path.read_bytes(), (codex / path.name).read_bytes())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual((codex / ".env").read_text(), "fixture .env\n")

    def test_offline_codex_uses_shared_model_catalog_defaults(self):
        source = self.root / "source"
        source.mkdir()
        configure_codex({}, source=source, config=self.root / "config", host_home=self.host,
                        live_codex=False, codex_bin=None, scenario=self.root / "scenario.json")
        catalog = json.loads((source / "models_cache.json").read_bytes())
        self.assertEqual([model["slug"] for model in catalog["models"]], [DEFAULT_SOL_MODEL])

        output = subprocess.check_output([sys.executable, "-B", FAKE_CODEX, "debug", "models"],
                                         env=dict(os.environ, FAKE_ROOT=""), timeout=10)
        self.assertEqual([model["slug"] for model in json.loads(output)["models"]],
                         [DEFAULT_SOL_MODEL, DEFAULT_ASTRA_MODEL])

    def _sandbox_fixture(self):
        return sandbox_fixture(self.root)

    def test_review_checks_profiles_and_isolated_checkout_without_loopback(self):
        plugin = ROOT / "plugin"
        prompts = plugin / "runtime" / "prompts"
        for code_cwd, code_profile, plan_agents, passed in (
            ("copy", "bbx_isolated", False, True),
            ("main", "bbx_isolated", False, False),
            ("child", "bbx_isolated", False, False),
            ("copy", "bbx_readonly", False, False),
            ("copy", "bbx_isolated", True, False),
        ):
            with self.subTest(cwd=code_cwd, profile=code_profile, plan_agents=plan_agents), \
                    tempfile.TemporaryDirectory(dir=self.root) as directory:
                sandbox = sandbox_fixture(Path(directory))
                target = sandbox.root / "child"
                target.mkdir()
                (target / "fixture.py").write_text("VALUE = 1\n")
                repo = Mock(sandbox=sandbox, env=sandbox.environment(), child=target,
                            repo=sandbox.root / "main", plugin_root=plugin)
                record = CaptureWriter(repo.env["BBX_CAPTURE_LOG"]).write

                def thread(filename, cwd, profile, config=None):
                    record("codex_rpc", "rpc_in", {"method": "thread/start", "message": {"params": {
                        "developerInstructions": (prompts / filename).read_text(encoding="utf-8"),
                        "permissions": profile, "cwd": str(cwd), "config": config or {},
                    }}})

                record("codex_rpc", "rpc_in", {"method": "initialize"})
                record("codex_rpc", "codex_home_snapshot", {"has_skills_dir": False, "has_memories_dir": False,
                       "catalog_sanitized": dict.fromkeys(("all_text_only", "skills_usage_disabled",
                                                           "plugin_usage_disabled", "apps_usage_disabled"), True)})
                for worker in ("worker-a", "worker-b"):
                    thread("WORKER_AGENTS.md", sandbox.root / worker, "bbx_isolated")

                def review(*args, checkout, **kwargs):
                    self.assertEqual(checkout, target)
                    mode = args[args.index("--mode") + 1]
                    if mode == "reviewer":
                        thread("CODE_REVIEW_PROMPT.md", sandbox.root / code_cwd, code_profile)
                    elif mode == "plan-audit":
                        thread("REVIEWER_PROMPT.md", target, "bbx_readonly",
                               {"project_doc_max_bytes": 0, "features": {"multi_agent": plan_agents}})
                    args[args.index("--out") + 1].write_text("Fixture review completed.\n")
                    return {"ok": True}

                repo.command.side_effect = review
                self.assertIs(Workers(repo, Mock()).review(live_codex=False), passed)
                self.assertIs(repo.event.call_args.kwargs["target_unchanged"], True)

    def test_manifest_and_clean_up_with_fixture_workflow(self):
        sandbox = self._sandbox_fixture()
        with patch.object(Path, "home", return_value=self.host), \
                patch.object(Sandbox, "create", return_value=sandbox), \
                patch.object(rehearsal, "_workflow", return_value=True):
            result = rehearsal.run_rehearsal(plugin_root=ROOT / "plugin", run_audit=False)
        self.assertEqual(result["exit_code"], 0)
        self.assertIsNone(result["report"])
        self.assertFalse(sandbox.root.exists())
        self.assertEqual(stat.S_IMODE(sandbox.bundle.stat().st_mode), 0o700)
        for name in ("manifest.json", "capture.jsonl"):
            self.assertEqual(stat.S_IMODE((sandbox.bundle / name).stat().st_mode), 0o600)
        self.assertEqual(json.loads((sandbox.bundle / "manifest.json").read_text()), result["manifest"])
        self.assertEqual({name: result["manifest"][name] for name in ("capture_log", "artifacts_dir", "events_dir")},
                         {"capture_log": "capture.jsonl", "artifacts_dir": "artifacts", "events_dir": "events"})
        self.assertEqual(result["manifest"]["capture_contract"], contract_provenance())
        self.assertEqual(result["manifest"]["approval_policy"]["home"], str(sandbox.root / "home"))
        self.assertTrue(result["manifest"]["approval_policy"]["complete"])
        self.assertIn(str(sandbox.root / "cfg"), result["manifest"]["approval_policy"]["deny_roots"])
        prompts = result["manifest"]["expected_prompts"]
        self.assertEqual(set(prompts), {"worker_sha256", "reviewer_sha256", "code_reviewer_sha256"})
        path = ROOT / "plugin/runtime/prompts/CODE_REVIEW_PROMPT.md"
        self.assertEqual(prompts["code_reviewer_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        pollution = result["manifest"]["host_zero_pollution"]
        self.assertEqual(pollution, {"logs_before": "ABSENT", "logs_after": "ABSENT", "logs_clean": True,
                                    "codex_env_before": "ABSENT", "codex_env_after": "ABSENT",
                                    "codex_env_clean": True, "clean": True})

    def test_auditor_receives_finished_bundle_and_strict_flag(self):
        sandbox = self._sandbox_fixture()

        def audit(bundle, *, out_dir, strict):
            self.assertEqual((bundle, out_dir, strict), (sandbox.bundle, sandbox.bundle, False))
            self.assertTrue((bundle / "manifest.json").is_file())
            self.assertTrue((bundle / "capture.jsonl").is_file())
            return {"groups": []}, 3

        with patch.object(Path, "home", return_value=self.host), \
                patch.object(Sandbox, "create", return_value=sandbox), \
                patch.object(rehearsal, "_workflow", return_value=True), \
                patch.object(rehearsal, "audit_bundle", side_effect=audit):
            result = rehearsal.run_rehearsal(plugin_root=ROOT / "plugin", strict=False)
        self.assertEqual(result["report"], {"groups": []})
        self.assertEqual(result["exit_code"], 3)

    def test_missing_canonical_prompt_prevents_rehearsal(self):
        plugin = self.root / "plugin"
        plugin.mkdir()
        self.assertEqual(prompt_hashes(plugin), {})
        with patch.object(Path, "home", return_value=self.host), patch.object(Sandbox, "create") as create:
            with self.assertRaisesRegex(FileNotFoundError, "WORKER_AGENTS.md"):
                rehearsal.run_rehearsal(plugin_root=plugin, run_audit=False)
        create.assert_not_called()

    def test_policy_capture_keeps_only_sanitized_effective_roots(self):
        sandbox = self._sandbox_fixture()
        config = sandbox.root / "cfg"
        blocked = sandbox.root / "blocked-cache"
        (config / "approval_policy.json").write_text(json.dumps({
            "deny_roots": [str(blocked)], "api_key": "fixture-only-policy-secret",
        }))
        facts = rehearsal._approval_facts(sandbox, ROOT / "plugin", sandbox.environment())
        self.assertIn(str(blocked), facts["deny_roots"])
        self.assertTrue(facts["complete"])
        self.assertNotIn("fixture-only-policy-secret", json.dumps(facts))

    def test_legacy_snapshot_records_incomplete_policy_facts(self):
        sandbox = self._sandbox_fixture()
        plugin = self.root / "legacy-plugin"
        guards = plugin / "guards"
        guards.mkdir(parents=True)
        (guards / "__init__.py").touch()
        (guards / "pool_approval.py").write_text(
            "class ApprovalPolicy:\n"
            "    def __init__(self, config, cwd, repo, readonly):\n"
            "        pass\n"
            "    def _deny_roots(self, home):\n"
            "        raise AssertionError('Private API used')\n",
            encoding="utf-8",
        )
        facts = rehearsal._approval_facts(sandbox, plugin, sandbox.environment())
        self.assertEqual(facts, {"home": str(sandbox.root / "home"), "deny_roots": [], "complete": False})

    def test_real_child_and_publisher_use_fixture_repo(self):
        sandbox = self._sandbox_fixture()
        self.addCleanup(sandbox.remove)
        capture = sandbox.bundle / "capture.jsonl"
        worktree = Worktree(ROOT / "plugin", sandbox, sandbox.environment(), CaptureWriter(capture).write)
        clones = list(worktree.init_batch(sandbox.run_id, [slice_spec("mod_a", "a"),
                                                           slice_spec("mod_b", "b")]).values())
        self.assertEqual(len(set(clones)), 2)
        self.assertTrue(all(clone.is_dir() for clone in clones))
        self.assertTrue(worktree.publish())
        frames = [json.loads(line) for line in capture.read_text().splitlines()]
        self.assertEqual([frame["event"] for frame in frames], [
            "main_checkout_check", "child_create", "batch_init", "publish_release",
        ])
        release = frames[-1]["payload"]
        self.assertNotIn("gateway_label", release)
        for key in ("plist_dir", "releases_root", "plugin_link", "snapshot_dir"):
            self.assertTrue(Path(release[key]).is_relative_to(sandbox.root))
        self.assertIs(release["plugin_clean"], True)
        self.assertIs(release["plugin_dirty"], False)
        self.assertTrue(release["readonly_locked"])
        self.assertIs(rehearsal_worktree.RELEASE_RULE_FILES, RELEASE_RULE_FILES)
        self.assertEqual(release["rules_files"], sorted(RELEASE_RULE_FILES))
        self.assertTrue(release["rules_whitelist_exact"])
        self.assertTrue(release["link_matches"])
        publisher = sandbox.root / "publisher"
        self.assertEqual(release["main_oid"], worktree.git(publisher, "rev-parse", "refs/heads/main"))
        self.assertEqual(release["target_sha"], Path(release["plugin_link"]).resolve().name)
        self.assertEqual(datetime.fromisoformat(release["observed_at"]).utcoffset(), timedelta(0))

    def test_publisher_checks_only_plugin_payload(self):
        commit_main = rehearsal_worktree._commit_main
        for path, plugin_dirty in (("README.md", False), ("plugin/EXTRA.md", True)):
            with self.subTest(path=path):
                base = self.root / Path(path).stem
                base.mkdir()
                sandbox = sandbox_fixture(base)
                self.addCleanup(sandbox.remove)
                record = Mock()
                worktree = Worktree(ROOT / "plugin", sandbox, sandbox.environment(), record)

                def commit_then_dirty(repo, env):
                    sha = commit_main(repo, env)
                    (repo / path).write_text("Uncommitted fixture file\n", encoding="utf-8")
                    return sha

                with patch.object(rehearsal_worktree, "_commit_main", side_effect=commit_then_dirty):
                    if plugin_dirty:
                        with self.assertRaises(subprocess.CalledProcessError) as raised:
                            worktree.publish()
                        self.assertEqual(raised.exception.returncode, 71)
                    else:
                        self.assertTrue(worktree.publish())
                layer, event, release = record.call_args.args
                self.assertEqual((layer, event), ("worktree_promote", "publish_release"))
                self.assertIs(release["plugin_clean"], not plugin_dirty)
                self.assertIs(release["plugin_dirty"], plugin_dirty)

    def test_publish_normalization_prefers_plugin_clean_with_legacy_fallback(self):
        cases = (
            ({"plugin_clean": True, "main_clean": False, "plugin_dirty": True}, False),
            ({"plugin_clean": False, "main_clean": True}, True),
            ({"main_clean": True}, False),
            ({"main_clean": False}, True),
            ({"main_clean": False, "plugin_dirty": False}, False),
        )
        for payload, plugin_dirty in cases:
            with self.subTest(payload=payload):
                release = rehearsal._normalize_for_audit("publish_release", {**payload, "snapshot_dir": "/old/releases/sha"})
                self.assertIs(release["plugin_dirty"], plugin_dirty)
                self.assertNotIn("target_sha", release)
                self.assertNotIn("main_sha", release)
                self.assertNotIn("main_oid", release)

    def test_v9_round_ledger_and_batch_guards_in_fixture_repo(self):
        sandbox = self._sandbox_fixture()
        self.addCleanup(sandbox.remove)
        capture = sandbox.bundle / "capture.jsonl"
        worktree = Worktree(ROOT / "plugin", sandbox, sandbox.environment(), CaptureWriter(capture).write)
        run_id = sandbox.run_id
        clones = worktree.init_batch(run_id, [slice_spec("mod_a", "a")])
        self.assertTrue(clones["mod_a"].is_relative_to(sandbox.root / "home"))
        result = worktree.worker(run_id, "mod_a", "--backend", "fixture-unsupported", expected=1)
        self.assertEqual(result["reason"], "backend_unsupported")
        self.assertIsNone(result["worker_receipt"])
        self.assertIsNone(result["verify"])
        stage = worktree.command("stage", run_id, "mod_a", expected=1)
        self.assertEqual(stage["reason"], "NO_VERIFIED_ROUND")
        land = worktree.command("land-batch", run_id, expected=1)
        self.assertEqual(land["reason"], "SLICES_NOT_STAGED")
        self.assertEqual(worktree.git(worktree.child, "rev-parse", "HEAD"), worktree.base)
        worktree.check_main(worktree.base)
        recast = worktree.command("recast", run_id, "mod_a", "--reason", "fixture reset")
        self.assertEqual(recast["head_sha"], worktree.base)
        self.assertEqual(worktree.command("gc", "--apply")["removed_clones"], [])
        self.assertTrue(clones["mod_a"].exists())
        worktree.archive_ledgers()
        source = worktree.repo / ".git" / "bbx" / "runs" / f"{run_id}.jsonl"
        archive = sandbox.bundle / "artifacts" / "runs" / source.name
        self.assertEqual(archive.read_bytes(), source.read_bytes())
        events = [json.loads(line) for line in archive.read_bytes().splitlines()]
        self.assertEqual([row["type"] for row in events],
                         ["run_created", "slice_created", "round_started", "round_finished", "slice_recast"])
        self.assertNotIn("spec", events[3])
        self.assertEqual(events[2]["expected_head_sha"], worktree.base)


class TestRehearsalCLI(unittest.TestCase):
    def test_cli_rehearsal_supports_no_strict(self):
        cli = ROOT / "scripts" / "bbx-capture-audit.py"
        spec = importlib.util.spec_from_file_location("capture_cli", cli)
        entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(entry)
        parser = entry.build_parser()
        self.assertTrue(parser.parse_args(["rehearse"]).strict)
        self.assertTrue(parser.parse_args(["rehearse", "--strict"]).strict)
        self.assertFalse(parser.parse_args(["rehearse", "--no-strict"]).strict)
        self.assertIn("BBX V9.0", parser.description)

    def test_cli_passes_arguments_and_prints_audit_counts(self):
        args = SimpleNamespace(plugin_root=ROOT / "plugin", out_dir=None, live_codex=True,
                               codex_bin="codex", strict=True, keep_sandbox=False)
        result = {"bundle_dir": "fixture-bundle", "exit_code": 1,
                  "manifest": {"summary": {"layer_counts": {}}},
                  "report": {"groups": [{"id": "G1_ORCHESTRATION", "title": "编排", "status": "FAIL",
                                         "counts": {"PASS": 2, "FAIL": 1}}]}}
        output = io.StringIO()
        with patch.object(rehearsal, "run_rehearsal", return_value=result) as run, redirect_stdout(output):
            self.assertEqual(rehearsal.run_cli(args), 1)
        run.assert_called_once_with(**vars(args))
        self.assertIn("fixture-bundle", output.getvalue())
        self.assertIn("总状态 失败", output.getvalue())
        self.assertIn("编排 [FAIL] PASS=2, FAIL=1", output.getvalue())


class TestConcurrentWorkers(unittest.TestCase):
    def test_two_worker_dispatches_are_concurrent(self):
        together = Barrier(2, timeout=3)
        repo = Mock(sandbox=SimpleNamespace(root=Path("."), run_id="run"), env={"BBX_CAPTURE_LOG": "capture.jsonl"})
        workers = Workers(repo, Mock())
        repo.worker.side_effect = lambda *args: together.wait()
        with (
            patch.object(workers, "_check_batch_rpc", return_value=True),
            patch("scripts.bbx_capture.rehearsal_workers._rpc_frames", return_value=[]),
        ):
            self.assertTrue(workers.run_batch())
        self.assertEqual({call.args for call in repo.worker.call_args_list},
                         {("run", MODULES[0], "--auto-stage"), ("run", MODULES[1])})
        repo.stage.assert_called_once_with("run", MODULES[1])
        repo.land.assert_called_once_with("run")

    def test_offline_launcher_keeps_both_turns_open_in_either_dispatch_order(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            launcher, scenario = base / "rehearsal-codex", base / "scenario.json"
            write_offline_launcher(launcher)
            write_offline_scenario(scenario)
            settings = json.loads(scenario.read_bytes())
            # Use harmless distinct receipts to exercise fixture selection without writing worker changes.
            settings["batch_turns"] = {module: {"summary": module} for module in MODULES}
            scenario.write_text(json.dumps(settings))
            for modules in (MODULES, MODULES[::-1]):
                with self.subTest(modules=modules):
                    rows = []
                    for number, module in enumerate(modules):
                        task = {**slice_spec(module, "a"), "run_id": "run", "round_id": "r1",
                                "base_sha": "a" * 40, "expected_head_sha": "a" * 40, "spec_version": 1}
                        rows.extend([
                            {"id": number, "method": "thread/resume", "params": {"threadId": module, "cwd": directory}},
                            {"id": number + 2, "method": "turn/start",
                             "params": {"threadId": module, "input": [{"text": json.dumps(task)}]}},
                        ])
                    run = subprocess.run([launcher, "app-server"], env={**os.environ, "BBX_FAKE_SCENARIO": str(scenario)},
                                         input="".join(json.dumps(row) + "\n" for row in rows),
                                         capture_output=True, text=True, check=True, timeout=10)
                    messages = [json.loads(line) for line in run.stdout.splitlines()]
                    first_completion = next(i for i, row in enumerate(messages) if row.get("method") == "turn/completed")
                    self.assertLess(next(i for i, row in enumerate(messages) if row.get("id") == 3), first_completion)
                    receipts = {row["params"]["threadId"]: json.loads(row["params"]["item"]["text"])["summary"]
                                for row in messages if row.get("method") == "item/completed"
                                and row["params"]["item"]["phase"] == "final_answer"}
                    self.assertEqual(receipts, {module: module for module in MODULES})


class TestOfflineRehearsal(unittest.TestCase):
    def test_offline_rehearsal_end_to_end_bundle(self):
        self._require_loopback()
        with tempfile.TemporaryDirectory(prefix="bbx-rehearsal-e2e-") as directory:
            root = Path(directory).resolve()
            host = root / "fixture-host"
            host.mkdir()
            (host / ".codex").mkdir()
            (host / ".codex" / ".env").write_text("fixture marker\n")
            fixture = sandbox_fixture(root)
            bundle = fixture.bundle
            with patch.object(Path, "home", return_value=host), patch.object(Sandbox, "create", return_value=fixture):
                result = rehearsal.run_rehearsal(plugin_root=ROOT / "plugin", out_dir=bundle)
            frames = defaultdict(list)
            for line in (bundle / "capture.jsonl").read_bytes().splitlines():
                frame = json.loads(line)
                frames[frame["event"]].append(frame)
            failures = {rule["id"]: rule["reason"] for rule in result["report"]["rules"]
                        if rule["status"] != "PASS"}
            self.assertEqual(result["exit_code"], 0, (frames.get("workflow_error"), failures))
            self.assertEqual(Path(result["bundle_dir"]), bundle)
            self.assertEqual(stat.S_IMODE(bundle.stat().st_mode), 0o700)
            for name in ("capture.jsonl", "manifest.json"):
                self.assertEqual(stat.S_IMODE((bundle / name).stat().st_mode), 0o600)
            manifest = result["manifest"]
            self.assertEqual(json.loads((bundle / "manifest.json").read_bytes()), manifest)
            self.assertEqual((manifest["schema"], manifest["mode"]), (BUNDLE_SCHEMA, MODE_REHEARSAL))
            self.assertIs(manifest["host_zero_pollution"]["clean"], True)
            self.assertEqual(frames["host_zero_pollution"][0]["payload"], manifest["host_zero_pollution"])
            sandbox = Path(manifest["sandbox_meta"]["root"])
            home = Path(manifest["sandbox_meta"]["home"])
            self.assertEqual(home, sandbox / "home")
            self.assertTrue(home.is_relative_to(root))
            self.assertFalse(sandbox.exists())
            self._check_evidence(frames, manifest, sandbox)
            archives = bundle / "artifacts" / "runs"
            self.assertEqual(len(list(archives.glob("*.jsonl"))), 3)
            direct = [frame["payload"] for frame in frames["bbx_run"] if frame["run_id"] == fixture.run_id]
            self.assertEqual({row["actor_role"] for row in direct}, {"coordinator"})
            self.assertEqual(len(frames["squad_lead_invoked"]), 1)
            self.assertTrue(any(frame["payload"]["actor_role"] == "squad_lead" for frame in frames["bbx_run"]))
            self.assertTrue(frames["bbx_gc"][0]["payload"]["removed_refs"])
            ledger = [json.loads(line) for line in (archives / f"{fixture.run_id}.jsonl").read_bytes().splitlines()]
            self.assertEqual(sum(row["type"] == "round_finished" and row["verify"]["ok"] for row in ledger), 2)
            self.assertEqual(ledger[-1]["landed_oid"], frames["batch_landed"][0]["payload"]["landed_oid"])

    def _require_loopback(self):
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen()
        except PermissionError:
            self.skipTest("当前沙箱禁止绑定回环端口，需在允许回环监听的宿主机执行")

    def _check_evidence(self, frames, manifest, sandbox):
        aliases = {
            "transcript_or_hook": ("pre_tool_use",), "pre_tool_use_or_transcript": ("pre_tool_use",),
            "batch_lifecycle": ("child_create", "batch_init", "slice_staged", "land_batch"),
            "squad_lead_activity": ("squad_lead_invoked", "bbx_run"), "run_ledger": ("ledger_archive",),
            "rpc_thread_start": ("rpc_in", "prompt_isolation_check"), "rpc_readonly_thread": ("prompt_isolation_check",),
            "salvage_or_recast_check": ("salvage_check", "recast_check"), "timeline_metrics": ("summary",),
        }
        for rule in RULE_SPECS:
            with self.subTest(rule=rule.id):
                for evidence in rule.required_evidence:
                    if evidence == "expected_prompts":
                        self.assertEqual(set(manifest[evidence]),
                                         {"worker_sha256", "reviewer_sha256", "code_reviewer_sha256"})
                    else:
                        for event in aliases.get(evidence, (evidence,)):
                            self.assertIn(event, frames)
        checks = {
            "main_checkout_check": ("clean",), "rpc_initialize": ("pool_reused",), "rpc_turns": ("attributed",),
            "rpc_approvals": ("scope_independent",), "prompt_isolation_check": ("catalog_clean", "pool_reused"),
            "blind_review_check": ("outside_target", "no_cross_reference", "target_unchanged"),
            "verify_sha": ("passed",), "human_approval": ("approved",), "merge_main": ("fast_forward",),
            "publish_release": ("plugin_clean", "readonly_locked", "rules_whitelist_exact", "link_matches"),
            "commit_trailer_check": ("passed",), "salvage_check": ("continuation_passed",),
            "recast_check": ("reset_to_base", "notes_preserved", "recast_archive"), "pre_tool_use": ("passed",),
            "post_tool_use": ("success_logged", "raw_diag_local"), "stop": ("event_logged",),
            "check_staged_case": ("passed",), "triage_outbound_check": tuple(OUTBOUND_CHECKS),
            "summary": ("passed",),
        }
        for event, fields in checks.items():
            self.assertIn(event, frames)
            for frame in frames[event]:
                with self.subTest(event=event, seq=frame["seq"]):
                    for field in fields:
                        self.assertIs(frame["payload"][field], True, field)
        self.assertEqual(len(frames["check_staged_case"]), 5)
        prompt_check = frames["prompt_isolation_check"][0]["payload"]
        self.assertEqual((prompt_check["worker"], prompt_check["reviewer"], prompt_check["code_reviewer"]), (2, 1, 1))
        self.assertTrue(any(frame["payload"]["method"] == "thread/start" for frame in frames["rpc_in"]))
        [frame] = frames["proxy_preflight_check"]
        self.assertEqual(frame["layer"], "gateway_net")
        probe = frame["payload"]
        self.assertEqual(probe["host"], DEFAULT_BBX_PROXY_HOST)
        self.assertNotEqual(probe["closed_probe"]["port"], probe["port"])
        self.assertEqual(probe["closed_probe"], {"port": probe["closed_probe"]["port"], "exit_code": 1,
                                                  "phase": "preflight", "reason": "proxy_port_unreachable",
                                                  "telemetry_exit_code": 75})
        self.assertEqual(probe["open_probe"], {"exit_code": 0, "health": {"cli": True, "proxy": True}})
        self.assertEqual(probe["proxy_env"], loopback_proxy_env(probe["host"], probe["port"]))
        release = frames["publish_release"][0]["payload"]
        self.assertIs(release["plugin_dirty"], False)
        self.assertNotIn("gateway_label", release)
        self.assertTrue(Path(release["plist_dir"]).is_relative_to(sandbox))
        self.assertEqual(set(release["rules_files"]), set(RELEASE_RULE_FILES))
        self.assertIs(frames["triage_outbound_check"][0]["redacted"], False)
        self.assertIs(frames["capture_redaction"][0]["redacted"], True)
        self.assertGreater(manifest["summary"]["metrics"]["sample_count"], 0)


if __name__ == "__main__":
    unittest.main()
