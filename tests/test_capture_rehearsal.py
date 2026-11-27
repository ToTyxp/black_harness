"""Tests for the isolated capture rehearsal."""

from collections import defaultdict
from contextlib import contextmanager, nullcontext, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import ssl
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts.bbx_capture import CaptureWriter
from scripts.bbx_capture import rehearsal
from scripts.bbx_capture import rehearsal_gateway as gateway_module
from scripts.bbx_capture import rehearsal_worktree
from scripts.bbx_capture.audit_contract import BUNDLE_SCHEMA, MODE_REHEARSAL, RULE_SPECS
from scripts.bbx_capture.rehearsal_gateway import _service, observe_eviction, seed_live_proxy_discovery, start_gateway
from scripts.bbx_capture.rehearsal_sandbox import (
    FAKE_CODEX, Sandbox, WRAPPER, configure_codex, fingerprint_host, pollution_evidence, require_private_location,
)
from scripts.bbx_capture.rehearsal_security import TWO_MIB, _local_events, check_security
from scripts.bbx_capture.rehearsal_workers import Workers
from scripts.bbx_capture.rehearsal_worktree import Worktree, slice_spec
from guards import defaults
from guards.defaults import DEFAULT_ASTRA_MODEL, DEFAULT_SOL_MODEL, MAX_STAGED_BLOB_BYTES, RELEASE_RULE_FILES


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


class TestEvictionObservation(unittest.TestCase):
    def test_timeout_does_not_count_as_eviction(self):
        reader, writer = socket.socketpair()
        with reader, writer:
            reader.settimeout(0.01)
            self.assertEqual(observe_eviction(reader), {"observation": "timeout", "evicted": False})
            writer.sendall(b"x")
            self.assertEqual(observe_eviction(reader), {"observation": "data", "evicted": False})
            writer.shutdown(socket.SHUT_WR)
            self.assertEqual(observe_eviction(reader), {"observation": "eof", "evicted": True})

    def test_connection_reset_counts_as_eviction(self):
        reader = Mock(spec=socket.socket)
        reader.recv.side_effect = ConnectionResetError
        self.assertEqual(observe_eviction(reader), {"observation": "connection_reset", "evicted": True})

    def test_tls_eof_and_broken_pipe_count_as_eviction(self):
        for error, observation in ((ssl.SSLEOFError, "eof"), (BrokenPipeError, "connection_reset")):
            with self.subTest(error=error):
                reader = Mock(spec=socket.socket)
                reader.recv.side_effect = error
                self.assertEqual(observe_eviction(reader), {"observation": observation, "evicted": True})

    def test_other_io_errors_propagate(self):
        reader = Mock(spec=socket.socket)
        reader.recv.side_effect = OSError
        with self.assertRaises(OSError):
            observe_eviction(reader)


