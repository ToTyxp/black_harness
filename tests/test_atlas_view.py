"""Contract checks for the shared atlas renderer, pane snapshot and live panel."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))

from guards.defaults import ATLAS_DISPLAY_TEXT_LIMIT, DEFAULT_WORKSPACE_AUTOPILOT, DEFAULT_WORKSPACE_PAUSED


RENDERER = ROOT / "plugin" / "sidecars" / "bbx_panel" / "atlas_view.js"
PANEL_MAIN = RENDERER.with_name("main.mjs")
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

ATLAS_DOM = r"""
function rect(left, top, width, height) {
  return { left, top, width, height, right: left + width, bottom: top + height };
}

class Element {
  constructor(tagName) {
    this.tagName = tagName;
    this.className = '';
    this.attributes = new Map();
    this.children = [];
    this.listeners = new Map();
    this.style = {};
    this.ownerDocument = doc;
    this.classList = {
      contains: (name) => this.className.split(' ').includes(name),
      toggle: (name, force) => {
        const classes = new Set(this.className.split(' ').filter(Boolean));
        if (force) classes.add(name);
        else classes.delete(name);
        this.className = [...classes].join(' ');
      },
    };
  }

  append(...children) {
    for (const child of children) {
      if (child instanceof Element) {
        if (child.tagName === '#fragment') {
          this.append(...child.children);
          continue;
        }
        child.parent = this;
      }
      this.children.push(child);
    }
  }

  replaceChildren(...children) {
    this.children = [];
    this.append(...children);
  }

  get childElementCount() {
    return this.children.filter((child) => child instanceof Element).length;
  }

  get textContent() {
    return this.children.map((child) => child instanceof Element ? child.textContent : child).join('');
  }

  set textContent(value) { this.replaceChildren(String(value)); }
  setAttribute(name, value) { this.attributes.set(name, String(value)); }
  addEventListener(name, listener) { this.listeners.set(name, listener); }

  dispatch(name) {
    let stopped = false;
    const event = { stopPropagation() { stopped = true; } };
    for (let element = this; element; element = element.parent) {
      element.listeners.get(name)?.(event);
      if (stopped || name !== 'click') break;
    }
  }

  getBoundingClientRect() {
    if (this.classList.contains('bbx-atlas-row')) {
      const rows = this.parent.children;
      const index = rows.indexOf(this);
      const top = rows.slice(0, index + 1).reduce(
        (y, row) => y + (parseInt(row.style.marginTop, 10) || 0), index * 48,
      );
      return rect(0, top, 600, 48);
    }
    if (this.classList.contains('bbx-atlas-wrap')) {
      return rect(48, this.parent.getBoundingClientRect().top, 542, 48);
    }
    if (this.tagName === 'button') {
      const { left, top } = this.parent.getBoundingClientRect();
      return rect(left + this.parent.children.indexOf(this) * 110, top + 8, 95, 32);
    }
    return rect(0, 0, 600, 480);
  }
}

const doc = {
  createElement: (tag) => new Element(tag),
  createElementNS: (_, tag) => new Element(tag),
  createDocumentFragment: () => new Element('#fragment'),
};

function byClass(name, root = host) {
  return root.children.filter((child) => child instanceof Element).flatMap((child) => [
    ...(child.classList.contains(name) ? [child] : []), ...byClass(name, child),
  ]);
}

const host = new Element('div');
const renderedText = (name, root) => byClass(name, root).map((element) => element.textContent);
const summary = () => renderedText('bbx-atlas-summary').join('');
const pillFor = (label) => byClass('bbx-atlas-pill').find((pill) =>
  renderedText('bbx-atlas-name', pill)[0] === label);
"""


class RendererTests(unittest.TestCase):
    def node(self, script):
        result = subprocess.run(
            ["node", "-e", NODE_SETUP + script, str(RENDERER)],
            input=json.dumps(SAMPLE), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def dom(self, script):
        self.node(ATLAS_DOM + script)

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

    def test_hybrid_drift_uses_legacy_node_counts_when_totals_are_missing(self):
        self.dom(r"""
delete graph.source_mode;
const [capture, publisher, lead] = graph.nodes;
publisher.unmapped = true;
publisher.tag = '发布组件';
atlas.render(host, graph);

