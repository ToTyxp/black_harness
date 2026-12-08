"""Contract exams for the declarative conductor and read-only observer."""

from hashlib import sha256
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from contracts.cli_contract import (
    BBX_SUBCOMMANDS,
    MCP_EXPOSED_SUBCOMMANDS,
    mcp_tool_name,
    parse_bbx_subcommand_args,
    validate_bbx_subcommand_options,
)

ROOT = Path(__file__).resolve().parents[2]
CONDUCTOR = ROOT / "boxes/conductor"
OBSERVER = ROOT / "boxes/observer_ui"
SIDECAR = OBSERVER / "sidecars/bbx_observer"
RUNTIME = "~/.gemini/config/plugins/bbx-runtime/bin/bbx"
BRANCH_LOCK = "[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]"
REVIEW_SCHEMA = "CODE_REVIEW_SCHEMA.json"


def _snapshot(root):
    return {
        path.relative_to(root): (path.lstat().st_mtime_ns, path.lstat().st_size)
        for path in [root, *root.rglob("*")]
    }


def _write_records(path, *records, tail=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records) + tail, encoding="utf-8")


def _git(repo, *args):
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, timeout=10,
    ).stdout.strip()


class ConductorTests(unittest.TestCase):
    def test_declarative_plugin_and_current_cli_contract(self):
        manifest = json.loads((CONDUCTOR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["name"], "bbx-conductor")
        self.assertEqual(list(CONDUCTOR.rglob("*.py")), [])
        self.assertFalse((CONDUCTOR / ".gitkeep").exists())
        required = (
            "rules/GEMINI.md", "rules/WORKFLOWS.md", "rules/REPO_HYGIENE.md",
            "agents/bbx-squad-lead.md", "skills/bbx-plan-max/SKILL.md",
            "prompts/CODE_REVIEW_PROMPT.md", "prompts/PLAN_AUDIT_PROMPT.md", f"prompts/{REVIEW_SCHEMA}",
        )
        self.assertFalse((CONDUCTOR / "prompts/WORKER_AGENTS.md").exists())
        text = {name: (CONDUCTOR / name).read_text(encoding="utf-8") for name in required}
        self.assertTrue(all(content.strip() for content in text.values()))
        for path in CONDUCTOR.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.read_text(encoding="utf-8"),
                                    r"(?<![\w-])(?:child-create|batch-init|run-batch|stage|probe(?!=))\b",
                                    str(path))
        gemini = text["rules/GEMINI.md"]
        for anchor in ("Proceed", "force_ask", "invoke_subagent", "LEARNINGS.md", "`bbx_work`", "`agy_session`"):
            self.assertIn(anchor, gemini)
        self.assertIn("原地小改最多 1 轮返工，进入第 2 轮即交分支队长", gemini)
        self.assertIn("用户明确要求主控直改时走直改通道", gemini)
        self.assertIn("主控不重读实现源码", gemini)
        self.assertNotIn("(Recommended)", gemini)
        workflows = text["rules/WORKFLOWS.md"]
        self.assertIn("BBX_RUNTIME_BIN", workflows)
        self.assertIn("零拷贝", workflows)
        self.assertIn("批次 `protect` 与每片的 `scope.protected` 取并集", workflows)
        squad = text["agents/bbx-squad-lead.md"]
        frontmatter = squad.split("---", 2)[1]
        self.assertIn("tools: [read_file, edit_file, write_file, run_command, manage_task, send_message]",
                      frontmatter)
        self.assertNotIn("call_mcp_tool", frontmatter)
        for anchor in ("1 名队长负责 1 个 feat/<slug>", "`git --no-optional-locks`",
                       "`call_mcp_tool`", "`run_command`", "`status --probe`", "`bbx_run`",
                       "`bbx_update_spec`", "`reverify --auto-stage`", "`pending_stage`", "`recast`",
                       'sandbox="readonly", multi_agent=True, agy_session=<coordinator_cid>',
                       'sandbox="cow", multi_agent=True, agy_session=<coordinator_cid>, instructions=CODE_REVIEW_PROMPT.md',
                       "`repo_head_sha`", "薄接线最多 1 轮返工"):
            self.assertIn(anchor, squad)
        skill = text["skills/bbx-plan-max/SKILL.md"].split("## 核验后派工", 1)[1]
        for name, guide in (("GEMINI", gemini), ("WORKFLOWS", workflows), ("bbx-plan-max", skill),
                            ("bbx-squad-lead", squad)):
            with self.subTest(guide=name):
                self.assertNotIn("bbx-steward", guide)
                self.assertNotIn("atlas_audit_path", guide)
                self.assertNotIn("flash_lite", guide)
                self.assertIn(BRANCH_LOCK, guide)
                self.assertNotIn("[SUBAGENT_LOCK role=squad_lead task=", guide)
                self.assertIn("`coordinator_cid`", guide)
                self.assertIn("固定验收清单", guide)
                self.assertIn("`reviewed_sha == verified_sha`", guide)
                self.assertIn("`git merge main`", guide)
                self.assertRegex(guide, r"(?:全部|所有)并行分支交卷后[^。\n]*(?:顺次|逐支)")
                if name == "bbx-squad-lead":
                    continue
                self.assertRegex(guide, r"`update-spec`[^。\n]*`ask`")
                self.assertRegex(guide, r"`merge-main`[^。\n]*`force_ask`")
                self.assertRegex(guide, r"`git push`[^。\n]*`gc --apply`[^。\n]*发布脚本[^。\n]*`force_ask`")
                for command in ("git merge", "git rebase", "git reset"):
                    self.assertRegex(guide, rf"主控[^。\n]*`{command}`[^。\n]*`force_ask`")
                self.assertRegex(guide, r"多波次[^\n]*`feat/<slug>`[^\n]*中途禁止 `merge-main`")
                self.assertRegex(guide, r"`child_wt`[^\n]*确定性预检")
                self.assertRegex(guide, r"`/goal`[^\n]*输出审阅结果[^\n]*`feat/<slug>`[^\n]*跳过合并")
                self.assertIn("`verified_sha`", guide)
        for command in ("work", "exec", "merge-main"):
            self.assertIn(f"`{mcp_tool_name(command)}`", skill)
            self.assertIn(f"`bbx {command}`", skill)
        self.assertIn("`agy_session`", skill)
        for command in BBX_SUBCOMMANDS:
            if command in MCP_EXPOSED_SUBCOMMANDS:
                self.assertIn(f"`{mcp_tool_name(command)}` | `bbx {command}`", workflows)
            else:
                self.assertNotIn(f"`{mcp_tool_name(command)}`", workflows)
        exec_commands = set()
        multi_agent_modes = set()
        examples = set()
        work_examples = []
        for source in text.values():
            for line in source.splitlines():
                if not line.startswith(RUNTIME + " "):
                    continue
                _, command, *args = shlex.split(line)
                options, positionals = parse_bbx_subcommand_args(command, args)
                self.assertIsNotNone(options, line)
                self.assertIsNone(validate_bbx_subcommand_options(command, options, positionals=positionals), line)
                examples.add((command, frozenset(options)))
                if command in {"work", "exec"}:
                    self.assertEqual(options.get("--agy-session"), "<cid>")
                if command == "work":
                    work_examples.append(options)
                if command == "exec":
                    self.assertEqual(positionals, ["<child_wt>" if options["--sandbox"] == "cow" else "<repo>"])
                    self.assertIn("--prompt", options)
                    template = options["--instructions"].split("/")[-1]
                    self.assertIn(f"prompts/{template}", text)
                    if template == "CODE_REVIEW_PROMPT.md":
                        self.assertEqual(options.get("--schema"), f"<conductor_prompts>/{REVIEW_SCHEMA}")
                        self.assertIn("--out", options)
                    else:
                        self.assertNotIn("--schema", options)
                    exec_commands.add((options["--sandbox"], template))
                    if "--multi-agent" in options:
                        multi_agent_modes.add(options["--sandbox"])
        self.assertEqual(exec_commands, {
            ("cow", "CODE_REVIEW_PROMPT.md"), ("readonly", "PLAN_AUDIT_PROMPT.md"),
        })
        self.assertEqual(multi_agent_modes, {"cow", "readonly"})
        self.assertEqual({command for command, _ in examples}, set(BBX_SUBCOMMANDS))
        self.assertTrue(any("--intent" in opts and "--race" not in opts for opts in work_examples))
        self.assertTrue(any("--slices-file" in opts and "--verify-cmd" in opts
                            and json.loads(opts.get("--protect", "[]")) for opts in work_examples))
        self.assertTrue(any(opts.get("--race") == "2" and json.loads(opts.get("--protect", "[]"))
                            for opts in work_examples))
        self.assertTrue({
            ("status", frozenset({"--probe", "--stats"})),
            ("reverify", frozenset({"--auto-stage"})),
            ("land-batch", frozenset({"--handoff"})),
            ("run", frozenset({"--rebase-target", "--auto-stage"})),
        }.issubset(examples))

    def test_orchestration_guides_keep_role_boundaries_and_model_selection(self):
        gemini = (CONDUCTOR / "rules/GEMINI.md").read_text(encoding="utf-8")
        workflows = (CONDUCTOR / "rules/WORKFLOWS.md").read_text(encoding="utf-8")
        skill = (CONDUCTOR / "skills/bbx-plan-max/SKILL.md").read_text(encoding="utf-8")
        squad = (CONDUCTOR / "agents/bbx-squad-lead.md").read_text(encoding="utf-8")

        for name, guide in (("GEMINI", gemini), ("WORKFLOWS", workflows), ("bbx-plan-max", skill)):
            with self.subTest(guide=name):
                self.assertIn("按编排复杂度选模", guide)
                self.assertIn("无详案、多波次依赖演进或复杂跨片薄接线恢复选 `inherit`", guide)
                self.assertIn("主控已给详案的单波次或清晰并行分支选 `flash`，与底层代码复杂度无关", guide)

        for name, guide in (("队长规程", squad), ("GEMINI", gemini), ("WORKFLOWS", workflows)):
            with self.subTest(guide=name):
                self.assertRegex(guide, r"队长[^。\n]*负责拆片、派工、恢复、薄接线和收口 CoW 审查")
                self.assertRegex(guide, r"Codex 工兵[^。\n]*负责[^。\n]*源码、编码设计、实现[和与]聚焦验测")

        for anchor in (
            "优先只读查阅主控计划工件与 `context_refs`",
            "最多做 1 次目录或接口签名核对，随即派 `bbx_work`",
            "严禁通读待改实现正文、全量单测或用 `git show` 翻阅历史",
            "无详案且任务模糊时，用 `read_file` 定点查主仓公开契约",
            "`intent` 只写本波分工、写入边界、已有计划的路径与章节、关键验收红线",
            "严禁重抄计划正文、代推公式或写伪代码",
            "只按需读取 `bbx_work` 和 `bbx_exec` 的 schema",
            "非恢复场景不预读未用 schema 或 [派工与合流手册]",
            "不空跑 `bbx_status`",
            "直接调用等价 BBX CLI 的绝对路径入口，禁止前置 `cd`",
            "普通 Shell 或 Git 命令跨工作树执行时，显式使用 `cd <repo> && ...`、`cd <child_wt> && ...` 或 Git 的 `git -C`",
            "只核对回执摘要、`git --no-optional-locks status --porcelain` 和 `git diff --shortstat`",
            "严禁逐行通读 `child_wt` 源码自审。清完全部开放批次后直接进入独立 CoW 审查",
            "视觉和架构防作弊红线写入审查范围",
        ):
            self.assertIn(anchor, squad)

        self.assertIn("`bbx_status` 不传 `run_id` 则返回近期批次与合入记录的轻量摘要", workflows)
        self.assertIn("常规派工无需在冷启动时空跑 `bbx_status`", workflows)

    def test_branch_review_schema_is_strict(self):
        schema = json.loads((CONDUCTOR / "prompts" / REVIEW_SCHEMA).read_text(encoding="utf-8"))
        string = {"type": "string"}
        string_array = {"type": "array", "items": string}
        issue_fields = {
            "severity": {"type": "string", "enum": ["P0", "P1", "P2"]},
            "title": string,
            "location": string,
            "fix": string,
        }
        review_fields = {
            "verdict": {"type": "string", "enum": ["PASS", "ISSUES_FOUND"]},
            "intent_aligned": {"type": "boolean"},
            "problem_summary": string,
            "issues": {"type": "array", "items": {
                "type": "object",
                "additionalProperties": False,
                "required": list(issue_fields),
                "properties": issue_fields,
            }},
            "assumptions": string_array,
            "open_items": string_array,
        }
        self.assertEqual(schema, {
            "type": "object",
            "additionalProperties": False,
            "required": list(review_fields),
            "properties": review_fields,
        })
        self.assertIs(schema["additionalProperties"], False)
        self.assertIs(schema["properties"]["issues"]["items"]["additionalProperties"], False)

    def test_branch_review_prompt_focuses_on_existing_gates_and_locked_intent(self):
        review = (CONDUCTOR / "prompts/CODE_REVIEW_PROMPT.md").read_text(encoding="utf-8")
        self.assertRegex(
            review,
            r"代码看起来没问题[^\n]*`git diff refs/heads/main\.\.\.HEAD`[^\n]*既有分支门禁和测试",
        )
        self.assertRegex(
            review,
            r"意图传达没偏差[^\n]*`agy_session_dir`[^\n]*锁定目标、功能边界和设计取舍",
        )
        self.assertIn("关键路径、边界条件与合流后的跨模块行为", review)
        self.assertIn("小改动直接单线程完成", review)
        self.assertRegex(
            review,
            r"`multi_agent`[^\n]*最多 3 个盒内子代理（深度 1 层）[^\n]*按职责并行提速[^\n]*根审查者",
        )
        self.assertRegex(review, r"严禁新编对抗性探针[^\n]*计划外的外部完整规范做模糊测试")
        self.assertNotIn(".task-tmp/", review)
        self.assertNotIn("边界探针", review)
        self.assertNotIn("Horizon Tradeoffs", review)
        self.assertRegex(review, r"`verdict` 仅在[^\n]*`P0/P1` 硬伤时判 `ISSUES_FOUND`")
        self.assertIn("`P2` 和 `open_items` 不阻断 `PASS`", review)
        self.assertRegex(review, r"`intent_aligned` 独立判定[^\n]*锁定目标与边界")
        self.assertRegex(
            review,
            r"上轮问题摘要[^\n]*上轮报告的宿主绝对路径[^\n]*上轮阻断项已闭环[^\n]*"
            r"既有门禁全绿[^\n]*本次修复未引入明显新硬伤[^\n]*未改动部分沿用已有审查证据",
        )
        headings = [line for line in review.splitlines() if line.startswith("### ")]
        self.assertEqual(headings, ["### Verdict", "### Issues", "### Open Items"])

    def test_branch_review_repairs_are_bounded_and_handoff_blocks_merge(self):
        squad = (CONDUCTOR / "agents/bbx-squad-lead.md").read_text(encoding="utf-8")
        workflows = (CONDUCTOR / "rules/WORKFLOWS.md").read_text(encoding="utf-8")
        gemini = (CONDUCTOR / "rules/GEMINI.md").read_text(encoding="utf-8")
        skill = (CONDUCTOR / "skills/bbx-plan-max/SKILL.md").read_text(encoding="utf-8")
        for name, guide in (("bbx-squad-lead", squad), ("WORKFLOWS", workflows),
                            ("GEMINI", gemini), ("bbx-plan-max", skill)):
            with self.subTest(guide=name):
                self.assertRegex(guide, r"最多补派 2 轮[^。\n]*并复审")
                self.assertRegex(
                    guide,
                    r"第 2 轮复审仍有阻断项[^。\n]*无有效回执[^。\n]*"
                    r"受审 SHA 无法对齐当前 HEAD[^。\n]*立即停手按实交回",
                )
        self.assertIn("主干同步复验沿用同一上限", gemini)
        for guide in (squad, workflows, skill):
            self.assertRegex(guide, r"`git merge main`[^\n]*沿用同一 2 轮上限")
            self.assertRegex(guide, r"`--out`[^。\n]*`scratch/` 或受控临时目录[^。\n]*禁止写入 `child_wt`")
            self.assertRegex(guide, r"上轮问题摘要[^。\n]*上轮报告的宿主绝对路径")
        for guide in (squad, workflows):
            self.assertNotIn("边界探针", guide)
            self.assertRegex(
                guide,
                r"仅主干基准漂移[^。\n]*刷新 `main_base_sha`[^。\n]*重取[^。\n]*"
                r"禁止补派 `bbx_work`[^。\n]*修复轮次维持原值",
            )
            self.assertRegex(guide, r"门禁未过[^。\n]*(?:`verified_sha` 可留空|可留空 `verified_sha`)")
            self.assertIn("已用轮次继续计入", guide)
        for guide in (workflows, gemini, skill):
            self.assertIn("主控禁止下达「直到 `PASS`」的无上限返工指令", guide)
            self.assertRegex(guide, r"停手(?:按实)?交回[^\n]*主控不得调用 `merge-main`[^\n]*用户")

    def test_branch_review_and_pr_summary_guidance(self):
        for name in ("agents/bbx-squad-lead.md", "rules/WORKFLOWS.md", "prompts/CODE_REVIEW_PROMPT.md"):
            with self.subTest(name=name):
                guide = (CONDUCTOR / name).read_text(encoding="utf-8")
                self.assertIn(REVIEW_SCHEMA, guide)
                self.assertIn("--schema", guide)
                if not name.startswith("prompts/"):
                    self.assertIn(f'schema="<conductor_prompts>/{REVIEW_SCHEMA}"', guide)
        workflows = (CONDUCTOR / "rules/WORKFLOWS.md").read_text(encoding="utf-8")
        template = workflows.split("```markdown\n## PR 审阅摘要\n", 1)[1].split("```", 1)[0]
        sections = [line for line in template.splitlines() if line.startswith("- **")]
        self.assertEqual([line.split("**")[1] for line in sections],
                         ["合入目标", "核心变化", "验证情况", "风险与假设", "待办 / 后续"])
        self.assertIn("`<7位SHA>`", sections[0])
        self.assertIn("`<N> 文件 +<ins>/-<del>`", sections[0])
        self.assertIn("最多 4 条", sections[1])
        self.assertIn("全部验证均已通过，未发现问题", sections[2])
        for section in sections[1:]:
            self.assertIn("每条写清主语", section)
        for section in sections[3:]:
            self.assertIn("无则写「无」", section)
        gemini = (CONDUCTOR / "rules/GEMINI.md").read_text(encoding="utf-8")
        self.assertIn("(WORKFLOWS.md#pr-审阅摘要)", gemini)
        self.assertRegex(gemini, r"每条写清主语，用通俗语言[^。\n]*\+<ins>/-<del>[^。\n]*`bbx_merge_main`")


