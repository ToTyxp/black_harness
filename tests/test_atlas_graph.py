from collections import Counter
from contextlib import contextmanager
from graphlib import TopologicalSorter
import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = REPO_ROOT / "plugin" / "scripts"
with patch.object(sys, "path", [str(SCRIPTS), *sys.path]):
    import atlas_interfaces
    import bbx_atlas
    import bbx_adapters
    import bbx_ctl
    import bbx_ledger
    import telemetry_store
    from guards.defaults import ATLAS_DISPLAY_TEXT_LIMIT, ATLAS_MAX_NODES, ATLAS_RAW_CELL_LIMIT


class PanelTranscriptTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    @staticmethod
    def planner(model, created_at):
        return {
            "type": "PLANNER_RESPONSE", "model": model, "created_at": created_at,
            "output_tokens": 20, "tool_calls": [{}], "status": "DONE",
        }

    def transcript(self, name, records):
        path = self.temp / name
        path.write_bytes(b"".join(json.dumps(record, ensure_ascii=False).encode("utf-8") + b"\r\n"
                                  for record in records))
        return path

    def test_recent_transcripts_order_utc_and_measure_mixed_timestamps(self):
        earlier = self.transcript("earlier.jsonl", [
            self.planner("offset-model", "2026-11-26T08:00:00+08:00"),
            {"type": "TOOL_RESULT", "created_at": "2026-11-26T00:00:02"},
            self.planner("invalid-model", "invalid"),
        ])
        later = self.transcript("later.jsonl", [
            self.planner("utc-model", "2026-11-26T03:00:00Z"),
            {"type": "TOOL_RESULT", "created_at": "2026-11-26T11:00:04+08:00"},
            self.planner("fractional-model", "2026-11-26T03:00:00.1"),
            {"type": "TOOL_RESULT", "created_at": None},
        ])
        with patch.object(bbx_ctl, "_find_recent_agy_transcripts", return_value=[earlier, later]):
            result = bbx_ctl.collect_antigravity_session("")
        self.assertEqual(result["active_model"], "fractional-model")
        self.assertEqual([(run["model"], run["tok_per_sec"]) for run in result["runs"]],
                         [("fractional-model", 0), ("utc-model", 5), ("offset-model", 10)])

    def test_tail_jsonl_preserves_unicode_separators_at_the_byte_limit(self):
        text = "first\u2028second\u2029third"
        record = {**self.planner("unicode-model", "2026-11-26T03:00:00Z"), "text": text}
        path = self.transcript("unicode.jsonl", [{"text": text}, record])
        tail_size = len(json.dumps(record, ensure_ascii=False).encode("utf-8")) + len(b"\r\n")
        for extra in (0, 10):
            with self.subTest(extra=extra):
                raw, = bbx_ctl._read_tail_lines_forward(path, max_bytes=tail_size + extra)
                self.assertFalse(raw.endswith("\r"))
                self.assertEqual(json.loads(raw), record)
                (_, run), = bbx_ctl._parse_agy_transcript(path, max_bytes=tail_size + extra)
                self.assertEqual(run["model"], "unicode-model")

    def test_telemetry_lookup_preserves_unicode_separators(self):
        diagnostic = "first\u2028second\u2029third"
        with patch.object(telemetry_store, "get_log_dir", return_value=str(self.temp / "logs")):
            event_id = telemetry_store.append_event(
                component="other", action="other_tool", exit_code=1, is_anomaly=True, raw_diag=diagnostic,
            )
            events = telemetry_store.lookup_local_events({event_id})
        self.assertEqual(events[event_id]["local_only"]["raw_diag"], diagnostic)


