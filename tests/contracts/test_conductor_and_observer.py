"""Contract exams for the declarative conductor and read-only observer."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from contracts.cli.cli_contract import (
    BBX_SUBCOMMANDS,
    CLI_CONTRACT_VERSION,
    MCP_EXPOSED_SUBCOMMANDS,
    mcp_args_to_cli_argv,
    mcp_tool_name,
    parse_bbx_subcommand_args,
    validate_bbx_subcommand_options,
)
from contracts.policies.guard_policy import load_guard_policy
from contracts.policies.model_policy import get_pool_policy, resolve_role_turn_policy
from contracts.policies.review_policy import get_review_policy
from contracts.ports.worktree_contract import DEFAULT_WAIT_TIMEOUT_SEC, OPEN_LEASE_STATES, RUN_LOCKS_SUBDIR
from scripts.checks.check_model_policy import check_plan_audit_models
from tests.assembly.fixtures import git, init_repo

ROOT = Path(__file__).resolve().parents[2]
CONDUCTOR = ROOT / "boxes/conductor"
OBSERVER = ROOT / "boxes/observer_ui"
SIDECAR = OBSERVER / "sidecars/bbx_observer"
RUNTIME = "~/.gemini/config/plugins/bbx-runtime/bin/bbx"
BRANCH_LOCK = "[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]"
REVIEW_SCHEMA = "CODE_REVIEW_SCHEMA.json"


def _snapshot(root):
    return {
        path.relative_to(root): (path.lstat().st_mtime_ns, path.lstat().st_size, path.lstat().st_mode)
        for path in [root, *root.rglob("*")]
    }


def _write_records(path, *records, tail=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in records) + tail, encoding="utf-8")


class ConductorTests(unittest.TestCase):
    def _read(self, path):
        return (CONDUCTOR / path).read_text(encoding="utf-8")

    def _json_object(self, pairs):
        result = {}
        for key, value in pairs:
            self.assertNotIn(key, result, f"Duplicate JSON field: {key}")
            result[key] = value
        return result

    def test_plan_audit_model_drift_in_each_example(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill = root / "skills/bbx-plan-max/SKILL.md"
            rules = root / "rules/WORKFLOWS.md"
            for path in (skill, rules):
                path.parent.mkdir(parents=True)
                shutil.copyfile(CONDUCTOR / path.relative_to(root), path)
            self.assertEqual(check_plan_audit_models(root), [])
            model = resolve_role_turn_policy("plan_audit").model
            self.assertIsNotNone(model)
            original = skill.read_text(encoding="utf-8")
            self.assertIn(model, original)
            for match in re.finditer(re.escape(model), original):
                with self.subTest(offset=match.start()):
                    skill.write_text(original[:match.start()] + "other" + original[match.end():], encoding="utf-8")
                    self.assertTrue(check_plan_audit_models(root))
            skill.write_text(original, encoding="utf-8")
            example, = (line for line in original.splitlines() if line.startswith(RUNTIME + " exec "))
            rules.write_text(rules.read_text(encoding="utf-8") + example + "\n", encoding="utf-8")
            error, = check_plan_audit_models(root)
            self.assertIn("WORKFLOWS.md", error)

    def test_declarative_plugin_has_current_assets_only(self):
        manifest = json.loads(self._read("plugin.json"))
        self.assertEqual(manifest["name"], "bbx-conductor")
        self.assertEqual(list(CONDUCTOR.rglob("*.py")), [])
        for name in (".gitkeep", "prompts/WORKER_AGENTS.md"):
            self.assertFalse((CONDUCTOR / name).exists())
        for name in (
            "prompts/CODEX.md", "rules/GEMINI.md", "rules/WORKFLOWS.md", "rules/REPO_HYGIENE.md",
            "agents/bbx-squad-lead.md", "agents/bbx-deputy-lead.md",
            "skills/bbx-plan-max/SKILL.md", "prompts/CODE_REVIEW_PROMPT.md", "prompts/PLAN_AUDIT_PROMPT.md",
            f"prompts/{REVIEW_SCHEMA}",
        ):
            with self.subTest(asset=name):
                self.assertTrue(self._read(name).strip())
        retired = (
            r"(?<![\w-])(?:child-create|batch-init|run-batch|stage|probe(?!=))\b"
            r"|\bbbx(?:_|\s+)work\b"
            r"|bbx-steward|atlas_audit_path|flash_lite|coordinator_cid|\[SUBAGENT_LOCK role=squad_lead task="
        )
        for path in CONDUCTOR.rglob("*"):
            if path.is_file():
                self.assertNotRegex(path.read_text(encoding="utf-8"), retired, str(path))

    def test_deputy_delegation_is_single_level(self):
        squad = self._read("agents/bbx-squad-lead.md")
        deputy = self._read("agents/bbx-deputy-lead.md")
        for tool in ("invoke_subagent", "manage_subagents"):
            self.assertRegex(squad, rf"(?m)^tools: .*\b{tool}\b")
            self.assertNotRegex(deputy, rf"(?m)^tools: .*\b{tool}\b")
        for anchor in ('Model="flash"', 'Model="inherit"', "lock_header", "bbx_merge_branch",
                       "--action open", "--action takeover", "--action abort"):
            self.assertIn(anchor, squad)
        for anchor in ("[SUBAGENT_LOCK role=deputy", "bbx_submit", "bbx_wait", "bbx_abort",
                       "--action shrink", "--action escalate", "verified_sha"):
            self.assertIn(anchor, deputy)

    def test_workflow_cli_examples_parse_for_all_subcommands(self):
        examples = set()
        exec_modes = set()
        delegate_actions = set()
        squad_examples = []
        squad_path = "agents/bbx-squad-lead.md"
        for name in ("rules/WORKFLOWS.md", "skills/bbx-plan-max/SKILL.md", squad_path):
            for line in self._read(name).splitlines():
                if not line.startswith(RUNTIME + " "):
                    continue
                with self.subTest(example=line):
                    _, command, *args = shlex.split(line)
                    args = ["medium" if arg == "<level>" else arg for arg in args]
                    options, positionals = parse_bbx_subcommand_args(command, args)
                    self.assertIsNotNone(options)
                    self.assertIsNone(validate_bbx_subcommand_options(command, options, positionals=positionals))
                    examples.add(command)
                    if name == squad_path:
                        self.assertEqual(command, "submit")
                        self.assertTrue(options["--request-id"])
                        squad_examples.append(json.loads(options["--slices"], object_pairs_hook=self._json_object))
                    if command == "delegate":
                        delegate_actions.add(options["--action"])
                    if command == "exec":
                        exec_modes.add((options["--sandbox"], options.get("--instructions", "").split("/")[-1]))
                        self.assertNotIn("--schema", options)
        self.assertEqual(len(examples), 17)
        self.assertEqual(delegate_actions, {"open", "shrink", "escalate", "takeover", "abort"})
        self.assertEqual(examples, set(BBX_SUBCOMMANDS))
        self.assertEqual(exec_modes, {("cow", ""), ("readonly", ""), ("readonly", "PLAN_AUDIT_PROMPT.md")})
        self.assertEqual(len(squad_examples), 1)
        self.assertGreaterEqual(len(squad_examples[0]), 2)
        writes = set()
        for item in squad_examples[0]:
            paths = set(item["scope"]["allowed"])
            self.assertTrue(paths)
            self.assertTrue(writes.isdisjoint(paths))
            writes.update(paths)

    def test_workflow_mcp_entries_and_minimal_squad_examples_match_contract(self):
        workflows = self._read("rules/WORKFLOWS.md")
        rows = re.findall(r"^\| .*? \| `(bbx_\w+)` \| `bbx ([\w-]+)` \|$", workflows, re.M)
        self.assertCountEqual(rows, [(mcp_tool_name(name), name) for name in MCP_EXPOSED_SUBCOMMANDS])
        self.assertEqual(len(rows), 14)

        squad = self._read("agents/bbx-squad-lead.md")
        self.assertNotIn("```json", squad)
        for field in ("request_id", "allow", "read_pins", "verify_cmd", "lease_ids", "lease_id", "reason"):
            self.assertIn(f"`{field}`", squad)
        self.assertIn(f"`timeout_sec` 默认 {DEFAULT_WAIT_TIMEOUT_SEC:g} 秒", squad)
        self.assertIn("开审默认仅传 `repo`、`branch`", squad)
        self.assertRegex(squad, r"`UNKNOWN`[^。]*禁止[^。]*重派")
        for field in ("intent", "focus"):
            self.assertRegex(squad, rf'允许的.*`{field}`.*"{field}":')
            self.assertRegex(squad, rf'禁止的.*`{field}`.*"{field}":')

        review = {"repo": "/path/to/repo", "branch": "feat/example"}
        submit = {**review, "request_id": "example-search-1", "allow": ["src/search.py"],
                  "read_pins": ["src/api.py"], "verify_cmd": "python3 -B -m unittest tests.test_search"}
        abort = {**review, "lease_id": "<lease_id>", "reason": "撤销本片任务"}
        wait = {**review, "lease_ids": [abort["lease_id"]], "timeout_sec": DEFAULT_WAIT_TIMEOUT_SEC}
        repo = review["repo"]
        target = {"repo": repo, "run_id": "example", "slice_id": "s1"}
        examples = {
            "branch": {**review, "plan": "/path/to/plan.md", "gate": "make check"},
            "delegate": {**review, "action": "open", "deputy_id": "search", "allow": submit["allow"],
                         "goal": "Implement search", "gate": submit["verify_cmd"]},
            "submit": submit,
            "wait": wait,
            "abort": abort,
            "review": review,
            "exec": {"repo": repo, "sandbox": "readonly", "prompt_text": "Inspect the public contract",
                     "multi_agent": True},
            "merge-main": {**review, "verified_sha": "a" * 40, "cleanup": True},
            "merge-branch": {**review, "branch": "feat/example--child", "verified_sha": "a" * 40, "cleanup": True},
            "status": {"repo": repo},
            "run": {**target, "continue": True, "auto_stage": True},
            "land-batch": {"repo": repo, "run_id": target["run_id"], "handoff": True},
            "update-spec": {**target, "patch": {"verify_cmd": submit["verify_cmd"]}},
            "reverify": {**target, "auto_stage": True},
        }
        self.assertEqual(examples.keys(), set(MCP_EXPOSED_SUBCOMMANDS))
        for command, arguments in examples.items():
            with self.subTest(tool=mcp_tool_name(command)):
                argv, stdin = mcp_args_to_cli_argv(command, arguments)
                self.assertIsNone(stdin)
                self.assertEqual(argv[0], command)
                options, positionals = parse_bbx_subcommand_args(command, argv[1:])
                self.assertIsNotNone(options)
                self.assertIsNone(validate_bbx_subcommand_options(command, options, positionals=positionals))

    def test_host_confirmation_guides_match_guard_policy(self):
        policy = load_guard_policy().host_confirmation
        forced = [
            *policy.force_ask_bbx,
            *(f"{cmd} {flag}" for cmd, flags in policy.force_ask_bbx_flags.items() for flag in flags),
            *policy.release_scripts, *policy.host_programs,
            *(f"git {cmd}" for cmd in policy.git_force_ask_subcommands),
            "git push",
        ]
        gemini = self._read("rules/GEMINI.md")
        self.assertIn("(WORKFLOWS.md#主控确认与守卫排障)", gemini)
        self.assertNotRegex(gemini, r"`(?:ask|force_ask)`")
        guide = self._read("rules/WORKFLOWS.md").split("## 主控确认与守卫排障\n", 1)[1].split("\n## ", 1)[0]
        for decision, commands in (("ask", policy.ask_bbx), ("force_ask", forced)):
            sentences = [s for s in re.split(r"[。\n]", guide) if f"`{decision}`" in s]
            for command in commands:
                self.assertTrue(any(f"`{command}`" in s for s in sentences), (command, decision))
        for anchor in ("guard-policy.json", "host_confirmation", "PAP", "PIP", "PDP", "PEP", "`policy_id`", "`rule`"):
            self.assertIn(anchor, guide)

    def test_orchestration_guides_keep_distinct_roles(self):
        gemini = self._read("rules/GEMINI.md")
        workflows = self._read("rules/WORKFLOWS.md")
        squad = self._read("agents/bbx-squad-lead.md")
        skill = self._read("skills/bbx-plan-max/SKILL.md")

        for anchor in ("Proceed", "LEARNINGS.md", "invoke_subagent", "原地小改最多 1 轮返工", BRANCH_LOCK,
                       "无详案、多波次依赖演进或高耦合且需要大量跨片整合的分支选 `inherit`",
                       "常规或并行边界清晰的分支选 `flash`", "(WORKFLOWS.md#pr-审阅摘要)"):
            self.assertIn(anchor, gemini)
        self.assertRegex(gemini, r"严禁.*`invoke_subagent`.*`self`")
        budget = get_review_policy().repair_budget
        self.assertRegex(gemini, rf"每次至多 {budget.window_rounds} 轮[^。\n]*单分支累计硬上限 {budget.branch_max_rounds} 轮")
        self.assertRegex(gemini, rf"原地打转[^。\n]*用尽 {budget.branch_max_rounds} 轮[^。\n]*用户裁决")

        codex = self._read("prompts/CODEX.md")
        for guide, prefix in ((gemini, "bbx_"), (workflows, "bbx_"), (squad, "bbx_"), (codex, "bbx ")):
            for anchor in ("UNKNOWN", "零未处置租约", "reviewed_sha == verified_sha == HEAD"):
                self.assertIn(anchor, guide)
            for verb in ("submit", "wait", "abort"):
                self.assertIn(prefix + verb, guide)
        for anchor in ("ScopeLease", "R-pin", "wait_any", "REQUEST_CONFLICT", "池端停止确认",
                       "不建锁、不改权限", "lease_index_warning", "evidence_incomplete=true"):
            self.assertIn(anchor, workflows)

        self.assertIn(BRANCH_LOCK, squad)
        self.assertIn("最多做 1 次目录或接口签名核对", squad)
        self.assertIn("只按需读取 `bbx_submit`、`bbx_wait` 和 `bbx_review` 的 schema", squad)
        self.assertIn("薄接线最多 1 轮返工", squad)
        self.assertIn(REVIEW_SCHEMA, squad)
        self.assertRegex(squad, r"base_ref != refs/heads/main.*verified_sha == HEAD.*禁止调用 `bbx_review`")
        self.assertRegex(squad, r"base_ref == refs/heads/main.*合流后调用 `bbx_review`")
        self.assertRegex(squad, r"仅基准漂移[^。\n]*禁止补派 `bbx_submit`[^。\n]*修复轮次维持原值")
        self.assertRegex(squad, rf"最多补派 {budget.window_rounds} 轮 `bbx_submit`[^。\n]*`bbx_wait`[^。\n]*复审")
        self.assertRegex(squad, r"正常交卷要求 `PASS`[^。\n]*`reviewed_sha == verified_sha == HEAD`")

        self.assertIn("trigger: model_decision", workflows)
        self.assertIn("批次 `protect`、快照 `protect` 与每片的 `scope.protected` 自动取并集", workflows)
        self.assertIn("中途禁止 `merge-main`", workflows)
        self.assertRegex(workflows, r"`--out`[^。\n]*禁止写入 `child_wt`")
        self.assertIn("已用轮次继续计入", workflows)
        self.assertIn("覆盖未审子支", workflows)
        self.assertNotRegex(workflows + squad, r"trunk_final|incremental|gate_only_skip|git merge-tree")
        self.assertNotRegex(workflows, r"\d+\s*(?:轮|个窗口)")
        self.assertIn("`git merge --no-edit <base>`", squad)
        self.assertIn("`bbx_status` 不传 `run_id` 时返回活跃分支快照审查状态", workflows)

        self.assertIn("--sandbox readonly", skill)
        self.assertIn("PLAN_AUDIT_PROMPT.md", skill)
        self.assertIn("本次审阅焦点", skill)
        self.assertIn("锁定不调整范围", skill)
        self.assertIn("按 [GEMINI.md](../../rules/GEMINI.md) 与 [WORKFLOWS.md](../../rules/WORKFLOWS.md) 进入执行", skill)

        self.assertNotIn(RUNTIME, gemini)
        self.assertIn(RUNTIME, workflows)
        self.assertNotRegex(skill, r"SUBAGENT_LOCK|bbx_submit|bbx_wait|bbx_abort|bbx_review|merge-main|force_ask")

    def test_planning_and_slice_execution_keep_distinct_guidance(self):
        gemini = self._read("rules/GEMINI.md")
        squad = self._read("agents/bbx-squad-lead.md")
        workflows = self._read("rules/WORKFLOWS.md")

        planning = gemini.split("## 规划与用户决策\n", 1)[1].split("\n## ", 1)[0]
        entries = [line for line in planning.splitlines() if "Map-Reduce" in line]
        self.assertEqual(len(entries), 1)
        self.assertRegex(entries[0], r"^- .*Amdahl.*N=1.*Wave 0.*单片冻结最小共享公开契约.*跨盒 E2E.*树干合流后")
        self.assertNotRegex(gemini, r"Min-Cut|P4_hybrid|未冻结的直接相对导入边|注册表键")

        dispatch = squad.split("## 3. 多波次派工与自治恢复\n", 1)[1].split("\n## ", 1)[0]
        self.assertEqual(re.findall(r"^\d\. \*\*([\w-]+) ", dispatch, re.M),
                         ["Amdahl", "Min-Cut", "LPT", "Reduce"])
        self.assertNotRegex(entries[0] + dispatch, r"70%|3 个文件|2–4")
        self.assertRegex(dispatch, r"Amdahl.*全部.*同一紧耦合模块或函数环.*或.*单模块微改.*N=1")
        self.assertRegex(dispatch, r"P4_hybrid.*Wave 0.*单片冻结.*共享公开契约")
        self.assertRegex(dispatch, r"未冻结的直接相对导入边.*或.*未冻结的运行时字典键.*Wire 键.*注册表键.*合片或分波")
        self.assertRegex(dispatch, r"独立快叶.*1 个实现模块.*对应聚焦单测.*1 片.*单分支.*jj.*共址.*slices\[\]")
        self.assertRegex(dispatch, r"intent.*冻结接缝清单.*禁贴对话流水")
        self.assertRegex(dispatch, r"并行单片 `verify_cmd` 只挂本片聚焦单测，扫全仓跨模块一致性的围栏测试留到合流后或收敛波")
        self.assertRegex(dispatch, r"LPT[^\n]*`slices\[0\]`")
        self.assertRegex(dispatch, r"Reduce 整合[^\n]*`conflicted_slices`[^\n]*`flash`[^\n]*`inherit`[^\n]*`protect`")
        self.assertRegex(squad, r"`prior_review` 中跨盒或跨栈的 P1 默认按盒或栈并行拆片修复")
        self.assertNotRegex(gemini + workflows, r"\bLPT\b|slices\[0\]|Reduce 整合")
        self.assertNotRegex(workflows, r"\bAmdahl\b|\bMin-Cut\b|分支选 `(?:inherit|flash)`")
        self.assertIn("(GEMINI.md#动码与交付)", workflows)
        self.assertRegex(dispatch, rf"(?m)^```text\n{re.escape(RUNTIME)} submit [^\n]+ --slices '\[.*\]'\n```$")

    def test_dispatch_guides_share_batch_and_waiter_limits_only(self):
        pool = get_pool_policy()
        for path in ("rules/GEMINI.md", "agents/bbx-squad-lead.md", "rules/WORKFLOWS.md", "prompts/CODEX.md"):
            with self.subTest(path=path):
                guide = self._read(path)
                self.assertIn("单批至多 12 片", guide)
                if path == "rules/WORKFLOWS.md":
                    self.assertIn(f"所有并行分支与委派共用单热池，在途写工兵软上限为 {pool.max_active_write_turns}，"
                                  f"总回合槽位为 {pool.max_active_turns}。", guide)
                else:
                    self.assertNotRegex(guide, r"在途写工兵软上限|总回合槽位")
                self.assertRegex(guide, r"每条目标分支只设一名 (?:`bbx_wait`|bbx wait) 吸纳者")

    def test_branch_review_schema_is_strict(self):
        schema = json.loads(self._read(f"prompts/{REVIEW_SCHEMA}"), object_pairs_hook=self._json_object)
        review_fields = {
            "verdict": "string",
            "intent_aligned": "boolean",
            "problem_summary": "string",
            "issues": "array",
            "assumptions": "array",
            "open_items": "array",
        }
        self.assertEqual(schema["type"], "object")
        self.assertIs(schema["additionalProperties"], False)
        self.assertCountEqual(schema["required"], review_fields)
        fields = schema["properties"]
        self.assertEqual({key: field["type"] for key, field in fields.items()}, review_fields)
        self.assertTrue(all(field["description"] for field in fields.values()))
        self.assertEqual(fields["verdict"]["enum"], ["PASS", "ISSUES_FOUND"])
        for name in ("assumptions", "open_items"):
            self.assertEqual(fields[name]["items"], {"type": "string"})
        issue = fields["issues"]["items"]
        self.assertEqual(issue["type"], "object")
        self.assertIs(issue["additionalProperties"], False)
        self.assertCountEqual(issue["required"], ["severity", "title", "location", "fix"])
        self.assertEqual(issue["properties"].keys(), set(issue["required"]))
        self.assertTrue(all(field["type"] == "string" and field["description"]
                            for field in issue["properties"].values()))
        self.assertEqual(issue["properties"]["severity"]["enum"], ["P0", "P1"])

    def test_branch_review_prompt_uses_pinned_evidence_and_blocking_issues(self):
        review = self._read("prompts/CODE_REVIEW_PROMPT.md")
        self.assertRegex(review, r"`<base_ref> == base_sha`[^\n]*`HEAD == head_sha`[^\n]*"
                                 r"`refs/heads/main`[^\n]*`main_base_sha`[^\n]*"
                                 r"`gate`")
        self.assertIn("`git diff <scope.diff_range> --`", review)
        self.assertIn("`base_sha...head_sha`", review)
        self.assertCountEqual(re.findall(r"^- `(\w+)`：", review, re.M), get_review_policy().modes)
        final = next(line for line in review.splitlines() if line.startswith("- `trunk_final`"))
        for clause in ("一手计划原件", "无 `plan` 时以冻结的 `branch_goal` 为主验收判据", "逐项", "父计划交付物",
                       "`merged_children`", "`trunk_direct_commit_files`", "合流行为", "跨盒接缝", "无人认领",
                       "假设由其他分支完成", "文件全覆盖不能证明父计划无漏项"):
            self.assertIn(clause, final)
        self.assertRegex(review, r"`incremental`[^\n]*`prior_reviewed_sha\.\.head_sha`")
        self.assertNotRegex(review, r"git diff [^`\n]*(?:HEAD|base_ref)|\.\.HEAD")
        self.assertRegex(review, r"`plan`[^\n]*只读打开该一手计划原件[^\n]*锁定目标、功能边界和设计取舍")
        self.assertRegex(review, r"`prior_review`[^\n]*直接只读打开该一手报告[^\n]*上轮 `P0/P1` 阻断项已闭环")
        self.assertRegex(review, r"`multi_agent`[^\n]*最多 3 个盒内子代理（深度 1 层）[^\n]*根审查者")
        self.assertIn("严禁新编对抗性探针", review)
        self.assertIn("`P2` 和 `open_items` 不阻断 `PASS`", review)
        self.assertIn("`intent_aligned` 独立判定", review)
        self.assertIn(f"自动绑定 [{REVIEW_SCHEMA}]({REVIEW_SCHEMA})", review)
        self.assertEqual(re.findall(r"^### (.+)$", review, re.M), ["Verdict", "Issues", "Open Items"])

    def test_pr_summary_has_five_sections(self):
        workflows = self._read("rules/WORKFLOWS.md")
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


class ObserverTests(unittest.TestCase):
    def _query(self, repo, logs):
        completed = subprocess.run(
            [sys.executable, "-B", str(ROOT / "assembly/bbx_cli.py"), "status", str(repo), "--observer"],
            env={**os.environ, "BBX_LOG_DIR": str(logs), "BBX_CONFIG_DIR": str(logs.parent / "cfg")},
            check=True, capture_output=True, text=True, timeout=10,
        )
        return json.loads(completed.stdout)

    def test_query_does_not_create_files_in_empty_workspace(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            before = _snapshot(root)
            self.assertEqual(self._query(root, root / "missing-logs"), {
                "ok": True, "contract_version": CLI_CONTRACT_VERSION, "repo_error": "",
                "runs": [], "merges": [], "events": [], "leases": [], "usage": [],
                "delegations": [], "corrupt_delegations": 0,
                "corrupt_runs": 0, "corrupt_merges": 0, "corrupt_events": 0,
            })
            self.assertEqual(_snapshot(root), before)

    def test_broken_git_config_preserves_readonly_ledger(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, logs = root / "repo", root / "logs"
            init_repo(repo)
            (repo / ".git/config").write_text("[broken\n")
            repo_hash = "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12]
            _write_records(logs / "events/2026-01-03.jsonl", {"repo_hash": repo_hash, "action": "probe"})
            before = _snapshot(root)
            status = self._query(repo, logs)
            self.assertEqual(status["repo_error"], "GIT_FAILED")
            self.assertEqual([row["action"] for row in status["events"]], ["probe"])
            self.assertNotIn(str(repo), json.dumps(status))
            self.assertEqual(_snapshot(root), before)

    def test_query_reads_linked_worktree_ledgers_without_touching_mtimes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, linked, logs = root / "repo", root / "linked", root / "logs"
            init_repo(repo)
            git(repo, "worktree", "add", "-q", "--detach", str(linked))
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
            self.assertTrue(status["ok"])

            self.assertEqual(status["runs"], [{
                "run_id": "modern", "goal": "Ship V10", "staged_slices": 1, "total_slices": 2,
                "last_event": "run_active", "updated_at": "2026-01-05",
            }])
            self.assertEqual(status["merges"], [{
                "verified_sha": "a" * 40, "merged_at": "2026-01-03",
                "target_ref": None, "main_after": None, "run_ids": [],
            }])
            self.assertEqual(status["events"], [
                {"event_id": "newer", "action": "merge_main"}, {"event_id": "older", "action": "probe"},
            ])
            self.assertEqual(_snapshot(root), before)

    def test_provider_usage_is_scoped_to_recent_events_and_preserves_nulls(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            logs = repo / "logs"
            repo_hash = "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12]
            codex = {"repo_hash": repo_hash, "provider": "codex", "action": "turn_complete",
                     "duration_ms": 25, "metrics": {"input_tokens": 10, "cached_input_tokens": 0,
                                                    "output_tokens": 2, "reasoning_tokens": 1}}
            agy = {"repo_hash": repo_hash, "provider": "agy", "action": "agy_response",
                   "duration_ms": 0, "metrics": {"input_tokens": 8, "cached_input_tokens": 3,
                                                 "output_tokens": 1, "reasoning_tokens": None,
                                                 "response_duration_ms": None, "private": "secret"}}
            _write_records(logs / "events/2026-01-03.jsonl", codex, *([{"repo_hash": repo_hash}] * 14),
                           codex, {**codex, "action": "turn_failed"}, agy,
                           {**agy, "metrics": {**agy["metrics"], "output_tokens": None, "response_duration_ms": 12}},
                           {**agy, "action": "post_tool_bbx"}, {**codex, "provider": "other"},
                           {**agy, "repo_hash": "repo_other"}, tail=json.dumps(agy))
            before = _snapshot(repo)
            status = self._query(repo, logs)
            self.assertEqual(len(status["events"]), 20)
            self.assertEqual(status["usage"], [
                {"provider": "codex", "count": 2, "input_tokens": 20, "cached_input_tokens": 0,
                 "output_tokens": 4, "reasoning_tokens": 2, "duration_ms": 50},
                {"provider": "agy", "count": 2, "input_tokens": 16, "cached_input_tokens": 6,
                 "output_tokens": None, "reasoning_tokens": None, "duration_ms": None},
            ])
            self.assertNotIn("secret", json.dumps(status))
            self.assertEqual(_snapshot(repo), before)

    def test_agy_usage_sums_native_response_durations(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            logs = repo / "logs"
            repo_hash = "repo_" + sha256(os.fsencode(repo)).hexdigest()[:12]
            agy = {"repo_hash": repo_hash, "provider": "agy", "action": "agy_response", "duration_ms": 0}
            _write_records(logs / "events/2026-01-03.jsonl",
                           *({**agy, "metrics": {"response_duration_ms": ms}} for ms in (0, 12, 7)))
            self.assertEqual(self._query(repo, logs)["usage"][0]["duration_ms"], 19)

    def test_linked_workspace_projects_only_open_lease_metadata(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo, linked = root / "repo", root / "linked"
            init_repo(repo)
            git(repo, "worktree", "add", "-q", "--detach", str(linked))
            runs = repo / ".git/bbx" / RUN_LOCKS_SUBDIR
            slices = {}
            for state in (*OPEN_LEASE_STATES, "ABORTED", "ABSORBED", "ESCALATED", "invalid"):
                slices[state] = {"lease": {
                    "lease_id": state, "state": state, "branch": "feat/a", "run_id": "r", "slice_id": state,
                    "generation": 2, "write_scope": ["private/**"], "detail": "private", "thread_id": "private",
                    "instance_id": "private", "job_pid": os.getpid() if state == "ACTIVE" else 0,
                }}
            _write_records(runs / "r.json", {
                "run_id": "r", "slices": slices,
                "publication_leases": [{"lease_id": "publish", "state": "ACTIVE", "branch": "feat/a",
                                        "run_id": "r", "slice_id": "s", "generation": 1, "instance_id": "private"}],
            })
            (runs / "alias.json").symlink_to(runs / "r.json")
            (runs / "broken.json").write_text("{")
            before = _snapshot(root)
            status = self._query(linked, root / "logs")
            self.assertEqual(status["corrupt_runs"], 1)
            rows = status["leases"]
            self.assertEqual(rows[0]["state"], "UNKNOWN")
            self.assertCountEqual(rows, [
                {"lease_id": state, "state": state, "branch": "feat/a", "run_id": "r", "slice_id": state,
                 "generation": 2} for state in OPEN_LEASE_STATES
            ] + [{"lease_id": "publish", "state": "UNKNOWN", "branch": "feat/a",
                  "run_id": "r", "slice_id": "s", "generation": 1}])
            self.assertEqual(_snapshot(root), before)

    def test_query_uses_mtime_ns_for_untimestamped_runs_and_merges(self):
        with TemporaryDirectory() as tmp:
            repo = Path(tmp).resolve()
            init_repo(repo)
            runs = repo / ".git" / "bbx" / "runs"
            merges = runs.with_name("merges")
            runs.mkdir(parents=True)
            merges.mkdir()
            for mtime, run_id in enumerate(("a-old", "z-new"), start=1):
                stamp = 1_000_000_000 + mtime
                for directory, record in (
                    (runs, {"run_id": run_id, "partial_landed": {"landed_oid": "a" * 40}}),
                    (merges, {"run_ids": [run_id], "main_after": "a" * 40, "runs": ["obsolete"]}),
                ):
                    path = directory / f"{run_id}.json"
                    path.write_text(json.dumps(record), encoding="utf-8")
                    os.utime(path, ns=(stamp, stamp))

            status = self._query(repo, repo / "missing-logs")
            self.assertEqual([row["run_id"] for row in status["runs"]], ["z-new", "a-old"])
            for row in status["runs"]:
                self.assertEqual(row["last_event"], "batch_partial_landed")
                self.assertEqual(row["updated_at"], "1970-01-01T00:00:01+00:00")
            self.assertEqual(status["merges"], [
                {"run_ids": [run_id], "main_after": "a" * 40, "merged_at": "1970-01-01T00:00:01+00:00",
                 "verified_sha": None, "target_ref": None}
                for run_id in ("z-new", "a-old")
            ])

    def test_sidecar_has_no_atlas_or_steward_references(self):
        for name in ("main.mjs", "core.mjs", "index.html", "app.js", "styles.css"):
            with self.subTest(name=name):
                self.assertNotRegex((SIDECAR / name).read_text(encoding="utf-8"), r"(?i)atlas|steward")
        self.assertEqual(list(OBSERVER.rglob("*.py")), [])

    def test_sidecar_shows_repo_error_alongside_corrupt_records(self):
        script = """
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { runInNewContext } from 'node:vm';

