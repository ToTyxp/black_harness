import inspect
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "plugin" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import bbx_atlas
    import bbx_ctl


class AtlasGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.temp / "workspace"
        self.workspace.mkdir()
        self.config = self.temp / "config"
        self.enterContext(patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(self.config)))
        os.environ.pop("BBX_ATLAS_BRIDGE", None)
        os.environ.pop(bbx_atlas.LOCK_FD_ENV, None)
        self.git("init", "-q")

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-C", str(self.workspace), "-c", "core.hooksPath=/dev/null", *args],
            stderr=subprocess.PIPE,
        )

    def write(self, path, content=""):
        file = self.workspace / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8")
        return file

    def track(self, files):
        for path, content in files.items():
            self.write(path, content)
        self.git("add", "-A")

    def graph(self, rows=()):
        return bbx_atlas.build_atlas_graph(str(self.workspace), list(rows))

    @staticmethod
    def nodes(graph):
        return {node["label"]: node for node in graph["nodes"]}

    @staticmethod
    def edges(graph):
        labels = {node["id"]: node["label"] for node in graph["nodes"]}
        return {(labels[edge["from"]], labels[edge["to"]]) for edge in graph["edges"]}

    def modules(self, adjacency):
        """Multi-file packages keep the given module graph intact through contraction."""
        sources = {}
        for module, calls in adjacency.items():
            sources[module + "/__init__.py"] = "".join(f"import {target}\n" for target in calls)
            sources[module + "/impl.py"] = ""
        self.track(sources)
        return [{"module_id": name, "only_does": f"`{name}/`"} for name in adjacency]

    def test_only_live_code_or_explicit_owned_files_attach_to_rows(self):
        self.track({
            "engine/triage_mailer.py": "", "billing/resolve_ticket.py": "",
            "extra/logger.py": "", "old/gone.py": "", "docs/manual.md": "",
        })
        (self.workspace / "old/gone.py").unlink()
        self.write("untracked/code.py")
        rows = [
            {"module_id": "scheduled-triage-mailer", "only_does": "分诊 `engine/` 并用 `resolve_ticket.py` 销账"},
            {"module_id": "router", "only_does": "向 `extra/logger.py` 转发", "flow": "调用 `extra/`"},
            {"module_id": "retired", "only_does": "调用 `old/gone.py`", "flow": "存活 `extra/`"},
            {"module_id": "ghost", "only_does": "读取 `deleted/`", "never_does": "`docs/manual.md`"},
            {"module_id": "guide", "only_does": "读取 `docs/manual.md`"},
        ]
        graph = self.graph(rows)
        nodes = self.nodes(graph)
        self.assertEqual(graph["source_mode"], "hybrid")
        self.assertEqual(graph["pruned_count"], 2)
        self.assertEqual(set(nodes), {"scheduled-triage-mailer", "extra"})
        self.assertEqual(nodes["scheduled-triage-mailer"]["path"], "engine/")
        self.assertEqual(nodes["extra"]["tag"], "未登记")

    def test_bipartite_match_uses_weights_and_unique_basenames(self):
        self.track({"pkg/alpha.py": "", "pkg/beta.py": "", "other/beta.py": "",
                    "loose/lone.py": ""})
        rows = [
            {"module_id": "first", "only_does": "在 `pkg/` 工作"},
            {"module_id": "runner", "only_does": "执行 `alpha.py`"},
            {"module_id": "ambiguous", "only_does": "执行 `beta.py`"},
            {"module_id": "lone", "only_does": "引用 `gone.py`"},
        ]
        graph = self.graph(rows)
        nodes = self.nodes(graph)
        self.assertEqual(set(nodes), {"first", "lone", "other"})
        self.assertEqual(nodes["first"]["path"], "pkg/")
        self.assertEqual(nodes["lone"]["path"], "loose/")
        self.assertTrue(nodes["other"]["unmapped"])
        self.assertEqual(graph["pruned_count"], 0)

    def test_private_subdirectory_and_external_script_roots(self):
        self.track({
            "llm/__init__.py": "from .providers import client",
            "llm/providers/client.py": "", "llm/entry.py": "",
            "ui/a.py": "import first, second", "ui/b.py": "",
            "job/a.py": "import first, second", "job/b.py": "",
            "bag/first.sh": "python3 helper.py\n", "bag/second.sh": "python3 helper.py\n",
            "bag/helper.py": "", "bag/alone.sh": "",
        })
        self.track({"ui/a.py": "subprocess.run(['sh', 'first.sh'])\nsubprocess.run(['sh', 'second.sh'])",
                    "job/a.py": "subprocess.run(['sh', 'first.sh'])\nsubprocess.run(['sh', 'second.sh'])"})
        nodes = self.nodes(self.graph())
        self.assertIn("llm", nodes)
        self.assertNotIn("llm/providers", nodes)
        self.assertTrue({"bag/first", "bag/second", "bag/alone"} <= nodes.keys())
        self.assertNotIn("bag/helper", nodes)

    def test_proxy_and_thin_entry_contraction_preserve_package_uid(self):
        self.track({
            "ui/index.mjs": "import '../proxy/ask.mjs'", "ui/render.mjs": "",
            "proxy/ask.mjs": "import '../engine/index.mjs'",
            "engine/index.mjs": "", "engine/model.mjs": "",
            "bin/start.mjs": "import '../engine/index.mjs'",
        })
        graph = self.graph()
        self.assertEqual({n["path"] for n in graph["nodes"]}, {"ui/", "engine/"})
        self.assertEqual(self.edges(graph), {("ui", "engine")})

    def test_registered_tags_use_status_or_a_complete_short_phrase(self):
        rows = [
            {"module_id": "status", "only_does": "跳过", "status": "active"},
            {"module_id": "short", "only_does": "调度任务，随后跟踪"},
            {"module_id": "code", "only_does": "由`x`驱动、跟踪"},
            {"module_id": "long", "only_does": "这是超过六个字的职责说明"},
            {"module_id": "path", "only_does": "src/x.py"},
        ]
        with patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.temp.parent)):
            with patch.object(bbx_atlas, "_tracked_files", return_value=None):
                nodes = self.nodes(self.graph(rows))
        self.assertEqual({n: item["tag"] for n, item in nodes.items()}, {
            "status": "active", "short": "调度任务", "code": "", "long": "", "path": "",
        })

    def references(self, sources):
        self.track(sources)
        files = {p: Path(p).suffix for p in sources if bbx_atlas._is_code(p)}
        return bbx_atlas._references(self.workspace, files)[0]

    def test_python_and_shell_only_link_execution_and_imports(self):
        edges = self.references({
            "entry.py": """
import guards.policy
from . import local
DENIED = {'dead.py'}
config = {'script': 'dead.py'}
log('dead.py')
subprocess.run(['sh', 'bin/run.sh'], env={'UNUSED': 'dead.py'})
spec_from_file_location('ignored', Path('dynamic.py'))
subprocess.call(['sh', 'not-run.sh'])
""",
            "bin/run.sh": """# python3 dead.py
cat <<'TEXT'
python3 dead.py
TEXT
exec python3 -B - "$@" <<'PY'
from guards import policy
import local
dead = "dead.py"
PY
python3 dynamic.py # dead.py
""",
            "pkg/guards/policy.py": "", "local.py": "", "dynamic.py": "", "dead.py": "",
        })
        self.assertEqual(edges, {
            ("entry.py", "pkg/guards/policy.py"): 2, ("entry.py", "local.py"): 2,
            ("entry.py", "bin/run.sh"): 1, ("entry.py", "dynamic.py"): 1,
            ("bin/run.sh", "pkg/guards/policy.py"): 2, ("bin/run.sh", "local.py"): 2,
            ("bin/run.sh", "dynamic.py"): 1,
        })

    def test_js_follows_only_used_arguments_bindings_and_helper_returns(self):
        edges = self.references({
            "ui/entry.mjs": """
import { render } from './view';
const a = 'a.py', b = 'b.sh';
const text = "spawn('python', ['a.py'])";
function resolvePath() {
  const ignored = 'b.sh';
  const live = path.join(base, 'live.py');
  return realpathSync(live);
}
function unused() { const ctl = 'a.py'; }
function launch() {
  const ctl = resolvePath()
  const argv = ['-B', ctl]
  execFileSync(python, argv, {env: {OTHER: 'a.py'}});
}
// require('./ghost.js'); fork('b.sh');
""",
            "ui/view/index.ts": "require('../../dep.cjs');", "dep.cjs": "",
            "ui/ghost.js": "", "live.py": "", "a.py": "", "b.sh": "",
        })
        self.assertEqual(edges, {("ui/entry.mjs", "ui/view/index.ts"): 2,
                                 ("ui/entry.mjs", "live.py"): 1,
                                 ("ui/view/index.ts", "dep.cjs"): 2})

    def test_code_only_filters(self):
        excluded = ["test/hidden.py", "tests/hidden.py", "src/__tests__/hidden.py",
                    "fixtures/hidden.py", "archive/hidden.py", "archived/hidden.py",
                    "skills_archived/hidden.py", "node_modules/hidden.js", "dist/a.ts",
                    "build/a.py", "src/test_hidden.py", "src/hidden.test.js", "src/hidden.spec.tsx",
                    "src/hidden_test.go", "src/selftest-v6.sh", "src/hidden.py.disabled"]
        self.track(dict.fromkeys(["keep.py", *excluded], ""))
        graph = self.graph()
        self.assertEqual(graph["source_mode"], "code_only")
        self.assertEqual([n["path"] for n in graph["nodes"]], ["keep.py"])

    def test_relative_imports_remain_unambiguous(self):
        edges = self.references({
            "first/main.py": "from .nested import work",
            "first/nested/work.py": "from .. import main",
            "second/nested/work.py": "", "orphan.py": "import work",
        })
        self.assertEqual(edges, {("first/main.py", "first/nested/work.py"): 2,
                                 ("first/nested/work.py", "first/main.py"): 2})

    def test_scc_keeps_mutual_calls_and_reduces_only_the_condensation(self):
        rows = self.modules({"a": ["b", "c", "d"], "b": ["a", "c"], "c": ["d"], "d": []})
        graph = self.graph(rows)
        self.assertEqual(self.edges(graph), {("a", "b"), ("b", "a"), ("a", "c"), ("c", "d")})
        nodes = self.nodes(graph)
        self.assertNotEqual(nodes["a"]["layer"], nodes["b"]["layer"])
        self.assertEqual(nodes["d"]["layer"], graph["layers"][-1]["id"])
        self.assertEqual(bbx_atlas._eades_order("ab", {("a", "b"): 1, ("b", "a"): 5}), ["b", "a"])

    def test_layering_sinks_compression_and_barycentric_order(self):
        adj = {f"m{i}": [f"m{i+1}"] for i in range(8)}
        adj.update(m8=[], leaf=[])
        adj["m0"].append("leaf")
        graph = self.graph(self.modules(adj))
        nodes = self.nodes(graph)
        self.assertEqual(len(graph["layers"]), 6)
        self.assertEqual([nodes[f"m{i}"]["layer"] for i in range(9)], [f"L{round(i*5/8)}" for i in range(9)])
        self.assertEqual(nodes["leaf"]["layer"], "L5")
        ordered = bbx_atlas._layout({n: {} for n in "abzy"},
                                    {("a", "z"): 2, ("b", "y"): 2})
        self.assertEqual(ordered, [["a", "b"], ["z", "y"]])

    def test_local_role_names_are_distinct(self):
        rows = self.modules({"ui": ["router"], "router": ["store"], "store": ["model"], "model": ["end"], "end": []})
        self.assertEqual([l["label"] for l in self.graph(rows)["layers"]], ["入口", "编排", "数据", "核心", "底座"])

    def test_limit_folds_smallest_unregistered_units_with_relative_paths(self):
        self.track({"a.py": "", "b.py": "", **{f"many/d{i:02}/entry.py": "" for i in range(32)}})
        graph = self.graph([{"module_id": "a", "only_does": "`a.py`"}])
        nodes = self.nodes(graph)
        self.assertEqual(len(nodes), 24)
        self.assertEqual(nodes["a"]["path"], "a.py")
        self.assertEqual(nodes["many"]["path"], "many/")
        self.assertTrue(all(n["path"] not in ("/", "./", "") and not Path(n["path"]).is_absolute() for n in nodes.values()))

    def test_doc_only_preserves_rows_and_sanitizes_all_text(self):
        outside_git = self.temp / "documents"
        outside_git.mkdir()
        absolute = str(outside_git)
        with patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.temp)):
            graph = bbx_atlas.build_atlas_graph(str(outside_git), [{
                "module_id": "module", "status": "常规状态说明很长字符",
                "only_does": f"进程{absolute}/gone.py 与 /another/private.py " + "a" * 160,
                "never_does": r"外泄 C:\private\file.py 或 \\server\share\secret",
            }])
        self.assertEqual(graph["source_mode"], "doc_only")
        self.assertEqual(graph["pruned_count"], 0)
        self.assertEqual(graph["layers"], [{"id": "L0", "label": "模块", "why": "", "ai_named": False}])
        self.assertEqual(graph["nodes"][0]["path"], "")
        self.assertEqual(len(graph["nodes"][0]["tag"]), 8)
        self.assertEqual(len(graph["nodes"][0]["only_does"]), 160)
        raw = json.dumps(graph, ensure_ascii=False)
        for private in (absolute, "/another/private.py", "private\\", "server\\"):
            self.assertNotIn(private, raw)

    def test_hot_and_active_goals_use_live_registration_and_shared_scope(self):
        self.track({"src/entry.py": "", "util/engine.py": ""})
        self.git("-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "-qm", "initial")
        self.track({"fresh/new.py": ""})
        receipts = self.workspace / ".git/gate-receipts/worktrees"
        receipts.mkdir(parents=True)
        worker = self.temp / "worker"
        (worker / ".task-tmp").mkdir(parents=True)
        scope = worker / ".task-tmp/scope.json"
        scope.write_text(json.dumps({"allowed": ["src/**", "fresh/*.py"]}))
        (receipts / "work.json").write_text(json.dumps({"wt_real": str(worker), "goal": f"处理 {worker}/entry.py " + "a" * 80}))
        (receipts / "gone.json").write_text(json.dumps({"wt_real": str(self.temp / "gone"), "goal": "旧任务"}))
        nodes = self.nodes(self.graph())
        self.assertTrue(nodes["src"]["hot"])
        self.assertTrue(nodes["util"]["hot"])
        self.assertFalse(nodes["fresh"]["hot"])
        self.assertEqual(len(nodes["src"]["active_goal"]), 60)
        self.assertNotIn(str(worker), nodes["src"]["active_goal"])
        self.assertEqual(nodes["fresh"]["active_goal"], nodes["src"]["active_goal"])
        self.assertEqual(nodes["util"]["active_goal"], "")
        scope.write_text(json.dumps({"allowed": ["util/**"]}))
        linked = self.temp / "linked"
        self.git("worktree", "add", "--quiet", "--detach", str(linked), "HEAD")
        self.assertTrue((linked / ".git").is_file())
        linked_nodes = self.nodes(bbx_atlas.build_atlas_graph(str(linked), []))
        self.assertEqual(linked_nodes["src"]["active_goal"], "")
        self.assertEqual(linked_nodes["util"]["active_goal"], nodes["src"]["active_goal"])
        self.assertTrue(self.nodes(self.graph())["util"]["active_goal"])
        scope.write_text(json.dumps({"allowed": ["**"]}))
        self.assertTrue(all(not node["active_goal"] for node in self.graph()["nodes"]))

    def cache(self):
        return self.config / "atlas_names" / (bbx_atlas.telemetry_store.hash_repo(str(self.workspace)) + ".json")

    def set_cache(self, names, fail_until=0):
        path = self.cache()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"names": names, "fail_until": fail_until}), encoding="utf-8")

    def test_exact_cache_and_jaccard_threshold(self):
        rows = self.modules({"a": ["e"], "b": [], "c": [], "d": [], "e": []})
        self.set_cache({
            "a,b,c,retired": {"name": "调度", "why": "处理来件"},
            "e": {"name": "内核", "why": "处理下游"},
        })
        layers = self.graph(rows)["layers"]
        self.assertEqual([(layer["label"], layer["ai_named"]) for layer in layers], [("调度", True), ("内核", True)])
        self.assertIn("a,b,c,d", json.loads(self.cache().read_text())["names"])
        self.set_cache({"a,b,retired": {"name": "模型", "why": ""}})
        self.assertEqual([layer["label"] for layer in self.graph(rows)["layers"]], ["入口", "底座"])

    def test_duplicate_or_invalid_cached_names_fall_back(self):
        rows = self.modules({"a": ["b"], "b": []})
        self.set_cache({"a": {"name": "分派", "why": ""}, "b": {"name": "分派", "why": ""}})
        self.assertEqual([layer["label"] for layer in self.graph(rows)["layers"]], ["分派", "底座"])
        self.set_cache({"a": {"name": "底座", "why": ""}, "b": {"name": "latin", "why": ""}})
        self.assertEqual([layer["label"] for layer in self.graph(rows)["layers"]], ["入口", "底座"])

    def test_config_override_and_pause_suppress_worker(self):
        self.track({"a.py": ""})
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.assertEqual(self.graph()["layers"][0]["label"], "模块")
        self.assertFalse(any("name-layers" in call.args[0] for call in popen.call_args_list))
        self.config.mkdir(exist_ok=True)
        (self.config / "workspace_state.json").write_text(json.dumps({
            "workspaces": {str(self.workspace): {"paused": True}},
        }))
        os.environ["BBX_ATLAS_BRIDGE"] = str(self.temp / "unreachable")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.graph()
        self.assertFalse(any("name-layers" in call.args[0] for call in popen.call_args_list))
        self.assertFalse(self.cache().with_suffix(".lock").exists())

    def fake_bridge(self, script):
        bridge = self.temp / "fake-bridge.sh"
        bridge.write_text(script, encoding="utf-8")
        os.environ["BBX_ATLAS_BRIDGE"] = str(bridge)

    def cli(self, command):
        return subprocess.check_output(
            [sys.executable, "-B", str(SCRIPTS / "bbx_atlas.py"), command, "--workspace", str(self.workspace)],
            text=True, timeout=8,
        )

    def test_background_names_share_lock_and_send_only_semantic_labels(self):
        self.track({"private_directory/launch.py": "import store\n", "hidden_directory/store.py": ""})
        self.write(
            "ARCHITECTURE.md",
            "| Module | Status | Scope | Exclusions | Flow |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| request-router | active | `private_directory/launch.py` | secret_code | local |\n",
        )
        self.fake_bridge(
            'test "$1 $2 $3" = "run-reviewer --effort low" || exit 32\n'
            'test -z "$(ls -A "$4")" || exit 33\n'
            'sleep 1\n'
            'printf "%s\\n" prelude \'{"layers":[{"id":"L0","name":"请求","why":"处理来件"},'
            '{"id":"L1","name":"存储","why":"保存状态"}]}\' epilogue\n'
        )
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        children = []
        original = subprocess.Popen

        def popen(args, *positional, **kwargs):
            process = original(args, *positional, **kwargs)
            if "name-layers" in args:
                children.append(process)
            return process

        with patch.object(subprocess, "Popen", side_effect=popen):
            self.assertEqual([layer["label"] for layer in self.graph(rows)["layers"]], ["入口", "底座"])
            self.graph(rows)
            self.assertEqual(len(children), 1)
            self.assertIsNone(children[0].poll())
        self.assertEqual(children[0].wait(timeout=8), 0)
        self.assertEqual([layer["label"] for layer in self.graph(rows)["layers"]], ["请求", "存储"])
        prompt = self.cache().with_suffix(".prompt.md").read_text()
        self.assertIn("request-router（active）", prompt)
        self.assertIn("L0 → L1", prompt)
        for private in (str(self.workspace), "private_directory", "hidden_directory", "launch.py", "store.py", "secret_code"):
            self.assertNotIn(private, prompt)

    def test_bridge_failure_and_invalid_reply_write_backoff(self):
        self.track({"a.py": ""})
        for script in (
            "exit 9\n",
            """printf '%s\\n' '{"layers":[null,{"id":[],"name":"核心","why":""},{"id":"L0","name":"BAD","why":""}]}'\n""",
        ):
            with self.subTest(script=script):
                self.set_cache({})
                self.fake_bridge(script)
                start = time.time()
                self.cli("name-layers")
                cache = json.loads(self.cache().read_text())
                self.assertEqual(cache["names"], {})
                self.assertGreaterEqual(cache["fail_until"], start + 1800)
                self.assertEqual(json.loads(self.cli("graph"))["layers"][0]["label"], "模块")

    def test_cache_path_uses_only_the_shared_config_directory(self):
        inside = self.workspace / "config"
        with patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(inside)):
            with patch.object(bbx_atlas.bbx_schema, "get_config_dir", return_value=str(self.config)) as getter:
                self.assertEqual(bbx_atlas._cache_path(self.workspace), self.cache())
                getter.assert_called_once_with()
        with patch.object(bbx_atlas.bbx_schema, "get_config_dir", return_value=str(inside)) as getter:
            self.assertIsNone(bbx_atlas._cache_path(self.workspace))
            getter.assert_called_once_with()
        self.assertNotIn("BBX_CONFIG_ROOT", inspect.getsource(bbx_atlas._cache_path))

    def test_cache_path_rejects_a_symlinked_names_directory(self):
        self.config.mkdir()
        (self.config / "atlas_names").symlink_to(self.workspace, target_is_directory=True)
        self.assertIsNone(bbx_atlas._cache_path(self.workspace))

    def test_config_beneath_checkout_keeps_atlas_cache_disabled(self):
        self.track({"a.py": ""})
        config = self.workspace / "config"
        with patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(config)):
            self.assertEqual(self.graph()["layers"][0]["label"], "模块")
        self.assertEqual(list(config.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
