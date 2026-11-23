"""Contract checks for the shared atlas renderer and pane snapshot."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "plugin" / "sidecars" / "bbx_panel" / "atlas_view.js"
PANEL_CORE = RENDERER.with_name("core.mjs")
CTL = ROOT / "plugin" / "scripts" / "bbx_ctl.py"

SAMPLE = {
    "layers": [
        {"id": "L0", "label": "操作入口", "why": "操作入口层", "ai_named": True},
        {"id": "L1", "label": "控制编排", "why": "编排层", "ai_named": True},
        {"id": "L2", "label": "核心2", "why": "", "ai_named": False},
        {"id": "L3", "label": "安全出站", "why": "安全层", "ai_named": True},
    ],
    "nodes": [
        {
            "id": node_id, "label": label, "tag": "",
            "layer": layer, "only_does": "", "never_does": "", "path": "",
            "hot": False, "active_goal": "", "unmapped": node_id == "capture",
        }
        for layer, node_id, label in [
            ("L0", "capture", "bbx-capture"),
            ("L0", "publisher", "plugin-release-publisher"),
            ("L0", "lead", "bbx-squad-lead-agent"),
            ("L0", "switcher", "desktop-proxy-switcher"),
            ("L1", "panel", "bbx-control-panel"),
            ("L1", "worktree", "squad-isolation-runtime"),
            ("L1", "hook", "lifecycle-telemetry-hook"),
            ("L2", "pool", "codex-pool-probe"),
            ("L2", "schema", "bbx-global-schema"),
            ("L3", "gateway", "codex-net-gateway"),
            ("L3", "guards", "unified-security-guards"),
            ("L3", "triage", "scheduled-triage-mailer"),
        ]
    ],
    "edges": [
        {"from": start, "to": end}
        for start, end in [
            ("capture", "pool"), ("publisher", "panel"), ("panel", "pool"),
            ("panel", "schema"), ("publisher", "hook"), ("switcher", "gateway"),
            ("lead", "pool"), ("lead", "worktree"), ("worktree", "schema"),
            ("worktree", "guards"), ("pool", "gateway"), ("pool", "guards"),
            ("schema", "guards"), ("hook", "guards"), ("hook", "triage"),
        ]
    ],
    "pruned_count": 1,
    "source_mode": "hybrid",
}

NODE_SETUP = """
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const graph = JSON.parse(fs.readFileSync(0, 'utf8'));
globalThis.window = {};
vm.runInThisContext(fs.readFileSync(process.argv[1], 'utf8'));
const atlas = window.BBXAtlas;
"""


class RendererTests(unittest.TestCase):
    def node(self, script):
        result = subprocess.run(
            ["node", "-e", NODE_SETUP + script, str(RENDERER)],
            input=json.dumps(SAMPLE), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_renderer_loads_without_document(self):
        self.node("""
assert.deepEqual(Object.keys(window), ['BBXAtlas']);
assert.deepEqual(Object.keys(atlas).sort(), ['corridorCounts', 'exportHtml', 'render', 'trace']);
assert.ok(Object.values(atlas).every((value) => typeof value === 'function'));
""")

    def test_trace_uses_shortest_node_distances_and_edge_hops(self):
        self.node("""
const trace = atlas.trace(graph, 'panel');
assert.deepEqual(Object.fromEntries(trace.up), { panel: 0, publisher: 1 });
assert.deepEqual(Object.fromEntries(trace.down), { panel: 0, pool: 1, schema: 1, gateway: 2, guards: 2 });
assert.deepEqual(Object.fromEntries(trace.upE), { 1: 1 });
assert.deepEqual(Object.fromEntries(trace.downE), { 2: 1, 3: 1, 10: 2, 11: 2, 12: 2 });
assert.equal(atlas.trace(graph, 'absent').down.size, 0);

graph.edges.push({ from: 'guards', to: 'panel' }, { from: 'panel', to: 'guards' });
const cycle = atlas.trace(graph, 'panel');
assert.equal(cycle.down.get('panel'), 0);
assert.equal(cycle.down.get('guards'), 1);
assert.equal(cycle.downE.get(15), 2);
assert.equal(cycle.upE.get(15), 1);
""")

    def test_corridors_count_every_crossed_layer(self):
        self.node("""
assert.deepEqual(atlas.corridorCounts(graph), [6, 9, 7]);
graph.edges.push({ from: 'gateway', to: 'publisher' }, { from: 'panel', to: 'hook' });
assert.deepEqual(atlas.corridorCounts(graph), [7, 10, 8]);
assert.deepEqual(atlas.corridorCounts({ layers: [], nodes: [], edges: [] }), []);
""")

    def test_export_is_self_contained_and_escapes_script_data(self):
        self.node(r"""