const outline = byClass('bbx-atlas-outline');
assert.equal(outline.length, 1);
assert.equal(outline[0].parent.textContent, '未登记');
assert.match(host.children[0].textContent, /\.bbx-atlas-pill\.unmapped\s*\{\s*border-style:\s*dashed/);
const capturePill = pillFor(capture.label);
const publisherPill = pillFor(publisher.label);
assert.ok(capturePill.classList.contains('unmapped'));
assert.ok(publisherPill.classList.contains('unmapped'));
assert.ok(!pillFor(lead.label).classList.contains('unmapped'));
assert.deepEqual(renderedText('bbx-atlas-tag', capturePill), ['未登记']);
assert.deepEqual(renderedText('bbx-atlas-tag', publisherPill), ['发布组件 · 未登记']);
const overview = '4 层 · 已登记 10 个 · 未登记 2 个 · 15 条连线 · 已剪除 1 条失效登记';
assert.equal(summary(), overview);

publisherPill.dispatch('mouseenter');
assert.equal(byClass('bbx-atlas-focus-name')[0].textContent, publisher.label);
assert.match(renderedText('bbx-atlas-details')[0], /未登记新模块 · 尚未登记职责边界/);
publisherPill.dispatch('mouseleave');
assert.equal(summary(), overview);
""")

    def test_hybrid_without_drift_hides_legend_item(self):
        self.dom("""
graph.nodes[0].unmapped = false;
graph.nodes[0].tag = '采集';
graph.registered_count = '20';
graph.unmapped_count = 0;
graph.pruned_count = 0;
atlas.render(host, graph);

assert.equal(byClass('bbx-atlas-legend').length, 1);
assert.equal(byClass('bbx-atlas-outline').length, 0);
assert.equal(byClass('unmapped').length, 0);
assert.equal(byClass('bbx-atlas-standalone').length, 0);
assert.deepEqual(renderedText('bbx-atlas-tag', pillFor(graph.nodes[0].label)), ['采集']);
assert.equal(summary(), '4 层 · 已登记 12 个 · 未登记 0 个 · 15 条连线');
""")

    def test_hybrid_reports_totals_and_folded_modules_on_a_capped_graph(self):
        self.dom("""
graph.layers = graph.layers.slice(0, 1);
graph.nodes = Array.from({ length: 24 }, (_, index) => ({
  id: String(index), label: '模块 ' + index, layer: 'L0',
  tag: index >= 7 ? '未登记' : '', unmapped: index >= 7,
}));
graph.edges = [];
graph.registered_count = 9;
graph.unmapped_count = 22;
atlas.render(host, graph);

assert.equal(byClass('bbx-atlas-pill').length, 24);
assert.equal(byClass('unmapped').length, 17);
assert.equal(byClass('bbx-atlas-outline').length, 1);
assert.deepEqual(renderedText('bbx-atlas-tag', pillFor('模块 7')), ['未登记']);
assert.equal(summary(), '1 层 · 已登记 9 个 · 未登记 22 个 · 0 条连线 · 已剪除 1 条失效登记' +
  ' · 另有 5 个未登记已折叠（可运行 /bbx-map 查看）（图内展示 24 个）');
""")

    def test_code_only_describes_discovery_without_drift_styling(self):
        self.dom(r"""
graph.source_mode = 'code_only';
graph.nodes.forEach((node) => { node.unmapped = true; });
const [capture, publisher, lead] = graph.nodes;
publisher.tag = '未登记';
lead.tag = '编队入口';
lead.only_does = '仅登记时展示的职责';
graph.unmapped_count = 27;
atlas.render(host, graph);

assert.equal(byClass('bbx-atlas-outline').length, 0);
assert.equal(byClass('unmapped').length, 0);
assert.deepEqual(renderedText('bbx-atlas-tag', pillFor(capture.label)), ['自动发现']);
assert.deepEqual(renderedText('bbx-atlas-tag', pillFor(publisher.label)), ['自动发现']);
assert.equal(pillFor(publisher.label).title, publisher.label + ' · 自动发现');
assert.deepEqual(renderedText('bbx-atlas-tag', pillFor(lead.label)), ['编队入口']);
assert.equal(summary(), '4 层 · 自动发现 27 个 · 15 条连线 · 未读取到模块登记（图内展示 12 个）');

pillFor(lead.label).dispatch('click');
assert.equal(byClass('bbx-atlas-focus-name')[0].textContent, lead.label);
assert.match(renderedText('bbx-atlas-details')[0], /自动发现模块 · 尚未登记职责边界/);
assert.doesNotMatch(renderedText('bbx-atlas-details')[0], /仅登记时展示的职责/);
pillFor(lead.label).dispatch('click');

graph.unmapped_count = 0;
atlas.render(host, graph);
assert.equal(summary(), '4 层 · 自动发现 12 个 · 15 条连线 · 未读取到模块登记');
""")

    def test_doc_only_shows_registration_and_documented_responsibilities(self):
        self.dom(r"""
graph.source_mode = 'doc_only';
graph.edges = [];
graph.layers = graph.layers.slice(0, 1);
graph.nodes = graph.nodes.slice(0, 2);
const [capture, publisher] = graph.nodes;
capture.tag = '采集';
publisher.only_does = '打包插件';
publisher.never_does = '修改模块';
graph.registered_count = 2;
graph.unmapped_count = 1;
atlas.render(host, graph);

assert.equal(byClass('bbx-atlas-outline').length, 0);
assert.equal(byClass('unmapped').length, 0);
assert.deepEqual(renderedText('bbx-atlas-tag', pillFor(capture.label)), ['采集']);
assert.equal(summary(), '1 层 · 已登记 2 个 · 仅文档视图');

pillFor(publisher.label).dispatch('click');
assert.match(renderedText('bbx-atlas-details')[0], /只管：打包插件 ｜ 不管：修改模块/);
""")

    def test_code_and_doc_only_report_totals_on_a_capped_graph(self):
        self.dom("""
graph.layers = graph.layers.slice(0, 1);
graph.edges = [];
const cases = [
  ['code_only', '1 层 · 自动发现 27 个 · 0 条连线 · 未读取到模块登记（图内展示 24 个）'],
  ['doc_only', '1 层 · 已登记 27 个 · 仅文档视图（图内展示 24 个）'],
];
for (const [mode, expected] of cases) {
  const isCodeOnly = mode === 'code_only';
  graph.source_mode = mode;
  graph.nodes = Array.from({ length: 24 }, (_, index) => ({
    id: String(index), label: '模块 ' + index, layer: 'L0', unmapped: isCodeOnly,
  }));
  graph.registered_count = isCodeOnly ? 0 : 27;
  graph.unmapped_count = isCodeOnly ? 27 : 0;
  atlas.render(host, graph);

  assert.equal(byClass('bbx-atlas-pill').length, 24, mode);
  assert.equal(summary(), expected, mode);
}
""")

    def test_standalone_modules_share_stage_interactions_and_use_visible_layers(self):
        self.dom(r"""
const senders = ['panel', 'worktree', 'hook'];
const receivers = ['gateway', 'guards'];
graph.edges = senders.flatMap((from) => receivers.map((to) => ({ from, to })));
const nodeIds = ['capture', 'pool', ...senders, ...receivers];
graph.nodes = graph.nodes.filter(({ id }) => nodeIds.includes(id));
const capture = graph.nodes.find(({ id }) => id === 'capture');
capture.path = 'capture/';
capture.active_goal = '采集地图样例';
atlas.render(host, graph);

const [stage] = byClass('bbx-atlas-stage');
const [section] = byClass('bbx-atlas-standalone');
const [hud] = byClass('bbx-atlas-hud');
assert.deepEqual(stage.parent.children.slice(-3), [stage, section, hud]);
assert.deepEqual(renderedText('bbx-atlas-standalone-title', section), ['独立模块 · 2 个（无静态调用连线）']);
assert.deepEqual(renderedText('bbx-atlas-name', section), ['bbx-capture', 'codex-pool-probe']);
assert.deepEqual(renderedText('bbx-atlas-layer-label', stage), ['控制编排', '安全出站']);
assert.equal(byClass('bbx-atlas-lane', stage).length, 2);
assert.equal(byClass('bbx-atlas-pill', stage).length, 5);
assert.ok(!byClass('bbx-atlas-pill', stage).includes(pillFor(capture.label)));
assert.deepEqual(atlas.corridorCounts(graph), [0, 6, 6]);
assert.equal(byClass('bbx-atlas-row', stage)[1].style.marginTop, '42px');

const wires = stage.children.find((element) => element.tagName === 'svg');
const paths = wires.children.find((element) => element.tagName === 'g').children
  .filter((element) => element.tagName === 'path');
assert.equal(paths.length, graph.edges.length);
for (const path of paths) assert.match(path.attributes.get('d'), /^M [-\d.]+ [-\d.]+ [LQ][-\d. LQ]+$/);
const overview = '2 层 · 已登记 6 个 · 未登记 1 个 · 6 条连线 · 已剪除 1 条失效登记';
assert.equal(summary(), overview);

const standalonePill = pillFor(capture.label);
const wiredPill = pillFor('bbx-control-panel');
wiredPill.dispatch('click');
assert.ok(wiredPill.classList.contains('focus'));
assert.ok(standalonePill.classList.contains('dim'));
standalonePill.dispatch('mouseenter');
assert.ok(standalonePill.classList.contains('focus'));
assert.ok(wiredPill.classList.contains('dim'));
assert.equal(standalonePill.attributes.get('aria-pressed'), 'false');
standalonePill.dispatch('mouseleave');
assert.ok(wiredPill.classList.contains('focus'));
assert.ok(standalonePill.classList.contains('dim'));

standalonePill.dispatch('click');
assert.ok(standalonePill.classList.contains('focus'));
assert.ok(!standalonePill.classList.contains('dim'));
assert.ok(wiredPill.classList.contains('dim'));
assert.equal(standalonePill.attributes.get('aria-pressed'), 'true');
assert.equal(wiredPill.attributes.get('aria-pressed'), 'false');
assert.deepEqual(renderedText('bbx-atlas-focus-name'), [capture.label]);
assert.match(renderedText('bbx-atlas-details')[0], /未登记新模块 · 尚未登记职责边界/);
assert.deepEqual(renderedText('bbx-atlas-meta'), ['↑0 ↓0· capture/']);
assert.deepEqual(renderedText('bbx-atlas-goal'), ['编队在途：采集地图样例']);

atlas.render(host, graph);
assert.ok(pillFor(capture.label).classList.contains('focus'));
byClass('bbx-atlas')[0].dispatch('click');
assert.equal(byClass('focus').length, 0);
assert.equal(byClass('dim').length, 0);
assert.equal(summary(), overview);
""")

    def test_graph_without_edges_keeps_every_module_in_its_single_layer(self):
        self.dom("""
graph.layers = graph.layers.slice(0, 1);
graph.nodes = graph.nodes.filter(({ layer }) => layer === 'L0');
graph.edges = [];
atlas.render(host, graph);

assert.equal(byClass('bbx-atlas-standalone').length, 0);
const [stage] = byClass('bbx-atlas-stage');
assert.equal(byClass('bbx-atlas-row', stage).length, 1);
assert.deepEqual(renderedText('bbx-atlas-name', stage), graph.nodes.map(({ label }) => label));
assert.match(summary(), /^1 层 · 已登记 3 个 · 未登记 1 个 · 0 条连线/);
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

    def test_status_returns_all_slash_commands(self):
        commands = self.ctl("status")["slash_commands"]
        self.assertEqual(
            [entry["cmd"] for entry in commands],
            ["/bbx-panel", "/bbx-auto", "/bbx-map", "/bbx-plan-max"],
        )

    def test_autopilot_cli_persists_and_reports_state(self):
        self.assertIs(self.ctl("status")["autopilot"], DEFAULT_WORKSPACE_AUTOPILOT)
        self.ctl("autopilot", "--state", "off")
        for args, expected in (
            (("--state", "status"), False), (("--state", "on"), True), (("--state", "on"), True),
            (("--state", "status"), True), (("--state", "toggle"), False), ((), True),
            (("--state", "off"), False), (("--state", "status"), False),
        ):
            with self.subTest(args=args):
                self.assertIs(self.ctl("autopilot", *args)["autopilot"], expected)
        self.assertIs(self.ctl("status")["autopilot"], False)

    def test_autopilot_route_and_live_switch(self):
        private_path = str(self.root / "live-atlas-input")
        (self.workspace / "worker.py").touch()
        subprocess.run(["git", "-C", str(self.workspace), "add", "worker.py"], check=True, capture_output=True)
        (self.workspace / "ARCHITECTURE.md").write_text(
            f"| demo | ready | Reads `{private_path}` using `worker.py` | none | local |\n", encoding="utf-8",
        )
        script = r"""
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { SourceTextModule, SyntheticModule, runInNewContext } from 'node:vm';

const pages = new Map();
const routes = new Map();
const sdk = {
  SidecarApp: class {
    page(path, handler) { pages.set(path, handler); }
    api(path, handler, method = 'POST') { routes.set(path, { handler, method }); }
    run() {}
  },
  Response: class { constructor(body) { this.body = body; } },
};
const mainUrl = new URL(process.argv[1]);
const main = new SourceTextModule(readFileSync(mainUrl, 'utf8'), {
  initializeImportMeta(meta) { meta.url = mainUrl.href; },
});
await main.link(async (specifier) => {
  const exports = specifier === 'sidecar_sdk' ? sdk : await import(new URL(specifier, mainUrl).href);
  return new SyntheticModule(Object.keys(exports), function () {
    for (const [name, value] of Object.entries(exports)) this.setExport(name, value);
  });
});
await main.evaluate();

function post(path, body) {
  assert.equal(routes.get(path)?.method, 'POST', path);
  return routes.get(path).handler(body);
}
const workspaceUri = process.argv[2];
const status = post('/api/status', { workspaceUri });
assert.equal(status.ok, true);
const [defaultAutopilot, defaultPaused] = JSON.parse(process.argv[4]);
assert.equal(status.status.autopilot, defaultAutopilot);
assert.equal(status.status.paused, defaultPaused);
assert.deepEqual(status.status.atlas_graph.nodes.map(({ label }) => label), ['demo']);
assert.equal(Object.hasOwn(status.status, 'atlas_modules'), false);
assert.ok(!JSON.stringify(status).includes(process.argv[3]));

const autopilot = (state) => post('/api/autopilot', { workspaceUri, state });
assert.deepEqual(autopilot('bad'), { ok: false, error: 'INVALID_AUTOPILOT_STATE' });
assert.deepEqual(post('/api/autopilot', {}), { ok: false, error: 'NO_ACTIVE_WORKSPACE' });
assert.deepEqual(post('/api/toggle', { workspaceUri, target: 'autopilot', state: 'on' }),
                 { ok: false, error: 'INVALID_MODE' });

const elements = new Map();
function createElement() {
  const classes = new Set();
  return {
    attributes: new Map(), events: new Map(), children: [], style: { setProperty() {} },
    set id(id) { elements.set(id, this); },
    get childElementCount() { return this.children.length; },
    setAttribute(name, value) { this.attributes.set(name, value); },
    addEventListener(name, callback) { this.events.set(name, callback); },
    append(...children) { this.children.push(...children); },
    appendChild(child) { this.append(child); },
    replaceChildren() { this.children = []; },
    classList: {
      add(name) { classes.add(name); },
      remove(name) { classes.delete(name); },
      contains(name) { return classes.has(name); },
      toggle(name, force = !classes.has(name)) {
        if (force) classes.add(name);
        else classes.delete(name);
        return force;
      },
    },
  };
}
for (const [, id] of pages.get('/')().matchAll(/\bid="([^"]+)"/g)) elements.set(id, createElement());
const requests = [];
runInNewContext(routes.get('/app.js').handler().body, {
  document: { documentElement: createElement(), getElementById: (id) => elements.get(id), createElement },
  location: { search: '' }, URLSearchParams, setTimeout() {}, clearTimeout() {},
  window: {
    BBXAtlas: { render() {} },
    sidecar: {
      workspaceUris: [workspaceUri],
      async fetch(path, options) {
        const body = JSON.parse(options.body);
        requests.push({ path, method: options.method, body });
        return { ok: true, json: async () => post(path, body) };
      },
    },
  },
});
await new Promise(setImmediate);
const button = elements.get('autopilot-toggle');
assert.equal(button.disabled, false);
assert.equal(button.attributes.get('aria-pressed'), String(defaultAutopilot));
assert.equal(button.classList.contains('on'), defaultAutopilot && !defaultPaused);
assert.equal(autopilot('off').autopilot, false);
assert.equal(post('/api/toggle', { workspaceUri, mode: 'active' }).status.paused, false);
await elements.get('refresh-btn').events.get('click')();
assert.equal(button.attributes.get('aria-pressed'), 'false');
const click = button.events.get('click');
const enabling = click();
assert.equal(button.disabled, true);
await enabling;
assert.equal(button.disabled, false);
assert.equal(button.attributes.get('aria-pressed'), 'true');
assert.ok(button.classList.contains('on'));
assert.deepEqual(autopilot('status'), { ok: true, autopilot: true, paused: false });

assert.equal(post('/api/toggle', { workspaceUri, mode: 'paused' }).status.paused, true);
await elements.get('refresh-btn').events.get('click')();
assert.equal(button.attributes.get('aria-pressed'), 'true');
assert.ok(!button.classList.contains('on'));
await click();
assert.equal(button.attributes.get('aria-pressed'), 'false');
assert.deepEqual(requests.filter(({ path }) => path === '/api/autopilot'), ['on', 'off'].map((state) => ({
  path: '/api/autopilot', method: 'POST', body: { workspaceUri, conversationId: '', state },
})));
"""
        result = subprocess.run(
            ["node", "--experimental-vm-modules", "--input-type=module", "-e", script,
             PANEL_MAIN.as_uri(), self.workspace.as_uri(), private_path,
             json.dumps([DEFAULT_WORKSPACE_AUTOPILOT, DEFAULT_WORKSPACE_PAUSED])],
            env=self.env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        status = self.ctl("status")
        self.assertIs(status["autopilot"], False)
        self.assertIs(status["paused"], True)

    def test_render_ui_inlines_renderer_without_workspace_paths_or_redundant_data(self):
        private_input = str(self.root / "private-input")
        private_output = r"C:\private\atlas-output"
        private_flow = str(self.workspace / "private-flow")
        private_label = "/local/module-label"
        private_status = "/local/module-status"
        description = f"Parses `{private_input}`. " + "Dispatches jobs. " * (ATLAS_DISPLAY_TEXT_LIMIT // 17 + 1)
        (self.workspace / "worker.py").write_text("", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "worker.py"], check=True, capture_output=True)
        (self.workspace / "ARCHITECTURE.md").write_text(
            f"| demo | ready | {description}`worker.py` | Publishes nothing to `{private_output}` | "
            f"Input `{private_flow}` |\n| auxiliary {private_label} | {private_status} | none | none | local |\n",
            encoding="utf-8",
        )
        self.ctl("autopilot", "--state", "on")
        inline, pane = (self.root / name for name in ("inline.html", "pane.html"))
        status = self.ctl("render-ui", "--inline-out", str(inline), "--pane-out", str(pane))["status"]
        primary, auxiliary = status["atlas_modules"]
        self.assertEqual((primary["module_id"], primary["status"]), ("demo", "ready"))
        self.assertEqual(len(primary["only_does"]), ATLAS_DISPLAY_TEXT_LIMIT)
        self.assertEqual((auxiliary["module_id"], auxiliary["status"]), ("auxiliary", ""))
        node, = status["atlas_graph"]["nodes"]
        self.assertEqual(node["label"], "demo")
        self.assertFalse(node["unmapped"])
        for path in (private_input, private_output, private_flow, private_label, private_status):
            self.assertNotIn(json.dumps(path)[1:-1], json.dumps(status))
        self.assertIs(status["autopilot"], True)

        html = pane.read_text(encoding="utf-8")
        renderer = RENDERER.read_text(encoding="utf-8").replace("</", "<\\/")
        self.assertIn(f"<script>{renderer}</script>", html)
        self.assertIn("S.atlas_graph", html)
        self.assertNotIn("__BBX_ATLAS_VIEW_JS__", html)
        for snapshot in (html, inline.read_text(encoding="utf-8")):
            self.assertNotIn(str(self.workspace), snapshot)
            data = json.loads(snapshot.split("const S = ", 1)[1].splitlines()[0].removesuffix(";"))
            for path in (private_input, private_output):
                self.assertNotIn(json.dumps(path)[1:-1], json.dumps(data))
            self.assertIs(data["autopilot"], True)
            self.assertNotIn("atlas_modules", data)
            self.assertNotIn("open_tickets", data)
        self.assertNotIn("atlas_graph", data)
        self.assertEqual(data["atlas_summary"]["node_count"], len(status["atlas_graph"]["nodes"]))


if __name__ == "__main__":
    unittest.main()
