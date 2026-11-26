"""Contract checks for the shared atlas renderer, pane snapshot and live panel."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))

from guards.defaults import (
    ATLAS_DISPLAY_TEXT_LIMIT,
    DEFAULT_WORKSPACE_AUTOPILOT,
    DEFAULT_WORKSPACE_PAUSED,
    UI_FONT_SIZE_SPEC,
    normalize_ui_font_size,
)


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

NODE_DOM = r"""
function makeDocument(html = '', view = {}, geometry = () => ({ width: 0 })) {
  const ids = new Map();
  class Element {
    constructor(tagName, namespaceURI) {
      this.tagName = tagName;
      this.namespaceURI = namespaceURI;
      this.ownerDocument = document;
      this.children = [];
      this.attributes = new Map();
      this.events = new Map();
      this.className = '';
      this.hidden = false;
      this.value = '';
      this.text = '';
      this.style = { setProperty(name, value) { this[name] = value; } };
      this.classList = {
        contains: (name) => this.className.split(/\s+/).includes(name),
        toggle: (name, force = !this.classList.contains(name)) => {
          const classes = new Set(this.className.split(/\s+/).filter(Boolean));
          if (force) classes.add(name);
          else classes.delete(name);
          this.className = [...classes].join(' ');
          return force;
        },
        add: (name) => this.classList.toggle(name, true),
        remove: (name) => this.classList.toggle(name, false),
      };
    }
    set id(value) { ids.set(value, this); }
    get childElementCount() { return this.children.filter((child) => child instanceof Element).length; }
    get textContent() {
      return this.text + this.children.map((child) => child.textContent ?? child).join('');
    }
    set textContent(value) { this.text = String(value ?? ''); this.children = []; }
    setAttribute(name, value) {
      this.attributes.set(name, String(value));
      if (name === 'class') this.className = value;
    }
    getAttribute(name) { return this.attributes.get(name) ?? null; }
    addEventListener(name, callback) { this.events.set(name, callback); }
    append(...children) {
      for (const child of children) {
        if (child.tagName === '#fragment') {
          this.append(...child.children);
          child.children = [];
        } else {
          this.children.push(child);
          if (child instanceof Element) child.parentElement = this;
        }
      }
    }
    appendChild(child) { this.append(child); }
    replaceChildren(...children) { this.textContent = ''; this.append(...children); }
    getBoundingClientRect() { return geometry(this); }
  }
  const document = {
    defaultView: view,
    createElement: (tag) => new Element(tag),
    createElementNS: (namespace, tag) => new Element(tag, namespace),
    createDocumentFragment: () => new Element('#fragment'),
    getElementById: (id) => ids.get(id),
  };
  document.documentElement = document.createElement('html');
  for (const [, tag, attrs, id, rest] of html.matchAll(/<(\w+)\b([^<>]*?)\bid="([^"]+)"([^<>]*)>/g)) {
    const el = document.createElement(tag);
    el.id = id;
    el.className = (attrs + rest).match(/\bclass="([^"]*)"/)?.[1] ?? '';
    el.hidden = /(?:^|\s)hidden(?:\s|$)/.test((attrs + rest).replace(/"[^"]*"/g, ''));
    const tail = html.slice(html.indexOf('id="' + id + '"') + id.length + 5);
    el.textContent = tail.match(/^[^>]*>([^<]*)<\/\w+>/)?.[1] ?? '';
  }
  return document;
}

function findAll(root, predicate) {
  if (!root?.children) return [];
  return [...(predicate(root) ? [root] : []), ...root.children.flatMap((child) => findAll(child, predicate))];
}
"""

PANEL_SETUP = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const fixture = JSON.parse(fs.readFileSync(0, 'utf8'));
const panelDir = process.argv[1];
const readPanel = (name) => fs.readFileSync(path.join(panelDir, name), 'utf8');

async function startPanel(status, { navigator = {}, localPrefs = null, apis = {} } = {}) {
  const document = makeDocument(readPanel('index.html'));
  const timers = new Map();
  const window = {
    BBXAtlas: { render() {} },
    sidecar: {
      async fetch(path, options) {
        const body = JSON.parse(options.body);
        const reply = path === '/api/status'
          ? { ok: true, status: { repo_hash: 'repo_fixture', ...status } }
          : apis[path](body);
        return { ok: true, json: async () => reply };
      },
    },
  };
  vm.runInNewContext(readPanel('app.js'), {
    document, window, navigator, location: { search: '' }, URLSearchParams,
    localStorage: { getItem: () => JSON.stringify(localPrefs), setItem() {} },
    setTimeout(callback, delay) { timers.set(delay, callback); return delay; },
    clearTimeout(delay) { timers.delete(delay); },
  });
  await new Promise(setImmediate);
  return { document, timers };
}
"""

