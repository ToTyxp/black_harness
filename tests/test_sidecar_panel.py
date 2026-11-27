"""Regression tests for the scripts in a rendered static pane."""

import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from tests.test_atlas_view import NODE_DOM, SAMPLE

from plugin.scripts import bbx_ctl


class StaticPaneTests(unittest.TestCase):
    def test_rendered_pane_scripts_execute_and_draw_atlas(self):
        html = bbx_ctl.build_side_pane_html({
            "workspace_name": "Fixture workspace",
            "has_workspace": True,
            "slash_commands": [],
            "atlas_graph": SAMPLE,
        })
        fixture = {"html": html, "labels": [node["label"] for node in SAMPLE["nodes"]]}
        result = subprocess.run(
            ["node", "-e", NODE_DOM + r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const { html, labels } = JSON.parse(fs.readFileSync(0, 'utf8'));
const scriptTag = /<script\b[^>]*>([\s\S]*?)<\/script\s*>/gi;
const document = makeDocument(html.replace(scriptTag, ''));
const window = {};
const context = vm.createContext({ document, window });
for (const [, source] of html.matchAll(scriptTag)) {
  new vm.Script(source).runInContext(context);
}

assert.equal(typeof window.BBXAtlas?.render, 'function');
const root = document.getElementById('view-atlas');
const nodes = findAll(root, (el) => el.classList.contains('bbx-atlas-name'));
assert.deepEqual(nodes.map((el) => el.textContent), labels);
"""],
            input=json.dumps(fixture), capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_inline_renderer_escapes_only_script_closings_case_insensitively(self):
        template = "<script>__BBX_ATLAS_VIEW_JS__</script>"
        source = 'const closings = ["</ScRiPt>", "</div>"];'
        with patch.object(Path, "read_text", side_effect=[template, source]):
            html = bbx_ctl.build_side_pane_html({})
        self.assertEqual(html, r'<script>const closings = ["<\/ScRiPt>", "</div>"];</script>')