class TestOfflineGateway(unittest.TestCase):
    def test_fixture_starts_in_unauthenticated_probe_mode(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(gateway_module.subprocess, "run"), \
                patch.object(gateway_module, "_service", return_value=nullcontext({"upstreams": []})):
            scratch = Path(directory)
            env = {"BBX_CAPTURE_LOG": str(scratch / "capture.jsonl")}
            with gateway_module._offline_upstreams(scratch, env) as (state, _, _):
                upstreams = json.loads(state.read_bytes())
        self.assertTrue(all("ws_mode" not in item for item in upstreams.values()))
        self.assertIs(upstreams["sg_ws_bad"]["ws_broken"], True)

    def test_probe_separates_upgrade_and_restores_fixture_even_on_error(self):
        probe = {"upstreams": [
            {"name": name, "loc": loc, "eligible": eligible}
            for name, loc, eligible in (("xingyun", "SG", True), ("clash", "AU", True),
                                        ("us_fast", "US", False), ("sg_ws_bad", "SG", False))
        ]}
        initial = {item["name"]: {"loc": item["loc"]} for item in probe["upstreams"]}
        for selected, fails in (("xingyun", False), ("clash", False), ("xingyun", True)):
            with self.subTest(selected=selected, fails=fails), tempfile.TemporaryDirectory() as directory:
                scratch = Path(directory)
                state = scratch / "upstream-state.json"
                state.write_text(json.dumps(initial))
                capture = scratch / "capture.jsonl"
                record = CaptureWriter(capture).write
                origin = {"upstream": "xingyun", "path": gateway_module.WS_PATH}
                record("gateway_net", "origin_request", {**origin, "status_code": 401})
                gateway = gateway_module.Gateway([], scratch, {"BBX_CAPTURE_LOG": str(capture)},
                                                 {"bind_host": "127.0.0.1", "bridge_port": 0}, state=state)

                def command(action):
                    self.assertEqual(action, "probe")
                    self.assertEqual(json.loads(state.read_bytes()), initial)
                    return {**probe, "selected_bridge": selected}

                def upgrade():
                    active = json.loads(state.read_bytes())
                    self.assertEqual(active, {**initial, "xingyun": {"loc": "SG", "ws_mode": "101"}})
                    record("gateway_net", "origin_request", {**origin, "status_code": 101})
                    if fails:
                        raise RuntimeError("fixture handshake failed")
                    return 101, True

                with patch.object(gateway, "command", side_effect=command), \
                        patch.object(gateway, "_websocket_upgrade", side_effect=upgrade):
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, "fixture handshake failed"):
                            gateway.check_probe(record)
                    else:
                        self.assertIs(gateway.check_probe(record), selected == "xingyun")
                        payload = json.loads(capture.read_bytes().splitlines()[-1])["payload"]
                        self.assertEqual(payload["probe_http_status_codes"]["xingyun"][gateway_module.WS_PATH], 401)
                        self.assertEqual(payload["websocket_status_code"], 101)
                self.assertEqual(json.loads(state.read_bytes()), initial)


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

    def test_live_gateway_uses_dynamic_ports_without_fixture(self):
        calls = []

        @contextmanager
        def service(argv, **kwargs):
            calls.append(argv)
            yield {"bind_host": "127.0.0.1", "bridge_port": 20351}

        with patch("scripts.bbx_capture.rehearsal_gateway._service", side_effect=service), \
                patch("scripts.bbx_capture.rehearsal_gateway._offline_upstreams") as offline:
            with start_gateway(ROOT / "plugin", self.root / "gateway", self.root / "cfg", {}, live_codex=True):
                pass
        offline.assert_not_called()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][3:], ["serve", "--desktop-port", "0", "--bridge-port", "0"])

    def test_live_gateway_probe_uses_shared_exit_countries(self):
        gateway = gateway_module.Gateway([], self.root, {}, {"bind_host": "127.0.0.1", "bridge_port": 0})
        with patch.object(defaults, "ALLOWED_EXIT_COUNTRIES", frozenset({"NZ"})):
            for loc, wss_ok, passed in (("NZ", True, True), ("SG", True, False), ("NZ", False, False)):
                with self.subTest(loc=loc, wss_ok=wss_ok):
                    probe = {"selected_bridge": "fixture", "upstreams": [
                        {"name": "fixture", "loc": loc, "wss_ok": wss_ok},
                    ]}
                    with patch.object(gateway, "command", return_value=probe):
                        self.assertIs(gateway.check_probe(Mock()), passed)

    def test_gateway_startup_error_retains_final_diagnostic(self):
        script = self.root / "gateway-fixture.py"
        script.write_text('raise PermissionError("loopback fixture refused")\n')
        argv = [sys.executable, "-B", script]
        with self.assertRaisesRegex(RuntimeError, "gateway-fixture.py.*PermissionError.*loopback fixture refused"):
            with _service(argv, scratch=self.root, env={}, ready_file=self.root / "ready.json"):
                self.fail("A failed process cannot become ready")

    def test_live_gateway_retains_only_local_proxy_endpoints(self):
        support = self.host / "Library" / "Application Support"
        xingyun = support / "xingyun" / "vortex.json"
        clash = support / "io.github.clash-verge-rev.clash-verge-rev" / "clash-verge.yaml"
        for path in (xingyun, clash):
            path.parent.mkdir(parents=True)
        xingyun.write_text('{"proxy_port": 21080, "token": "fixture-only"}\n')
        clash.write_text("mixed-port: 21090\nbind-address: 127.0.0.1\nsecret: fixture-only\n")
        isolated = self.root / "isolated-home"
        isolated.mkdir(mode=0o700)
        seed_live_proxy_discovery(ROOT / "plugin", self.host, {"HOME": str(isolated)})
        replicas = [isolated / path.relative_to(self.host) for path in (xingyun, clash)]
        self.assertEqual(json.loads(replicas[0].read_text()), {"proxy_port": 21080})
        self.assertEqual(replicas[1].read_text(), "mixed-port: 21090\nbind-address: 127.0.0.1\n")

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
            return {"exit_code": 3}

        with patch.object(Path, "home", return_value=self.host), \
                patch.object(Sandbox, "create", return_value=sandbox), \
                patch.object(rehearsal, "_workflow", return_value=True), \
                patch.object(rehearsal, "_find_auditor", return_value=audit):
            result = rehearsal.run_rehearsal(plugin_root=ROOT / "plugin", strict=False)
        self.assertEqual(result["report"], {"exit_code": 3})
        self.assertEqual(result["exit_code"], 3)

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
        self.assertTrue(release["gateway_label"].startswith("com.codex-blackbox.capture-test."))
        for key in ("plist_dir", "releases_root", "plugin_link", "snapshot_dir"):
            self.assertTrue(Path(release[key]).is_relative_to(sandbox.root))
        self.assertIs(release["plugin_clean"], True)
        self.assertIs(release["plugin_dirty"], False)
        self.assertTrue(release["readonly_locked"])
        self.assertIs(rehearsal_worktree.RELEASE_RULE_FILES, RELEASE_RULE_FILES)
        self.assertEqual(release["rules_files"], sorted(RELEASE_RULE_FILES))
        self.assertTrue(release["rules_whitelist_exact"])
        self.assertTrue(release["link_matches"])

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
                release = rehearsal._normalize_for_audit("publish_release", payload)
                self.assertIs(release["plugin_dirty"], plugin_dirty)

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
    def test_missing_auditor_reports_dependency(self):
        name = f"{rehearsal.__package__}.auditor"
        with patch.dict(sys.modules, {name: None}):
            with self.assertRaisesRegex(RuntimeError, "bbx_capture.auditor.audit_bundle"):
                rehearsal.run_rehearsal(plugin_root=ROOT / "plugin")

    def test_cli_passes_arguments_and_prints_audit_counts(self):
        args = SimpleNamespace(plugin_root=ROOT / "plugin", out_dir=None, live_codex=True,
                               codex_bin="codex", strict=True, keep_sandbox=False)
        result = {"bundle_dir": "fixture-bundle", "exit_code": 1,
                  "manifest": {"summary": {"layer_counts": {}}},
                  "report": {"groups": {"G1_ORCHESTRATION": {"PASS": 2, "FAIL": 1}}}}
        output = io.StringIO()
        with patch.object(rehearsal, "run_rehearsal", return_value=result) as run, redirect_stdout(output):
            self.assertEqual(rehearsal.run_cli(args), 1)
        run.assert_called_once_with(**vars(args))
        self.assertIn("fixture-bundle", output.getvalue())
        self.assertIn("总状态 失败", output.getvalue())
        self.assertIn("G1_ORCHESTRATION PASS=2, FAIL=1", output.getvalue())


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
            "gateway_probe_result": ("passed", "ws_handshake_101", "sec_websocket_accept_valid"),
            "gateway_reject_check": ("passed",), "gateway_evict_check": ("passed", "evicted"), "summary": ("passed",),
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
        probe = frames["gateway_probe_result"][0]["payload"]
        self.assertEqual((probe["selected_bridge"], probe["websocket_status_code"]), ("xingyun", 101))
        for upstream in ("xingyun", "clash"):
            self.assertEqual(probe["probe_http_status_codes"][upstream][gateway_module.WS_PATH], 401)
        eviction = frames["gateway_evict_check"][0]["payload"]
        self.assertIn(eviction["observation"], {"eof", "connection_reset"})
        self.assertEqual(eviction["selected_bridge_after"], "clash")
        release = frames["publish_release"][0]["payload"]
        self.assertIs(release["plugin_dirty"], False)
        self.assertRegex(release["gateway_label"], rf"^com\.codex-blackbox\.capture-test\.{os.getpid()}\.[0-9a-f]{{12}}$")
        self.assertTrue(Path(release["plist_dir"]).is_relative_to(sandbox))
        self.assertEqual(set(release["rules_files"]), set(RELEASE_RULE_FILES))
        self.assertIs(frames["triage_outbound_check"][0]["redacted"], False)
        self.assertIs(frames["capture_redaction"][0]["redacted"], True)
        self.assertGreater(manifest["summary"]["metrics"]["sample_count"], 0)


if __name__ == "__main__":
    unittest.main()
