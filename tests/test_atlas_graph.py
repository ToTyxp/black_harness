from contextlib import contextmanager
import hashlib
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
    import atlas_interfaces
    import bbx_atlas
    import bbx_ctl
    from atlas_rows import _module_scope
    from guards.defaults import ATLAS_DISPLAY_TEXT_LIMIT, ATLAS_MAX_NODES, ATLAS_RAW_CELL_LIMIT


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

    def module_files(self):
        inventory = atlas_interfaces.inspect_workspace_atlas(str(self.workspace))
        return {module["label"]: {interface["path"] for interface in module["interfaces"]}
                for module in inventory["modules"]}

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
            {"module_id": "former", "only_does": "加载 old/missing.py"},
            {"module_id": "reader", "only_does": "读取 extra/logger.py 内容"},
            {"module_id": "guide", "only_does": "读取 `docs/manual.md`"},
        ]
        graph = self.graph(rows)
        nodes = self.nodes(graph)
        self.assertEqual(graph["source_mode"], "hybrid")
        self.assertEqual(graph["pruned_count"], 3)
        self.assertEqual(set(nodes), {"scheduled-triage-mailer", "extra"})
        self.assertEqual(nodes["scheduled-triage-mailer"]["path"], "engine/")
        self.assertEqual(nodes["extra"]["tag"], "未登记")

    def test_ownership_uses_unredacted_cells_and_keeps_display_sanitized(self):
        self.track({"graph/bbx_atlas.py": "", "cli/bbx_ctl.py": "", "extra/worker.py": ""})
        self.write("ARCHITECTURE.md", (
            "| `bbx-control-panel` | 常驻侧车与 `/bbx-panel`：由 `bbx_atlas.py` 与 `bbx_ctl.py` 生成地图 "
            "| 不调用 `extra/worker.py` 或 `/private/elsewhere.py` | local |\n"
        ))
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        nodes = self.nodes(self.graph(rows))
        self.assertEqual(set(nodes), {"bbx-control-panel", "extra"})
        self.assertTrue(nodes["extra"]["unmapped"])
        panel = nodes["bbx-control-panel"]
        self.assertNotIn("/bbx-panel", panel["only_does"])
        self.assertNotIn("/private/elsewhere.py", panel["never_does"])

    def test_ownership_reads_claims_beyond_the_display_limit(self):
        self.track({"engine/worker.py": ""})
        description = "Dispatch jobs. " * (ATLAS_DISPLAY_TEXT_LIMIT // 15 + 1)
        self.write("ARCHITECTURE.md", (
            f"| dispatch | {description}`worker.py` " + "d" * ATLAS_RAW_CELL_LIMIT
            + " | " + "n" * ATLAS_RAW_CELL_LIMIT + " | " + "f" * ATLAS_RAW_CELL_LIMIT + " |\n"
        ))

        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        self.assertIn("`worker.py`", rows[0]["only_does"][ATLAS_DISPLAY_TEXT_LIMIT:])
        for field in ("only_does", "never_does", "flow"):
            self.assertEqual(len(rows[0][field]), ATLAS_RAW_CELL_LIMIT)
        nodes = self.nodes(self.graph(rows))
        self.assertEqual(set(nodes), {"dispatch"})
        node = nodes["dispatch"]
        self.assertFalse(node["unmapped"])
        self.assertEqual(node["path"], "engine/")
        self.assertEqual(node["only_does"], description[:ATLAS_DISPLAY_TEXT_LIMIT])
        self.assertEqual(len(node["never_does"]), ATLAS_DISPLAY_TEXT_LIMIT)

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
        launch = "subprocess.run(['sh', 'first.sh'])\nsubprocess.run(['sh', 'second.sh'])"
        self.track({
            "llm/__init__.py": "from .providers import client",
            "llm/providers/client.py": "", "llm/entry.py": "",
            "ui/a.py": launch, "ui/b.py": "", "job/a.py": launch, "job/b.py": "",
            "bag/first.sh": "python3 helper.py\n", "bag/second.sh": "python3 helper.py\n",
            "bag/helper.py": "", "bag/alone.sh": "",
        })
        nodes = self.nodes(self.graph())
        self.assertIn("llm", nodes)
        self.assertNotIn("llm/providers", nodes)
        self.assertTrue({"bag/first", "bag/second", "bag/alone"} <= nodes.keys())
        self.assertNotIn("bag/helper", nodes)

    def test_bag_recounts_callers_after_helpers_join_groups(self):
        members = {"bag/a.py", "bag/z.py", "bag/shared.py"}
        edges = {("outside.py", "bag/z.py"): 2, ("bag/z.py", "bag/shared.py"): 2,
                 ("bag/a.py", "bag/shared.py"): 2}
        incoming, outgoing = bbx_atlas._neighbors(edges)
        self.assertEqual(bbx_atlas._bag_units(members, edges, incoming, outgoing),
                         {"bag/z.py": members})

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
        with patch.object(bbx_atlas, "_tracked_files", return_value=None):
            nodes = self.nodes(self.graph(rows))
        self.assertEqual({n: item["tag"] for n, item in nodes.items()}, {
            "status": "active", "short": "调度任务", "code": "", "long": "", "path": "",
        })

    def test_architecture_parser_matches_panel_table_and_prefers_current_doc(self):
        self.write("openspec/atlas.md", "| `legacy` | owns `old.py` | none | local |\n")
        workspace = str(self.workspace)
        rows = atlas_interfaces.parse_architecture_rows(workspace)
        self.assertEqual(rows, bbx_ctl.parse_workspace_atlas(workspace))
        self.assertEqual([row["module_id"] for row in rows], ["legacy"])
        self.write("ARCHITECTURE.md", """~~~markdown
| fenced | none | none | local |
~~~
    | indented | none | none | local |
| Name | Status | Owns | Excludes | Flow |
| :--- | --- | --- | --- | ---: |
| `current` | **active** | owns `current.py` | none | local |
""")
        rows = atlas_interfaces.parse_architecture_rows(workspace)
        self.assertEqual(rows, bbx_ctl.parse_workspace_atlas(workspace))
        self.assertEqual([(row["module_id"], row["status"]) for row in rows], [("current", "active")])

    def test_empty_architecture_is_read_once_without_legacy_fallback(self):
        atlas = self.write("ARCHITECTURE.md")
        self.write("openspec/atlas.md", "| legacy | none | none | local |\n")
        with (
            patch("atlas_rows.open", wraps=open, create=True) as open_document,
            patch.object(Path, "open", side_effect=AssertionError("Unexpected atlas reread")),
        ):
            self.assertEqual(bbx_ctl.parse_workspace_atlas(str(self.workspace)), [])
        self.assertEqual(open_document.call_count, 1)
        self.assertEqual(open_document.call_args.args[0], atlas)

    def test_architecture_parser_extracts_only_path_qualifiers(self):
        long_hint = "deep/" * ATLAS_RAW_CELL_LIMIT
        self.write("ARCHITECTURE.md",
                   "| **`web` (`app/`)** | live | first | none | local |\n"
                   "| _router（entry.tsx）_ | live | first | none | local |\n"
                   "| **worker (legacy)** | live | first | none | local |\n"
                   "| 任务（旧版） | local | none | local |\n"
                   f"| long ({long_hint}) | local | none | local |\n")
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        self.assertEqual([(row["module_id"], row["scope_hint"]) for row in rows], [
            ("web", "`app/`"), ("router", "entry.tsx"), ("worker (legacy)", ""),
            ("任务（旧版）", ""), ("long", long_hint[:ATLAS_RAW_CELL_LIMIT]),
        ])

    def test_architecture_parser_keeps_route_ids_and_matches_the_final_brackets(self):
        route = "app/(admin)/(settings)"
        page = route + "/page.py"
        worker = "app/(admin)/elsewhere/worker.py"
        public = "app/public/page.py"
        self.track(dict.fromkeys([page, worker, public], "def run(): pass\n"))
        self.write("ARCHITECTURE.md",
                   f"| {route} | local | none | local |\n"
                   f"| `{route}` | local | none | local |\n"
                   "| web (legacy) (app/(admin)/) | local | none | local |\n")
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        self.assertEqual([(row["module_id"], row["scope_hint"]) for row in rows], [
            (route, ""), (route, ""), ("web (legacy)", "app/(admin)/"),
        ])
        self.assertEqual({node["path"]: node["unmapped"] for node in self.graph(rows)["nodes"]}, {
            route + "/": False, "app/(admin)/elsewhere/": False, "app/public/": True,
        })
        self.assertEqual(_module_scope("web（`app/(open/`）"), ("web", "`app/(open/`"))

        unclosed = "broken " + "(" * (ATLAS_RAW_CELL_LIMIT * 4) + "/"
        unmatched = "broken (/" + ")" * (ATLAS_RAW_CELL_LIMIT * 4)
        for cell in (unclosed, unmatched):
            self.assertTrue(_module_scope(cell) == (cell, ""))

    def test_duplicate_rows_merge_scope_and_file_claims_using_first_display(self):
        paths = {"app/main.py", "components/render.py", "space folder/logic.py", "ops/runner.py"}
        self.track(dict.fromkeys(paths, "def run(): pass\n"))
        self.write("ARCHITECTURE.md",
                   "| web (app/) | live | First role | First boundary | local |\n"
                   "| web（components/、`space folder/`，runner.py） | retired | Uses `ops/runner.py` | other | local |\n")
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        nodes = self.nodes(self.graph(rows))
        self.assertEqual(set(nodes), {"web"})
        self.assertEqual(nodes["web"]["tag"], "live")
        self.assertEqual(nodes["web"]["only_does"], "First role")
        self.assertEqual(nodes["web"]["never_does"], "First boundary")
        self.assertEqual(nodes["web"]["path"], "ops/")
        self.assertEqual(self.module_files(), {"web": paths})

    def test_tracked_ids_and_colliding_display_labels_keep_separate_modules(self):
        routes = [f"app/{segment}/{name}.ts" for segment in ("(admin)", "[id]") for name in ("a", "b")]
        long_prefix = "long/" + "x" * 64
        long_paths = [long_prefix + name + ".ts" for name in ("a", "b")]
        private_paths = [f"handlers/{name}/file.ts" for name in ("a", "b")]
        paths = routes + long_paths + private_paths
        self.track(dict.fromkeys(paths, "export function run() {}\n"))
        document = [f"| {path} | local | none | local |\n" for path in routes + long_paths]
        document.extend(f"| private[/private/{name}.ts] | owns `{path}` | none | local |\n"
                        for name, path in zip(("a", "b"), private_paths))
        self.write("ARCHITECTURE.md", "".join(document))

        inventory = atlas_interfaces.inspect_workspace_atlas(str(self.workspace))["modules"]
        self.assertEqual(len(inventory), len(paths))
        self.assertEqual(len({module["id"] for module in inventory}), len(paths))
        by_path = {}
        for module in inventory:
            self.assertFalse(module["unmapped"])
            self.assertEqual(len(module["interfaces"]), 1)
            by_path[module["interfaces"][0]["path"]] = module["label"]
        self.assertEqual(by_path, {
            **{path: path for path in routes},
            **dict.fromkeys(long_paths, long_prefix[:64]),
            **dict.fromkeys(private_paths, "private[]"),
        })
        self.assertNotIn("/private/", json.dumps(inventory))

    def test_scope_hints_preserve_scoped_packages_and_route_groups(self):
        owned = {"packages/@openmaic/classroom/task.py", "lib/engine.py", "app/(admin)/console.py"}
        unowned = {"packages/@openmaic/editor/view.py", "packages/other/store.py",
                   "library/bookshelf.py", "app/public/home.py", "loose/unqualified.py"}
        self.track(dict.fromkeys(owned | unowned, "def run(): pass\n"))
        self.write("ARCHITECTURE.md",
                   "| web (packages/@openmaic/classroom/; 'lib/'；app/(admin)/，unqualified.py, "
                   "`/packages/`, `/library/`) | local | none | local |\n")
        inventory = self.module_files()
        self.assertEqual(inventory.pop("web"), owned)
        self.assertEqual(set().union(*inventory.values()), unowned)

    def test_scope_hints_keep_spaces_inside_matching_quotes(self):
        owned = "space folder/logic.py"
        unowned = {"space/other.py", "folder/other.py"}
        self.track(dict.fromkeys({owned} | unowned, "def run(): pass\n"))
        for opening, closing in (('`', '`'), ("'", "'"), ('"', '"'), ('“', '”'), ('‘', '’')):
            with self.subTest(opening=opening):
                self.write("ARCHITECTURE.md",
                           f"| owner ({opening}space folder/{closing}) | local | none | local |\n")
                inventory = self.module_files()
                self.assertEqual(inventory.pop("owner"), {owned})
                self.assertEqual(set().union(*inventory.values()), unowned)

    def test_nested_declarations_split_import_connected_units_and_retain_edges(self):
        self.track({"app/main.py": "from .billing import route\ndef start(): pass\n",
                    "app/billing/route.py": "from .. import main\ndef bill(): pass\n"})
        self.assertEqual(bbx_atlas._scan_code(self.workspace, include_metadata=False)[1],
                         {"app/": {"app/main.py", "app/billing/route.py"}})
        self.write("ARCHITECTURE.md", "| portal (app/) | local | none | local |\n"
                   "| billing (app/billing/) | local | none | local |\n")
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        graph = self.graph(rows)
        self.assertEqual(self.module_files(), {"portal": {"app/main.py"}, "billing": {"app/billing/route.py"}})
        self.assertEqual(self.edges(graph), {("portal", "billing"), ("billing", "portal")})
        self.assertEqual({label: node["path"] for label, node in self.nodes(graph).items()},
                         {"portal": "app/", "billing": "app/billing/"})

    def test_mixed_unit_split_preserves_existing_keys_and_unclaimed_members(self):
        units = {"outside/": {"outside/entry.py", "pkg/worker.py"}, "pkg/": {"pkg/core.py"}}
        boundaries = bbx_atlas._split_mixed_units(units, {"pkg": "registered"})
        self.assertEqual(units, {"outside/": {"outside/entry.py"}, "pkg/": {"pkg/core.py"},
                                 "pkg/worker.py": {"pkg/worker.py"}})
        self.assertEqual(boundaries, {"outside/": None, "pkg/": "pkg", "pkg/worker.py": "pkg"})

    def test_deepest_exclusive_claim_beats_matching_words_in_child_paths(self):
        billing = {"app/api/billing/orders/handler.py", "app/api/billing/reports/summary.py"}
        self.track(dict.fromkeys({"app/layout/start.py"} | billing, "def run(): pass\n"))
        self.write("ARCHITECTURE.md", "| orders (app/) | local | none | local |\n"
                   "| payments (app/api/billing/) | local | none | local |\n")
        self.assertEqual(self.module_files(), {"orders": {"app/layout/start.py"}, "payments": billing})

    def test_live_module_ids_claim_directories_and_exact_files(self):
        self.track({"src/other/worker.py": "def work(): pass\n", "src/sub/api.py": "def call(): pass\n"})
        self.write("ARCHITECTURE.md", "| src | local | none | local |\n"
                   "| src/sub/api.py | local | none | local |\n")
        self.assertEqual(self.module_files(), {"src": {"src/other/worker.py"}, "src/sub/api.py": {"src/sub/api.py"}})

    def test_exact_file_claim_splits_a_directory_unit_when_rows_compete(self):
        remaining = {"src/__init__.py", "src/worker.py"}
        api = "src/api.py"
        paths = remaining | {api}
        self.track(dict.fromkeys(paths, "def run(): pass\n"))
        scan = bbx_atlas._scan_code(self.workspace, include_metadata=False)
        self.assertEqual(scan[1], {"src/": paths})
        self.write("ARCHITECTURE.md", "| src | local | none | local |\n"
                   "| src/api.py | local | none | local |\n")
        self.assertEqual(self.module_files(), {"src": remaining, api: {api}})

    def test_shared_directory_keeps_rows_live_without_granting_ownership(self):
        self.track({"src/a/entry.py": "", "src/b/entry.py": "", "src/z/entry.py": ""})
        rows = [{"module_id": "writer", "scope_hint": "src/"}, {"module_id": "reader", "only_does": "`src/`"}]
        graph = self.graph(rows)
        self.assertEqual(graph["pruned_count"], 0)
        self.assertEqual({node["path"] for node in graph["nodes"]}, {"src/a/", "src/b/", "src/z/"})
        self.assertTrue(all(node["unmapped"] for node in graph["nodes"]))

        self.track({"isolated/owner.py": ""})
        rows[0]["only_does"] = "`isolated/owner.py`"
        graph = self.graph(rows)
        self.assertEqual(self.nodes(graph)["writer"]["path"], "isolated/")
        self.assertEqual({node["path"] for node in graph["nodes"] if node["unmapped"]},
                         {"src/a/", "src/b/", "src/z/"})

    def test_promoted_parent_path_does_not_activate_for_child_module_files(self):
        self.track({"app/dashboard/screen.ts": "", "app/settings/page.ts": "", "app/api/billing/route.ts": ""})
        rows = [{"module_id": "portal", "scope_hint": "app/"},
                {"module_id": "billing", "scope_hint": "app/api/billing/"}]
        with patch.object(bbx_atlas, "_live_metadata", return_value=(set(), [
            (["app/api/billing/route.ts"], "更新账单"),
        ])):
            nodes = self.nodes(self.graph(rows))
        self.assertEqual(nodes["portal"]["path"], "app/")
        self.assertEqual(nodes["portal"]["active_goal"], "")
        self.assertEqual(nodes["billing"]["active_goal"], "更新账单")

    def test_architecture_parser_rejects_linked_documents(self):
        legacy = self.write("openspec/atlas.md", "| legacy | none | none | local |\n")
        external = self.temp / "outside.md"
        external.write_text("| outside | none | none | local |\n", encoding="utf-8")
        atlas = self.workspace / "ARCHITECTURE.md"
        atlas.symlink_to(external)
        workspace = str(self.workspace)
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])
        external.unlink()
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])

        atlas.unlink()
        outside_dir = self.temp / "outside"
        legacy.parent.rename(outside_dir)
        legacy.parent.symlink_to(outside_dir, target_is_directory=True)
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])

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
python3 dynamic.py <<DATA
import dead
DATA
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
  const argv = ['-B', a === 'a.py' ? ctl : ctl]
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

    def test_typed_js_binding_and_parameter_shadowing(self):
        edges = self.references({
            "typed.ts": """import /* dependency */ './dep';
const shadowed = 'dead.py';
let outer = 'live.py';
function dormant() { outer = 'dead.py'; }
spawn('python', [outer]);
function invoke(shadowed: string) { spawn('python', [shadowed]); }
function pathForScript(): string {
  let chosen: string = 'dead.py';
  chosen = 'live.py';
  return chosen;
}
execFile('python', [pathForScript()]);
""",
            "dep.ts": "", "live.py": "", "dead.py": "",
        })
        self.assertEqual(edges, {("typed.ts", "dep.ts"): 2, ("typed.ts", "live.py"): 1})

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

    def test_cohesive_checkout_root_uses_a_real_entry_file_as_uid(self):
        self.track({"index.mjs": "import './render.mjs'", "render.mjs": ""})
        self.assertEqual([n["path"] for n in self.graph()["nodes"]], ["index.mjs"])

    def test_unmapped_routes_and_nested_packages_fold_to_local_roots(self):
        expected = {
            "features": {"features/[runId]/route.py", "features/(group)/details/page.py",
                         "features/(group)/(nested)/audit/route.py"},
            "[root]": {"[root]/entry.py"},
            "pkg": {"pkg/core/worker.py", "pkg/utils/format.py"},
            "pkg/nested": {"pkg/nested/api/one.py", "pkg/nested/storage/two.py"},
            "rust": {"rust/bin/main.rs", "rust/src/lib.rs"},
            "go": {"go/server/main.go", "go/worker/tool.go"},
            "loose": {"loose/one.py"},
            "outside": {"outside/two.py"},
            "root": {"root.py"},
        }
        sources = dict.fromkeys(set().union(*expected.values()), "")
        sources.update({"package.json": "{}", "pkg/package.json": "{}", "pkg/nested/pyproject.toml": "",
                        "rust/Cargo.toml": "", "go/go.mod": ""})
        self.track(sources)
        graph = self.graph()
        self.assertEqual({node["label"] for node in graph["nodes"]}, expected.keys())
        self.assertEqual(graph["registered_count"], 0)
        self.assertEqual(graph["unmapped_count"], len(expected))
        scan = bbx_atlas._scan_code(self.workspace, include_metadata=False)
        nodes, members, *_ = bbx_atlas._atlas_topology(self.workspace, [], scan)
        self.assertEqual({nodes[mid]["label"]: paths for mid, paths in members.items()}, expected)

    def test_unmapped_route_folding_preserves_a_nested_go_package(self):
        expected = {
            "app/": {"app/(tenant)/page.ts", "app/(tenant)/layout/entry.ts"},
            "app/(tenant)/service/": {"app/(tenant)/service/cmd/main.go", "app/(tenant)/service/internal/handler.go"},
        }
        sources = dict.fromkeys(set().union(*expected.values()), "")
        sources.update({"app/package.json": "{}", "app/(tenant)/service/go.mod": "module service\n"})
        self.track(sources)

        scan = bbx_atlas._scan_code(self.workspace, include_metadata=False)
        nodes, members, _, _, _, counts = bbx_atlas._atlas_topology(self.workspace, [], scan)
        self.assertEqual({nodes[mid]["path"]: paths for mid, paths in members.items()}, expected)
        self.assertEqual(counts, {"registered_count": 0, "unmapped_count": 2})

    def test_unmapped_folds_do_not_merge_into_claimed_directory_keys(self):
        expected = {"known": {"pkg/entry.py"}, "pkg/(group)": {"pkg/(group)/route.py"},
                    "pkg/isolated": {"pkg/isolated/work.py"},
                    "pkg/nested": {"pkg/nested/src/tool.py", "pkg/nested/bin/main.py"}}
        sources = dict.fromkeys(set().union(*expected.values()), "def run(): pass\n")
        sources.update({"pkg/package.json": "{}", "pkg/nested/package.json": "{}"})
        self.track(sources)
        self.write("ARCHITECTURE.md", "| known | `pkg/entry.py` | none | local |\n")
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        graph = self.graph(rows)
        self.assertEqual(self.nodes(graph)["known"]["path"], "pkg/")
        self.assertEqual(graph["registered_count"], 1)
        self.assertEqual(graph["unmapped_count"], 3)
        self.assertEqual(self.module_files(), expected)

    def test_limit_folds_smallest_unregistered_units_with_relative_paths(self):
        self.track({"a.py": "", "b.py": "", **{f"many/d{i:02}/entry.py": "" for i in range(ATLAS_MAX_NODES + 8)}})
        graph = self.graph([{"module_id": "a", "only_does": "`a.py`"}])
        nodes = self.nodes(graph)
        self.assertEqual(len(nodes), ATLAS_MAX_NODES)
        self.assertEqual(nodes["a"]["path"], "a.py")
        self.assertEqual(nodes["many"]["path"], "many/")
        self.assertTrue(all(n["path"] not in ("/", "./", "") and not Path(n["path"]).is_absolute() for n in nodes.values()))

    def test_limit_preserves_registered_uids_when_one_free_cluster_remains(self):
        packages = {f"pkg{i}": [] for i in range(ATLAS_MAX_NODES)}
        rows = self.modules(packages)
        self.track({"pkg0/extra/loose.py": ""})
        graph = self.graph(rows)
        self.assertEqual({n["path"] for n in graph["nodes"]}, {p + "/" for p in packages})
        self.assertTrue(all(not n["unmapped"] for n in graph["nodes"]))

    def test_panel_totals_and_cli_diagnostics_preserve_unmapped_units_beyond_limit(self):
        packages = {f"pkg{i}": [] for i in range(ATLAS_MAX_NODES)}
        rows = self.modules(packages)
        self.track({"outside/loose.py": ""})
        self.write("ARCHITECTURE.md", "\n".join(f"| {name} | `{name}/` | none | local |" for name in packages))
        graph = self.graph(rows)
        self.assertEqual(len(graph["nodes"]), ATLAS_MAX_NODES)
        self.assertTrue(all(not node["unmapped"] for node in graph["nodes"]))
        self.assertEqual(graph["registered_count"], ATLAS_MAX_NODES)
        self.assertEqual(graph["unmapped_count"], 1)
        diagnose = self.cli_diagnose()
        self.assertEqual(diagnose["diagnostics"]["unmapped_modules"], ["unmapped:outside/"])
        self.assertIn("- 未登记模块 `outside`", diagnose["markdown"])

    def test_limit_folds_registered_units_when_no_free_cluster_remains(self):
        rows = self.modules({f"pkg{i:02}": [] for i in range(ATLAS_MAX_NODES + 3)})
        graph = self.graph(rows)
        self.assertEqual(len(graph["nodes"]), bbx_atlas.MAX_NODES)
        self.assertTrue(all(not n["unmapped"] for n in graph["nodes"]))
        self.assertEqual(graph["registered_count"], len(rows))
        self.assertEqual(graph["unmapped_count"], 0)

    def test_doc_only_limits_registered_rows(self):
        rows = [{"module_id": f"module{i:02}"} for i in range(ATLAS_MAX_NODES + 1)]
        with patch.object(bbx_atlas, "_tracked_files", return_value=None):
            graph = self.graph(rows)
        self.assertEqual(graph["source_mode"], "doc_only")
        self.assertEqual(len(graph["nodes"]), bbx_atlas.MAX_NODES)
        self.assertEqual(graph["registered_count"], len(rows))
        self.assertEqual(graph["unmapped_count"], 0)

    def test_empty_graph_has_zero_ownership_counts(self):
        graph = bbx_atlas.build_atlas_graph("", [])
        self.assertEqual(graph["registered_count"], 0)
        self.assertEqual(graph["unmapped_count"], 0)

    def test_code_only_cli_diagnostics_describe_automatic_discovery(self):
        self.track({"outside/loose.py": ""})
        result = self.cli_diagnose("--json")
        self.assertEqual(result["source_mode"], "code_only")
        self.assertEqual(result["diagnostics"]["unmapped_modules"], ["unmapped:outside/"])
        self.assertIn("- 自动发现模块（未登记） `outside`", result["markdown"])

    def test_interface_inventory_uses_uncapped_ownership_and_unreduced_edges(self):
        adjacency = {"front": ["middle", "end"], "middle": ["end"], "end": ["deep"], "deep": []}
        adjacency.update({f"extra{i:02}": [] for i in range(ATLAS_MAX_NODES)})
        rows = self.modules(adjacency)
        self.track({"front/impl.py": "import end\ndef launch(): pass\n",
                    "middle/impl.py": "def route(): pass\n",
                    "end/impl.py": "def store(): pass\n",
                    "deep/impl.py": "def persist(): pass\n"})
        self.write("ARCHITECTURE.md", "\n".join(f"| {name} | `{name}/` | none | local |" for name in adjacency))
        workspace = str(self.workspace)
        with patch.object(bbx_atlas, "_live_metadata") as live, patch.object(bbx_atlas, "_label") as label:
            result = atlas_interfaces.inspect_workspace_atlas(workspace, scopes=("./front*",))
        live.assert_not_called()
        label.assert_not_called()
        self.assertFalse(self.config.exists())
        self.assertEqual(len(self.graph(rows)["nodes"]), bbx_atlas.MAX_NODES)
        self.assertEqual(len(result["modules"]), len(adjacency))
        self.assertEqual(self.edges({"nodes": result["modules"], "edges": result["edges"]}), {
            ("front", "middle"), ("front", "end"), ("middle", "end"), ("end", "deep"),
        })
        modules = {module["id"]: module for module in result["modules"]}
        self.assertEqual(modules["end"]["fan_in"], 2)
        self.assertEqual({item["module_id"] for item in result["reuse_reminders"]}, {"front", "middle", "end"})
        self.assertIn("## 复用提醒", result["markdown"])
        self.assertIn("front/impl.py:2", result["markdown"])

        missed = atlas_interfaces.inspect_workspace_atlas(workspace, scopes=("missing/**/*.py",))
        self.assertEqual(missed["reuse_reminders"], [])
        self.assertNotIn("复用提醒", missed["markdown"])

    def test_interfaces_extract_public_python_js_and_cli_without_absolute_paths(self):
        absolute = str(self.temp / "private")
        self.track({
            "api/model.py": rf'''def lookup(item: str, /, *, limit: int = 1) -> str:
    def hidden(): pass
    pass
async def load(path={absolute!r}, home=r"C:\private\drop") -> None: pass
def _private(): pass
class Item(Base, metaclass=Meta):
    def method(self): pass
''',
            "api/web.ts": '''// export function fake() {}
const sample = `export class Template {}`;
export
async function fetchData() {}
export default class Handler {}
export const limit = 42;
function privateHelper() {}
export abstract class Renderer {}
''',
            "api/cli.py": '''BBX_SUBCOMMANDS: dict = {
    "scan": SubcommandSpec("scan", positionals=(("target", True),), options=(
        OptionSpec("--mode", required=True), OptionSpec("--dry-run", takes_value=False),
    )),
    "probe": SubcommandSpec("probe", repo=False),
}
raise RuntimeError("source must never execute")
''',
            "broken/bad.py": "def broken(\n",
        })
        result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), scopes=("api/",))
        signatures = {interface["name"]: (interface["signature"], interface["path"], interface["line"])
                      for module in result["modules"] for interface in module["interfaces"]}
        self.assertEqual(signatures, {
            "lookup": ("def lookup(item: str, /, *, limit: int=1) -> str", "api/model.py", 1),
            "load": ("async def load(path='', home='') -> None", "api/model.py", 4),
            "Item": ("class Item(Base, metaclass=Meta)", "api/model.py", 6),
            "fetchData": ("export async function fetchData", "api/web.ts", 3),
            "Handler": ("export default class Handler", "api/web.ts", 5),
            "limit": ("export const limit", "api/web.ts", 6),
            "Renderer": ("export abstract class Renderer", "api/web.ts", 8),
            "scan": ("bbx.py scan <repo> <target> --mode <mode> [--dry-run]", "api/cli.py", 2),
            "probe": ("bbx.py probe", "api/cli.py", 5),
        })
        raw = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(absolute, raw)
        self.assertNotIn(r"C:\\private", raw)

    def test_legacy_diagnostics_and_explicit_refresh(self):
        self.track({"known/api.py": "def run(): pass", "other/help.py": "def help_text(): pass"})
        self.write("openspec/atlas.md", "| known | `known/` | none | local |\n"
                   "| stale | `retired/old.py` | none | local |\n")
        rows = atlas_interfaces.parse_architecture_rows(str(self.workspace))
        with patch.object(bbx_atlas, "_label") as label:
            result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), diagnose=True, refresh=True)
        label.assert_called_once_with(self.workspace, rows, force=True)
        self.assertEqual(result["source_mode"], "hybrid")
        self.assertEqual(result["diagnostics"], {
            "has_architecture_md": False, "legacy_atlas_md": True,
            "unmapped_modules": ["unmapped:other/"], "pruned_count": 1,
        })
        self.assertEqual(result["reuse_reminders"], [])
        self.assertIn("失效登记 1 个", result["markdown"])
        self.write("ARCHITECTURE.md", "| other | `other/` | none | local |\n")
        result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), diagnose=True)
        self.assertEqual(result["diagnostics"], {
            "has_architecture_md": True, "legacy_atlas_md": True,
            "unmapped_modules": ["unmapped:known/"], "pruned_count": 0,
        })

    def test_interface_refresh_applies_the_shared_label_cache(self):
        self.track({"api/service.py": "def start(): pass\n"})
        self.fake_bridge("""echo '{"layers":{"L0":{"name":"服务","why":"接收请求"}},"tags":{"n0":"入口"}}'\n""")
        result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=True)
        self.assertEqual(result["layers"][0]["label"], "服务")
        self.assertEqual(result["modules"][0]["tag"], "入口")
        self.assertTrue(self.cache().is_file())

    def test_doc_only_preserves_rows_and_sanitizes_all_text(self):
        outside_git = self.temp / "documents"
        outside_git.mkdir()
        absolute = str(outside_git)
        with patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.temp)):
            graph = bbx_atlas.build_atlas_graph(str(outside_git), [{
                "module_id": "module", "status": "常规状态说明很长字符",
                "only_does": f"进程{absolute}/gone.py 与 /another/private.py " + "a" * ATLAS_DISPLAY_TEXT_LIMIT,
                "never_does": r"外泄 C:\private\file.py 或 \\server\share\secret",
            }])
        self.assertEqual(graph["source_mode"], "doc_only")
        self.assertEqual(graph["pruned_count"], 0)
        self.assertEqual(graph["layers"], [{"id": "L0", "label": "模块", "why": "", "ai_named": False}])
        self.assertEqual(graph["nodes"][0]["path"], "")
        self.assertEqual(len(graph["nodes"][0]["tag"]), 8)
        self.assertEqual(len(graph["nodes"][0]["only_does"]), ATLAS_DISPLAY_TEXT_LIMIT)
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

    def set_cache(self, names, tags=None, fail_until=0):
        path = self.cache()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"names": names, "tags": tags or {}, "fail_until": fail_until}), encoding="utf-8")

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
        self.assertFalse(any({"label", "name-layers"}.intersection(call.args[0]) for call in popen.call_args_list))
        self.config.mkdir(exist_ok=True)
        (self.config / "workspace_state.json").write_text(json.dumps({
            "workspaces": {str(self.workspace): {"paused": True}},
        }))
        os.environ["BBX_ATLAS_BRIDGE"] = str(self.temp / "unreachable")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.graph()
        self.assertFalse(any({"label", "name-layers"}.intersection(call.args[0]) for call in popen.call_args_list))
        self.assertFalse(self.cache().with_suffix(".lock").exists())

    def fake_bridge(self, script):
        bridge = self.temp / "fake-bridge.sh"
        bridge.write_text(script, encoding="utf-8")
        os.environ["BBX_ATLAS_BRIDGE"] = str(bridge)

    def cli(self, command, *options):
        return subprocess.check_output(
            [sys.executable, "-B", str(SCRIPTS / "bbx_atlas.py"), command, "--workspace", str(self.workspace), *options],
            text=True, timeout=8,
        )

    def cli_diagnose(self, *options):
        runtime = SCRIPTS.parent / "runtime" / "bbx.py"
        return json.loads(subprocess.check_output(
            [sys.executable, "-B", str(runtime), "atlas", str(self.workspace), "--diagnose", *options],
            text=True, timeout=8,
        ))

    @contextmanager
    def workers(self):
        children = []
        launch = subprocess.Popen

        def popen(args, *positional, **kwargs):
            child = launch(args, *positional, **kwargs)
            if "label" in args:
                children.append(child)
            return child

        with patch.object(subprocess, "Popen", side_effect=popen):
            try:
                yield children
            finally:
                for child in children:
                    self.assertEqual(child.wait(timeout=8), 0)

    def test_background_lock_and_complete_anonymous_bridge_request(self):
        self.track({"private_directory/launch.py": "import store\n", "lib/data-store/store.py": ""})
        self.write("ARCHITECTURE.md",
                   "| Module | Status | Scope | Exclusions | Flow |\n"
                   "| --- | --- | --- | --- | --- |\n"
                   "| private/request-router.py | active | 调度任务，处理 `private_directory/launch.py` "
                   "和 local/state.db | secret_code | local |\n")
        request = self.temp / "request"
        os.environ["REQUEST_COPY"] = str(request)
        self.fake_bridge(
            'test "$1 $2 $3" = "run-reviewer --effort low" || exit 32\n'
            'test -z "$(ls -A "$4")" || exit 33\n'
            'cp "$5" "$REQUEST_COPY"\nsleep 0.2\n'
            """echo '{"layers":{"L0":{"name":"请求","why":"接受来件"},"L1":{"name":"存储","why":""}},"tags":{"n0":"调度","n1":"落库"}}'\n"""
        )
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        with self.workers() as children:
            first = self.graph(rows)
            self.graph(rows)
            self.assertEqual(len(children), 1)
        self.assertEqual([l["label"] for l in first["layers"]], ["入口", "底座"])
        named = self.graph(rows)
        self.assertEqual(json.loads(self.cli("graph")), named)
        self.assertEqual([l["label"] for l in named["layers"]], ["请求", "存储"])
        self.assertEqual([n["tag"] for n in named["nodes"]], ["调度", "落库"])
        prompt = request.read_text()
        for private in ("/", "\\", "`", ".py", ".db", "private_directory", "secret_code", "unmapped:"):
            self.assertNotIn(private, prompt)
        topology = json.loads(prompt.splitlines()[-1])
        self.assertEqual(topology["layers"], ["L0", "L1"])
        self.assertEqual(topology["edges"], [{"from": "n0", "to": "n1"}])
        self.assertEqual(topology["nodes"][0]["name"], "request-router")
        self.assertIn("调度任务", topology["nodes"][0]["role"])
        self.assertLessEqual(len(topology["nodes"][0]["role"]), 40)
        self.assertEqual(topology["nodes"][1], {"id": "n1", "name": "data-store", "layer": "L1", "files": 1})
        self.assertEqual(set(json.loads(self.cache().read_text())), {"names", "tags", "fail_until"})

    def test_jaccard_hit_still_spawns_for_new_tag_and_force_refreshes_both(self):
        self.track({"a.py": "", "b.py": "", "c.py": ""})
        self.fake_bridge("""echo '{"layers":{"L0":{"name":"部件","why":""}},"tags":{"n0":"已有","n1":"已有","n2":"已有","n3":"新增"}}'\n""")
        self.cli("name-layers")
        self.track({"d.py": ""})
        with self.workers() as children:
            first = self.graph()
            self.assertTrue(first["layers"][0]["ai_named"])
            self.assertEqual(first["layers"][0]["label"], "部件")
            self.assertEqual(self.nodes(first)["d"]["tag"], "未登记")
            self.assertEqual(len(children), 1)
        with self.workers() as children:
            self.assertEqual(self.nodes(self.graph())["d"]["tag"], "新增")
            self.assertEqual(len(children), 0)

        self.fake_bridge("""echo '{"layers":{"L0":{"name":"组件","why":"重新审阅"}},"tags":{"n0":"更新","n1":"更新","n2":"更新","n3":"更新"}}'\n""")
        self.cli("label")
        self.assertEqual(self.graph()["layers"][0]["label"], "部件")
        self.cli("label", "--force")
        refreshed = self.graph()
        self.assertEqual(refreshed["layers"][0]["label"], "组件")
        self.assertEqual({n["tag"] for n in refreshed["nodes"]}, {"更新"})

    def test_tag_digest_follows_description_and_hits_independently(self):
        self.track({"router.py": ""})
        row = {"module_id": "router", "only_does": "调度"}
        key = "router:" + hashlib.sha1("调度".encode()).hexdigest()[:8]
        self.set_cache({}, {key: "派单"})
        graph = self.graph([row])
        self.assertEqual(graph["nodes"][0]["tag"], "派单")
        self.assertFalse(graph["layers"][0]["ai_named"])
        self.set_cache({"router": {"name": "入口", "why": ""}}, {key: "派单"})
        graph = self.graph([{**row, "only_does": "复核"}])
        self.assertTrue(graph["layers"][0]["ai_named"])
        self.assertEqual(graph["nodes"][0]["tag"], "复核")

    def test_partial_review_keeps_existing_name_and_backs_off_on_duplicate(self):
        self.track({"top/entry.py": "import sink", "bottom/sink.py": ""})
        top, bottom = self.graph()["nodes"]
        self.set_cache({bottom["id"]: {"name": "存储", "why": ""}})
        self.fake_bridge("""echo '{"layers":{"L0":{"name":"存储","why":""}},"tags":{"n0":"派单","n1":"x"}}'\n""")
        self.cli("label")
        graph = self.graph()
        self.assertEqual([(l["label"], l["ai_named"]) for l in graph["layers"]], [("入口", False), ("存储", True)])
        self.assertEqual(self.nodes(graph)[top["label"]]["tag"], "派单")
        self.assertGreater(json.loads(self.cache().read_text())["fail_until"], time.time())

    def test_bridge_failure_and_invalid_reply_write_backoff(self):
        self.track({"a.py": ""})
        for script in (
            "exit 9\n",
            """echo '{"layers":{"L0":{"name":"BAD","why":""}},"tags":{"n0":"A","unknown":"未知"}}'\n""",
        ):
            with self.subTest(script=script):
                self.set_cache({})
                self.fake_bridge(script)
                start = time.time()
                self.cli("name-layers")
                cache = json.loads(self.cache().read_text())
                self.assertEqual(cache["names"], {})
                self.assertEqual(cache["tags"], {})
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

    def test_live_metadata_reads_v9_inflight_jsonl_runs_and_skips_landed(self):
        self.track({"src/entry.py": "", "util/engine.py": ""})
        runs = self.workspace / ".git/bbx/runs"
        runs.mkdir(parents=True)
        active_wt = self.temp / "wt-active"
        active_wt.mkdir()
        done_wt = self.temp / "wt-done"
        done_wt.mkdir()
        (runs / "active.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "run_created", "run_id": "active", "goal": "V9在途目标"}),
                json.dumps({"type": "slice_created", "run_id": "active", "slice_id": "s1",
                            "wt_real": str(active_wt), "spec": {"scope": {"allowed": ["src/**"]}}}),
            ]) + "\n{\"type\":\"partial",
            encoding="utf-8",
        )
        (runs / "landed.jsonl").write_text(
            "\n".join([
                json.dumps({"type": "run_created", "run_id": "landed", "goal": "已合流目标"}),
                json.dumps({"type": "slice_created", "run_id": "landed", "slice_id": "s2",
                            "wt_real": str(done_wt), "spec": {"scope": {"allowed": ["util/**"]}}}),
                json.dumps({"type": "batch_landed", "run_id": "landed"}),
            ]) + "\n",
            encoding="utf-8",
        )
        nodes = self.nodes(self.graph())
        self.assertEqual(nodes["src"]["active_goal"], "V9在途目标")
        self.assertEqual(nodes["util"]["active_goal"], "")

    def test_bridge_labels_defaults_to_v9_run_review_adapter(self):
        self.track({"a.py": ""})
        runtime_dir = str(SCRIPTS.parent / "runtime")
        if runtime_dir not in sys.path:
            sys.path.insert(0, runtime_dir)
        import bbx_adapters
        reply = bbx_adapters.TurnResult(
            True, 0, "codex",
            raw_text='{"layers":{"L0":{"name":"核心","why":"负责核心计算"}},"tags":{"n0":"核心模块"}}',
        )
        cache_path = self.cache()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        with patch.object(bbx_adapters, "run_review", return_value=reply) as mock_review:
            payload = bbx_atlas._bridge_labels(cache_path, {"layers": ["L0"], "nodes": [], "edges": []})
        self.assertEqual(payload["layers"]["L0"]["name"], "核心")
        self.assertEqual(payload["tags"]["n0"], "核心模块")
        mock_review.assert_called_once()
        self.assertEqual(mock_review.call_args.kwargs["role"], "reviewer")
        self.assertEqual(mock_review.call_args.kwargs["effort"], "low")
        self.assertIs(mock_review.call_args.kwargs["readonly"], True)


if __name__ == "__main__":
    unittest.main()