PANEL_ROUTES_SETUP = r"""
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
import { SourceTextModule, SyntheticModule, runInNewContext } from 'node:vm';

const fixture = JSON.parse(readFileSync(0, 'utf8'));
const { workspaceUri, defaultAutopilot, defaultPaused } = fixture;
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
const html = pages.get('/')();

function post(path, body) {
  assert.equal(routes.get(path)?.method, 'POST', path);
  return routes.get(path).handler(body);
}

function lightStatus(uri) {
  return post('/api/status', { workspaceUri: uri, include_atlas: false, include_speed: false });
}

function mountPanel(beforePost) {
  const document = makeDocument(html);
  const get = (id) => document.getElementById(id);
  const timers = new Map();
  const requests = [];
  const replies = new Map();
  const graphs = [];
  const workspaceUris = [workspaceUri];
  function tick(delay) {
    const callback = timers.get(delay);
    assert.equal(typeof callback, 'function');
    timers.delete(delay);
    return callback();
  }
  runInNewContext(routes.get('/app.js').handler().body, {
    document, location: { search: '' }, URLSearchParams,
    setTimeout(callback, delay) { timers.set(delay, callback); return delay; },
    clearTimeout(delay) { timers.delete(delay); },
    window: {
      BBXAtlas: { render(_root, graph) { graphs.push(graph); } },
      sidecar: {
        workspaceUris,
        async fetch(path, options) {
          const body = JSON.parse(options.body);
          requests.push({ path, method: options.method, body });
          await beforePost?.(path, body);
          return { ok: true, async json() {
            const reply = post(path, body);
            replies.set(path, reply);
            return reply;
          } };
        },
      },
    },
  });
  return { get, graphs, replies, requests, tick, workspaceUris };
}
"""


