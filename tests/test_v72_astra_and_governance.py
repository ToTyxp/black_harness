from contextlib import redirect_stderr, redirect_stdout
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch


if __package__:
    from .test_v71_pool_and_probes import PoolFixture
else:
    from test_v71_pool_and_probes import PoolFixture


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATHS = [str(ROOT / "plugin" / directory) for directory in ("runtime", "scripts")]
with patch.object(sys, "path", PLUGIN_PATHS + sys.path):
    import bbx_ctl
    import bbx_schema
    import plugin_hook
    from bbx_pool_turn import ROLES, role_settings
    from bbx_schema import SMELL_RE
    from guards import git_fence


REVIEWER_PROMPT = "plugin/runtime/prompts/REVIEWER_PROMPT.md"
SCRIPTS = ROOT / "plugin/scripts"
PANEL = ROOT / "plugin/sidecars/bbx_panel"


class AstraReviewTests(unittest.TestCase):
    def test_readonly_roles_default_to_medium_and_allow_explicit_effort(self):
        expected = ("gpt-6.2-astra", "medium", "fast")
        with patch.dict(os.environ):
            os.environ.pop("CODEX_ASTRA_MODEL", None)
            for role in ("reviewer", "plan-audit"):
                with self.subTest(role=role):
                    self.assertEqual(ROLES[role], expected)
                    model, effort, tier, readonly = role_settings(role, None)
                    self.assertEqual((model, effort, tier), expected)
                    self.assertIs(readonly, True)
                    for override in ("low", "medium", "high", "xhigh", "max"):
                        self.assertEqual(role_settings(role, override), (model, override, tier, True))

    def test_reviewer_uses_three_dimensions_and_two_columns(self):
        prompt = (ROOT / REVIEWER_PROMPT).read_text(encoding="utf-8")
        for term in (
            "物理与协议可行性",
            "未来演进弹性",
            "反臃肿正则",
            "高安全对抗场景",
            "精确文件与行号",
            "真实触发路径",
            "化繁为简的最小改法",
            "未来收益 vs 当下代价",
        ):
            with self.subTest(term=term):
                self.assertIn(term, prompt)
        for column in ("feasibility_gaps", "horizon_tradeoffs"):
            self.assertRegex(prompt, rf"`{column}`[^\n]*`无`")
        self.assertRegex(prompt, r"显式指定输出 Schema 时按该结构返回")
        self.assertNotRegex(prompt, r"\b(?:P[01](?:_BLOCKED)?|BLOCKED|PASS)\b|-100")


class PoolPromptTests(PoolFixture, unittest.TestCase):
    def test_sterile_home_catalog_and_matching_gateway_env(self):
        from bbx_pool_home import clean_gateway_proxy_env

        for name in ("skills", "memories", "sessions"):
            (self.source / name).mkdir()
        for name in ("auth.json", "version.json", "config.toml"):
            (self.source / name).write_text("{}")
        proxy = clean_gateway_proxy_env(self.gateway["bind_host"], self.gateway["bridge_port"])
        (self.source / ".env").write_text("".join(f"{k}={v}\n" for k, v in proxy.items()))
        source_sessions = self.source / "sessions"
        (source_sessions / "personal-session").touch()
        result = self.worker("stream")
        self.assertEqual(result.returncode, 0, result.stderr)
        home = self.config / "codex-home"
        self.assertTrue((home / "sessions").is_dir())
        self.assertFalse((home / "sessions").is_symlink())
        self.assertFalse((home / "sessions" / "personal-session").exists())
        self.assertTrue((home / "auth.json").is_file())
        self.assertFalse((home / "auth.json").is_symlink())
        self.assertTrue((home / "version.json").is_file())
        for name in ("skills", "memories", "models_cache.json"):
            self.assertFalse((home / name).exists())
        model = json.loads((home / "catalog_sanitized.json").read_text())["models"][0]
        self.assertEqual(model["input_modalities"], ["text"])
        self.assertEqual(model["additional_speed_tiers"], ["ultrafast", "fast"])
        self.assertEqual([value for key, value in model.items() if key.startswith("include_")], [False] * 3)
        config = tomllib.loads((home / "config.toml").read_text())
        self.assertEqual(config["default_permissions"], "bbx_isolated")
        self.assertEqual(config["shell_environment_policy"], {"inherit": "core"})
        self.assertEqual(config["agents"], {"max_depth": 1, "max_threads": 3})
        self.assertIs(config["skills"]["bundled"]["enabled"], False)
        filesystem = config["permissions"]["bbx_isolated"]["filesystem"]
        self.assertEqual(filesystem["~/.codex"], "none")
        self.assertEqual(filesystem["~/.gemini/antigravity"], "none")
        self.assertEqual((home / ".env").read_text(), (self.source / ".env").read_text())

    def test_silent_exec_fallback_has_same_feature_and_effort_settings(self):
        (self.root / "rpc-disabled").touch()
        output = self.root / "last-message.txt"
        result = self.bridge_command("run-plan-audit", "--effort", "medium", self.reader_target, self.task("plan"), output)
        self.assertEqual((result.returncode, result.stdout), (0, "fallback-final"), result.stderr)
        self.assertEqual(output.read_text(), "fallback-final")
        self.assertNotIn("intermediate", result.stderr)
        argv = json.loads((self.root / "exec_args.json").read_text())
        self.assertIn('service_tier="fast"', argv)
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertFalse(any(arg.startswith("shell_environment_policy.set.TMPDIR=") for arg in argv))
        self.assertFalse((self.reader_target / ".task-tmp").exists())
        self.assertIn("view_image", argv)
        self.assertIn("image_generation", argv)
        self.assertIn("omit_skill_descriptions", [name for flag, name in zip(argv, argv[1:]) if flag == "--enable"])
        self.assertIn("multi_agent", [name for flag, name in zip(argv, argv[1:]) if flag == "--disable"])
        self.assertTrue(any(arg.startswith("model_catalog_json=") for arg in argv))
        self.assertGreater(self.stats()["suppressed_output_bytes"], 500)

    def test_exec_only_disables_multi_agent_for_readonly_roles(self):
        from bbx_pool_bridge import exec_arguments

        for role, readonly in (("sol", False), ("astra", False), ("reviewer", True), ("plan-audit", True)):
            with self.subTest(role=role):
                target = self.reader_target if readonly else self.target
                argv = exec_arguments(str(self.fake), self.source, str(target), role, None, "", self.root / "final", None)
                disabled = [name for flag, name in zip(argv, argv[1:]) if flag == "--disable"]
                self.assertEqual("multi_agent" in disabled, readonly)


class PanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.workspace = self.root / "example workspace"
        self.workspace.mkdir()
        subprocess.run(["git", "init", str(self.workspace)], check=True, capture_output=True)
        self.config = self.root / "config"
        self.env = {
            **os.environ,
            "CODEX_BLACKBOX_CONFIG_DIR": str(self.config),
            "CODEX_BLACKBOX_LOG_DIR": str(self.root / "logs"),
        }

    def ctl(self, *args):
        result = subprocess.run(
            [sys.executable, "-B", str(SCRIPTS / "bbx_ctl.py"), *args],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_cli_persists_two_states(self):
        for command, expected in (("status", False), ("pause", True), ("status", True), ("resume", False)):
            with self.subTest(command=command, paused=expected):
                raw = self.ctl(command, "--workspace", str(self.workspace))
                status = json.loads(raw)
                self.assertIs(status["paused"], expected)
                self.assertEqual(status["workspace_mode"], "paused" if expected else "active")
                self.assertEqual(status["effective_mode"], status["workspace_mode"])
                self.assertNotIn(str(self.root), raw)
                self.assertNotIn("governance_mode", status)
                self.assertNotIn("pending_candidates", status)
        self.assertFalse(json.loads(self.ctl("status", "--no-workspace"))["has_workspace"])
        with patch("sys.stderr"):
            for args in (["set-mode", "--mode", "agile"], ["set-mode", "--mode", "strict"], ["approve-candidate"]):
                with self.subTest(args=args), self.assertRaises(SystemExit):
                    bbx_ctl.build_parser().parse_args(args)

    def test_status_normalizes_paused_state(self):
        cases = (
            ({"paused": True}, True),
            ({"workspace_mode": "paused"}, True),
            ({"effective_mode": "paused"}, True),
            ({"effective_mode": "strict"}, False),
            ({}, False),
        )
        with patch.dict(os.environ, self.env):
            for stored, paused in cases:
                with self.subTest(stored=stored), patch.object(bbx_ctl.bbx_schema, "get_workspace_state", return_value=stored):
                    self.assertIs(bbx_ctl.is_workspace_paused(str(self.workspace)), paused)
                    status = bbx_ctl.collect_status(str(self.workspace))
                    self.assertIs(status["paused"], paused)
                    self.assertNotIn(str(self.root), json.dumps(status))

    def test_pause_and_resume_reuse_updated_workspace_state(self):
        workspace = str(self.workspace)
        with patch.dict(os.environ, self.env), patch.object(bbx_schema, "get_workspace_state") as read_state:
            for command, paused in (("pause", True), ("resume", False)):
                with self.subTest(command=command), redirect_stdout(StringIO()) as out, \
                        patch.object(sys, "argv", ["bbx_ctl", command, "--workspace", workspace]), \
                        patch.object(bbx_ctl, "set_workspace_mode", wraps=bbx_ctl.set_workspace_mode) as update:
                    bbx_ctl.main()
                    update.assert_called_once_with(workspace, "paused" if paused else "active")
                    status = json.loads(out.getvalue())
                    self.assertIs(status["paused"], paused)
                    self.assertEqual(status["paused_workspaces_count"], int(paused))
            self.assertFalse(bbx_ctl.collect_status(workspace, ws_state={})["paused"])
            read_state.assert_not_called()

    def test_atlas_prefers_root_and_accepts_both_table_shapes(self):
        legacy = self.workspace / "openspec" / "atlas.md"
        legacy.parent.mkdir()
        legacy.write_text(
            "| 模块 ID (`Module ID`) | Status | Scope | Exclusions | Flow |\n"
            "| --- | :--- | ---: | --- | --- |\n"
            "| legacy | active | stored | gateway | X -> Y |\n",
            encoding="utf-8",
        )
        atlas = self.workspace / "ARCHITECTURE.md"
        atlas.write_text(
            "| 职责登记 | 只管 | 不管 | 上游 -> 下游 |\n"
            "| --- | :--- | ---: | :---: |\n"
            "| **黑盒模块** | 只管 | 不管 | 上游 -> 下游 |\n"
            "| 模块 ID (`Module ID`) | 只管 | 不管 | 上游 -> 下游 |\n"
            "| _示例模块_ | 示例 | 示例 | 示例 |\n"
            "```markdown\n| fenced | A | B | C |\n```\n"
            "~~~\n| tilde | A | B | C |\n~~~\n"
            "    | indented | A | B | C |\n"
            "| `panel` | 开关 | 派工 | 会话 -> 工作区 |\n"
            "| hook | enabled | 保护 | 渲染 | 工具 -> 钩子 |\n",
            encoding="utf-8",
        )
        expected = [
            {"module_id": "panel", "status": "", "only_does": "开关", "never_does": "派工", "flow": "会话 -> 工作区"},
            {"module_id": "hook", "status": "enabled", "only_does": "保护", "never_does": "渲染", "flow": "工具 -> 钩子"},
        ]
        self.assertEqual(bbx_ctl.parse_workspace_atlas(str(self.workspace)), expected)
        atlas.write_text("# 项目概况\n", encoding="utf-8")
        self.assertEqual(bbx_ctl.parse_workspace_atlas(str(self.workspace)), [])
        atlas.unlink()
        self.assertEqual(bbx_ctl.parse_workspace_atlas(str(self.workspace)), [
            {"module_id": "legacy", "status": "active", "only_does": "stored", "never_does": "gateway", "flow": "X -> Y"},
        ])

    def test_render_ui_escapes_atlas_data_and_hides_output_paths(self):
        payload = "</script><script>alert(1)</script>&"
        (self.workspace / "ARCHITECTURE.md").write_text(f"| panel | {payload} | none | A -> B |\n", encoding="utf-8")
        inline, pane = self.root / "inline.html", self.root / "pane.html"
        raw = self.ctl("render-ui", "--workspace", str(self.workspace), "--inline-out", str(inline), "--pane-out", str(pane))
        self.assertNotIn(str(self.root), raw)
        self.assertNotIn(payload, raw)
        self.assertNotRegex(raw, r"P0/P1|2\s*轮收敛")
        self.assertNotRegex((PANEL / "index.html").read_text(encoding="utf-8"), r"\bV7\b")
        for path in (inline, pane):
            with self.subTest(path=path.name):
                html = path.read_text(encoding="utf-8")
                self.assertNotIn(payload, html)
                self.assertNotIn(str(self.root), html)
                self.assertNotRegex(html, r"\bV7\b")
                data = json.loads(re.search(r"const S = (.+);", html)[1])
                self.assertEqual(data["atlas_modules"][0]["only_does"], payload)
                self.assertIn("ARCHITECTURE.md", html)

    def test_sidecar_module_import_registers_routes_and_controls_status(self):
        sdk = self.root / "node_modules" / "sidecar_sdk"
        sdk.mkdir(parents=True)
        (sdk / "package.json").write_text('{"exports":"./mock.mjs"}', encoding="utf-8")
        (sdk / "mock.mjs").write_text("""
export class Response {}
export class SidecarApp {
  constructor() { globalThis.bbxApp = this; }
  routes = new Map();
  page(path, handler) { this.api(path, handler, 'PAGE'); }
  api(path, handler, method = 'POST') { this.routes.set(path, { handler, method }); }
  run() {}
}
""", encoding="utf-8")
        for filename in ("main.mjs", "core.mjs"):
            shutil.copyfile(PANEL / filename, self.root / filename)
        script = """
import assert from 'node:assert/strict';
import http from 'node:http';
import { pathToFileURL } from 'node:url';
await import('./main.mjs');
const { routes } = globalThis.bbxApp;
assert.deepEqual([...routes].map(([path, { method }]) => [path, method]), [
  ['/', 'PAGE'], ['/styles.css', 'GET'], ['/app.js', 'GET'],
  ['/api/status', 'POST'], ['/api/toggle', 'POST'], ['/api/scan', 'POST'],
  ['/api/speed-live', 'POST'], ['/api/net-speed', 'POST'], ['/api/prefs', 'POST'],
]);
const prefs = routes.get('/api/prefs').handler;
assert.deepEqual(prefs({}).prefs, { font: 'system', font_custom: '', font_size: 13 });
assert.deepEqual(
  prefs({ prefs: { font: 'custom', font_custom: 'Menlo', font_size: 15 } }).prefs,
  { font: 'custom', font_custom: 'Menlo', font_size: 15 },
);
assert.equal(prefs({}).prefs.font_size, 15);
const status = routes.get('/api/status').handler;
const toggle = routes.get('/api/toggle').handler;
const speedLive = routes.get('/api/speed-live').handler;
const netSpeed = routes.get('/api/net-speed').handler;
assert.equal(status({}).status.has_workspace, false);
const ctx = { workspaceUri: pathToFileURL(process.argv[1]).href };
assert.equal(status(ctx).status.workspace_mode, 'active');
for (const mode of ['agile', 'strict']) {
  assert.deepEqual(toggle({ ...ctx, mode }), { ok: false, error: 'INVALID_MODE' });
}
for (const mode of ['paused', 'active']) {
  assert.equal(toggle({ ...ctx, mode }).status.workspace_mode, mode);
  assert.equal(status(ctx).status.workspace_mode, mode);
}
const liveRes = await speedLive();
assert.equal(liveRes.ok, true);
assert.equal(liveRes.live.pool_state, 'idle');
assert.equal(liveRes.live.live_count, 0);
const host = ['127', '0', '0', '1'].join('.');
const payload = Buffer.alloc(65536, 97);
const server = http.createServer((req, res) => {
  setTimeout(() => {
    res.writeHead(200, { 'Content-Type': 'application/octet-stream' });
    res.end(payload);
  }, 40);
});
await new Promise((resolve) => server.listen(0, host, resolve));
try {
  const { port } = server.address();
  process.env.BBX_NET_SPEED_URL = `http://${host}:${port}/down`;
  let timerFiredBeforeDone = false;
  const timer = setTimeout(() => { timerFiredBeforeDone = true; }, 20);
  const res = await netSpeed();
  clearTimeout(timer);
  assert.equal(res.ok, true);
  assert.equal(res.net_speed.bytes, payload.length);
  assert.equal(typeof res.net_speed.rtt_ms, 'number');
  assert.equal(typeof res.net_speed.ttfb_ms, 'number');
  assert.equal(res.net_speed.target, host);
  assert.equal(timerFiredBeforeDone, true);
} finally {
  server.close();
}
"""
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, str(self.workspace)], cwd=self.root,
            env={**self.env, "CODEX_BLACKBOX_SELFTEST": "1", "CODEX_BLACKBOX_PLUGIN_LINK": str(ROOT / "plugin"),
                 "ANTIGRAVITY_CONVERSATION_ID": ""},
            capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_collect_throughput_aggregates_events_and_live_turns(self):
        import socket
        import threading

        events_dir = Path(self.env["CODEX_BLACKBOX_LOG_DIR"]) / "events"
        events_dir.mkdir(parents=True, exist_ok=True)
        repo_hash = bbx_ctl.telemetry_store.hash_repo(str(self.workspace))
        records = [
            {
                "ts": "2026-11-20T08:00:00+00:00",
                "repo_hash": repo_hash,
                "action": "sol_worker_run",
                "exit_code": 0,
                "duration_ms": 10000,
                "metrics": {
                    "tok_per_sec": 80.0,
                    "output_tokens": 600,
                    "spawn_ms": 120.5,
                    "pool_hit": True,
                    "effort": "medium",
                    "resolved_tier": "fast",
                },
            },
            {
                "ts": "2026-11-20T08:05:00+00:00",
                "repo_hash": "repo_other",
                "action": "reviewer_run",
                "exit_code": 1,
                "duration_ms": 20000,
                "metrics": {
                    "tok_per_sec": 40.0,
                    "output_tokens": 400,
                    "pool_hit": False,
                    "effort": "high",
                    "requested_tier": "default",
                },
            },
            {
                "ts": "2026-11-20T08:06:00+00:00",
                "repo_hash": repo_hash,
                "action": ["bad_list_action"],
                "exit_code": 0,
                "duration_ms": 500,
                "metrics": {"tok_per_sec": 99.0},
            },
            {
                "ts": "not-a-timestamp",
                "repo_hash": "repo_other",
                "action": "sol_worker_run",
                "exit_code": 1,
                "duration_ms": 3000,
                "metrics": {
                    "tok_per_sec": 0.0,
                    "output_tokens": 0,
                    "effort": "/etc/secret",
                    "resolved_tier": "/etc/tier",
                },
            },
        ]
        (events_dir / "2026-11-20.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )

        # Real Broker pool_state.json + AF_UNIX socket contract with 9 live turns
        cfg_dir = Path(self.env["CODEX_BLACKBOX_CONFIG_DIR"])
        cfg_dir.mkdir(parents=True, exist_ok=True)
        sock_dir = Path(tempfile.mkdtemp(prefix="bbx-sock-"))
        sock_path = sock_dir / "pool.sock"
        token = "test-live-token"
        nine_turns = [
            {
                "role": "sol",
                "effort": "medium",
                "tier": "fast",
                "readonly": False,
                "in_tool": False,
                "elapsed_ms": 4200,
                "gen_ms": 4000,
                "output_tokens": 40,
                "tok_per_sec": 10.0,
            }
            for _ in range(9)
        ]
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(sock_path))
        os.chmod(sock_path, 0o600)
        srv.listen(2)
        (cfg_dir / bbx_ctl.bbx_codex_pool.STATE).write_text(
            json.dumps({"socket_path": str(sock_path), "token": token}), encoding="utf-8"
        )

        def serve_once():
            try:
                conn, _ = srv.accept()
                with conn:
                    req = json.loads(conn.recv(4096).decode("utf-8"))
                    if req.get("token") == token and req.get("action") == "status":
                        resp = {"running": True, "active_turns": 9, "live_turns": nine_turns}
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except OSError:
                pass

        thread = threading.Thread(target=serve_once, daemon=True)
        thread.start()
        try:
            with patch.dict(os.environ, self.env, clear=False):
                sm = bbx_ctl.collect_throughput(str(self.workspace))
                # render-ui must not embed cross-repo speed_metrics into static artifacts
                inline, pane = self.root / "inline_clean.html", self.root / "pane_clean.html"
                st_no_speed = bbx_ctl.collect_status(str(self.workspace), include_speed=False)
                self.assertNotIn("speed_metrics", st_no_speed)
                for html in (bbx_ctl.build_inline_html({**st_no_speed, "speed_metrics": sm}),
                             bbx_ctl.build_side_pane_html({**st_no_speed, "speed_metrics": sm})):
                    self.assertNotIn("speed_metrics", html)
                    self.assertNotIn("reviewer_run", html)
        finally:
            thread.join(timeout=2.0)
            srv.close()
            shutil.rmtree(sock_dir, ignore_errors=True)

        self.assertEqual(sm["scope"], "all_local")
        self.assertEqual(sm["pool_state"], "ready")
        self.assertEqual(sm["history_state"], "ok")
        self.assertTrue(sm["pool_running"])
        self.assertEqual(sm["live_count"], 9)
        self.assertEqual(sm["live_tok_per_sec"], 90.0)
        self.assertEqual(len(sm["live_turns"]), 8)
        self.assertEqual(sm["summary"]["sample_count"], 3)
        self.assertEqual(sm["summary"]["latest_tok_per_sec"], 0.0)
        self.assertEqual(sm["summary"]["avg_tok_per_sec"], 60.0)
        self.assertEqual(sm["summary"]["median_tok_per_sec"], 60.0)
        self.assertEqual(sm["summary"]["avg_duration_ms"], 11000)
        self.assertEqual(sm["summary"]["pool_hit_rate"], 50.0)
        self.assertEqual(sm["summary"]["total_output_tokens"], 1000)
        self.assertEqual(sm["recent_runs"][0]["ts"], "")
        self.assertEqual(sm["recent_runs"][0]["effort"], "")
        self.assertEqual(sm["recent_runs"][0]["tier"], "")
        self.assertTrue(sm["recent_runs"][2]["current_repo"])

        # Stale state file -> pool_state=unavailable; removed state file -> pool_state=idle
        with patch.dict(os.environ, self.env, clear=False):
            stale_live = bbx_ctl.collect_live_throughput()
            self.assertEqual(stale_live["pool_state"], "unavailable")
            (cfg_dir / bbx_ctl.bbx_codex_pool.STATE).unlink()
            idle_live = bbx_ctl.collect_live_throughput()
            self.assertEqual(idle_live["pool_state"], "idle")

        # Unreadable events dir must not crash status collection and sets history_state=unreadable
        with patch.dict(os.environ, self.env, clear=False), \
                patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            degraded = bbx_ctl.collect_throughput(str(self.workspace))
        self.assertEqual(degraded["recent_runs"], [])
        self.assertEqual(degraded["history_state"], "unreadable")

    def test_run_net_speed_parses_curl_metrics_and_errors(self):
        clean_env = {"CODEX_BLACKBOX_SELFTEST": ""}
        five_lines = "\n".join([
            "200 0.032 0.210 0 0",
            "200 0.000 0.080 0 0",
            "200 0.000 0.086 0 0",
            "200 0.000 0.092 0 0",
            "200 0.000 0.088 12500000 1000000",
        ]) + "\n"
        ok_proc = subprocess.CompletedProcess(args=["curl"], returncode=0, stdout=five_lines, stderr="")
        with patch.dict(os.environ, clean_env, clear=False), \
                patch.object(bbx_ctl.subprocess, "run", return_value=ok_proc) as mocked:
            res = bbx_ctl.run_net_speed()
        argv = mocked.call_args.args[0]
        self.assertEqual(argv[1], "-q")
        self.assertNotIn("-L", argv)
        self.assertIn("--proto", argv)
        self.assertEqual(argv[argv.index("--proto") + 1], "=https")
        self.assertEqual(argv.count("-o"), 5)
        self.assertTrue(res["ok"])
        self.assertEqual(res["rtt_ms"], 86.0)
        self.assertEqual(res["rtt_jitter_ms"], 12.0)
        self.assertEqual(res["ttfb_ms"], 210.0)
        self.assertEqual(res["connect_ms"], 32.0)
        self.assertEqual(res["down_mbps"], 100.0)
        self.assertEqual(res["bytes"], 1000000)
        self.assertEqual(res["target"], "speed.cloudflare.com")

        bad_cases = (
            "\n".join(["302 0.01 0.02 5000 125"] * 5) + "\n",
            "\n".join(["200 0.01 0.02 0 0"] * 4 + ["200 0.00 0.02 5000 125"]) + "\n",
            "\n".join(["200 0.01 0.02 0 0"] * 5) + "\n",
        )
        for bad_out in bad_cases:
            bad_proc = subprocess.CompletedProcess(args=["curl"], returncode=0, stdout=bad_out, stderr="")
            with patch.dict(os.environ, clean_env, clear=False), \
                    patch.object(bbx_ctl.subprocess, "run", return_value=bad_proc):
                self.assertEqual(bbx_ctl.run_net_speed(), {"ok": False, "error": "NET_SPEED_HTTP_ERROR"})

        with patch.dict(os.environ, clean_env, clear=False):
            self.assertEqual(
                bbx_ctl.run_net_speed(url="http://example.invalid/test"),
                {"ok": False, "error": "NET_SPEED_INVALID_URL"},
            )

        timeout_proc = subprocess.CompletedProcess(args=["curl"], returncode=28, stdout="", stderr="timeout")
        with patch.dict(os.environ, clean_env, clear=False), \
                patch.object(bbx_ctl.subprocess, "run", return_value=timeout_proc):
            err = bbx_ctl.run_net_speed()
        self.assertEqual(err, {"ok": False, "error": "NET_SPEED_TIMEOUT"})

    def test_codex_runs_are_capped_per_model_and_rollout_reads_are_bounded(self):
        events_dir = Path(self.env["CODEX_BLACKBOX_LOG_DIR"]) / "events"
        events_dir.mkdir(parents=True, exist_ok=True)
        records = []
        for i in range(3):
            records.append({
                "ts": f"2026-11-20T07:0{i}:00+00:00", "repo_hash": "repo_x", "action": "reviewer_run",
                "exit_code": 0, "duration_ms": 1000,
                "metrics": {"tok_per_sec": 30.0 + i, "output_tokens": 10},
                "local_only": {"codex_rollout": f"rollout-review-{i}.jsonl"},
            })
        for i in range(25):
            records.append({
                "ts": f"2026-11-20T08:{i:02d}:00+00:00", "repo_hash": "repo_x", "action": "sol_worker_run",
                "exit_code": 0, "duration_ms": 1000,
                "metrics": {"tok_per_sec": 100.0 + i, "output_tokens": 10},
                "local_only": {"codex_rollout": f"rollout-sol-{i}.jsonl"},
            })
        (events_dir / "2026-11-20.jsonl").write_text(
            "\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8"
        )
        with patch.dict(os.environ, self.env, clear=False), \
                patch.object(bbx_ctl, "_extract_rollout_cache_hit", return_value=90.0) as rollout, \
                patch.object(bbx_ctl, "_query_pool_live_turns", return_value=("idle", 0, 0.0, [])), \
                patch.object(bbx_ctl, "collect_antigravity_session", return_value={"available": False, "runs": []}):
            sm = bbx_ctl.collect_throughput(str(self.workspace))
        models = [r["model"] for r in sm["recent_runs"]]
        self.assertEqual(models.count("Codex Sol"), 20)
        self.assertEqual(models.count("Astra Review"), 3)
        self.assertEqual(rollout.call_count, 12)
        self.assertEqual(sm["summary"]["sample_count"], 20)
        self.assertEqual(sm["summary"]["latest_tok_per_sec"], 124.0)
        self.assertEqual(sm["summary"]["avg_tok_per_sec"], 114.5)

    def test_antigravity_runs_are_capped_per_model(self):
        conv_id = "40b1b762-5b95-44b6-a68b-ef3eaa63953d"
        t_dir = self.root / "agy-cap" / "brain" / conv_id / ".system_generated" / "logs"
        t_dir.mkdir(parents=True, exist_ok=True)
        steps = []
        for i, model in enumerate(["gemini-4-neon-medium"] * 3 + ["gemini-4-neon-high"] * 25):
            steps.append({
                "type": "PLANNER_RESPONSE", "status": "DONE", "model": model,
                "created_at": f"2026-11-20T09:{i:02d}:00Z",
                "input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 50,
            })
        (t_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(s) for s in steps) + "\n", encoding="utf-8"
        )
        env = {**self.env, "CODEX_BLACKBOX_SELFTEST": "1", "BBX_AGY_DATA_DIR": str(self.root / "agy-cap")}
        with patch.dict(os.environ, env, clear=False):
            agy = bbx_ctl.collect_antigravity_session(conv_id)
        models = [r["model"] for r in agy["runs"]]
        self.assertEqual(models.count("gemini-4-neon-high"), 20)
        self.assertEqual(models.count("gemini-4-neon-medium"), 3)
        self.assertEqual(agy["summary"]["sample_count"], 20)
        self.assertEqual(agy["active_model"], "gemini-4-neon-high")

    def test_ui_prefs_are_validated_clamped_and_persisted(self):
        norm = bbx_ctl.normalize_ui_prefs
        self.assertEqual(norm(None), {"font": "system", "font_custom": "", "font_size": 13})
        self.assertEqual(norm({"font": "mono", "font_size": 99})["font_size"], 16)
        self.assertEqual(norm({"font_size": 3})["font_size"], 11)
        self.assertEqual(norm({"font": "evil"})["font"], "system")
        # CSS-breaking characters are rejected and custom without a name falls back.
        bad = norm({"font": "custom", "font_custom": "x; } body { background: url(a)"})
        self.assertEqual(bad, {"font": "system", "font_custom": "", "font_size": 13})
        self.assertEqual(norm({"font": "custom", "font_custom": "霞鹜文楷, Menlo"})["font_custom"], "霞鹜文楷, Menlo")
        with patch.dict(os.environ, self.env, clear=False):
            saved = bbx_ctl.save_ui_prefs({"font": "pingfang", "font_size": 14.6})
            self.assertEqual(saved, {"font": "pingfang", "font_custom": "", "font_size": 15})
            self.assertEqual(bbx_ctl.load_ui_prefs(), saved)
            path = Path(self.env["CODEX_BLACKBOX_CONFIG_DIR"]) / "panel_prefs.json"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertEqual(bbx_ctl.collect_status("", include_speed=False)["ui_prefs"], saved)

    def test_tail_jsonl_reader_handles_chunk_boundaries_and_cap(self):
        p = self.root / "tail.jsonl"
        lines = [f'{{"idx":{i},"pad":"{"x" * 40}"}}' for i in range(40)]
        p.write_text("\n".join(lines) + "\n", encoding="utf-8")
        full = list(bbx_ctl._iter_jsonl_lines_reverse(p, max_bytes=100000, chunk_size=64))
        self.assertEqual(full, list(reversed(lines)))
        capped = list(bbx_ctl._iter_jsonl_lines_reverse(p, max_bytes=300, chunk_size=64))
        self.assertTrue(1 <= len(capped) < len(lines))
        self.assertEqual(capped[0], lines[-1])
        for item in capped:
            json.loads(item)

    def test_pool_turn_snapshot_excludes_tool_time_and_hides_paths(self):
        runtime_dir = str(ROOT / "plugin" / "runtime")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import bbx_pool_turn
        turn = bbx_pool_turn.Turn(
            rpc=None,
            config=Path(self.env["CODEX_BLACKBOX_CONFIG_DIR"]),
            request={"cwd": str(self.workspace), "role": "sol", "prompt": "secret prompt"},
        )
        turn.started = 100.0
        turn.metrics["output_tokens"] = 50
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=100.1):
            warmup = turn.snapshot()
        self.assertEqual(warmup["tok_per_sec"], 0.0)

        # Replay overlapping mcpToolCall [101, 104] and commandExecution [103, 105] -> union busy = 4s
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=101.0):
            turn.item({"type": "mcpToolCall", "id": "m1"}, False)
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=102.0):
            mid = turn.snapshot()
        self.assertTrue(mid["in_tool"])
        self.assertEqual(mid["gen_ms"], 1000)
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=103.0):
            turn.item({"type": "commandExecution", "id": "c1"}, False)
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=104.0):
            turn.item({"type": "mcpToolCall", "id": "m1"}, True)
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=105.0):
            turn.item({"type": "commandExecution", "id": "c1"}, True)
        turn.metrics["output_tokens"] = 400
        turn.metrics["input_tokens"] = 1000
        turn.metrics["cached_input_tokens"] = 750
        with patch.object(bbx_pool_turn.time, "monotonic", return_value=107.0):
            snap = turn.snapshot()
        self.assertFalse(snap["in_tool"])
        self.assertEqual(snap["elapsed_ms"], 7000)
        self.assertEqual(snap["gen_ms"], 3000)
        self.assertEqual(snap["output_tokens"], 400)
        self.assertEqual(snap["cache_hit_rate"], 75.0)
        self.assertAlmostEqual(snap["tok_per_sec"], 133.33, places=2)
        self.assertNotIn("cwd", snap)
        self.assertNotIn("prompt", snap)

    def test_collect_antigravity_session_computes_speed_and_cache_hit_without_user_wait(self):
        conv_id = "30b1b762-5b95-44b6-a68b-ef3eaa63953d"
        t_dir = self.root / "agy" / "brain" / conv_id / ".system_generated" / "logs"
        t_dir.mkdir(parents=True, exist_ok=True)
        transcript = [
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-neon-high",
                "created_at": "2026-11-20T09:00:00Z",
                "input_tokens": 1000,
                "cache_read_tokens": 9000,
                "output_tokens": 500,
                "tool_calls": [{"name": "read_file"}],
                "content": "secret text must not leak",
            },
            {
                "type": "GENERIC",
                "created_at": "2026-11-20T09:00:10Z",
            },
            {
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "model": "gemini-4-neon-high",
                "created_at": "2026-11-20T09:00:11Z",
                "input_tokens": 2000,
                "cache_read_tokens": 8000,
                "output_tokens": 300,
                "tool_calls": [],
            },
            {
                "type": "USER_INPUT",
                "created_at": "2026-11-20T09:05:11Z",
            },
        ]
        (t_dir / "transcript.jsonl").write_text(
            "\n".join(json.dumps(s) for s in transcript) + "\n", encoding="utf-8"
        )
        env = {**self.env, "CODEX_BLACKBOX_SELFTEST": "1", "BBX_AGY_DATA_DIR": str(self.root / "agy")}
        with patch.dict(os.environ, env, clear=False):
            agy = bbx_ctl.collect_antigravity_session(conv_id)
            fallback = bbx_ctl.collect_antigravity_session("")
            bad = bbx_ctl.collect_antigravity_session("../escape")
        self.assertFalse(bad["available"])
        self.assertTrue(agy["available"])
        self.assertEqual(agy["scope"], "session")
        self.assertEqual(agy["active_model"], "gemini-4-neon-high")
        self.assertTrue(fallback["available"])
        self.assertEqual(fallback["scope"], "recent_local")
        self.assertEqual(fallback["active_model"], "gemini-4-neon-high")
        self.assertEqual(len(fallback["runs"]), 2)
        self.assertEqual(len(agy["runs"]), 2)
        # Newest first: final response had no tool_calls -> tok_per_sec must stay 0.0 (not polluted by 5m user wait)
        self.assertEqual(agy["runs"][0]["tok_per_sec"], 0.0)
        self.assertEqual(agy["runs"][0]["cache_hit_rate"], 80.0)
        # First step had tool_calls + 10s gap -> 500 / 10 = 50.0 tok/s, 9000 / 10000 = 90.0%
        self.assertEqual(agy["runs"][1]["tok_per_sec"], 50.0)
        self.assertEqual(agy["runs"][1]["cache_hit_rate"], 90.0)
        self.assertEqual(agy["summary"]["avg_tok_per_sec"], 50.0)
        self.assertEqual(agy["summary"]["avg_cache_hit_rate"], 85.0)
        self.assertNotIn("secret text", json.dumps(agy))


