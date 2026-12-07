"""Contract tests for the read-only architecture atlas box."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from boxes.arch_atlas import ArchAtlasEngine
from contracts.atlas_contract import AtlasPort


ROOT = Path(__file__).resolve().parents[2]


def _json(path):
    return json.loads(path.read_text(encoding="utf-8"))


class ArchAtlasTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q")
        self.atlas = self.root / "atlas"
        self.engine: AtlasPort = ArchAtlasEngine()

    def _git(self, *args):
        return subprocess.run(
            ["git", "-C", str(self.repo), *args],
            check=True, capture_output=True, text=True,
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        ).stdout.strip()

    def _write(self, rel, content):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _snapshot(self):
        self._git("add", "-A")
        self._git("-c", "user.name=Atlas Test", "-c", "user.email=atlas@example.test",
                  "-c", "core.hooksPath=/dev/null", "commit", "-qm", "Fixture")
        oid = self._git("rev-parse", "HEAD")
        snapshot_dir = self.root / oid
        shutil.copytree(self.repo, snapshot_dir, ignore=shutil.ignore_patterns(".git"))
        return self.engine.extract_structural_snapshot(snapshot_dir, repo_root=self.repo, head_oid=oid), snapshot_dir

    def _build(self, snapshot, **kwargs):
        result = self.engine.build_deterministic_atlas(snapshot, self.atlas, repo_root=self.repo, **kwargs)
        self.assertEqual(result.status, "ok", result.error)
        return result

    def test_bbx_public_facade_protocol_cli_routes_and_checker(self):
        self._write("boxes/worktree_occ/__init__.py", 'from ._engine import WorktreeOccEngine\n__all__ = ["WorktreeOccEngine"]\n')
        self._write("boxes/worktree_occ/_engine.py", 'class WorktreeOccEngine:\n'
                    '    def stage_slice(self, name: str, *, cleanup=False) -> str:\n'
                    '        return name\n\n    def _internal(self):\n        pass\n')
        self._write("vocab/__init__.py", '__all__ = ["ID"]\nID = 1\n')
        self._write("contracts/__init__.py", 'from .cli_contract import Port\n__all__ = ["Port"]\n')
        self._write("contracts/cli_contract.py", 'from typing import Protocol\n'
                    'class Port(Protocol):\n    async def read(self, key: str) -> int: ...\n'
                    'BBX_SUBCOMMANDS = {"stage": SubcommandSpec("stage", options=(OptionSpec("--cleanup"),))}\n')
        self._write("assembly/app.py", "from boxes.worktree_occ import WorktreeOccEngine\n")
        self._write("boxes/observer_ui/main.mjs", "app.page('/', () => 'ok');\n"
                    "app.api('/api/status', handleStatus, 'POST');\n")
        self._write("scripts/checks/check_box_boundaries.py", "import sys\nfrom pathlib import Path\n"
                    "assert sys.dont_write_bytecode\nassert sys.argv[1] == '--root'\n"
                    "assert Path(sys.argv[2]).resolve() == Path.cwd()\n"
                    "print(\"assembly/app.py:7: [box-boundary] custom rule -> Fix: use a seam\")\n"
                    "sys.exit(1)\n")
        snapshot, snapshot_dir = self._snapshot()
        modules = {module.module_id: module for module in snapshot.modules}
        engine = modules["boxes.worktree_occ"]
        by_name = {symbol.name: symbol for symbol in engine.symbols}
        self.assertEqual(set(by_name), {"WorktreeOccEngine", "WorktreeOccEngine.stage_slice"})
        method = by_name["WorktreeOccEngine.stage_slice"]
        self.assertEqual((method.rel_path, method.line, method.end_line), ("boxes/worktree_occ/_engine.py", 2, 3))
        self.assertIn("*, cleanup=False", method.signature)
        contracts = {symbol.name: symbol for symbol in modules["contracts"].symbols}
        self.assertEqual(contracts["Port.read"].signature, "async def Port.read(self, key: str) -> int")
        self.assertEqual(contracts["stage"].kind, "cli_subcommand")
        self.assertIn("--cleanup", contracts["stage"].signature)
        self.assertEqual({symbol.name for symbol in modules["boxes.observer_ui"].symbols}, {"GET /", "POST /api/status"})
        violation, = snapshot.violations
        self.assertEqual((violation.rule_id, violation.subject_id, violation.line), ("box_boundary", "assembly", 7))
        self.assertEqual(snapshot.layout_kind, "bbx")
        self.assertEqual(snapshot.language_mode, "mixed")
        self.assertFalse((snapshot_dir / "scripts/checks/__pycache__").exists())

    def test_generic_python_topology_and_fingerprint_ignore_implementation(self):
        self._write("src/alpha/__init__.py", 'from beta import _helper\n'
                    'def action(value: int = 1) -> int:\n    from unused import fake\n    return value\n')
        self._write("src/beta/__init__.py", 'from alpha import action\n'
                    '__all__ = ["_helper"]\ndef _helper(): pass\n')
        self._write("src/unused/__init__.py", "\n".join(f"def value{i}(): pass" for i in range(21)))
        self._write("tests/test_example.py", "invalid syntax!\n")
        self._write("src/alpha/test_more.py", "invalid syntax!\n")
        self._write("docs/examples.py", "invalid syntax!\n")
        self._write("vendor/examples.py", "invalid syntax!\n")
        before, _ = self._snapshot()
        modules = {module.module_id: module for module in before.modules}
        self.assertEqual(before.layout_kind, "generic")
        self.assertEqual(before.language_mode, "python")
        self.assertEqual(set(modules), {"src.alpha", "src.beta", "src.unused"})
        self.assertEqual({edge.kind for edge in before.edges}, {"python_import"})
        self.assertEqual(len(before.edges), 2)
        self.assertEqual(len({edge.edge_id for edge in before.edges}), 2)
        self.assertTrue({"private_leak", "missing_all", "cycle_dependency"} <= set(modules["src.alpha"].flags))
        self.assertTrue({"orphan_module", "wide_surface"} <= set(modules["src.unused"].flags))
        self.assertEqual({v.rule_id for v in before.violations}, {"private_leak", "cycle_dependency"})

        self._write("src/alpha/__init__.py", '# line shift\nfrom beta import _helper\n\n'
                    'def action(value: int = 1) -> int:\n    # internal\n    return value + 42\n')
        self._write("docs/guide.md", "New documentation")
        self._write("tests/test_example.py", "def test_example(): pass")
        after, _ = self._snapshot()
        self.assertEqual(before.fingerprint, after.fingerprint)
        self.assertEqual([m.module_fingerprint for m in before.modules], [m.module_fingerprint for m in after.modules])
        self.assertNotEqual(before.violations, after.violations)

        self._write("src/alpha/__init__.py", "from beta import _helper\ndef action(value: str = '') -> str: return value\n")
        after_signature, _ = self._snapshot()
        self.assertNotEqual(after_signature.fingerprint, before.fingerprint)
        self.assertEqual([edge.edge_id for edge in before.edges], [edge.edge_id for edge in after_signature.edges])

    def test_javascript_exports_import_require_and_stable_headers(self):
        self._write("packages/core/package.json", '{"name":"@workspace/core"}')
        self._write("packages/core/index.ts", "export function convert(text: string): number { return 1; }\n"
                    "export interface Props { label: string }\nexport const fromText = (value: string) => value;\n")
        self._write("packages/core/legacy.cjs", "function legacy(value) { return value; }\nmodule.exports = { parseLegacy: legacy };\n")
        self._write("apps/web/main.mjs", "import { convert } from '@workspace/core';\n"
                    "const core = require('../../packages/core/index');\n"
                    "export { convert as parse };\n"
                    "app.api('/api/parse', () => convert('text'), 'POST');\n")
        self._write("apps/web/main.test.mjs", "export const skipped = 1;")
        before, _ = self._snapshot()
        modules = {module.module_id: module for module in before.modules}
        self.assertEqual(before.language_mode, "typescript")
        self.assertEqual({edge.kind for edge in before.edges}, {"js_import", "js_require"})
        self.assertEqual({symbol.name for symbol in modules["apps.web"].symbols}, {"POST /api/parse", "parse"})
        core = {symbol.name: symbol.signature for symbol in modules["packages.core"].symbols}
        self.assertIn("text : string", core["convert"])
        self.assertIn("label : string", core["Props"])
        self.assertIn("value : string", core["fromText"])
        self.assertIn("legacy ( value )", core["parseLegacy"])
        self._write("packages/core/index.ts", "// comment\nexport function convert(text: string): number { return /}/.test(text) ? 2 : 3; }\n"
                    "export interface Props { label: string }\nexport const fromText = (value: string) => value.trim();\n")
        after, _ = self._snapshot()
        self.assertEqual(after.fingerprint, before.fingerprint)

    def test_fallback_path_hash_and_source_ignores(self):
        self._write("apps/service/main.go", "package main\n")
        self._write("apps/service/main_test.go", "test")
        self._write("node_modules/unwanted/index.js", "export const evil = 1;")
        self._write("dist/unwanted.js", "export const generated = 1;")
        self._write("docs/unwanted.go", "ignored")
        before, _ = self._snapshot()
        self.assertEqual(before.language_mode, "fallback_paths")
        self.assertEqual(len(before.path_hash), 64)
        self._write("apps/service/main.go", "package main\n// implementation-only\n")
        after, _ = self._snapshot()
        self.assertEqual((after.path_hash, after.fingerprint), (before.path_hash, before.fingerprint))
        (self.repo / "apps/service/main.go").rename(self.repo / "apps/service/serve.go")
        moved, _ = self._snapshot()
        self.assertNotEqual(moved.path_hash, before.path_hash)
        self.assertNotEqual(moved.fingerprint, before.fingerprint)
        self.assertNotEqual(moved.modules[0].module_fingerprint, before.modules[0].module_fingerprint)

    def test_high_fan_out_counts_distinct_targets(self):
        dependencies = [f"dependency_{index}" for index in range(9)]
        for name in dependencies:
            self._write(f"{name}/__init__.py", "def public(): pass\n")
        self._write("app/__init__.py", "".join(f"import {name}\n" for name in dependencies))
        snapshot, _ = self._snapshot()
        app = next(module for module in snapshot.modules if module.module_id == "app")
        self.assertIn("high_fan_out", app.flags)

    def test_real_archify_publishes_revision_pinned_head_and_delta(self):
        self._git("remote", "add", "origin", "https://github.com/example/atlas.git")
        self._write("alpha/__init__.py", "from beta import get\ndef work(value: int) -> int: return get()\n")
        self._write("beta/__init__.py", "def get() -> int: return 1\n")
        self._write("empty/__init__.py", "")
        self._write("old/__init__.py", "def gone(): pass\n")
        before, _ = self._snapshot()
        first = self._build(before)
        first_ir = _json(first.ir_path)
        self.assertEqual(first_ir["meta"]["repository"], {
            "revision": before.head_oid, "url": "https://github.com/example/atlas.git",
            "provider": "github", "link_mode": "web",
        })
        self.assertEqual(first_ir["meta"]["locale"], "zh-CN")
        self.assertEqual(first_ir["meta"]["quality_profile"], "standard")
        self.assertIs(first_ir["meta"]["feedback_links"], False)
        self.assertEqual(first_ir["layout"], {"mode": "auto"})
        self.assertTrue(all(c["sources"] for c in first_ir["components"]))
        self.assertIsNone(first.delta_html_path)

        self._write("alpha/__init__.py", "from beta import get\ndef work(value: str) -> int: return get()\n")
        (self.repo / "old/__init__.py").unlink()
        after, _ = self._snapshot()
        (self.repo / "alpha/__init__.py").unlink()  # Evidence resolves the committed blob.
        second = self._build(after)
        self.assertIsNotNone(second.delta_html_path, second.warnings)
        self.assertEqual(second.base_oid, before.head_oid)
        self.assertIn("REVISION-PINNED", second.delta_html_path.read_text(encoding="utf-8").upper())
        ir = _json(second.ir_path)
        self.assertEqual({item["label"] for item in ir["components"]}, {"alpha", "beta", "empty"})
        self.assertTrue(all("change" not in item for item in ir["components"]))
        self.assertEqual(first_ir["connections"], ir["connections"])
        alpha_before, alpha_after = first_ir["components"][0], ir["components"][0]
        self.assertEqual(alpha_before["id"], alpha_after["id"])
        self.assertNotEqual(alpha_before["tag"], alpha_after["tag"])
        self.assertTrue(ir["meta"].get("views"))
        diff = next(card for card in ir["cards"] if card["title"] == "本次接口签名变更")
        self.assertTrue(any("value: int" in item and "−" in item for item in diff["items"]))
        self.assertTrue(any("value: str" in item and "+" in item for item in diff["items"]))
        manifest = _json(second.manifest_path)
        self.assertEqual(manifest["checked_oid"], after.head_oid)
        for field, path in (
            ("audit_rel", second.audit_path), ("ir_rel", second.ir_path),
            ("html_rel", second.html_path), ("delta_html_rel", second.delta_html_path),
        ):
            self.assertEqual(self.atlas / manifest[field], path)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(len(list(second.html_path.parent.iterdir())), 4)

    def test_real_archify_compacts_dense_dependency_labels(self):
        exports = {
            "alpha": "load_public_configuration",
            "beta": "resolve_public_environment",
            "gamma": "加载应用程序运行配置",
            "delta": "publish_data",
            "epsilon": "读取公开配置",
        }
        modules = list(exports)
        for index, (module, symbol) in enumerate(exports.items()):
            imports = [f"from {target} import {exports[target]}\n" for target in modules[index + 1:]]
            self._write(f"{module}/__init__.py", "".join(imports) + f"def {symbol}(): pass\n")

        snapshot, _ = self._snapshot()
        self.assertEqual(len(snapshot.edges), 10)
        result = self._build(snapshot)
        self.assertTrue(result.html_path.is_file())
        ir = _json(result.ir_path)
        self.assertEqual(ir["layout"], {"mode": "auto"})
        labels = {connection["id"]: connection["label"] for connection in ir["connections"]}
        expected_labels = {
            "beta": "resolve_pub…",
            "gamma": "加载应用程…",
            "delta": "publish_data",
            "epsilon": "读取公开配置",
        }
        explanations = {component["label"]: component["explanation"] for component in ir["components"]}
        audit_labels = {edge["edge_id"]: edge["label"] for edge in _json(result.audit_path)["edges"]}
        for edge in snapshot.edges:
            with self.subTest(source=edge.source_id, target=edge.target_id):
                self.assertEqual(labels[edge.edge_id], expected_labels[edge.target_id])
                self.assertEqual(audit_labels[edge.edge_id], exports[edge.target_id])
                if edge.source_id in {"alpha", "beta"}:
                    self.assertIn(f"• {edge.target_id}: {exports[edge.target_id]}",
                                  explanations[edge.source_id].splitlines())
        self.assertIn("依赖接口:", explanations["alpha"].splitlines())
        self.assertNotIn("依赖接口:", explanations["gamma"].splitlines())

    def test_no_origin_local_only_and_mark_checked(self):
        self._write("app/__init__.py", "def run(): pass\n")
        snapshot, _ = self._snapshot()
        result = self._build(snapshot)
        ir = _json(result.ir_path)
        self.assertNotIn("repository", ir["meta"])
        self.assertNotIn("sources", ir["components"][0])
        self.assertIn("app/__init__.py", "".join(ir["cards"][0]["items"]))
        self.assertEqual(_json(result.audit_path)["modules"][0]["source_file"], "app/__init__.py")
        html = result.html_path.read_bytes()
        checked_oid = "a" * 40
        with patch("boxes.arch_atlas.engine.render_atlas", side_effect=AssertionError("recompiled HTML")):
            self.assertTrue(self.engine.mark_checked_oid(self.atlas, checked_oid=checked_oid))
        self.assertEqual(_json(result.manifest_path)["head_oid"], snapshot.head_oid)
        self.assertEqual(_json(result.manifest_path)["checked_oid"], checked_oid)
        self.assertEqual(_json(result.audit_path)["checked_oid"], checked_oid)
        self.assertEqual(result.html_path.read_bytes(), html)

        self._git("remote", "add", "origin", "git@github.com:example/atlas.git")
        remote = self.engine.extract_structural_snapshot(self.root / snapshot.head_oid, repo_root=self.repo, head_oid=snapshot.head_oid)
        local = self._build(remote)
        self.assertEqual(_json(local.ir_path)["meta"]["repository"]["link_mode"], "local-only")
        self.assertFalse(self.engine.mark_checked_oid(self.root / "missing", checked_oid=checked_oid))

    def test_unusable_previous_ir_leaves_verified_current_head(self):
        self._write("app/__init__.py", "def run(): pass\n")
        snapshot, _ = self._snapshot()
        prior = self._build(snapshot)
        prior.ir_path.write_text("{}", encoding="utf-8")
        self._write("app/__init__.py", "def run(steps: int): pass\n")
        changed, _ = self._snapshot()
        result = self._build(changed)
        self.assertIsNone(result.delta_html_path)
        self.assertIn("comparison is unavailable", " ".join(result.warnings))
        self.assertEqual(_json(result.manifest_path)["head_oid"], changed.head_oid)

    def test_review_cache_incremental_projection_and_failure(self):
        self._write("alpha/__init__.py", "def alpha(value: str): pass\n")
        self._write("beta/__init__.py", "def beta(): pass\n")
        snapshot, directory = self._snapshot()
        deterministic = self._build(snapshot)
        log = self.root / "review_log.jsonl"
        worker = self.root / "bbx"
        worker.write_text(f"#!{sys.executable}\n" + '''
import json
from pathlib import Path
import sys

args = sys.argv[1:]
assert args[0] == 'exec' and Path(args[1]).is_dir()
assert args[args.index('--sandbox') + 1] == 'readonly'
assert args[args.index('--model') + 1] == 'test-model'
assert args[args.index('--effort') + 1] == 'medium'
assert Path(args[args.index('--instructions') + 1]).name == 'atlas_review.md'
payload = json.loads(Path(args[args.index('--prompt') + 1]).read_text())
targets = [module['module_id'] for module in payload['target_modules']]
with Path(__file__).with_name('review_log.jsonl').open('a') as stream:
    stream.write(json.dumps(targets) + '\\n')
out = Path(args[args.index('--out') + 1])
if Path(__file__).with_name('invalid').exists():
    out.write_text('invalid JSON')
else:
    out.write_text(json.dumps({'reviews': {
        target: {'verdict': 'ok', 'interface_comment': '😀' * 850, 'topology_comment': 'topology'}
        for target in targets
    }}))
''', encoding="utf-8")
        worker.chmod(0o700)

        def enrich(value, path):
            return self.engine.enrich_atlas_with_llm(
                value, self.atlas, bbx_bin=worker, repo_root=self.repo, snapshot_dir=path,
                model="test-model", effort="medium",
            )

        first = enrich(snapshot, directory)
        self.assertEqual(first.status, "ok", first.error)
        self.assertEqual(first.mode, "llm_enriched")
        self.assertEqual(len(first.llm_fingerprint), 64)
        ir = _json(first.ir_path)
        self.assertTrue(all(len(c["explanation"].encode("utf-16-le")) // 2 <= 1200 for c in ir["components"]))
        self.assertTrue(any("😀" * 850 in item for card in ir["cards"] for item in card["items"]))
        self.assertEqual(enrich(snapshot, directory).llm_fingerprint, first.llm_fingerprint)
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()], [["alpha", "beta"]])
        self.assertFalse(deterministic.html_path.parent.exists())

        self._write("alpha/__init__.py", "def alpha(value: int): pass\n")
        changed, changed_dir = self._snapshot()
        deterministic_change = self._build(changed)
        self.assertIsNotNone(deterministic_change.delta_html_path, deterministic_change.warnings)
        second = enrich(changed, changed_dir)
        self.assertEqual(second.status, "ok", second.error)
        self.assertEqual(second.delta_html_path.read_bytes(), deterministic_change.delta_html_path.read_bytes())
        self.assertEqual(second.base_oid, snapshot.head_oid)
        self.assertNotEqual(second.llm_fingerprint, first.llm_fingerprint)
        self.assertEqual([json.loads(line) for line in log.read_text().splitlines()], [["alpha", "beta"], ["alpha"]])
        cache = self.atlas / "module_reviews.json"
        self.assertEqual(_json(cache)["beta"]["module_fingerprint"], snapshot.modules[1].module_fingerprint)

        self._write("beta/__init__.py", "def beta(value: int): pass\n")
        changed_again, changed_again_dir = self._snapshot()
        (self.root / "invalid").touch()
        before = (second.manifest_path.read_bytes(), cache.read_bytes())
        failure = enrich(changed_again, changed_again_dir)
        self.assertEqual(failure.status, "failed")
        self.assertTrue(failure.error)
        self.assertEqual((second.manifest_path.read_bytes(), cache.read_bytes()), before)
        self.assertEqual(len(list((self.atlas / "builds").iterdir())), 2)
        fallback = self._build(changed_again)
        self.assertEqual(fallback.mode, "deterministic")
        self.assertEqual(cache.read_bytes(), before[1])

    def test_failed_render_preserves_active_build_and_concurrent_retention(self):
        self._write("app/__init__.py", "def run(): pass\n")
        snapshot, _ = self._snapshot()
        prior = self._build(snapshot)
        manifest = prior.manifest_path.read_bytes()
        with patch("boxes.arch_atlas.engine.render_atlas", side_effect=RuntimeError("delivery failed")):
            failed = self.engine.build_deterministic_atlas(snapshot, self.atlas, repo_root=self.repo)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(prior.manifest_path.read_bytes(), manifest)
        self.assertEqual(list((self.atlas / "builds").iterdir()), [prior.html_path.parent])
        with ThreadPoolExecutor(max_workers=2) as executor:
            completed = list(executor.map(self._build, [snapshot, snapshot]))
        self.assertEqual({item.html_path.parent for item in completed}, set((self.atlas / "builds").iterdir()))
        self.assertIn(_json(prior.manifest_path)["version_id"], {item.version_id for item in completed})

    def test_extract_current_bbx_tree(self):
        result = self.engine.extract_structural_snapshot(ROOT, repo_root=self.repo, head_oid="a" * 40)
        modules = {module.module_id: module for module in result.modules}
        symbol = next(s for s in modules["boxes.worktree_occ"].symbols if s.name == "WorktreeOccEngine.stage_slice")
        self.assertEqual(symbol.rel_path, "boxes/worktree_occ/_engine.py")
        self.assertIn("--sandbox", next(s.signature for s in modules["contracts"].symbols if s.name == "exec"))
        self.assertTrue(any(s.name == "POST /api/status" for s in modules["boxes.observer_ui"].symbols))
        self._build(result)