const state = {}, ledger = {}, delegations = [];
const document = {
  getElementById(id) {
    if (id === 'workspace-state') return state;
    if (id === 'ledger') return ledger;
    if (id === 'delegations') return {
      replaceChildren() { delegations.length = 0; }, append(item) { delegations.push(item); },
    };
    return { dataset: {}, addEventListener() {}, replaceChildren() {}, append() {} };
  },
  createElement() { return { append(...children) { this.children = children; } }; },
  addEventListener() {},
};
const status = {
  runs: [], merges: [], events: [], repo_error: 'GIT_FAILED', corrupt_events: 2, corrupt_delegations: 3,
  delegations: [{ generation: 3, write_scope: ['a', 'b', 'c', 'd'], merged_oid: 'abc', takeover_oid: 'def' }],
};
const window = { fetch: async () => ({ ok: true, json: async () => ({ ok: true, status, pool: {} }) }) };
const context = { document, window, setInterval() {} };
runInNewContext(readFileSync('app.js', 'utf8'), context);
await new Promise(resolve => setImmediate(resolve));
assert.equal(ledger.hidden, false);
const [label, detail] = delegations[0].children;
assert.match(label.textContent, /第 3 代/);
assert.match(detail.textContent, /a、b、c 等 4 项/);
assert.match(detail.textContent, /合并 OID：abc/);
assert.match(detail.textContent, /接管 OID：def/);
assert.match(state.textContent, /GIT_FAILED/);
assert.match(state.textContent, /事件 2 条/);
assert.match(state.textContent, /委派记录 3 条/);
status.repo_error = '';
status.corrupt_events = 0;
status.corrupt_delegations = 0;
await context.refreshLedger();
assert.equal(state.textContent, '');
"""
        subprocess.run(["node", "--input-type=module", "-e", script], cwd=SIDECAR, check=True, timeout=10)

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
                'echo "/private/runtime diagnostic" >&2\n'
                'case "$BBX_TEST_POOL_JSON" in fail) exit 1;; timeout) exec sleep 10;; esac\n'
                'if [ "$#" -eq 3 ] && [ "$1" = status ] && [ "$2" = "$BBX_TEST_REPO" ] && [ "$3" = --observer ]; then\n'
                '  echo "$BBX_TEST_STATUS_JSON"; exit 0\nfi\n'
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
assert.match(page, /id="usage"/);
assert.match(page, /id="leases"/);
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
assert.deepEqual(await getPool({ pool: { running: false, reachable: false } }),
                 { ok: false, error: 'POOL_UNREACHABLE' });
const getStatus = route('/api/status');
assert.deepEqual(await getStatus(), { ok: true, status: null });
const workspaceUri = pathToFileURL(process.argv[1]).href;
assert.deepEqual(await getStatus({ workspaceUri }), { ok: true, status: { runs: [], merges: [], events: [] } });
const delegation = {
  delegation_id: 'dep-1', generation: 1, parent_branch: 'feat/search', child_branch: 'feat/search--dep-1',
  state: 'ACTIVE', write_scope: ['src/search'], frozen_draft_sha: null, merged_oid: null, takeover_oid: null,
};
async function childCounts(open, unknown) {
  process.env.BBX_TEST_STATUS_JSON = JSON.stringify({
    runs: [], merges: [], events: [],
    delegations: [{ ...delegation, open_child_leases: open, unknown_child_leases: unknown }],
  });
  const { status } = await getStatus({ workspaceUri });
  const [row] = status.delegations;
  return [row.open_child_leases, row.unknown_child_leases];
}
assert.deepEqual(await childCounts(1, 1), [1, 1], '共享池退出');
assert.deepEqual(await childCounts(0, 0), [0, 0], '正常结束');
assert.deepEqual(await childCounts(1, -1), [1, undefined]);
assert.deepEqual(await childCounts([], 0), [undefined, 0]);
const failure = error => ({ ok: false, error });
assert.deepEqual(await getPool({ running: 1 }), failure('INVALID_STATUS'));
assert.deepEqual(await getPool({ ok: false, error: '/private/runtime' }), failure('QUERY_FAILED'));
process.env.BBX_TEST_STATUS_JSON = '{"runs":[],"merges":[]}';
assert.deepEqual(await getStatus({ workspaceUri }), failure('INVALID_STATUS'));
process.env.BBX_TEST_STATUS_JSON = '/private/invalid';
assert.deepEqual(await getStatus({ workspaceUri }), failure('INVALID_JSON'));
process.env.BBX_TEST_POOL_JSON = 'fail';
assert.deepEqual(await route('/api/pool-live')(), failure('QUERY_FAILED'));
process.env.BBX_TEST_POOL_JSON = 'timeout';
assert.deepEqual(await route('/api/pool-live')(), failure('QUERY_TIMEOUT'));
process.env.BBX_RUNTIME_BIN += '.missing';
assert.deepEqual(await getStatus({ workspaceUri }), failure('RUNTIME_UNAVAILABLE'));
"""
            before = _snapshot(root)
            result = subprocess.run(
                ["node", "--input-type=module", "-e", script, str(repo)], cwd=sidecar,
                env={**os.environ, "BBX_RUNTIME_BIN": f"  {fake_bbx}  ", "BBX_LOG_DIR": str(root / "missing"),
                     "BBX_TEST_REPO": str(repo),
                     "BBX_TEST_STATUS_JSON": json.dumps({"runs": [], "merges": [], "events": []})},
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(_snapshot(root), before)
            self.assertFalse((root / "missing").exists())


if __name__ == "__main__":
    unittest.main()