class AtlasGraphTests(unittest.TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.workspace = self.temp / "workspace"
        self.workspace.mkdir()
        self.config = self.temp / "config"
        self.enterContext(patch.dict(os.environ, CODEX_BLACKBOX_CONFIG_DIR=str(self.config)))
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
        self.assertEqual(set(nodes), {"first", "runner", "lone", "other"})
        self.assertEqual(nodes["first"]["path"], "pkg/")
        self.assertEqual(nodes["runner"]["path"], "pkg/alpha.py")
        self.assertEqual(nodes["lone"]["path"], "loose/")
        self.assertTrue(nodes["other"]["unmapped"])
        self.assertEqual(graph["pruned_count"], 0)

    def test_unique_claims_split_clusters_without_stealing_shared_or_unclaimed_files(self):
        self.track({
            "engine/__init__.py": "", "engine/entry.py": "from . import tools, shared",
            "engine/tools.py": "def tools(): pass", "engine/shared.py": "def shared(): pass",
        })
        self.write("ARCHITECTURE.md", "\n".join((
            "| runtime | `engine/` uses `entry.py` and `shared.py` | none | local |",
            "| utilities | `tools.py` uses `shared.py` | none | local |",
        )))
        result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), diagnose=True)
        modules = {module["id"]: module for module in result["modules"]}
        self.assertEqual(set(modules), {"runtime", "utilities"})
        self.assertEqual([item["path"] for item in modules["runtime"]["interfaces"]], ["engine/shared.py"])
        self.assertEqual([item["path"] for item in modules["utilities"]["interfaces"]], ["engine/tools.py"])
        self.assertEqual(result["edges"], [{"from": "runtime", "to": "utilities"}])

    def test_declarative_agents_do_not_attach_to_code_or_count_as_pruned(self):
        self.track({"agent/module.py": "def start(): pass", "plugin/agents/lead.md": "---\nname: lead\n---"})
        self.write("ARCHITECTURE.md", "\n".join((
            "| agent | `plugin/agents/lead.md` coordinates | none | local |",
            "| retired | `plugin/agents/missing.md` | none | local |",
        )))
        result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), diagnose=True)
        self.assertEqual(result["diagnostics"]["pruned_count"], 1)
        self.assertEqual(result["diagnostics"]["declarative_agents"], [{
            "id": "agent", "label": "agent", "paths": ["plugin/agents/lead.md"],
            "only_does": "`plugin/agents/lead.md` coordinates",
        }])
        self.assertEqual({module["id"] for module in result["modules"]}, {"unmapped:agent/"})
        self.assertEqual(result["edges"], [])
        self.assertIn("声明式代理 `agent` · `plugin/agents/lead.md`", result["markdown"])

    def assert_registered_dag(self, result):
        self.assertEqual(result["source_mode"], "hybrid")
        diagnostics = result["diagnostics"]
        self.assertEqual(diagnostics["unmapped_modules"], [])
        self.assertEqual(diagnostics["pruned_count"], 0)
        self.assertEqual(diagnostics["cycles"], [])
        sorter = TopologicalSorter()
        for module in result["modules"]:
            sorter.add(module["id"])
        for edge in result["edges"]:
            sorter.add(edge["from"], edge["to"])
        self.assertEqual(len(tuple(sorter.static_order())), len(result["modules"]))

    def test_repository_atlas_has_no_cycles_unmapped_modules_or_pruned_rows(self):
        if not ((REPO_ROOT / ".git").exists() and (REPO_ROOT / "README.md").is_file()):
            self.skipTest("Requires full Git mother repo checkout")
        result = atlas_interfaces.inspect_workspace_atlas(str(REPO_ROOT), diagnose=True)
        self.assertEqual(result["diagnostics"]["architecture_md_status"], "present")
        self.assertEqual(result["diagnostics"]["legacy_architecture_md_status"], "missing")
        self.assert_registered_dag(result)
        self.assertIn("bbx-squad-lead-agent",
                      {agent["id"] for agent in result["diagnostics"]["declarative_agents"]})

    def test_explicit_ownership_resolves_cycle_and_diagnoses_declarative_agent_in_fixture_repo(self):
        manifest = "plugin/agents/supervisor.md"
        self.track({
            "engine/__init__.py": "",
            "engine/dispatch.py": "import pool.worker\ndef dispatch(): pass\n",
            "engine/storage.py": "def persist(): pass\n",
            "pool/__init__.py": "",
            "pool/worker.py": "import engine.storage\ndef work(): pass\n",
            manifest: "---\nname: supervisor\n---\n",
        })
        workspace = str(self.workspace)
        clustered = atlas_interfaces.inspect_workspace_atlas(workspace, diagnose=True)
        self.assertEqual(clustered["diagnostics"]["cycles"], [["unmapped:engine/", "unmapped:pool/"]])

        role = f"`{manifest}` coordinates workers"
        self.track({"ARCHITECTURE.md": "\n".join((
            "| runtime | `engine/` dispatches via `dispatch.py` | none | local |",
            "| workers | `pool/` runs `worker.py` | none | local |",
            "| ledger | `storage.py` persists results | none | local |",
            f"| supervisor | {role} | none | local |",
        ))})
        result = atlas_interfaces.inspect_workspace_atlas(workspace, diagnose=True)
        self.assert_registered_dag(result)
        self.assertEqual({
            module["id"]: [interface["path"] for interface in module["interfaces"]]
            for module in result["modules"]
        }, {
            "runtime": ["engine/dispatch.py"], "workers": ["pool/worker.py"], "ledger": ["engine/storage.py"],
        })
        self.assertEqual({(edge["from"], edge["to"]) for edge in result["edges"]},
                         {("runtime", "workers"), ("workers", "ledger")})
        self.assertEqual(result["diagnostics"]["declarative_agents"], [{
            "id": "supervisor", "label": "supervisor", "paths": [manifest], "only_does": role,
        }])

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

    def test_architecture_parser_uses_current_doc_and_preserves_inline_markdown(self):
        self.write("openspec/atlas.md", "| `legacy` | owns `old.py` | none | local |\n")
        workspace = str(self.workspace)
        rows = atlas_interfaces.parse_architecture_rows(workspace)
        self.assertEqual(rows, bbx_ctl.parse_workspace_atlas(workspace))
        self.assertEqual(rows, [])
        self.write("docs/architecture.md", r"""~~~markdown
| fenced | none | none | local |
~~~
    | indented | none | none | local |
| Name | Status | Owns | Excludes | Flow |
| :--- | --- | --- | --- | ---: |
| `__svc__` | **active** | `_worker.py` \| `other.py` | `skip.py` | `a\|b` |
| `_worker.py` | __ready__ | owns | none | local |
| *public* | _pending_ | owns | none | local |
| _implicit | unpaired_ | owns | none | local |
""")
        rows = atlas_interfaces.parse_architecture_rows(workspace)
        self.assertEqual(rows, bbx_ctl.parse_workspace_atlas(workspace))
        self.assertEqual([(row["module_id"], row["status"]) for row in rows], [
            ("__svc__", "active"), ("_worker.py", "ready"), ("public", "pending"), ("_implicit", "unpaired_"),
        ])
        self.assertEqual(rows[0]["only_does"], "`_worker.py` | `other.py`")
        self.assertEqual(rows[0]["never_does"], "`skip.py`")
        self.assertEqual(rows[0]["flow"], "`a|b`")

    def test_empty_architecture_is_read_once_without_legacy_fallback(self):
        atlas = self.write("docs/architecture.md")
        self.write("ARCHITECTURE.md", "| legacy | none | none | local |\n")
        with (
            patch("atlas_rows.open", wraps=open, create=True) as open_document,
            patch.object(Path, "open", side_effect=AssertionError("Unexpected atlas reread")),
        ):
            self.assertEqual(bbx_ctl.parse_workspace_atlas(str(self.workspace)), [])
        self.assertEqual(open_document.call_count, 1)
        self.assertEqual(open_document.call_args.args[0], atlas)

    def test_architecture_parser_rejects_linked_and_nonregular_documents(self):
        legacy = self.write("ARCHITECTURE.md", "| legacy | none | none | local |\n")
        external = self.temp / "outside.md"
        external.write_text("| outside | none | none | local |\n", encoding="utf-8")
        atlas = self.workspace / "docs/architecture.md"
        atlas.parent.mkdir()
        atlas.symlink_to(external)
        workspace = str(self.workspace)
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])
        external.unlink()
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])

        atlas.unlink()
        os.mkfifo(atlas)
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])
        atlas.unlink()
        legacy.unlink()
        legacy.symlink_to(external)
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])

    def test_linked_docs_directory_blocks_fallback_and_is_reported(self):
        self.write("ARCHITECTURE.md", "| legacy | none | none | local |\n")
        external = self.temp / "outside"
        external.mkdir()
        (external / "architecture.md").write_text("| outside | none | none | local |\n", encoding="utf-8")
        workspace = str(self.workspace)
        legacy_fingerprint = bbx_atlas.atlas_fingerprint(workspace)
        (self.workspace / "docs").symlink_to(external, target_is_directory=True)
        self.assertEqual(bbx_ctl.parse_workspace_atlas(workspace), [])
        self.assertNotEqual(bbx_atlas.atlas_fingerprint(workspace), legacy_fingerprint)
        result = atlas_interfaces.inspect_workspace_atlas(workspace, diagnose=True)
        self.assertEqual(result["diagnostics"]["architecture_md_status"], "unavailable")
        self.assertFalse(result["diagnostics"]["has_architecture_md"])
        self.assertTrue(result["diagnostics"]["legacy_architecture_md"])
        self.assertIn("`docs/architecture.md` 不可用", result["markdown"])

    def references(self, sources):
        self.track(sources)
        return bbx_atlas._scan_code(self.workspace, include_metadata=False).edges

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
importlib.import_module('pkg.guards.policy')
import_module(name='pkg.feature')
import_module('dynamic.py')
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
cat ./dead.py; head dead.py; tail dead.py; grep x dead.py; rg x dead.py
sed -n p dead.py; awk '{ print }' dead.py; wc dead.py; ls dead.py; stat dead.py
cp dead.py dead.py; mv dead.py dead.py; rm dead.py; chmod +x dead.py
diff dead.py dead.py; echo dead.py; printf '%s' dead.py
env cat dead.py; exec cat dead.py; nohup cat dead.py; timeout 1 cat dead.py
xargs -n 1 cat dead.py
env FLAG=yes python3 feature.py
timeout -s TERM 10 sh ./run.sh
exec source ./more.sh
""",
            "pkg/guards/policy.py": "", "local.py": "", "dynamic.py": "", "dead.py": "",
            "pkg/feature.py": "", "more.sh": "",
        })
        self.assertEqual(edges, {
            ("entry.py", "pkg/guards/policy.py"): 2, ("entry.py", "local.py"): 2,
            ("entry.py", "bin/run.sh"): 1, ("entry.py", "dynamic.py"): 1,
            ("entry.py", "pkg/feature.py"): 2,
            ("bin/run.sh", "pkg/guards/policy.py"): 2, ("bin/run.sh", "local.py"): 2,
            ("bin/run.sh", "dynamic.py"): 1, ("bin/run.sh", "pkg/feature.py"): 1,
            ("bin/run.sh", "more.sh"): 1,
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
                    "skills_archived/hidden.py", "archived_old/hidden.py", "node_modules/hidden.js", "dist/a.ts",
                    "build/a.py", "src/test_hidden.py", "src/hidden.test.js", "src/hidden.spec.tsx",
                    "src/hidden_test.go", "src/selftest-v6.sh", "src/hidden.py.disabled"]
        self.track(dict.fromkeys(["keep.py", "src/read_archived_state.py", *excluded], ""))
        graph = self.graph()
        self.assertEqual(graph["source_mode"], "code_only")
        self.assertEqual({n["path"] for n in graph["nodes"]}, {"keep.py", "src/"})

    def test_extensionless_executables_use_the_shebang_scanner(self):
        self.track({
            "hooks/pre-commit": "#!/usr/bin/env sh\nSCRIPT=$DIR/worker.py\nexec python3 \"$SCRIPT\"\n",
            "hooks/commit-msg": "#!/bin/dash\n./pre-commit helper.py\ncat ./nonexec\n",
            "bin/run-py": "#!/usr/bin/env -S python3 -B\nimport worker\n",
            "bin/run-js": "#!/usr/bin/node\nimport '../js/model.js'\n",
            "bin/unsupported": "#!/usr/bin/perl\n", "bin/no-header": "python3 worker.py\n",
            "hooks/nonexec": "#!/bin/sh\npython3 worker.py\n", "worker.py": "", "helper.py": "",
            "js/model.js": "",
        })
        for path in ("hooks/pre-commit", "hooks/commit-msg", "bin/run-py", "bin/run-js",
                     "bin/unsupported", "bin/no-header"):
            (self.workspace / path).chmod(0o755)
        scan = bbx_atlas._scan_code(self.workspace, include_metadata=False)
        self.assertEqual(set(bbx_atlas._ownership(scan.units)), {
            "hooks/pre-commit", "hooks/commit-msg", "bin/run-py", "bin/run-js",
            "js/model.js", "worker.py", "helper.py",
        })
        self.assertEqual(scan.edges, {
            ("hooks/pre-commit", "worker.py"): 1, ("hooks/commit-msg", "hooks/pre-commit"): 1,
            ("hooks/commit-msg", "helper.py"): 1, ("bin/run-py", "worker.py"): 2,
            ("bin/run-js", "js/model.js"): 2,
        })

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

    def test_limit_folds_registered_units_when_no_free_cluster_remains(self):
        rows = self.modules({f"pkg{i:02}": [] for i in range(ATLAS_MAX_NODES + 3)})
        graph = self.graph(rows)
        self.assertEqual(len(graph["nodes"]), bbx_atlas.MAX_NODES)
        self.assertTrue(all(not n["unmapped"] for n in graph["nodes"]))

    def test_doc_only_limits_registered_rows(self):
        rows = [{"module_id": f"module{i:02}"} for i in range(ATLAS_MAX_NODES + 1)]
        with patch.object(bbx_atlas, "_tracked_files", return_value=None):
            graph = self.graph(rows)
        self.assertEqual(graph["source_mode"], "doc_only")
        self.assertEqual(len(graph["nodes"]), bbx_atlas.MAX_NODES)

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
export let count = 1;
export var legacy = 2;
export { privateHelper, limit as bounded, };
export /* re-export */ { local, other /* comma, brace } */ as alias } from './other.js';
const names = 'export { stringOnly }';
// export { notExported };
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
            "count": ("export let count", "api/web.ts", 9),
            "legacy": ("export var legacy", "api/web.ts", 10),
            "privateHelper": ("export { privateHelper }", "api/web.ts", 11),
            "bounded": ("export { limit as bounded }", "api/web.ts", 11),
            "local": ("export { local }", "api/web.ts", 12),
            "alias": ("export { other as alias }", "api/web.ts", 12),
            "scan": ("bbx.py scan <repo> <target> --mode <mode> [--dry-run]", "api/cli.py", 2),
            "probe": ("bbx.py probe", "api/cli.py", 5),
        })
        raw = json.dumps(result, ensure_ascii=False)
        self.assertNotIn(absolute, raw)
        self.assertNotIn(r"C:\\private", raw)

    def test_interface_inventory_opens_sources_and_parses_python_once(self):
        sources = {
            "api/server.py": "import client\ndef listen(): pass\n",
            "client.py": "def dispatch(): pass\n",
            "broken.py": "def broken(",
            "bin/worker": "#!/usr/bin/env python3\ndef process(): pass\n",
            "web/view.js": "export function render() {}\n",
            "bin/cli": "#!/usr/bin/env node\nexport function start() {}\n",
        }
        self.track(sources)
        for executable in ("bin/worker", "bin/cli"):
            (self.workspace / executable).chmod(0o755)
        for refresh in (False, True):
            with (self.subTest(refresh=refresh), self.review({}),
                  patch.object(bbx_atlas, "_open_regular", wraps=bbx_atlas._open_regular) as open_source,
                  patch.object(bbx_atlas.ast, "parse", wraps=bbx_atlas.ast.parse) as parse,
                  patch.object(bbx_atlas, "_js_refs", wraps=bbx_atlas._js_refs) as js_refs,
                  patch.object(atlas_interfaces, "_js_interfaces",
                               wraps=atlas_interfaces._js_interfaces) as js_interfaces):
                result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=refresh)
                self.assertEqual(Counter(call.args[0] for call in open_source.call_args_list
                                         if call.args[0].is_relative_to(self.workspace)),
                                 Counter(self.workspace / path for path in sources))
                self.assertEqual(Counter(call.args[0] for call in parse.call_args_list),
                                 Counter(source.encode() for path, source in sources.items()
                                         if path.endswith(".py") or path == "bin/worker"))
                self.assertEqual(js_refs.call_count, 2)
                self.assertEqual(js_interfaces.call_count, 2)
                for refs, symbols in zip(js_refs.call_args_list, js_interfaces.call_args_list):
                    self.assertIs(refs.args[0], symbols.args[0])
                self.assertEqual({item["name"] for module in result["modules"] for item in module["interfaces"]},
                                 {"listen", "dispatch", "process", "render", "start"})
        with (patch.object(atlas_interfaces, "_python_interfaces_from_tree") as py_interfaces,
              patch.object(atlas_interfaces, "_js_interfaces") as js_interfaces):
            self.graph()
        py_interfaces.assert_not_called()
        js_interfaces.assert_not_called()

    def test_legacy_diagnostics_and_explicit_refresh(self):
        self.track({"known/api.py": "def run(): pass", "other/help.py": "def help_text(): pass"})
        self.write("openspec/atlas.md", "| known | `known/` | none | local |\n"
                   "| stale | `retired/old.py` | none | local |\n")
        rows = atlas_interfaces.parse_architecture_rows(str(self.workspace))
        with patch.object(bbx_atlas, "_label", return_value="busy") as label:
            result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), diagnose=True, refresh=True)
        self.assertEqual(label.call_args.args, (self.workspace, rows))
        self.assertTrue(label.call_args.kwargs["force"])
        self.assertEqual(result["refresh_status"], "busy")
        self.assertTrue(result["ok"])
        self.assertEqual(result["source_mode"], "code_only")
        self.assertEqual(result["diagnostics"], {
            "has_architecture_md": False, "architecture_md_status": "missing",
            "legacy_architecture_md": False, "legacy_architecture_md_status": "missing", "legacy_atlas_md": True,
            "unmapped_modules": ["unmapped:known/", "unmapped:other/"], "pruned_count": 0,
            "declarative_agents": [], "cycles": [],
        })
        self.assertEqual(result["reuse_reminders"], [])
        self.assertIn("`openspec/atlas.md` 存在", result["markdown"])
        self.write("ARCHITECTURE.md", "| other | `other/` | none | local |\n")
        result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), diagnose=True)
        self.assertNotIn("refresh_status", result)
        self.assertEqual(result["diagnostics"], {
            "has_architecture_md": False, "architecture_md_status": "missing",
            "legacy_architecture_md": True, "legacy_architecture_md_status": "present", "legacy_atlas_md": True,
            "unmapped_modules": ["unmapped:known/"], "pruned_count": 0,
            "declarative_agents": [], "cycles": [],
        })

    def test_cli_diagnoses_architecture_migration_and_selects_the_same_rows(self):
        self.track({"worker.py": ""})
        self.write("openspec/atlas.md", "| old-format | `worker.py` | none | local |\n")
        docs = self.workspace / "docs/architecture.md"
        legacy = self.workspace / "ARCHITECTURE.md"
        cases = (
            ("missing", "missing", [], "`docs/architecture.md` 缺失"),
            ("present", "missing", ["current"], "`ARCHITECTURE.md` 缺失"),
            ("present", "present", ["current"], "新旧文件并存"),
            ("empty", "present", [], "`docs/architecture.md` 存在（空文件）"),
            ("missing", "present", ["legacy"], "请将其迁移到 `docs/architecture.md`"),
        )
        for current_status, legacy_status, expected, message in cases:
            with self.subTest(current=current_status, legacy=legacy_status):
                for path, status, module in ((docs, current_status, "current"), (legacy, legacy_status, "legacy")):
                    if status == "missing":
                        path.unlink(missing_ok=True)
                    else:
                        self.write(path.relative_to(self.workspace),
                                   f"| {module} | `worker.py` | none | local |\n" if status == "present" else "")
                result = json.loads(subprocess.check_output([
                    sys.executable, "-B", str(SCRIPTS.parent / "runtime" / "bbx.py"),
                    "atlas", str(self.workspace), "--diagnose", "--json",
                ], timeout=8))
                self.assertEqual([module["id"] for module in result["modules"] if not module["unmapped"]], expected)
                self.assertEqual([row["module_id"] for row in bbx_ctl.parse_workspace_atlas(str(self.workspace))],
                                 expected)
                diagnostics = result["diagnostics"]
                self.assertEqual(diagnostics["architecture_md_status"], current_status)
                self.assertEqual(diagnostics["has_architecture_md"], current_status != "missing")
                self.assertEqual(diagnostics["legacy_architecture_md_status"], legacy_status)
                self.assertEqual(diagnostics["legacy_architecture_md"], legacy_status != "missing")
                self.assertTrue(diagnostics["legacy_atlas_md"])
                self.assertIn(message, result["markdown"])
                if current_status != "missing" and legacy_status == "present":
                    self.assertIn("请核对内容后清理旧版根文件", result["markdown"])

    def test_interface_refresh_applies_the_shared_label_cache(self):
        self.track({"api/service.py": "def start(): pass\n"})
        with self.review({"layers": {"L0": {"name": "服务", "why": "接收请求"}}, "tags": {"n0": "入口"}}):
            result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=True)
        self.assertTrue(result["ok"])
        self.assertEqual(result["refresh_status"], "refreshed")
        self.assertEqual(result["layers"][0]["label"], "服务")
        self.assertEqual(result["modules"][0]["tag"], "入口")
        self.assertTrue(self.cache().is_file())

    def test_refresh_status_keeps_readable_map_when_paused_or_failed(self):
        self.track({"api/service.py": "def start(): pass\n"})
        with (patch.object(bbx_atlas.policy, "is_workspace_paused_fast", return_value=True),
              self.review(None) as review):
            paused = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=True)
            review.assert_not_called()
        self.assertEqual(paused["refresh_status"], "paused")
        self.assertTrue(paused["ok"])
        self.assertEqual(paused["modules"][0]["interfaces"][0]["name"], "start")
        with patch.object(bbx_atlas, "_cache_path", return_value=None):
            failed = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=True)
        self.assertEqual(failed["refresh_status"], "failed")
        self.assertTrue(failed["ok"])
        self.assertEqual(failed["modules"], paused["modules"])

    def test_refresh_fails_for_doc_only_and_empty_graphs_in_cli(self):
        documents = self.temp / "documents"
        documents.mkdir()
        (documents / "ARCHITECTURE.md").write_text("| notes | role | none | local |\n")
        self.enterContext(patch.dict(os.environ, GIT_CEILING_DIRECTORIES=str(self.temp)))
        self.assertEqual(bbx_atlas._label(documents, [{"module_id": "notes"}], force=True), "failed")
        self.assertEqual(bbx_atlas._label(self.workspace, [], force=True), "failed")
        for repo, mode in ((documents, "doc_only"), (self.workspace, "code_only")):
            for options in ([], ["--json"]):
                with self.subTest(mode=mode, options=options):
                    result = json.loads(subprocess.check_output([
                        sys.executable, "-B", str(SCRIPTS.parent / "runtime" / "bbx.py"),
                        "atlas", str(repo), "--refresh", *options,
                    ], timeout=8))
                    self.assertTrue(result["ok"])
                    self.assertEqual(result["refresh_status"], "failed")
                    if options:
                        self.assertEqual(result["source_mode"], mode)
                    else:
                        self.assertIn("# 黑盒拓扑与公开接口", result["markdown"])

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

    def test_hot_and_active_goals_use_ledger_scope_and_ignore_legacy_receipts(self):
        self.track({"src/entry.py": "", "util/engine.py": ""})
        self.git("-c", "user.name=Atlas", "-c", "user.email=atlas@example.invalid", "commit", "-qm", "initial")
        self.track({"fresh/new.py": ""})
        receipts = self.workspace / ".git/gate-receipts/worktrees"
        receipts.mkdir(parents=True)
        worker = self.temp / "worker"
        (worker / ".task-tmp").mkdir(parents=True)
        scope = worker / ".task-tmp/scope.json"
        scope.write_text(json.dumps({"allowed": ["util/**"]}))
        (receipts / "work.json").write_text(json.dumps({"wt_real": str(worker), "goal": "旧任务"}))
        self.create_v9_run("current", f"处理 {worker}/entry.py " + "a" * 80, ["src/**", "fresh/*.py"])
        nodes = self.nodes(self.graph())
        self.assertTrue(nodes["src"]["hot"])
        self.assertTrue(nodes["util"]["hot"])
        self.assertFalse(nodes["fresh"]["hot"])
        self.assertEqual(len(nodes["src"]["active_goal"]), 60)
        self.assertNotIn(str(worker), nodes["src"]["active_goal"])
        self.assertEqual(nodes["fresh"]["active_goal"], nodes["src"]["active_goal"])
        self.assertEqual(nodes["util"]["active_goal"], "")
        linked = self.temp / "linked"
        self.git("worktree", "add", "--quiet", "--detach", str(linked), "HEAD")
        self.assertTrue((linked / ".git").is_file())
        linked_nodes = self.nodes(bbx_atlas.build_atlas_graph(str(linked), []))
        self.assertEqual(linked_nodes["src"]["active_goal"], nodes["src"]["active_goal"])
        self.assertEqual(linked_nodes["util"]["active_goal"], "")
        bbx_ledger.append_event(self.workspace, "current", {"type": "batch_landed"})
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
        os.environ["BBX_ATLAS_BRIDGE"] = str(self.temp / "unreachable")
        with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.assertEqual(self.graph()["layers"][0]["label"], "模块")
        self.assertFalse(any("label" in call.args[0] for call in popen.call_args_list))
        self.config.mkdir(exist_ok=True)
        (self.config / "workspace_state.json").write_text(json.dumps({
            "workspaces": {str(self.workspace): {"paused": True}},
        }))
        with self.allow_background_labels(), patch.object(subprocess, "Popen", wraps=subprocess.Popen) as popen:
            self.graph()
        self.assertFalse(any("label" in call.args[0] for call in popen.call_args_list))
        self.assertFalse(self.cache().with_suffix(".lock").exists())

    def test_panel_status_reads_cached_names_without_rewriting_them(self):
        rows = self.modules({"a": ["e"], "b": [], "c": [], "d": [], "e": []})
        self.write("ARCHITECTURE.md", "".join(
            f"| {row['module_id']} | {row['only_does']} | none | local |\n" for row in rows
        ))
        self.set_cache({"a,b,c,retired": {"name": "调度", "why": "处理来件"}})
        original = self.cache().read_bytes()
        with patch.object(bbx_ctl, "check_timer_installed", return_value=False):
            status = bbx_ctl.collect_status(str(self.workspace), include_speed=False)
        self.assertEqual(status["atlas_graph"]["layers"][0]["label"], "调度")
        self.assertEqual(self.cache().read_bytes(), original)
        self.assertFalse(self.cache().with_suffix(".lock").exists())

    def test_panel_status_omits_retired_fields_and_helpers(self):
        with patch.object(bbx_ctl, "check_timer_installed", return_value=False):
            status = bbx_ctl.collect_status(str(self.workspace), include_speed=False)
        for field in ("atlas_modules", "open_count", "uncertain_count", "open_tickets", "paused_workspaces_count"):
            self.assertNotIn(field, status)
        self.assertFalse(hasattr(bbx_ctl, "is_workspace_paused"))
        self.assertFalse(hasattr(bbx_ctl, "_count_paused_workspaces"))

    def test_lightweight_status_fingerprints_head_and_mtimes_without_building_atlas(self):
        workspace = str(self.workspace)
        with patch.object(bbx_ctl, "check_timer_installed", return_value=False), \
             patch.object(bbx_ctl, "parse_workspace_atlas") as parse_rows, \
             patch.object(bbx_atlas, "build_atlas_graph") as build_graph:
            def status():
                return bbx_ctl.collect_status(workspace, include_atlas=False, include_speed=False)

            initial = status()
            self.assertNotIn("atlas_graph", initial)
            self.assertNotIn("speed_metrics", initial)
            self.assertEqual(status()["atlas_fingerprint"], initial["atlas_fingerprint"])

            self.track({"worker.py": ""})
            staged = status()["atlas_fingerprint"]
            self.assertNotEqual(staged, initial["atlas_fingerprint"])
            tree = self.git("write-tree").decode().strip()
            before_commit = status()["atlas_fingerprint"]
            commit = self.git(
                "-c", "user.name=Atlas Test", "-c", "user.email=atlas@example.invalid",
                "commit-tree", tree, "-m", "Atlas fixture",
            ).decode().strip()
            self.git("update-ref", "HEAD", commit)
            committed = status()["atlas_fingerprint"]
            self.assertNotEqual(committed, before_commit)

            previous = committed
            for path in ("docs/architecture.md", "ARCHITECTURE.md"):
                with self.subTest(path=path):
                    doc = self.write(path, "| fixture | code | none | local |\n")
                    with_doc = status()["atlas_fingerprint"]
                    self.assertNotEqual(with_doc, previous)
                    mtime = doc.stat().st_mtime_ns + 1_000_000_000
                    os.utime(doc, ns=(mtime, mtime))
                    previous = status()["atlas_fingerprint"]
                    self.assertNotEqual(previous, with_doc)
            self.write("openspec/atlas.md", "| legacy | code | none | local |")
            self.assertEqual(status()["atlas_fingerprint"], previous)
            parse_rows.assert_not_called()
            build_graph.assert_not_called()

    def test_timer_probe_accepts_an_overridden_config_directory(self):
        with patch.dict(os.environ, CODEX_BLACKBOX_SELFTEST="0"), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.assertTrue(bbx_ctl.check_timer_installed())
            self.assertEqual(run.call_args.args[0], [
                "launchctl", "print", f"gui/{os.getuid()}/{bbx_ctl.TRIAGE_TIMER_LAUNCHD_LABEL}",
            ])
            run.side_effect = FileNotFoundError
            self.assertFalse(bbx_ctl.check_timer_installed())

    def review(self, reply):
        turn = bbx_adapters.TurnResult(
            reply is not None, 0 if reply is not None else 1, "codex",
            raw_text=json.dumps(reply) if reply is not None else "",
        )
        return patch.object(bbx_adapters, "run_review", return_value=turn)

    def cli(self, command, *options):
        return subprocess.check_output(
            [sys.executable, "-B", str(SCRIPTS / "bbx_atlas.py"), command, "--workspace", str(self.workspace), *options],
            text=True, timeout=8,
        )

    @contextmanager
    def allow_background_labels(self):
        with (patch.dict(os.environ),
              patch.object(bbx_atlas.bbx_schema, "get_config_dir", return_value=str(self.config)),
              patch.object(bbx_atlas.policy, "workspace_config_dir", return_value=str(self.config))):
            os.environ.pop("CODEX_BLACKBOX_CONFIG_DIR")
            yield

    @contextmanager
    def workers(self, reply, *, request=None):
        children = []
        launch = subprocess.Popen
        worker = """