class RendererTests(unittest.TestCase):
    def node(self, script):
        result = subprocess.run(
            ["node", "-e", NODE_SETUP + NODE_DOM + script, str(RENDERER)],
            input=json.dumps(SAMPLE), capture_output=True, text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_renderer_loads_without_document(self):
        self.node("""
assert.deepEqual(Object.keys(window), ['BBXAtlas']);
assert.equal(typeof bbxAtlasModule, 'undefined');
assert.equal(Object.hasOwn(globalThis, 'bbxAtlasModule'), false);
assert.deepEqual(Object.keys(atlas).sort(), ['corridorCounts', 'exportHtml', 'render', 'trace']);
assert.ok(Object.values(atlas).every((value) => typeof value === 'function'));
""")

    def test_atlas_css_uses_panel_font_variables_with_offline_fallbacks(self):
        css = RENDERER.read_text(encoding="utf-8")
        for selector, size in ((".bbx-atlas", 12), (".bbx-atlas-name", 13), (".bbx-atlas-tag", 12)):
            with self.subTest(selector=selector):
                rule = css.split(f"{selector} {{", 1)[1].split("}", 1)[0]
                self.assertIn("font-family: var(--bbx-font, ", rule)
                self.assertIn(f"font-size: calc({size}px * var(--bbx-fs-scale, 1))", rule)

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

    def test_summary_reports_liveness_according_to_source_mode(self):
        self.node("""
const root = makeDocument().createElement('main');
const verified = '4 层 · 12 个存活模块 · 15 条连线 · 已自动剪除 1 条失效登记';
for (const [source_mode, expected] of [
  ['doc_only', '4 层 · 12 个文档登记（存活未核验） · 15 条连线'],
  ['hybrid', verified],
  ['code_only', verified],
]) {
  atlas.render(root, { ...graph, source_mode });
  const [summary] = findAll(root, (el) => el.className === 'bbx-atlas-summary');
  assert.equal(summary?.textContent, expected, source_mode);
}
""")

    def test_renderer_routes_wires_and_redraws_in_a_browser_like_vm(self):
        self.node(r"""
function atlasPage() {
  let width = 680;
  let observer;
  const frames = new Map();
  let nextFrame = 0;
  const view = {
    ResizeObserver: class {
      constructor(callback) { observer = this; this.callback = callback; this.targets = []; }
      observe(target) { this.targets.push(target); }
      disconnect() { this.targets = []; }
    },
    requestAnimationFrame(callback) { frames.set(++nextFrame, callback); return nextFrame; },
    cancelAnimationFrame(id) { frames.delete(id); },
  };
  const rect = (left, top, width, height) => ({ left, top, width, height, right: left + width, bottom: top + height });
  function geometry(el) {
    if (el === root || el.className === 'bbx-atlas-stage') return rect(20, 10, width, 310);
    const isPill = el.classList.contains('bbx-atlas-pill');
    const wrap = isPill ? el.parentElement : el;
    const row = wrap.classList.contains('bbx-atlas-wrap') ? wrap.parentElement : wrap;
    const layer = row.parentElement.children.indexOf(row);
    const top = 10 + layer * 80;
    if (isPill) {
      const col = wrap.children.indexOf(el);
      return rect(75 + col * (width - 64) / 4, top + 4, 84, 34);
    }
    if (el === row) return rect(20, top, width, 42);
    return rect(66, top, width - 46, 42);
  }
  const document = makeDocument('<main id="atlas"></main>', view, geometry);
  const root = document.getElementById('atlas');
  const context = vm.createContext(view);
  view.window = view;
  view.document = document;
  return {
    context, root,
    resize(nextWidth) {
      width = nextWidth;
      assert.deepEqual(observer.targets.map((el) => el.tagName), ['main', 'div']);
      observer.callback();
      observer.callback();
      const [frame] = frames.values();
      assert.equal(frames.size, 1);
      frames.clear();
      frame();
    },
  };
}
const source = fs.readFileSync(process.argv[1], 'utf8');
const page = atlasPage();
vm.runInContext(source, page.context);
assert.equal(vm.runInContext('window === globalThis', page.context), true);
assert.equal(vm.runInContext('typeof bbxAtlasModule', page.context), 'undefined');
assert.equal(Object.hasOwn(page.context, 'bbxAtlasModule'), false);
const api = page.context.window.BBXAtlas;
api.render(page.root, graph);

const withClass = (root, cls) => findAll(root, (el) => el.classList.contains(cls));
const wires = (root) => {
  const [svg] = withClass(root, 'bbx-atlas-wires');
  assert.equal(svg.namespaceURI, 'http://www.w3.org/2000/svg');
  return findAll(svg.children[1], (el) => el.tagName === 'path');
};
const paths = (root) => wires(root).map((el) => el.getAttribute('d'));
const initial = paths(page.root);
assert.equal(initial.length, graph.edges.length);
assert.ok(initial.every((d) => /^M [\d.]+ [\d.]+.* L [\d.]+ [\d.]+$/.test(d) && !d.includes('NaN')));
assert.ok(initial.some((d) => d.includes(' Q ')));
assert.ok(wires(page.root).every((el) => /url\(#bbx-atlas-marker-\d+-base\)/.test(el.getAttribute('marker-end'))));

const pill = (label) => withClass(page.root, 'bbx-atlas-pill').find((el) => el.children[0].textContent === label);
const panel = pill('bbx-control-panel');
const switcher = pill('desktop-proxy-switcher');
panel.events.get('click')({ stopPropagation() {} });
assert.equal(panel.getAttribute('aria-pressed'), 'true');
assert.ok(panel.classList.contains('focus'));
assert.ok(switcher.classList.contains('dim'));
assert.equal(withClass(page.root, 'bbx-atlas-focus-name')[0].textContent, 'bbx-control-panel');
assert.ok(wires(page.root).some((el) => el.classList.contains('bbx-atlas-flow')));
assert.ok(wires(page.root).some((el) => el.getAttribute('stroke') === 'var(--success)'));
assert.ok(wires(page.root).some((el) => el.getAttribute('stroke') === 'var(--primary)'));

switcher.events.get('mouseenter')();
assert.ok(switcher.classList.contains('focus'));
assert.equal(panel.getAttribute('aria-pressed'), 'true');
switcher.events.get('mouseleave')();
assert.ok(panel.classList.contains('focus'));
const [shell] = withClass(page.root, 'bbx-atlas');
shell.events.get('click')();
assert.equal(panel.getAttribute('aria-pressed'), 'false');
assert.deepEqual(paths(page.root), initial);

page.resize(430);
assert.ok(shell.classList.contains('bbx-atlas-narrow'));
assert.equal(paths(page.root).length, initial.length);
assert.notDeepEqual(paths(page.root), initial);

const offline = atlasPage();
const exportedScript = api.exportHtml(graph).match(/<script>([\s\S]*?)<\/script>/)[1];
vm.runInContext(exportedScript, offline.context);
assert.equal(vm.runInContext('typeof bbxAtlasModule', offline.context), 'undefined');
assert.deepEqual(paths(offline.root), initial);
assert.match(offline.root.children[0].textContent, /var\(--bbx-fs-scale, 1\)/);
""")

    def test_export_is_self_contained_and_escapes_script_data(self):
        self.node(r"""
const payload = '</script><script>throw "injected"</script> & <';
graph.nodes[0].label = payload;
const html = atlas.exportHtml(graph);
assert.match(html, /<script>\s*\(function bbxAtlasModule\(\) \{/);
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

    def node(self, script, fixture=None):
        result = subprocess.run(
            ["node", "-e", NODE_DOM + PANEL_SETUP + "\n(async () => {\n" + script
             + "\n})().catch((error) => { console.error(error); process.exitCode = 1; });",
             str(RENDERER.parent)],
            env=self.env, input=json.dumps(fixture), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def run_panel_routes(self, script, **fixture):
        result = subprocess.run(
            ["node", "--experimental-vm-modules", "--input-type=module", "-e",
             PANEL_ROUTES_SETUP + NODE_DOM + script, PANEL_MAIN.as_uri()],
            env=self.env, input=json.dumps({
                "workspaceUri": self.workspace.as_uri(),
                "defaultAutopilot": DEFAULT_WORKSPACE_AUTOPILOT,
                "defaultPaused": DEFAULT_WORKSPACE_PAUSED,
                **fixture,
            }), capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def seed_workspace_atlas(self, workspace, source, row):
        (workspace / source).touch()
        subprocess.run(["git", "-C", str(workspace), "add", source], check=True, capture_output=True)
        (workspace / "ARCHITECTURE.md").write_text(row + "\n", encoding="utf-8")

    def test_live_turn_snapshot_reaches_the_reviewer_model_group(self):
        with patch.object(sys, "path", [str(CTL.parent), str(ROOT / "plugin" / "runtime"), *sys.path]):
            import bbx_ctl
            from bbx_pool_turn import Turn

        config = self.root / "config"
        config.mkdir()
        (config / bbx_ctl.bbx_codex_pool.STATE).touch()
        turn = Turn(None, config, {
            "cwd": str(self.workspace), "role": "reviewer", "model": "custom-review-v1",
            "prompt": "review fixture", "readonly": True,
        })
        snapshot = turn.snapshot()
        self.assertEqual(snapshot["model"], "custom-review-v1")
        payload = {"running": True, "live_turns": [
            {**snapshot, "metrics": {"model": "ignored-legacy-model"}},
            {"role": "reviewer", "metrics": {"model": "legacy-model"}},
            {"role": "reviewer"},
        ]}
        with patch.object(bbx_ctl.triage_mailer, "get_config_dir", return_value=config), \
             patch.object(bbx_ctl.bbx_codex_pool, "control", return_value=payload):
            metrics = bbx_ctl.collect_live_throughput()
        self.node("""
const { document } = await startPanel({ speed_metrics: fixture });
const groups = findAll(document.getElementById('panel-speed'), (el) => el.className === 'model-group');
const labels = groups.map((group) => findAll(group, (el) => el.className === 'mono-title')[0].textContent);
assert.deepEqual(labels, ['custom-review-v1 Review', 'legacy-model Review', 'Astra Review']);
""", metrics)

    def test_font_preferences_match_python_and_adopt_server_bounds(self):
        values = [12.5, None, "16", 16, 10, 20, True]
        expected = [normalize_ui_font_size(value) for value in values]
        self.assertEqual(expected, [13, 13, 13, 16, 11, 16, 13])
        status_spec = self.ctl("status", "--no-atlas", "--no-speed")["ui_prefs_spec"]
        self.assertEqual(status_spec, UI_FONT_SIZE_SPEC)
        self.node("""
const { pathToFileURL } = require('node:url');
const { handlePrefs } = await import(pathToFileURL(path.join(panelDir, 'core.mjs')));
assert.deepEqual(handlePrefs().prefs_spec, fixture.spec);
for (const [i, raw] of fixture.values.entries()) {
  const prefs = { font_size: raw };
  const reply = handlePrefs({ prefs });
  assert.equal(reply.ok, true);
  assert.deepEqual(reply.prefs_spec, fixture.spec);
  assert.equal(reply.prefs.font_size, fixture.expected[i]);
  const { document } = await startPanel({ ui_prefs: prefs, ui_prefs_spec: fixture.spec });
  assert.equal(document.getElementById('prefs-size').value, String(fixture.expected[i]));
}

let saved;
const customSpec = { min: 9, max: 18, default: 14 };
const { document, timers } = await startPanel(
  { ui_prefs: { font: 'mono', font_size: null }, ui_prefs_spec: customSpec },
  { apis: { '/api/prefs': ({ prefs }) => {
    saved = prefs;
    return { ok: true, prefs, prefs_spec: customSpec };
  } } },
);
const slider = document.getElementById('prefs-size');
assert.deepEqual([slider.min, slider.max, slider.value], ['9', '18', '14']);
assert.match(document.documentElement.style['--bbx-font'], /SF Mono/);
assert.equal(document.documentElement.style['--bbx-fs-scale'], String(14 / 13));
slider.value = '18';
slider.events.get('input')();
timers.get(400)();
await new Promise(setImmediate);
assert.equal(saved.font_size, 18);
document.getElementById('prefs-reset').events.get('click')();
assert.equal(slider.value, '14');
""", {"values": values, "expected": expected, "spec": status_spec})

    def test_clipboard_feedback_and_snapshot_tab_visibility(self):
        self.node(r"""
const command = { cmd: '/bbx-panel', label: '控制台', desc: '打开面板' };
const status = { slash_commands: [command], atlas_summary: { layer_count: 0, node_count: 0 } };

function snapshotClipboard(view, navigator) {
  const html = readPanel(view + '.html');
  const document = makeDocument(html);
  const get = (id) => document.getElementById(id);
  const script = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].at(-1)[1]
    .replace('__BBX_STATUS_JSON__', JSON.stringify(status));
  const sandbox = {
    document, navigator, window: { BBXAtlas: { render() {} } }, setTimeout() {}, clearTimeout() {},
  };
  if (view === 'pane') assert.equal(get('view-cmds').hidden, true);
  vm.runInNewContext(script, sandbox);
  if (view === 'inline') {
    const notice = get('copyNotice');
    assert.match(html, /id="copyNotice"[^>]*style="user-select:\s*text"/);
    return { click: get('cmdGrid').children[0].onclick, feedback: () => notice.textContent };
  }
  const atlas = get('view-atlas');
  const cmds = get('view-cmds');
  assert.equal(atlas.hidden, false);
  assert.equal(cmds.hidden, true);
  sandbox.showTab('cmds');
  assert.equal(atlas.hidden, true);
  assert.equal(cmds.hidden, false);
  assert.ok(cmds.classList.contains('space-y-2'));
  assert.ok(!cmds.classList.contains('hidden'));
  const [left, button] = cmds.children[0].children;
  const [notice] = findAll(left, (el) => el.getAttribute('role') === 'status');
  assert.equal(notice.style.userSelect, 'text');
  return { click: button.onclick, feedback: () => button.textContent + notice.textContent };
}

async function liveClipboard(label, navigator) {
  const { document, timers } = await startPanel(status, { navigator });
  const [button] = findAll(document.getElementById('panel-cmds'),
    (el) => el.tagName === 'button' && el.textContent === label);
  assert.ok(button, label);
  const toast = document.getElementById('toast');
  assert.match(readPanel('styles.css'), /\.toast\s*\{[^}]*user-select:\s*text/);
  return {
    click: button.events.get('click'),
    feedback: () => toast.classList.contains('hidden') ? '' : toast.textContent,
    persistent: () => !timers.has(2400),
  };
}

for (const view of ['inline', 'pane', '发入对话', '复制']) {
  for (const outcome of ['resolved', 'rejected', 'missing']) {
    let finish;
    const navigator = outcome === 'missing' ? {} : { clipboard: {
      writeText(cmd) {
        assert.equal(cmd, command.cmd);
        return new Promise((resolve, reject) => {
          finish = outcome === 'resolved' ? resolve : () => reject(new Error('denied'));
        });
      },
    } };
    const ui = ['inline', 'pane'].includes(view)
      ? snapshotClipboard(view, navigator) : await liveClipboard(view, navigator);
    const pending = ui.click();
    if (finish) {
      await new Promise(setImmediate);
      assert.doesNotMatch(ui.feedback(), /已复制/, view + ' while pending');
      finish();
    } else {
      assert.equal(outcome, 'missing');
    }
    await pending;
    if (outcome === 'resolved') {
      assert.match(ui.feedback(), /已复制/, view);
    } else {
      assert.doesNotMatch(ui.feedback(), /已复制/, view);
      assert.ok(ui.feedback().includes('请手动复制：' + command.cmd), view);
      if (ui.persistent) assert.ok(ui.persistent(), view);
    }
  }
}
""")

    def test_status_returns_all_slash_commands(self):
        commands = self.ctl("status")["slash_commands"]
        self.assertEqual(
            [entry["cmd"] for entry in commands],
            ["/bbx-panel", "/bbx-auto", "/bbx-map", "/bbx-plan-max"],
        )

    def test_speed_panel_labels_warm_and_cold_metrics_and_uses_raw_history_action(self):
        self.node("""
const recent_runs = [
  { model: 'custom-model', action: 'reviewer_run' }, { action: 'sol_worker_run' }, {},
];
const net_speed = { rtt_ms: 12.3, rtt_jitter_ms: 4, ttfb_ms: 39, connect_ms: 10, down_mbps: 42 };
const { document } = await startPanel({ speed_metrics: { recent_runs } }, {
  apis: { '/api/net-speed': () => ({ ok: true, net_speed }) },
});
const history = document.getElementById('speed-history-slot');
const names = findAll(history, (el) => el.className === 'mono-title').map((el) => el.textContent);
assert.deepEqual(names, ['各模型速率', 'custom-model', 'sol_worker_run', 'Unknown']);
const net = document.getElementById('speed-net-slot');
assert.match(net.textContent, /热请求首字节中位数、冷请求首字节（TTFB）/);
const [button] = findAll(net, (el) => el.textContent === '开始测速');
await button.events.get('click')();
assert.match(net.textContent, /热请求首字节中位数12.3 ms样本极差 4 ms/);
assert.match(net.textContent, /冷请求首字节 TTFB39 ms建连 10 ms/);
assert.match(document.getElementById('toast').textContent, /热请求首字节中位数 12.3 ms/);
""")

    def test_status_reads_triage_environment_without_creating_config(self):
        config = self.root / "config"
        self.env.update(
            TRIAGE_API_BASE="https://triage.example.invalid/v1",
            TRIAGE_API_KEY="fixture-key",
            SMTP_HOST="smtp.example.invalid",
            ALERT_TO_EMAIL="alerts@example.invalid",
            SMTP_MODE="ssl",
            SMTP_PORT="465",
        )
        status = self.ctl("status")
        self.assertTrue(status["api_configured"])
        self.assertTrue(status["smtp_configured"])
        self.assertFalse(config.exists())
        self.assertNotIn("fixture-key", json.dumps(status))

        config.mkdir()
        state_file = config / "workspace_state.json"
        original = json.dumps({"workspaces": {str(self.workspace): {"mode": "paused"}}})
        state_file.write_text(original, encoding="utf-8")
        (config / "triage.env").write_text("TRIAGE_API_KEY=file-key\n", encoding="utf-8")
        self.env.update(TRIAGE_API_KEY="", SMTP_PORT="invalid")
        status = self.ctl("status")
        self.assertTrue(status["paused"])
        self.assertFalse(status["api_configured"])
        self.assertFalse(status["smtp_configured"])
        self.assertEqual(state_file.read_text(encoding="utf-8"), original)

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
        other_plugin = self.root / "other-plugin"
        (other_plugin / "scripts").mkdir(parents=True)
        (other_plugin / "scripts" / "bbx_ctl.py").touch()
        self.env["CODEX_BLACKBOX_PLUGIN_LINK"] = str(other_plugin)
        self.seed_workspace_atlas(
            self.workspace, "worker.py", f"| demo | ready | Reads `{private_path}` using `worker.py` | none | local |",
        )
        self.run_panel_routes(r"""
assert.equal(routes.has('/api/scan'), false);
assert.ok(!html.includes('scan-btn'));

let releasePrefs;
let releaseStatus;
const initialStatus = new Promise((resolve) => { releaseStatus = resolve; });
const { get, graphs, replies, requests, tick } = mountPanel((path, body) => {
  if (path === '/api/status') return initialStatus;
  if (path === '/api/prefs' && body.prefs.font_size === 15) {
    return new Promise((resolve) => { releasePrefs = resolve; });
  }
});
const commandBadge = get('count-cmds');
const atlasBadge = get('count-atlas');
assert.equal(commandBadge.textContent, '--');
assert.equal(atlasBadge.textContent, '--');
await new Promise(setImmediate);
assert.equal(requests.at(-1).path, '/api/status');
assert.equal(commandBadge.textContent, '--');
assert.equal(atlasBadge.textContent, '--');
releaseStatus();
await new Promise(setImmediate);

const status = replies.get('/api/status');
const retiredFields = ['atlas_modules', 'open_count', 'uncertain_count', 'open_tickets', 'paused_workspaces_count'];
assert.equal(status.ok, true);
assert.equal(status.status.autopilot, defaultAutopilot);
assert.equal(status.status.paused, defaultPaused);
assert.deepEqual(status.status.atlas_graph.nodes.map(({ label }) => label), ['demo']);
assert.ok(Object.hasOwn(status.status, 'speed_metrics'));
for (const field of retiredFields) assert.equal(Object.hasOwn(status.status, field), false, field);
assert.ok(!JSON.stringify(status).includes(fixture.privatePath));
assert.equal(commandBadge.textContent, String(status.status.slash_commands.length));
assert.equal(atlasBadge.textContent, String(status.status.atlas_graph.nodes.length));

const repo_hash = status.status.repo_hash;
const autopilot = (state) => post('/api/autopilot', { workspaceUri, state, repo_hash });
assert.deepEqual(autopilot('bad'), { ok: false, error: 'INVALID_AUTOPILOT_STATE' });
assert.deepEqual(post('/api/autopilot', {}), { ok: false, error: 'NO_ACTIVE_WORKSPACE' });
assert.deepEqual(post('/api/toggle', { workspaceUri, target: 'autopilot', state: 'on' }),
                 { ok: false, error: 'INVALID_MODE' });

const button = get('autopilot-toggle');
assert.equal(button.disabled, false);
assert.equal(button.getAttribute('aria-pressed'), String(defaultAutopilot));
assert.equal(button.classList.contains('on'), defaultAutopilot && !defaultPaused);
const stale = get('atlas-stale');
assert.ok(stale.classList.contains('hidden'));
const initialGraphCount = graphs.length;
await tick(5000);
assert.equal(requests.at(-1).body.include_atlas, false);
assert.equal(requests.at(-1).body.include_speed, false);
assert.equal(atlasBadge.textContent, String(status.status.atlas_graph.nodes.length));
assert.ok(stale.classList.contains('hidden'));
const light = replies.get('/api/status').status;
assert.equal(Object.hasOwn(light, 'atlas_graph'), false);
assert.equal(Object.hasOwn(light, 'speed_metrics'), false);
assert.equal(typeof light.atlas_fingerprint, 'string');

writeFileSync(new URL('ARCHITECTURE.md', workspaceUri + '/'),
              '| updated | ready | Reads `worker.py` | none | local |\n');
await tick(5000);
assert.equal(graphs.length, initialGraphCount);
assert.ok(!stale.classList.contains('hidden'));
await stale.events.get('click')();
assert.equal(requests.at(-1).body.include_atlas, true);
assert.equal(graphs.at(-1).nodes[0].label, 'updated');
assert.ok(stale.classList.contains('hidden'));

const size = get('prefs-size');
const saveSize = size.events.get('input');
size.value = '15';
saveSize();
tick(400);
await new Promise(setImmediate);
assert.equal(typeof releasePrefs, 'function');
size.value = '16';
saveSize();
tick(400);
await new Promise(setImmediate);
const prefsWrites = () => requests.filter(({ path }) => path === '/api/prefs');
assert.equal(prefsWrites().length, 1);
releasePrefs();
await new Promise(setImmediate);
assert.deepEqual(prefsWrites().map(({ body }) => body.prefs.font_size), [15, 16]);
assert.equal(post('/api/prefs', {}).prefs.font_size, 16);

assert.equal(autopilot('off').autopilot, false);
const resumed = post('/api/toggle', { workspaceUri, mode: 'active', repo_hash });
const current = lightStatus(workspaceUri);
assert.equal(resumed.ok, true);
assert.equal(current.ok, true);
assert.equal(resumed.status.paused, false);
assert.deepEqual(Object.keys(resumed.status).sort(), Object.keys(current.status).sort());
for (const field of retiredFields) assert.equal(Object.hasOwn(resumed.status, field), false, field);
await get('refresh-btn').events.get('click')();
assert.equal(button.getAttribute('aria-pressed'), 'false');
const click = button.events.get('click');
const enabling = click();
assert.equal(button.disabled, true);
await enabling;
assert.equal(button.disabled, false);
assert.equal(button.getAttribute('aria-pressed'), 'true');
assert.ok(button.classList.contains('on'));
assert.deepEqual(autopilot('status'), { ok: true, autopilot: true, paused: false });

await get('ws-toggle').events.get('click')();
assert.equal(button.getAttribute('aria-pressed'), 'true');
assert.ok(!button.classList.contains('on'));
await click();
assert.equal(button.getAttribute('aria-pressed'), 'false');
assert.deepEqual(requests.filter(({ path }) => path === '/api/autopilot'), ['on', 'off'].map((state) => ({
  path: '/api/autopilot', method: 'POST', body: { workspaceUri, conversationId: '', state, repo_hash },
})));
assert.deepEqual(requests.find(({ path }) => path === '/api/toggle'), {
  path: '/api/toggle', method: 'POST', body: { workspaceUri, conversationId: '', mode: 'paused', repo_hash },
});
""", privatePath=private_path)
        status = self.ctl("status", "--no-atlas", "--no-speed")
        self.assertIs(status["autopilot"], False)
        self.assertIs(status["paused"], True)

    def test_dual_workspace_switch_and_toggle_isolation(self):
        other_workspace = self.root / "other workspace"
        subprocess.run(["git", "init", "-q", str(other_workspace)], check=True, capture_output=True)
        self.seed_workspace_atlas(self.workspace, "worker.py", "| demo | ready | Reads `worker.py` | none | local |")
        self.seed_workspace_atlas(other_workspace, "other.py", "| other | ready | Reads `other.py` | none | local |")
        self.ctl("pause", "--no-atlas", "--no-speed")
        self.ctl("autopilot", "--state", "off")
        self.run_panel_routes(r"""
const { otherUri } = fixture;
const { get, graphs, replies, requests, tick, workspaceUris } = mountPanel();
await new Promise(setImmediate);
const primary = replies.get('/api/status').status;
assert.equal(primary.paused, true);
assert.equal(primary.autopilot, false);
assert.deepEqual(primary.atlas_graph.nodes.map(({ label }) => label), ['demo']);
assert.equal(graphs.at(-1).nodes[0].label, 'demo');

for (const [path, body] of [
  ['/api/toggle', { mode: 'paused' }],
  ['/api/autopilot', { state: 'off' }],
]) {
  assert.deepEqual(post(path, { ...body, workspaceUri }), { ok: false, error: 'REPO_HASH_REQUIRED' });
  assert.deepEqual(post(path, { ...body, workspaceUri: otherUri, repo_hash: primary.repo_hash }),
                   { ok: false, error: 'REPO_HASH_MISMATCH' });
}

const atlasBadge = get('count-atlas');
const button = get('autopilot-toggle');
const refresh = get('refresh-btn').events.get('click');
const toggleWorkspace = get('ws-toggle').events.get('click');
const toggleAutopilot = button.events.get('click');
workspaceUris[0] = otherUri;
await tick(5000);
assert.equal(atlasBadge.textContent, '--');
assert.equal(graphs.at(-1), null);
assert.equal(button.getAttribute('aria-pressed'), String(defaultAutopilot));
await refresh();
const other = replies.get('/api/status').status;
assert.equal(other.paused, defaultPaused);
assert.equal(other.autopilot, defaultAutopilot);
assert.deepEqual(other.atlas_graph.nodes.map(({ label }) => label), ['other']);
assert.equal(atlasBadge.textContent, String(other.atlas_graph.nodes.length));
assert.equal(graphs.at(-1).nodes[0].label, 'other');

await toggleWorkspace();
await toggleAutopilot();
const otherControls = requests.filter(({ path, body }) =>
  ['/api/toggle', '/api/autopilot'].includes(path) && body.workspaceUri === otherUri);
assert.equal(otherControls.length, 2);
assert.ok(otherControls.every(({ body }) => body.repo_hash === other.repo_hash));
const toggledOther = lightStatus(otherUri);
assert.equal(toggledOther.status.paused, !defaultPaused);
assert.equal(toggledOther.status.autopilot, !defaultAutopilot);
const untouchedPrimary = lightStatus(workspaceUri).status;
assert.equal(untouchedPrimary.paused, primary.paused);
assert.equal(untouchedPrimary.autopilot, primary.autopilot);

await toggleWorkspace();
await toggleAutopilot();
const restoredOther = lightStatus(otherUri);
assert.equal(restoredOther.status.paused, defaultPaused);
assert.equal(restoredOther.status.autopilot, defaultAutopilot);

writeFileSync(new URL('ARCHITECTURE.md', workspaceUri + '/'),
              '| updated | ready | Reads `worker.py` | none | local |\n');
workspaceUris[0] = workspaceUri;
await tick(5000);
assert.equal(atlasBadge.textContent, '--');
const primaryAfterRestore = replies.get('/api/status').status;
assert.equal(primaryAfterRestore.paused, true);
assert.equal(primaryAfterRestore.autopilot, false);
await refresh();
assert.equal(graphs.at(-1).nodes[0].label, 'updated');
""", otherUri=other_workspace.as_uri())

    def test_render_ui_inlines_renderer_without_workspace_paths_or_redundant_data(self):
        private_input = str(self.root / "private-input")
        private_output = r"C:\private\atlas-output"
        description = f"Parses `{private_input}`. " + "Dispatches jobs. " * (ATLAS_DISPLAY_TEXT_LIMIT // 17 + 1)
        (self.workspace / "worker.py").write_text("", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "worker.py"], check=True, capture_output=True)
        (self.workspace / "ARCHITECTURE.md").write_text(
            f"| demo | ready | {description}`worker.py` | Publishes nothing to `{private_output}` | local |\n",
            encoding="utf-8",
        )
        self.ctl("autopilot", "--state", "on")
        inline, pane = (self.root / name for name in ("inline.html", "pane.html"))
        status = self.ctl("render-ui", "--inline-out", str(inline), "--pane-out", str(pane))["status"]
        node, = status["atlas_graph"]["nodes"]
        self.assertEqual((node["label"], node["tag"]), ("demo", "ready"))
        self.assertEqual(len(node["only_does"]), ATLAS_DISPLAY_TEXT_LIMIT)
        self.assertFalse(node["unmapped"])
        for path in (private_input, private_output):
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
