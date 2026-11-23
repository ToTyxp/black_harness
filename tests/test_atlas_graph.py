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

    def test_hybrid_prunes_unstaged_deletion_and_discovers_unregistered_directory(self):
        self.track({
            "src/dispatch.py": "import sink\n",
            "lib/sink.py": "",
            "forgotten/engine.py": "",
            "extra/sibling.py": "import dispatch\n",
            "src/sibling.py": "import dispatch\n",
            "old/gone.py": "",
        })
        (self.workspace / "old/gone.py").unlink()
        self.write("untracked/code.py")
        rows = [
            {"module_id": "dispatch-main", "only_does": "启动 `src/`", "never_does": "读取 `forgotten/`"},
            {"module_id": "storage", "flow": "调用 `sink.py`"},
            {"module_id": "obsolete", "only_does": "调用 `old/gone.py`"},
        ]
        graph = self.graph(rows)
        nodes = self.nodes(graph)
        self.assertEqual(graph["source_mode"], "hybrid")
        self.assertEqual(graph["pruned_count"], 1)
        self.assertEqual(set(nodes), {"dispatch-main", "storage", "forgotten", "extra"})
        self.assertEqual(nodes["dispatch-main"]["path"], "src/")
        self.assertEqual(nodes["storage"]["path"], "lib/sink.py")
        self.assertEqual(nodes["forgotten"]["path"], "forgotten/")
        self.assertTrue(nodes["forgotten"]["unmapped"])
        self.assertEqual(nodes["forgotten"]["tag"], "未登记")
        self.assertEqual(self.edges(graph), {("dispatch-main", "storage"), ("extra", "dispatch-main")})

    def test_recognition_prioritizes_directory_and_uses_name_fallback(self):
        self.track({
            "actual/data_checks.py": "",
            "fresh/record_store.py": "",
            "fresh/record_other.py": "",
            "misc/worker_init.py": "import worker\n",
            "misc/worker.py": "",
            "src/reference.md": "",
        })
        rows = [
            {"module_id": "filesystem", "only_does": "`actual/`"},
            {"module_id": "other", "only_does": "`actual/data_checks.py`"},
            {"module_id": "bbx-record-store", "only_does": "调用 `stale/record.py`"},
            {"module_id": "runner", "only_does": "调用 `misc/worker.py`"},
            {"module_id": "manual", "only_does": "参考 `src/reference.md`"},
            {"module_id": "unknown", "never_does": "调用 `archive/old.py`"},
        ]
        graph = self.graph(rows)
        nodes = self.nodes(graph)
        self.assertEqual(graph["pruned_count"], 0)
        self.assertEqual(nodes["filesystem"]["path"], "actual/data_checks.py")
        self.assertEqual(nodes["other"]["path"], "")
        self.assertEqual(nodes["bbx-record-store"]["path"], "fresh/record_store.py")
        self.assertEqual(nodes["fresh"]["path"], "fresh/")
        self.assertEqual(nodes["runner"]["path"], "misc/")
        self.assertFalse(nodes["manual"]["unmapped"])
        self.assertEqual(nodes["unknown"]["path"], "")

    def test_name_matching_requires_a_complete_filename_or_two_hits(self):
        self.track({
            "lib/bbx_schema.py": "",
            "tools/capture_schema.py": "",
            "plugin/plugin_hook.py": "",
            "plugin/proxy_switcher.py": "",
            "tools/install-desktop-switcher.sh": "",
        })
        rows = [{"module_id": name} for name in (
            "x-schema", "lifecycle-telemetry-hook", "desktop-proxy-switcher",
        )]
        nodes = self.nodes(self.graph(rows))
        self.assertEqual(nodes["x-schema"]["path"], "lib/bbx_schema.py")
        self.assertTrue(nodes["tools"]["unmapped"])
        self.assertEqual(nodes["lifecycle-telemetry-hook"]["path"], "plugin/plugin_hook.py")
        self.assertEqual(nodes["desktop-proxy-switcher"]["path"], "./")

    def test_same_directory_references_must_agree_on_an_owner(self):
        self.track({
            "lib/first.py": "import shared\nimport solo\n",
            "lib/second.py": "import shared\n",
            "lib/second_extra.py": "import shared\n",
            "lib/shared.py": "",
            "lib/solo.py": "",
        })
        graph = self.graph([
            {"module_id": "first", "only_does": "`lib/first.py`"},
            {"module_id": "second", "only_does": "入口 `lib/second.py` 和 `lib/second_extra.py`"},
        ])
        nodes = self.nodes(graph)
        self.assertEqual(nodes["first"]["path"], "lib/")
        self.assertIn("lib", nodes)
        self.assertTrue(nodes["lib"]["unmapped"])
        self.assertEqual(self.edges(graph), {("first", "lib"), ("second", "lib")})

    def test_registered_tags_use_status_or_the_short_description(self):
        self.track({"lib/internal.py": ""})
        self.write(
            "ARCHITECTURE.md",
            "| Module | Scope | Exclusions | Flow |\n"
            "| --- | --- | --- | --- |\n"
            "| schema | 统一负责 `内部代号，略`（补充(细节)）数据模型注册与状态校验，后续说明 | | |\n"
            "| review | `Sol` 队长驱动 `Carbon` 自治、校验 `Astra` | | |\n"
            "| clipped | 处理方案校验项 进度 | | |\n"
            "| empty | 负责（补充）、说明 | | |\n"
            "| internal | `lib/internal.py` | | |\n"
            "| Module | Status | Scope | Exclusions | Flow |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| reviewer | active | 审验交付结果 | | |\n",
        )
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        nodes = self.nodes(self.graph(rows))
        self.assertEqual({label: node["tag"] for label, node in nodes.items()}, {
            "schema": "数据模型注册与状", "review": "队长驱动 自治", "clipped": "处理方案校验项",
            "empty": "", "internal": "", "reviewer": "active",
        })

    def test_unregistered_directory_labels_include_the_relative_path(self):
        self.track({"plugin/scripts/first.py": "", "scripts/second.py": "", "工具/scripts/third.py": ""})
        nodes = self.nodes(self.graph())
        self.assertEqual({label: node["path"] for label, node in nodes.items()}, {
            "plugin/scripts": "plugin/scripts/", "scripts": "scripts/", "工具/scripts": "工具/scripts/",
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

    def test_relative_python_import_disambiguates_packages_and_cyclic_edges_remain(self):
        self.track({
            "first/main.py": "from .nested import work\n",
            "first/nested/work.py": "from .. import main\n",
            "second/nested/work.py": "",
        })
        graph = self.graph([
            {"module_id": "caller", "only_does": "`first/main.py`"},
            {"module_id": "callee", "only_does": "`first/nested/work.py`"},
            {"module_id": "other", "only_does": "`second/nested/work.py`"},
        ])
        self.assertEqual(self.edges(graph), {("caller", "callee"), ("callee", "caller")})
        self.assertEqual([layer["label"] for layer in graph["layers"]], ["入口", "底座"])
        self.assertNotEqual(self.nodes(graph)["caller"]["layer"], self.nodes(graph)["callee"]["layer"])

    def test_layering_leaf_alignment_and_six_layer_limit(self):
        self.track({
            "a.py": "import b\nimport leaf\n", "b.py": "import c\n", "c.py": "import d\n",
            "d.py": "", "leaf.py": "",
        })
        four = self.graph()
        self.assertEqual([layer["label"] for layer in four["layers"]], ["入口", "核心1", "核心2", "底座"])
        self.assertEqual([node["layer"] for node in four["nodes"]], ["L0", "L1", "L2", "L3", "L3"])
        self.assertEqual(self.nodes(four)["leaf"]["layer"], "L3")
        self.track({"c.py": "", "d.py": ""})
        self.assertEqual([layer["label"] for layer in self.graph()["layers"]], ["入口", "核心", "底座"])
        self.track({
            "d.py": "import m0\n",
            **{f"m{index}.py": f"import m{index + 1}\n" for index in range(10)},
            "m10.py": "",
        })
        deep = self.graph()
        self.assertEqual(len(deep["layers"]), 6)
        self.assertEqual(self.nodes(deep)["leaf"]["layer"], "L5")
        self.assertEqual(self.nodes(deep)["m10"]["layer"], "L5")

    def test_layer_order_follows_shared_neighbors(self):
        self.track({"a.py": "import z\n", "b.py": "import y\n", "y.py": "", "z.py": ""})
        graph = self.graph()
        self.assertEqual([node["label"] for node in graph["nodes"]], ["a", "b", "z", "y"])

    def test_discovery_folds_smallest_groups_and_keeps_root_files_separate_when_possible(self):
        self.track({
            "a.py": "", "b.py": "",
            **{f"many/d{index:02d}/entry.py": "" for index in range(28)},
            **{f"larger/f{index}.py": "" for index in range(3)},
        })
        nodes = self.nodes(self.graph())
        self.assertLessEqual(len(nodes), 24)
        self.assertEqual(nodes["a"]["path"], "a.py")
        self.assertEqual(nodes["b"]["path"], "b.py")
        self.assertEqual(nodes["many"]["path"], "many/")
        self.assertEqual(nodes["larger"]["path"], "larger/")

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
        scope.write_text(json.dumps({"allowed": ["**"]}))
        self.assertTrue(all(not node["active_goal"] for node in self.graph()["nodes"]))

    def cache(self):
        return self.config / "atlas_names" / (bbx_atlas.telemetry_store.hash_repo(str(self.workspace)) + ".json")

    def set_cache(self, names, fail_until=0):
        path = self.cache()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"names": names, "fail_until": fail_until}), encoding="utf-8")

    def test_exact_cache_and_jaccard_threshold(self):
        self.track({"a.py": "import e\n", "b.py": "", "c.py": "", "d.py": "", "e.py": ""})
        rows = [{"module_id": name, "only_does": f"`{name}.py`"} for name in "abcde"]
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
        self.track({"a.py": "import b\n", "b.py": ""})
        rows = [{"module_id": "a"}, {"module_id": "b"}]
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