class HookTests(unittest.TestCase):
    def test_host_removal_is_available_on_hook_module(self):
        self.assertTrue(plugin_hook.host_removal(os.path.sep, str(ROOT)))
        self.assertFalse(plugin_hook.host_removal("scratch", str(ROOT)))

    def test_non_root_denials_and_coordinator_confirmation(self):
        payload = {
            "hookEventName": "PreToolUse",
            "lastUserInput": "[SUBAGENT_LOCK role=worker task=panel wt=workspace]",
            "toolCall": {"name": "run_command", "args": {}},
        }
        cases = (
            "./worktree.sh child-merge", "bash ./worktree.sh child-merge",
            "git push", "sudo true", "launchctl list", "security help", "osascript -e 1", "rm -rf /",
            "./publish-plugin-release.sh", "python3 ./resolve_ticket.py resolve",
            "cat ~/.ssh/sample", "cat ~/.aws/sample", "cat auth.json", "cat ~/.codex/config.toml", "cat ~/.codex/.env",
            "cat ~/.config/codex-blackbox/sample", "cat ~/.gemini-codex-runs/logs/sample",
        )
        with patch.object(plugin_hook, "safe_emit"), patch.object(plugin_hook, "emit_json_and_exit", side_effect=SystemExit) as emit:
            for command in cases:
                with self.subTest(command=command):
                    payload["toolCall"]["args"]["commandline"] = command
                    with self.assertRaises(SystemExit):
                        plugin_hook.handle_pre_tool_use(payload)
                    self.assertEqual(emit.call_args.args[0]["decision"], "deny")
            payload["toolCall"]["args"]["commandline"] = "./worktree.sh child-merge"
            payload["lastUserInput"] = "合并子工作区"
            with self.assertRaises(SystemExit):
                plugin_hook.handle_pre_tool_use(payload)
            self.assertEqual(emit.call_args.args[0]["decision"], "ask")

    def test_linked_worktree_inherits_pause_and_standalone_path_still_works(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, child = root / "workspace", root / "child"
            workspace.mkdir()

            def git(*args):
                subprocess.run(["git", "-C", str(workspace), *args], check=True, capture_output=True)

            git("init")
            git("-c", "user.name=BBX Test", "-c", "user.email=bbx@example.invalid", "commit", "--allow-empty", "-m", "base")
            git("worktree", "add", "--detach", str(child))
            directory = child / "subdirectory"
            directory.mkdir()
            config = root / "config"
            with patch.dict(os.environ, {"CODEX_BLACKBOX_CONFIG_DIR": str(config), "GIT_CEILING_DIRECTORIES": str(root)}):
                bbx_ctl.set_workspace_mode(str(child), "active")
                bbx_ctl.set_workspace_mode(str(workspace), "paused")
                self.assertTrue(plugin_hook.is_workspace_paused_fast(str(child)))
                self.assertTrue(plugin_hook.is_workspace_paused_fast(str(directory)))
                bbx_ctl.set_workspace_mode(str(workspace), "active")
                self.assertFalse(plugin_hook.is_workspace_paused_fast(str(child)))
                standalone = root / "ordinary-directory"
                standalone.mkdir()
                self.assertFalse(plugin_hook.is_workspace_paused_fast(str(standalone)))
                (config / "workspace_state.json").write_text(json.dumps({
                    "workspaces": {str(standalone): {"mode": "paused"}},
                }), encoding="utf-8")
                self.assertTrue(plugin_hook.is_workspace_paused_fast(str(standalone)))

    def test_pause_lookup_uses_no_git_for_active_entries_and_direct_legacy_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            workspace, other = str(root / "workspace"), str(root / "other")
            state = root / "workspace_state.json"
            cases = (
                ({}, False),
                ({workspace: {"mode": "active"}, other: {"paused": False, "mode": "paused"}}, False),
                ({workspace: {"mode": "paused"}}, True),
            )
            with patch.dict(os.environ, {"CODEX_BLACKBOX_CONFIG_DIR": str(root)}), \
                    patch.object(plugin_hook.subprocess, "run") as run:
                self.assertFalse(plugin_hook.is_workspace_paused_fast(workspace))
                for entries, paused in cases:
                    with self.subTest(entries=entries):
                        state.write_text(json.dumps({"workspaces": entries}), encoding="utf-8")
                        self.assertIs(plugin_hook.is_workspace_paused_fast(workspace), paused)
                run.assert_not_called()


def commit_card(summary):
    return (
        f"feat(core): {summary}\n\nIntent: Verify fixture behavior\n"
        "Approach: Exercise the Git checks\nVerify: unittest\n"
        "BBX-Module: core\nBBX-Role: worker\n"
    )


class SchemaHookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_commit_message_fast_path_accepts_both_option_forms_and_reports_schema_errors(self):
        msg_path = self.root / "commit message"
        msg_path.write_text(commit_card("validate hook"), encoding="utf-8")
        cases = (
            (["--msg-file", str(msg_path)], 0, ""),
            ([f"--msg-file={msg_path}", "--module-id", "other", "--module-id=core", "--mode=agile"], 0, ""),
            (["--msg-file", str(msg_path), "--module-id=other", "--mode", "agile"], 69,
             "COMMIT_SCOPE_MISMATCH: Commit scope 'core' does not match expected module 'other'\n"),
        )
        for argv, code, error in cases:
            with self.subTest(argv=argv), patch.object(sys, "argv", ["bbx_schema", "check-commit-msg", *argv]), \
                    patch.object(bbx_schema.argparse, "ArgumentParser") as parser, redirect_stderr(StringIO()) as stderr:
                with self.assertRaises(SystemExit) as result:
                    bbx_schema.main()
                parser.assert_not_called()
                self.assertEqual(result.exception.code, code)
                self.assertEqual(stderr.getvalue(), error)

    def test_commit_message_fast_path_falls_back_for_help_and_invalid_arguments(self):
        cases = (
            (["-h"], 0, "usage:"),
            (["--help"], 0, "usage:"),
            ([], 2, "required: --msg-file"),
            (["--msg-file"], 2, "expected one argument"),
            (["--msg-file=message", "--mode", "--module-id=core"], 2, "expected one argument"),
            (["--msg-file=message", "--other=x"], 2, "unrecognized arguments"),
        )
        for argv, code, diagnostic in cases:
            with self.subTest(argv=argv), patch.object(sys, "argv", ["bbx_schema", "check-commit-msg", *argv]), \
                    patch.object(bbx_schema, "_build_parser", wraps=bbx_schema._build_parser) as parser, \
                    redirect_stderr(StringIO()) as stderr, redirect_stdout(StringIO()) as stdout:
                with self.assertRaises(SystemExit) as result:
                    bbx_schema.main()
                parser.assert_called_once_with()
                self.assertEqual(result.exception.code, code)
                self.assertIn(diagnostic, stderr.getvalue() + stdout.getvalue())

    def test_staged_batch_size_checks_preserve_path_and_suffix_precedence(self):
        scope_path = self.root / "scope.json"
        scope_path.write_text(json.dumps({
            "allowed": ["assets/**"], "protected": ["assets/private/**"],
            "allow_large_assets": ["assets/exempt.zip"],
        }), encoding="utf-8")
        args = bbx_schema.argparse.Namespace(git_dir="index-repo", work_tree="checkout", scope_json=scope_path)
        git = ["git", "--git-dir=index-repo", "--work-tree=checkout"]
        sample = (
            ("100644", "D", "assets/deleted.zip"),
            ("100644", "A", "assets/exempt.zip"),
            ("160000", "A", "assets/link"),
            ("100644", "A", "assets/first.txt"),
            ("100644", "A", "assets/second.txt"),
        )
        limit = bbx_schema.MAX_STAGED_BLOB_BYTES
        cases = (
            ((), 0, "", "No staged changes"),
            (sample[:3], 0, "", ""),
            (sample, 2, f"{limit + 1}\n{limit + 2}\n", "staged 'assets/first.txt'"),
            (sample, 2, f"{limit}\n{limit + 1}\n", "staged 'assets/second.txt'"),
            (sample + (("160000", "A", "assets/restricted.zip"),), 2, "0\n1\n", "restricted suffix"),
            (sample + (("100644", "D", "assets/private/item"),), 2, f"0\n{limit + 1}\n", "staged 'assets/second.txt'"),
            ((sample[3], ("100644", "A", "assets/restricted.zip"), sample[4]), 1,
             f"{limit + 1}\n", "staged 'assets/first.txt'"),
            ((("100644", "D", "assets/private/item"), *sample), 0, "", "PROTECTED_OVERRIDE"),
        )
        for entries, pending, sizes, diagnostic in cases:
            oids = [f"{idx + 1:040x}" for idx in range(len(entries))]
            raw = "".join(
                f":100644 {mode} {'0' * 40} {oid} {status}\x00{path}\x00"
                for (mode, status, path), oid in zip(entries, oids)
            ).encode("ascii")
            with self.subTest(entries=entries, sizes=sizes), redirect_stderr(StringIO()) as stderr, \
                    patch.object(bbx_schema.subprocess, "check_output", side_effect=[raw, sizes]) as output:
                self.assertEqual(bbx_schema._cmd_check_staged(args), int(bool(diagnostic)))
                self.assertEqual(output.call_count, 1 + bool(pending))
                if pending:
                    queried = [oid for (_, _, path), oid in zip(entries, oids) if path.endswith(".txt")][:pending]
                    self.assertEqual(output.call_args.args[0], [*git, "cat-file", "--batch-check=%(objectsize)"])
                    self.assertEqual(output.call_args.kwargs["input"], "".join(f"{oid}\n" for oid in queried))
                if diagnostic:
                    self.assertTrue(stderr.getvalue().startswith("BBX_PRECOMMIT_REJECT: "))
                    self.assertIn(diagnostic, stderr.getvalue())
                else:
                    self.assertEqual(stderr.getvalue(), "")


class CommitRangeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.git("init", "--quiet")
        self.git("config", "user.name", "BBX Fixture")
        self.git("config", "user.email", "fixture@bbx.local")
        self.git("config", "commit.gpgsign", "false")
        self.base = self.commit("base")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, summary, *options):
        self.git("add", "--all")
        self.git("commit", "--quiet", "--allow-empty", "-m", commit_card(summary), *options)
        return self.git("rev-parse", "HEAD")

    def test_chain_walks_once_and_rejects_a_base_reached_through_a_merge(self):
        first = self.commit("first")
        tip = self.commit("second")
        with patch.object(subprocess, "run", wraps=subprocess.run) as run:
            chain = bbx_schema.verify_single_parent_chain(str(self.repo), self.base, tip)
        self.assertEqual(chain, [first, tip])
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][3:], [
            "rev-list", "--first-parent", "--parents", "--max-count=5002", f"{self.base}..{tip}",
        ])
        tree = self.git("rev-parse", "HEAD^{tree}")
        branch = self.git("commit-tree", tree, "-p", self.base, "-m", "side branch")
        merge = self.git("commit-tree", tree, "-p", tip, "-p", branch, "-m", "merge")
        with self.assertRaises(bbx_schema.SchemaError) as error:
            bbx_schema.verify_single_parent_chain(str(self.repo), branch, merge)
        self.assertEqual((error.exception.code, error.exception.exit_code), ("NON_LINEAR_COMMIT", 67))
        self.assertIn(f"Commit {merge} has 2 parents", str(error.exception))

    def test_chain_preflight_uses_no_git(self):
        with patch.object(subprocess, "run") as run:
            self.assertEqual(bbx_schema.verify_single_parent_chain(str(self.repo), self.base, self.base, True), [])
            for base, code, exit_code in (("bad", "BAD_SHA", 64), (self.base, "EMPTY_CHAIN", 66)):
                with self.subTest(base=base), self.assertRaises(bbx_schema.SchemaError) as error:
                    bbx_schema.verify_single_parent_chain(str(self.repo), base, self.base)
                self.assertEqual((error.exception.code, error.exception.exit_code), (code, exit_code))
            run.assert_not_called()

    def test_chain_failure_checks_ancestry_before_shape_and_depth(self):
        base, tip, parent, extra = (f"{idx:040x}" for idx in (0, 5001, 5000, 5002))
        long_chain = "\n".join(f"{idx:040x} {idx - 1:040x}" for idx in range(5001, 0, -1))
        cases = (
            (128, "", "NON_LINEAR_COMMIT"),
            (0, "", "NON_LINEAR_COMMIT"),
            (0, f"{parent} {base}", "NON_LINEAR_COMMIT"),
            (0, f"{tip} {parent} {extra}", "NON_LINEAR_COMMIT"),
            (0, f"{tip} {parent}\n{extra} {base}", "NON_LINEAR_COMMIT"),
            (0, f"{tip} {parent}", "NON_LINEAR_COMMIT"),
            (0, long_chain, "CHAIN_TOO_DEEP"),
            (0, f"{tip} {parent} {extra}\n" + long_chain.partition("\n")[2], "NON_LINEAR_COMMIT"),
        )
        for status, rows, failure in cases:
            for ancestor in (False, True):
                with self.subTest(ancestor=ancestor, failure=failure, status=status), \
                        patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], status, rows)), \
                        patch.object(git_fence, "_is_ancestor", return_value=ancestor) as ancestry:
                    with self.assertRaises(bbx_schema.SchemaError) as error:
                        bbx_schema.verify_single_parent_chain(str(self.repo), base, tip)
                    ancestry.assert_called_once_with(str(self.repo), base, tip)
                    self.assertEqual(error.exception.code, failure if ancestor else "NOT_ANCESTOR")
                    self.assertEqual(error.exception.exit_code, 67)
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, long_chain.partition("\n")[2],
        )), patch.object(git_fence, "_is_ancestor") as ancestry:
            accepted = bbx_schema.verify_single_parent_chain(str(self.repo), base, parent)
            self.assertEqual((len(accepted), accepted[-1]), (5000, parent))
            ancestry.assert_not_called()

    def test_range_batches_metadata_and_preserves_input_order_and_duplicates(self):
        first = self.commit("first")
        tip = self.commit("second", "--author=Other Agent <other@bbx.local>")
        requested = [tip, first, tip, first[:12]]
        with patch.object(subprocess, "check_output", wraps=subprocess.check_output) as output, \
                patch.object(bbx_schema, "validate_commit_message", wraps=bbx_schema.validate_commit_message) as validate:
            self.assertEqual(bbx_schema.validate_commit_range_schema(str(self.repo), []), [])
            output.assert_not_called()
            parsed = bbx_schema.validate_commit_range_schema(str(self.repo), requested, expected_module="core")
        output.assert_called_once_with(
            ["git", "-C", str(self.repo), "log", "--no-walk=unsorted", "--stdin", "-z", "--format=%H%x00%an%x00%ae%x00%B"],
            input="".join(csha + "\n" for csha in requested), text=True,
        )
        self.assertEqual([entry["sha"] for entry in parsed], requested)
        self.assertEqual([entry["author_email"] for entry in parsed], ["other@bbx.local", "fixture@bbx.local"] * 2)
        self.assertEqual([call.args[0] for call in validate.call_args_list], [commit_card("second"), commit_card("first")] * 2)

    def test_range_reports_the_first_invalid_commit_and_checks_author_before_body(self):
        self.git("commit", "--quiet", "--allow-empty", "-m", "invalid header")
        invalid_message = self.git("rev-parse", "HEAD")
        self.git("commit", "--quiet", "--allow-empty", "--author=Personal <personal@example.invalid>", "-m", "invalid header")
        invalid_author = self.git("rev-parse", "HEAD")
        for sequence, code in (
            ([invalid_message, invalid_author], "BAD_COMMIT_HEADER"),
            ([invalid_author, invalid_message], "PERSONAL_AUTHOR_FORBIDDEN"),
        ):
            with self.subTest(code=code), self.assertRaises(bbx_schema.SchemaError) as error:
                bbx_schema.validate_commit_range_schema(str(self.repo), sequence)
            self.assertEqual((error.exception.code, error.exception.exit_code), (code, 69))


    def test_audit_batches_transient_symlinks_and_tip_content_with_prevalidated_commits(self):
        data, docs, outside = (self.repo / path for path in ("data", "openspec", "outside"))
        for directory in (data, docs, outside):
            directory.mkdir()
        todo = b"TODO" + b"(codex)"
        debt = b"@coupling" + b"-debt"
        (data / "baseline.txt").write_bytes(todo)
        (outside / "baseline.txt").write_bytes(todo)
        base = self.commit("baseline text")

        escaping = data / "temp-link"
        escaping.symlink_to("../../outside")
        first = self.commit("add escaping symlink")
        error = bbx_schema._verify_safe_symlink_in_commit(str(self.repo), first, "data/temp-link")
        self.assertIn("SYMLINK_ESCAPE", error)
        self.assertEqual(bbx_schema._diff_trees_all_entries(str(self.repo), base, first), [
            ("A", "120000", "data/temp-link"),
        ])

        escaping.unlink()
        (data / "empty.txt").touch()
        (data / "binary.bin").write_bytes(b"\xff\x00" * (128 * 1024) + b"\n" + todo + b"\n")
        unusual = data / "file\twith\nseparators.txt"
        unusual.write_bytes(b"line one\r\n" + debt)
        (docs / "plan.md").write_bytes(todo)
        (outside / "changed.txt").write_bytes(todo)
        second = self.commit("delete symlink and add content")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},data/gitlink")
        self.git("commit", "--quiet", "-m", commit_card("add gitlink"))
        tip = self.git("rev-parse", "HEAD")
        sequence = (first, second, tip)
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn, \
                patch.object(git_fence, "verify_single_parent_chain") as verify:
            audit = bbx_schema.audit_commit_chain(str(self.repo), base, tip, ["data/**", "openspec/**"], [], commits=sequence)
        verify.assert_not_called()
        commands = [call.args[0][3:] for call in spawn.call_args_list]
        self.assertEqual([cmd for cmd in commands if cmd[0] == "cat-file"], [["cat-file", "--batch"]])
        self.assertIn(["-c", "core.quotepath=false", "ls-tree", "-r", "-z", tip], commands)
        self.assertFalse(any(cmd[0] == "show" for cmd in commands))
        self.assertEqual(audit["commits"], list(sequence))
        self.assertFalse(audit["ok"])
        self.assertEqual(audit["violations"], [
            f"[{first[:10]}] {error}",
            f"[{second[:10]}:A] OUT_OF_SCOPE: 'outside/changed.txt' is not covered by any Allowed Scope rule",
            f"[{tip[:10]}] SUBMODULE_FORBIDDEN: gitlink mode 160000 not permitted (data/gitlink)",
            f"RESIDUAL_TODO: data/baseline.txt:1:{todo.decode()}",
            f"RESIDUAL_TODO: data/binary.bin:2:{todo.decode()}",
            f"RESIDUAL_DEBT: {unusual.relative_to(self.repo)}:2:{debt.decode()}",
            f"RESIDUAL_TODO: outside/changed.txt:1:{todo.decode()}",
        ])

    def test_audit_empty_prevalidated_chain_and_no_pending_blobs(self):
        path = self.repo / "tracked.txt"
        path.write_text("content", encoding="utf-8")
        first = self.commit("add file")
        path.unlink()
        tip = self.commit("delete file")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as spawn, \
                patch.object(git_fence, "verify_single_parent_chain") as verify:
            with self.assertRaises(bbx_schema.SchemaError) as error:
                bbx_schema.audit_commit_chain(str(self.repo), first, tip, [path.name], [], commits=[])
            self.assertEqual((error.exception.code, error.exception.exit_code), ("EMPTY_CHAIN", 66))
            spawn.assert_not_called()
            audit = bbx_schema.audit_commit_chain(str(self.repo), first, tip, [path.name], [], commits=[tip])
            verify.assert_not_called()
        self.assertTrue(audit["ok"])
        self.assertFalse(any("cat-file" in call.args[0] for call in spawn.call_args_list))