import runpy
import sys
from pathlib import Path

runtime, response, request, *argv = sys.argv[1:]
sys.path[:0] = [str(Path(argv[0]).parent), runtime, str(Path(runtime).parent)]
import bbx_adapters

def review(**kwargs):
    assert kwargs["backend"] == "codex" and kwargs["role"] == "reviewer"
    assert kwargs["readonly"] and kwargs["effort"] == "low"
    assert not any(Path(kwargs["repo_dir"]).iterdir())
    if request:
        Path(request).write_text(kwargs["prompt_text"], encoding="utf-8")
        sys.stdout.write("R")
        sys.stdout.flush()
        sys.stdin.buffer.read(1)
    return bbx_adapters.TurnResult(True, 0, "codex", raw_text=response)

bbx_adapters.run_review = review
sys.argv = argv
runpy.run_path(argv[0], run_name="__main__")
"""

        def popen(args, *positional, **kwargs):
            if args[2:4] != [str(SCRIPTS / "bbx_atlas.py"), "label"]:
                return launch(args, *positional, **kwargs)
            kwargs["env"]["CODEX_BLACKBOX_CONFIG_DIR"] = str(self.config)
            if request is not None:
                kwargs.update(stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            child = launch([
                sys.executable, "-B", "-c", worker, str(SCRIPTS.parent / "runtime"),
                json.dumps(reply), str(request) if request is not None else "", *args[2:],
            ], *positional, **kwargs)
            children.append(child)
            return child

        with self.allow_background_labels(), patch.object(subprocess, "Popen", side_effect=popen):
            try:
                yield children
            finally:
                for child in children:
                    if child.stdin is not None:
                        child.stdin.close()
                for child in children:
                    with child:
                        try:
                            self.assertEqual(child.wait(timeout=8), 0)
                        except subprocess.TimeoutExpired:
                            child.kill()
                            raise

    def test_background_lock_deduplicates_workers_and_reports_busy_to_refresh(self):
        self.track({"private_directory/launch.py": "import store\n", "lib/data-store/store.py": ""})
        self.write("ARCHITECTURE.md",
                   "| Module | Status | Scope | Exclusions | Flow |\n"
                   "| --- | --- | --- | --- | --- |\n"
                   "| private/request-router.py | active | 调度任务，处理 `private_directory/launch.py` "
                   "和 local/state.db | secret_code | local |\n")
        request = self.temp / "request"
        reply = {"layers": {"L0": {"name": "请求", "why": "接受来件"}, "L1": {"name": "存储", "why": ""}},
                 "tags": {"n0": "调度", "n1": "落库"}}
        rows = bbx_ctl.parse_workspace_atlas(str(self.workspace))
        with self.workers(reply, request=request) as children:
            first = self.graph(rows)
            self.assertEqual(len(children), 1)
            child, = children
            ready, _, _ = select.select([child.stdout], [], [], 8)
            self.assertTrue(ready, "Atlas worker did not signal that it held the naming lock")
            self.assertEqual(child.stdout.read(1), b"R")
            self.assertEqual(self.graph(rows), first)
            with self.review(None) as review:
                result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=True)
                review.assert_not_called()
            self.assertTrue(result["ok"])
            self.assertEqual(result["refresh_status"], "busy")
            self.assertEqual(len(result["modules"]), 2)
            self.assertEqual(len(children), 1)
            self.assertIsNone(child.poll())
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
        reply = {"layers": {"L0": {"name": "部件", "why": ""}},
                 "tags": {"n0": "已有", "n1": "已有", "n2": "已有", "n3": "新增"}}
        with self.review(reply):
            self.assertEqual(bbx_atlas._label(self.workspace, []), "refreshed")
        self.track({"d.py": ""})
        with self.workers(reply) as children:
            first = self.graph()
            self.assertTrue(first["layers"][0]["ai_named"])
            self.assertEqual(first["layers"][0]["label"], "部件")
            self.assertEqual(self.nodes(first)["d"]["tag"], "未登记")
            self.assertEqual(len(children), 1)
        with self.workers(reply) as children:
            self.assertEqual(self.nodes(self.graph())["d"]["tag"], "新增")
            self.assertEqual(len(children), 0)

        reply = {"layers": {"L0": {"name": "组件", "why": "重新审阅"}},
                 "tags": {f"n{index}": "更新" for index in range(4)}}
        with self.review(reply) as review:
            self.assertEqual(bbx_atlas._label(self.workspace, []), "refreshed")
            review.assert_not_called()
            self.assertEqual(self.graph()["layers"][0]["label"], "部件")
            self.assertEqual(bbx_atlas._label(self.workspace, [], force=True), "refreshed")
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
        with self.review({"layers": {"L0": {"name": "存储", "why": ""}}, "tags": {"n0": "派单", "n1": "x"}}):
            self.assertEqual(bbx_atlas._label(self.workspace, []), "refreshed")
        graph = self.graph()
        self.assertEqual([(l["label"], l["ai_named"]) for l in graph["layers"]], [("入口", False), ("存储", True)])
        self.assertEqual(self.nodes(graph)[top["label"]]["tag"], "派单")
        self.assertGreater(json.loads(self.cache().read_text())["fail_until"], time.time())

    def test_reviewer_failure_empty_and_invalid_replies_write_backoff(self):
        self.track({"a.py": ""})
        for reply in (
            None,
            {},
            {"layers": {"L0": {"name": "BAD", "why": ""}}, "tags": {"n0": "A", "unknown": "未知"}},
        ):
            with self.subTest(reply=reply), self.review(reply) as review:
                self.set_cache({})
                start = time.time()
                result = atlas_interfaces.inspect_workspace_atlas(str(self.workspace), refresh=True)
                self.assertTrue(result["ok"])
                self.assertEqual(result["refresh_status"], "failed")
                self.assertEqual(result["layers"][0]["label"], "模块")
                cache = json.loads(self.cache().read_text())
                self.assertEqual(cache["names"], {})
                self.assertEqual(cache["tags"], {})
                self.assertGreaterEqual(cache["fail_until"], start + bbx_atlas.NAME_BACKOFF)
                self.assertEqual(bbx_atlas._label(self.workspace, []), "failed")
                review.assert_called_once()
                self.assertEqual(json.loads(self.cli("graph"))["layers"][0]["label"], "模块")

    def test_name_layers_alias_is_retired(self):
        with self.assertRaises(subprocess.CalledProcessError) as error:
            subprocess.check_output([
                sys.executable, "-B", str(SCRIPTS / "bbx_atlas.py"),
                "name-layers", "--workspace", str(self.workspace),
            ], stderr=subprocess.PIPE, text=True, timeout=8)
        self.assertEqual(error.exception.returncode, 2)
        self.assertIn("invalid choice", error.exception.stderr)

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

    def create_v9_run(self, run_id, goal, allowed):
        worktree = self.temp / f"wt-{run_id}"
        worktree.mkdir()
        bbx_ledger.append_event(self.workspace, run_id, {
            "type": "run_created", "goal": goal, "planned_slices": ["s1"],
            "base_sha": "a" * 40, "target_ref": "refs/heads/feat/atlas",
        })
        bbx_ledger.append_event(self.workspace, run_id, {
            "type": "slice_created", "slice_id": "s1", "wt_real": str(worktree),
            "spec": {"scope": {"allowed": allowed, "protected": []}},
        })
        return bbx_ledger.run_log_path(self.workspace, run_id)

    def test_live_metadata_reads_v9_inflight_jsonl_runs_and_skips_landed(self):
        self.track({"src/entry.py": "", "util/engine.py": ""})
        active = self.create_v9_run("active", "V9在途目标", ["src/**"])
        with active.open("ab") as stream:
            stream.write(b'{"type":"partial')
        self.create_v9_run("landed", "已合流目标", ["util/**"])
        bbx_ledger.append_event(self.workspace, "landed", {"type": "batch_landed"})

        nodes = self.nodes(self.graph())
        self.assertEqual(nodes["src"]["active_goal"], "V9在途目标")
        self.assertEqual(nodes["util"]["active_goal"], "")

    def test_live_metadata_skips_corrupt_v9_run_and_keeps_valid_sibling(self):
        self.track({"src/entry.py": "", "util/engine.py": ""})
        corrupt = self.create_v9_run("corrupt", "损坏账本目标", ["util/**"])
        run_created, slice_created = corrupt.read_bytes().splitlines(keepends=True)
        corrupt.write_bytes(run_created + b'{"type":\n' + slice_created)
        self.create_v9_run("valid", "有效账本目标", ["src/**"])

        nodes = self.nodes(self.graph())
        self.assertEqual(nodes["src"]["active_goal"], "有效账本目标")
        self.assertEqual(nodes["util"]["active_goal"], "")

    def test_bridge_labels_use_only_v9_run_review_adapter(self):
        os.environ["BBX_ATLAS_BRIDGE"] = str(self.temp / "unreachable")
        cache_path = self.cache()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        reply = {"layers": {"L0": {"name": "核心", "why": "负责核心计算"}}, "tags": {"n0": "核心模块"}}
        with self.review(reply) as mock_review:
            payload = bbx_atlas._bridge_labels(cache_path, {"layers": ["L0"], "nodes": [], "edges": []})
        self.assertEqual(payload["layers"]["L0"]["name"], "核心")
        self.assertEqual(payload["tags"]["n0"], "核心模块")
        mock_review.assert_called_once()
        self.assertEqual(mock_review.call_args.kwargs["role"], "reviewer")
        self.assertEqual(mock_review.call_args.kwargs["effort"], "low")
        self.assertIs(mock_review.call_args.kwargs["readonly"], True)


if __name__ == "__main__":
    unittest.main()