const payload = '</script><script>throw "injected"</script> & <';
graph.nodes[0].label = payload;
const html = atlas.exportHtml(graph);
assert.ok(html.includes('(' + bbxAtlasModule.toString() + ')()'));
assert.ok(!html.includes(payload));
assert.ok(html.includes('\\u003c/script>\\u003cscript>'));
assert.match(html, /\\u003c"/);
assert.doesNotMatch(html, /<script\b[^>]+src=/i);
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/gi)];
assert.equal(scripts.length, 1);

let rendered = false;
let exportedApi;
Object.defineProperty(window, 'BBXAtlas', {
  get() { return exportedApi; },
  set(api) {
    exportedApi = api;
    api.render = (root, received) => {
      assert.equal(root, 'atlas');
      assert.deepEqual(received, graph);
      rendered = true;
    };
  },
});
globalThis.document = { getElementById: (id) => id };
vm.runInThisContext(scripts[0][1]);
assert.ok(rendered);
""")


class PaneSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.root / "fixture workspace"
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True, capture_output=True)
        self.env = {
            **os.environ,
            "CODEX_BLACKBOX_CONFIG_DIR": str(self.root / "config"),
            "CODEX_BLACKBOX_LOG_DIR": str(self.root / "logs"),
            "CODEX_BLACKBOX_SELFTEST": "1",
            "CODEX_BLACKBOX_PLUGIN_LINK": str(CTL.parents[1]),
            "BBX_AGY_DATA_DIR": str(self.root / "host"),
            "ANTIGRAVITY_CONVERSATION_ID": "",
        }

    def ctl(self, command, *args):
        result = subprocess.run(
            [sys.executable, "-B", str(CTL), command, "--workspace", str(self.workspace), *args],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_autopilot_cli_persists_and_reports_state(self):
        for args, expected in (
            (("--state", "status"), False), (("--state", "on"), True), (("--state", "on"), True),
            (("--state", "status"), True), (("--state", "toggle"), False), ((), True),
            (("--state", "off"), False), (("--state", "status"), False),
        ):
            with self.subTest(args=args):
                self.assertIs(self.ctl("autopilot", *args)["autopilot"], expected)
        self.assertIs(self.ctl("status")["autopilot"], False)

    def test_live_toggle_calls_the_workspace_cli(self):
        script = """
import assert from 'node:assert/strict';
const { handleToggle } = await import(process.argv[1]);
const input = { workspaceUri: process.argv[2], target: 'autopilot' };
assert.deepEqual(handleToggle({ ...input, state: 'bad' }), { ok: false, error: 'INVALID_AUTOPILOT_STATE' });
assert.deepEqual(handleToggle({ target: 'autopilot' }), { ok: false, error: 'NO_ACTIVE_WORKSPACE' });
assert.deepEqual(handleToggle({ ...input, state: 'on' }), { ok: true, autopilot: true, paused: false });
const paused = handleToggle({ workspaceUri: input.workspaceUri, mode: 'paused' });
assert.equal(paused.status.paused, true);
assert.deepEqual(handleToggle({ ...input, state: 'status' }), { ok: true, autopilot: true, paused: true });
"""
        result = subprocess.run(
            ["node", "--input-type=module", "-e", script, PANEL_CORE.as_uri(), self.workspace.as_uri()],
            env=self.env, capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIs(self.ctl("status")["autopilot"], True)

    def test_render_ui_inlines_renderer_without_workspace_paths_or_redundant_data(self):
        (self.workspace / "ARCHITECTURE.md").write_text("| demo | ready | Parses files | Publishes nothing | Input |\n")
        self.ctl("autopilot", "--state", "on")
        inline, pane = (self.root / name for name in ("inline.html", "pane.html"))
        status = self.ctl("render-ui", "--inline-out", str(inline), "--pane-out", str(pane))["status"]
        self.assertEqual(status["atlas_modules"][0]["module_id"], "demo")
        self.assertIs(status["autopilot"], True)

        html = pane.read_text(encoding="utf-8")
        renderer = RENDERER.read_text(encoding="utf-8").replace("</", "<\\/")
        self.assertIn(f"<script>{renderer}</script>", html)
        self.assertIn("S.atlas_graph", html)
        self.assertNotIn("__BBX_ATLAS_VIEW_JS__", html)
        for snapshot in (html, inline.read_text(encoding="utf-8")):
            self.assertNotIn(str(self.workspace), snapshot)
            data = json.loads(snapshot.split("const S = ", 1)[1].splitlines()[0].removesuffix(";"))
            self.assertIs(data["autopilot"], True)
            self.assertNotIn("atlas_modules", data)
            self.assertNotIn("open_tickets", data)
        self.assertNotIn("atlas_graph", data)
        self.assertEqual(data["atlas_summary"]["node_count"], len(status["atlas_graph"]["nodes"]))


if __name__ == "__main__":
    unittest.main()