class ObserverTests(unittest.TestCase):
    def _query(self, repo, logs):
        completed = subprocess.run(
            [sys.executable, "-B", str(SIDECAR / "ro_query.py"), "--repo", str(repo), "--log-dir", str(logs)],
            check=True, capture_output=True, text=True, timeout=10,
        )
        return json.loads(completed.stdout)

    def test_query_does_not_create_files_in_empty_workspace(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = _snapshot(root)
            self.assertEqual(self._query(root, root / "missing-logs"), {
                "runs": [], "merges": [], "events": [],
            })
            self.assertEqual(_snapshot(root), before)

    def test_query_reads_linked_worktree_ledgers_without_touching_mtimes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, linked, logs = root / "repo", root / "linked", root / "logs"
            repo.mkdir()
            _git(repo, "init", "-q")
            _git(repo, "-c", "user.name=Contract", "-c", "user.email=contract@example.invalid",
                 "commit", "--allow-empty", "-qm", "fixture")
            _git(repo, "worktree", "add", "-q", "--detach", str(linked))
            bbx = repo / ".git/bbx"
            _write_records(bbx / "runs" / "demo.jsonl",
                           {"type": "run_created", "target_ref": "refs/heads/feat/demo", "ts": "2026-01-01"},
                           {"type": "slice_staged", "ts": "2026-01-02"}, tail='{"type": "batch')
            run_json = bbx / "runs" / "modern.json"
            run_json.write_text(json.dumps({
                "run_id": "modern",
                "target_ref": "refs/heads/feat/modern",
                "goal": "Ship V10",
                "planned_slices": ["s1", "s2"],
                "slices": {"s1": {"staged_oid": "b" * 40}, "s2": {"staged_oid": None}},
                "ts": "2026-01-05",
            }))
            merge = bbx / "merges" / "demo.json"
            merge.parent.mkdir()
            merge.write_text(json.dumps({"verified_sha": "a" * 40, "merged_at": "2026-01-03"}))
            event_path = logs / "events/2026-01-03.jsonl"
            repo_hash = "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12]
            _write_records(event_path,
                           {"repo_hash": repo_hash, "event_id": "older", "action": "probe"},
                           {"repo_hash": "repo_others", "event_id": "unrelated"},
                           {"repo_hash": repo_hash, "event_id": "newer", "action": "merge_main",
                            "local_only": {"raw_diag": "internal data"}}, tail='{"event_id": "torn"}')
            (event_path.parent / "2006-01-04.jsonl").symlink_to(event_path)
            before = _snapshot(root)

            status = self._query(linked, logs)
            self.assertEqual(set(status), {"runs", "merges", "events"})

            self.assertEqual([row["run_id"] for row in status["runs"]], ["modern", "demo"])
            self.assertEqual(
                (status["runs"][0]["goal"], status["runs"][0]["staged_slices"], status["runs"][0]["total_slices"]),
                ("Ship V10", 1, 2),
            )
            self.assertEqual(status["runs"][1]["last_event"], "slice_staged")
            self.assertEqual(status["merges"], [{"verified_sha": "a" * 40, "merged_at": "2026-01-03"}])
            self.assertEqual(status["events"], [
                {"event_id": "newer", "action": "merge_main"}, {"event_id": "older", "action": "probe"},
            ])
            self.assertEqual(_snapshot(root), before)

    def test_sidecar_has_no_atlas_or_steward_references(self):
        for name in ("ro_query.py", "main.mjs", "core.mjs", "index.html", "app.js", "styles.css"):
            with self.subTest(name=name):
                self.assertNotRegex((SIDECAR / name).read_text(encoding="utf-8"), r"(?i)atlas|steward")
        self.assertNotIn("--version", (SIDECAR / "ro_query.py").read_text(encoding="utf-8"))

    def test_sidecar_registers_read_only_routes_and_polls_runtime(self):
        self.assertEqual(json.loads((OBSERVER / "plugin.json").read_text())["name"], "bbx-observer")
        config = json.loads((SIDECAR / "sidecar.json").read_text())
        self.assertEqual(config["args"], ["main.mjs"])
        self.assertFalse(config["agent_permissions"]["allows_user_interactions"])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            sidecar = root / "sidecar"
            shutil.copytree(SIDECAR, sidecar)
            sdk = sidecar / "node_modules/sidecar_sdk"
            sdk.mkdir(parents=True)
            (sdk / "package.json").write_text('{"type":"module","exports":"./index.js"}')
            (sdk / "index.js").write_text("""
export const routes = [];
export class SidecarApp {
  page(path, handler) { routes.push({path, handler, method: 'GET'}); }
  api(path, handler, method) { routes.push({path, handler, method}); }
  run() {}
}
export class Response {
  constructor(body, options) { Object.assign(this, { body, ...options }); }
}
""")
            fake_bbx = root / "runtime with spaces"
            fake_bbx.write_text(
                "#!/bin/sh\n"
                '[ "$#" -eq 2 ] && [ "$1" = status ] && [ "$2" = --pool ] || exit 1\n'
                """printf '%s\\n' "$BBX_TEST_POOL_JSON"\n"""
            )
            fake_bbx.chmod(0o700)
            repo = root / "empty"
            repo.mkdir()
            script = """
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
import './main.mjs';
import { routes } from 'sidecar_sdk';

assert.deepEqual(routes.map(({ path, method }) => [path, method]), [
  ['/', 'GET'], ['/styles.css', 'GET'], ['/app.js', 'GET'],
  ['/api/status', 'POST'], ['/api/pool-live', 'POST'],
]);
const route = (path) => routes.find((entry) => entry.path === path).handler;
const page = route('/')();
assert.match(page, /BBX Observer/);
assert.match(page, /<section class="card" aria-labelledby="pool-heading">/);
assert.match(page, /aria-label="工作区账本"/);
assert.doesNotMatch(page, /tablist|tabpanel|<dialog|<iframe|frame-src|child-src/);
assert.match(page, /id="live-turns-wrap" hidden/);
assert.match(route('/styles.css')().contentType, /^text\\/css/);
assert.match(route('/app.js')().body, /\\/api\\/pool-live/);
const getPool = (data) => {
  process.env.BBX_TEST_POOL_JSON = JSON.stringify(data);
  return route('/api/pool-live')();
};
const turn = {
  session_id: 'session-01', turn_id: 'turn.01', step_count: 0, elapsed_sec: 3.5,
  last_tool_kind: 'commandExecution', effort: 'high', subagent_spawns: 2, tok_per_sec: 10.25,
};
const { ok, pool } = await getPool({ pool: {
  running: true, active_turns: 2, private: '/private/pool',
  live_turns: [
    { ...turn, cwd: '/private/worktree', prompt: 'private text', input_tokens: 3000 },
    { session_id: '/private/session', turn_id: 'turn-02', step_count: '9', elapsed_sec: -1,
      last_tool_kind: '../private', effort: { path: '/secret' }, subagent_spawns: 3.5, tok_per_sec: null },
    'non-object', [], null, { cwd: '/private/only' },
  ],
} });
assert.equal(ok, true);
assert.equal(pool.running, true);
assert.equal(pool.active_turns, 2);
assert.equal('private' in pool, false);
assert.deepEqual(pool.live_turns, [turn, { turn_id: 'turn-02', tok_per_sec: null }]);
assert.deepEqual((await getPool({ running: false, active_turns: 0, live_turns: [] })).pool.live_turns, []);
assert.deepEqual((await getPool({ running: true })).pool.live_turns, []);
assert.deepEqual((await getPool({ running: true, live_turns: {} })).pool.live_turns, []);
const getStatus = route('/api/status');
assert.deepEqual(await getStatus(), { ok: true, status: null });
const workspaceUri = pathToFileURL(process.argv[1]).href;
assert.deepEqual(await getStatus({ workspaceUri }), { ok: true, status: { runs: [], merges: [], events: [] } });
"""
            before = _snapshot(root)
            result = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(repo)], cwd=sidecar,
                env={**os.environ, "BBX_RUNTIME_BIN": str(fake_bbx), "BBX_LOG_DIR": str(root / "missing"),
                     "BBX_PYTHON": sys.executable},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_snapshot(root), before)
            self.assertFalse((root / "missing").exists())


if __name__ == "__main__":
    unittest.main()