class BatchBlobTests(unittest.TestCase):
    def test_blob_batch_frames_fragmented_binary_payloads_and_empty_files(self):
        class FragmentedRead(BytesIO):
            def read(self, size):
                return super().read(min(size, 2))

        first, empty = "a" * 40, "b" * 40
        proc = SimpleNamespace(
            stdin=BytesIO(), stdout=FragmentedRead(f"{first} blob 5\n".encode() + b"a\xff\x00b\n\n" + f"{empty} blob 0\n\n".encode()),
        )
        self.assertEqual(bbx_schema._read_batch_blob(proc, first), "a\ufffd\x00b\n")
        self.assertEqual(bbx_schema._read_batch_blob(proc, empty), "")
        self.assertEqual(proc.stdin.getvalue(), f"{first}\n{empty}\n".encode())

    def test_blob_batch_rejects_missing_object_and_invalid_frames(self):
        oid = "a" * 40
        cases = (
            (f"{oid} missing\n", ValueError, "Missing Git blob"),
            (f"{oid} blob -1\n", ValueError, "Invalid cat-file batch header"),
            (f"{oid} blob 0", ValueError, "Invalid cat-file batch header"),
            (f"{'b' * 40} blob 0\n", ValueError, "Invalid cat-file batch header"),
            (f"{oid} tree 0\n", ValueError, "Invalid cat-file batch header"),
            (f"{oid} blob 10\nshort", EOFError, "Incomplete cat-file batch payload"),
            (f"{oid} blob 0\n!", ValueError, "Missing cat-file batch payload terminator"),
            (f"{oid} blob 0\n", ValueError, "Missing cat-file batch payload terminator"),
        )
        for response, error, message in cases:
            with self.subTest(response=response), self.assertRaisesRegex(error, message):
                bbx_schema._read_batch_blob(SimpleNamespace(stdin=BytesIO(), stdout=BytesIO(response.encode())), oid)


class ScopeTests(unittest.TestCase):
    def test_sidecar_contains_no_python_modules(self):
        self.assertEqual(list(PANEL.rglob("*.py")), [])

    def test_allowed_scope_has_no_schema_smells(self):
        files = (
            SCRIPTS / "bbx_ctl.py", SCRIPTS / "plugin_hook.py", ROOT / "plugin/skills/bbx-panel/SKILL.md",
            Path(__file__).resolve(), *(path for path in PANEL.rglob("*") if path.is_file() and path.suffix != ".pyc"),
        )
        for path in files:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertNotRegex(path.read_text(encoding="utf-8"), SMELL_RE)
