"""Contract exams for the declarative conductor."""

import json
from pathlib import Path
import re
import shlex
import shutil
from tempfile import TemporaryDirectory
import unittest

from contracts.cli.cli_contract import (
    BBX_SUBCOMMANDS,
    MCP_EXPOSED_SUBCOMMANDS,
    mcp_args_to_cli_argv,
    mcp_tool_name,
    parse_bbx_subcommand_args,
    validate_bbx_subcommand_options,
)
from contracts.policies.guard_policy import load_guard_policy
from contracts.policies.model_policy import get_pool_policy, resolve_role_turn_policy
from contracts.policies.review_policy import get_review_policy
from contracts.ports.worktree_contract import DEFAULT_WAIT_TIMEOUT_SEC, F3_MAX_PARALLEL_SLOTS
from contracts.primitives.batch_edits import VALID_BATCH_EDIT_OPS, parse_context_ref
from contracts.primitives.json_strict import loads_strict
from scripts.checks.check_guard_ssot import check_plugin_manifests
from scripts.checks.check_model_policy import check_plan_audit_models

ROOT = Path(__file__).resolve().parents[2]
CONDUCTOR = ROOT / "boxes/conductor"
RUNTIME = "~/.gemini/config/plugins/bbx-runtime/bin/bbx"
BRANCH_LOCK = "[SUBAGENT_LOCK role=squad_lead branch=feat/<slug> repo=<repo_real> protect=<csv>]"
REVIEW_SCHEMA = "CODE_REVIEW_SCHEMA.json"


class ConductorTests(unittest.TestCase):
    def _read(self, path):
        return (CONDUCTOR / path).read_text(encoding="utf-8")

    def test_plugin_manifest_rejections(self):
        scout, relay = (f"boxes/conductor/agents/bbx-{role}.md" for role in ("scout", "relay"))
        release = "assembly/build_release.py"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            shutil.copytree(CONDUCTOR, root / "boxes/conductor")
            (root / "assembly").mkdir()
            for file in (release, "assembly/_defaults.py"):
                shutil.copyfile(ROOT / file, root / file)
            self.assertEqual(check_plugin_manifests(root), [])
            for file, old, new in (
                (scout, "model: flash", "model: unknown"), (scout, "hidden: true", 'hidden: "true"'),
                (scout, "model: flash", "commandExecutionPolicy: allow"), (scout, "model: flash", "hidden: true"),
                (scout, "[read_file, send_message]", "read_file"), (scout, "read_file", "unsupported_tool"),
                (scout, "disabled: true", 'disabled: "true"'), (relay, "hidden: true", "hidden: true\nmodel: pro"),
                (release, '"Stop":', '"Unknown":'), (release, '"timeout": HOOK_TIMEOUT_SEC', '"timeout": True'),
                (release, '"bbx-runtime"', '"wrong"'), ("boxes/conductor/plugin.json", '"10.0.0"', 'false'),
            ):
                with self.subTest(file=file, change=new):
                    original = (ROOT / file).read_text(encoding="utf-8")
                    (root / file).write_text(original.replace(old, new), encoding="utf-8")
                    errors = check_plugin_manifests(root)
                    (root / file).write_text(original, encoding="utf-8")
                    self.assertEqual([error.file for error in errors], [file], errors)

    def test_runtime_manifest_errors_identify_the_source_file(self):
        defaults = "assembly/_defaults.py"
        release = "assembly/build_release.py"
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            plugin = root / "boxes/conductor/plugin.json"
            plugin.parent.mkdir(parents=True)
            shutil.copyfile(CONDUCTOR / "plugin.json", plugin)
            (root / "assembly").mkdir()
            for file in (defaults, release):
                shutil.copyfile(ROOT / file, root / file)
            self.assertEqual(check_plugin_manifests(root), [])
            for file in (defaults, release):
                for source, line in (("# valid first line\nbroken =\n", 2), (None, 1)):
                    with self.subTest(file=file, source=source):
                        path = root / file
                        if source is None:
                            path.unlink()
                        else:
                            path.write_text(source, encoding="utf-8")
                        errors = check_plugin_manifests(root)
                        shutil.copyfile(ROOT / file, path)
                        self.assertEqual([(error.file, error.line) for error in errors], [(file, line)], errors)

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
        budgets = json.loads((ROOT / "doc-budgets.json").read_text(encoding="utf-8"))
        self.assertEqual(
            {p.relative_to(ROOT).as_posix() for p in CONDUCTOR.rglob("*.md")},
            {path for path in budgets if path.startswith("boxes/conductor/")},
        )
        manifest = json.loads(self._read("plugin.json"))
        self.assertEqual(manifest["name"], "bbx-conductor")
        self.assertEqual(list(CONDUCTOR.rglob("*.py")), [])
        for name in (".gitkeep", "prompts/WORKER_AGENTS.md"):
            self.assertFalse((CONDUCTOR / name).exists())
        for name in (
            "prompts/CODEX.md", "rules/GEMINI.md", "rules/WORKFLOWS.md", "rules/REPO_HYGIENE.md",
            "agents/bbx-squad-lead.md", "agents/bbx-deputy-lead.md", "agents/bbx-relay.md", "agents/bbx-scout.md",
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

    def test_agent_isolation(self):
        for role in ("relay", "scout", "squad-lead", "deputy-lead"):
            with self.subTest(role=role):
                header = self._read(f"agents/bbx-{role}.md").split("\n---\n", 1)[0].splitlines()
                self.assertIn("excludeDefaultComponents: true", header)
                self.assertIn("mainAgent: " + ("true" if role == "relay" else "false"), header)
                self.assertIn("subagent: " + ("false" if role == "relay" else "true"), header)
                if role != "squad-lead":
                    self.assertIn("hidden: true", header)
                if role in ("relay", "scout"):
                    self.assertIn("mcpServers: [{name: none, disabled: true}]", header)
                else:
                    self.assertFalse(any(line.startswith("mcpServers:") for line in header))
                if role == "scout":
                    self.assertIn("model: flash", header)
                    self.assertIn("tools: [read_file, send_message]", header)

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
        inline_examples = []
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
                        self.assertIn("--slices", options)
                    if command == "submit" and "--slices" in options:
                        slices = loads_strict(options["--slices"])
                        if name == squad_path:
                            squad_examples.append(slices)
                        if any("edits" in item for item in slices):
                            inline_examples.append(slices)
                    if command == "delegate":
                        delegate_actions.add(options["--action"])
                    if command == "exec":
                        exec_modes.add((options["--sandbox"], options.get("--instructions", "").split("/")[-1]))
                        self.assertNotIn("--schema", options)
        self.assertEqual(len(examples), 18)
        self.assertEqual(delegate_actions, {"open", "shrink", "escalate", "takeover", "abort"})
        self.assertEqual(examples, set(BBX_SUBCOMMANDS))
        self.assertEqual(exec_modes, {("cow", ""), ("readonly", ""), ("readonly", "PLAN_AUDIT_PROMPT.md")})
        self.assertEqual(len(squad_examples), 1)
        self.assertGreaterEqual(len(squad_examples[0]), 2)
        self.assertLessEqual(len(squad_examples[0]), F3_MAX_PARALLEL_SLOTS)
        writes = set()
        for item in squad_examples[0]:
            refs = [parse_context_ref(ref) for ref in item["context_refs"]]
            self.assertTrue(any(ref.start_line is not None for ref in refs))
            paths = set(item["scope"]["allowed"])
            self.assertTrue(paths)
            self.assertTrue(writes.isdisjoint(paths))
            writes.update(paths)
        self.assertTrue(inline_examples)
        inline_ops = set()
        for slices in inline_examples:
            for item in slices:
                for edit in item.get("edits", ()):
                    self.assertIn(edit["path"], item["scope"]["allowed"])
                    self.assertIn(edit["op"], VALID_BATCH_EDIT_OPS)
                    if edit["op"] == "replace":
                        self.assertEqual(set(edit), {"op", "path", "new"})
                        self.assertTrue(edit["new"])
                        inline_ops.add("replace")
                    if edit["op"] == "edit" and "start_line" in edit:
                        self.assertEqual(set(edit), {"op", "path", "start_line", "end_line", "new"})
                        self.assertGreaterEqual(edit["start_line"], 1)
                        self.assertGreaterEqual(edit["end_line"], edit["start_line"])
                        inline_ops.add("line_edit")
            argv, payload = mcp_args_to_cli_argv("submit", {
                "repo": "/path/to/repo", "branch": "feat/example", "request_id": "example-inline",
                "verify_cmd": "make check", "slices": slices,
            })
            options, _ = parse_bbx_subcommand_args(argv[0], argv[1:])
            self.assertIsNone(payload)
            self.assertEqual(json.loads(options["--slices"]), slices)
        self.assertEqual(inline_ops, {"replace", "line_edit"})

    def test_workflow_mcp_entries_and_minimal_squad_examples_match_contract(self):
        workflows = self._read("rules/WORKFLOWS.md")
        rows = re.findall(r"^\| .*? \| `(bbx_\w+)` \| `bbx ([\w-]+)` \|$", workflows, re.M)
        self.assertCountEqual(rows, [(mcp_tool_name(name), name) for name in MCP_EXPOSED_SUBCOMMANDS])
        self.assertEqual(len(rows), 15)

        squad = self._read("agents/bbx-squad-lead.md")
        self.assertNotIn("```json", squad)
        for field in ("request_id", "allow", "read_pins", "verify_cmd", "lease_ids", "lease_id", "reason"):
            self.assertIn(f"`{field}`", squad)
        for guide in (squad, workflows):
            self.assertIn(f"`timeout_sec` 默认 {DEFAULT_WAIT_TIMEOUT_SEC:g} 秒", guide)
        self.assertIn(f"--timeout-sec {DEFAULT_WAIT_TIMEOUT_SEC:g}", workflows)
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
            "consult": {"repo": repo, "prompt_text": "Check the public API", "multi_agent": True},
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
                self.assertEqual(argv[0], command)
                options, positionals = parse_bbx_subcommand_args(command, argv[1:])
                self.assertIsNotNone(options)
                if command == "update-spec":
                    self.assertEqual(options["--patch"], "-")
                    self.assertEqual(json.loads(stdin), arguments["patch"])
                else:
                    self.assertIsNone(stdin)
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

        self.assertIn("一次合并交接", gemini)
        for guide in (gemini, squad):
            self.assertIn("同一完整测试标识", guide)
        for guide in (workflows, squad):
            self.assertIn("可共进退", guide)
            self.assertIn("需独立发票或首票即触发下游时逐片提交", guide)
            self.assertIn("审查范围由快照证据决定", guide)
        for anchor in ("非活动记录默认展示 6 小时", "凭 `bbx_status` 与未决清单核销",
                       "`focus` 仅传现场关注点，不改变比较基准"):
            self.assertIn(anchor, workflows)
        self.assertIn("`focus` 不触发全审", squad)

        self.assertIn(BRANCH_LOCK, squad)
        self.assertIn("最多做 1 次目录或接口签名核对", squad)
        self.assertIn("只按需用 `read_file` 读取 `~/.gemini/antigravity/mcp/bbx-runtime_bbx/<tool>.json` 中 "
                      "`bbx_submit`、`bbx_wait` 和 `bbx_review` 的 schema", squad)
        self.assertIn("薄接线最多 1 轮返工", squad)
        self.assertIn(REVIEW_SCHEMA, squad)
        self.assertRegex(squad, r"base_ref != refs/heads/main.*verified_sha == HEAD.*禁止调用 `bbx_review`")
        self.assertRegex(squad, r"base_ref == refs/heads/main.*合流后调用 `bbx_review`")
        self.assertRegex(squad, r"仅基准漂移[^。\n]*禁止补派 `bbx_submit`[^。\n]*修复轮次维持原值")
        self.assertRegex(squad, rf"最多补派 {budget.window_rounds} 轮 `bbx_submit`[^。\n]*`bbx_wait`[^。\n]*复审")
        self.assertRegex(squad, r"正常交卷要求 `PASS`[^。\n]*`reviewed_sha == verified_sha == HEAD`")

        for anchor in ("trigger: model_decision", "批次 `protect`、快照 `protect` 与每片的 `scope.protected` 自动取并集",
                       "中途禁止 `merge-main`", "已用轮次继续计入", "覆盖未审子支"):
            self.assertIn(anchor, workflows)
        self.assertRegex(workflows, r"`--out`[^。\n]*禁止写入 `child_wt`")
        self.assertNotRegex(workflows + squad, r"trunk_final|incremental|gate_only_skip|git merge-tree")
        self.assertNotRegex(workflows, r"\d+\s*(?:轮|个窗口)")
        self.assertIn("`git merge --no-edit <base>`", squad)
        self.assertIn("`bbx_status` 不传 `run_id` 时返回活跃分支快照审查状态", workflows)

        deputy = self._read("agents/bbx-deputy-lead.md")
        self.assertIn("勿硬压入平铺切片", gemini)
        self.assertIn("勿硬压入平铺波次", codex)
        self.assertIn("同步读取 `bbx_delegate` 与 `bbx_merge_branch` 的 schema", squad)
        self.assertIn("保留终验前 `shrink` 可退租性", squad)
        self.assertIn("严禁在宿主 Shell 裸跑", deputy)

        for anchor in ("--sandbox readonly", "PLAN_AUDIT_PROMPT.md", "本次审阅焦点", "锁定不调整范围"):
            self.assertIn(anchor, skill)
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
        self.assertRegex(dispatch, r"独立快叶.*1 个实现模块.*对应聚焦单测.*1 片.*单分支.*slices\[\].*写入范围.*不相交")
        for guide in (dispatch, workflows, self._read("agents/bbx-deputy-lead.md")):
            self.assertRegex(guide, r"同域[^。\n]*互斥[^。\n]*同批 `slices\[\]` 并行")
            self.assertRegex(guide, r"高碰撞注册表[^。\n]*分片输入[^。\n]*禁止[^。\n]*共写")
        for guide in (dispatch, workflows):
            self.assertRegex(guide, r"高碰撞注册表[^。\n]*`make gen`[^。\n]*薄接线汇总")
            self.assertIn("每个 `ScopeLease` 只绑定一个线程会话", guide)
        self.assertRegex(workflows, r"`absorb_group`[^。\n]*`verify_many`[^。\n]*单次 CAS 发布")
        self.assertRegex(dispatch, r"intent.*冻结接缝清单.*禁贴对话流水")
        self.assertRegex(dispatch, r"并行单片 `verify_cmd` 只挂本片聚焦单测，扫全仓跨模块一致性的围栏测试留到合流后或收敛波")
        self.assertRegex(dispatch, r"LPT[^\n]*`slices\[0\]`")
        self.assertRegex(dispatch, r"Reduce 整合[^\n]*`conflicted_slices`[^\n]*`flash`[^\n]*`inherit`[^\n]*`protect`")
        self.assertRegex(squad, r"`prior_review` 中跨盒或跨栈的 P1 默认按盒或栈并行拆片修复")
        self.assertNotRegex(gemini + workflows, r"\bLPT\b|slices\[0\]|Reduce 整合")
        self.assertNotRegex(workflows, r"\bAmdahl\b|\bMin-Cut\b|分支选 `(?:inherit|flash)`")
        self.assertIn("(GEMINI.md#动码与交付)", workflows)
        self.assertRegex(dispatch, rf"(?m)^```text\n{re.escape(RUNTIME)} submit [^\n]+ --slices '\[.*\]'\n```$")

    def test_worker_guides_distinguish_inline_edits_from_context_requests(self):
        workflows = self._read("rules/WORKFLOWS.md")
        squad = self._read("agents/bbx-squad-lead.md")
        for guide in (workflows, squad, self._read("rules/GEMINI.md"), self._read("prompts/CODEX.md"),
                      self._read("agents/bbx-deputy-lead.md")):
            for field in ("worker:readonly", "need_context", "edits"):
                self.assertIn(field, guide)
            self.assertNotRegex(guide, r"\bjj\b|worker:worktree|工兵自动加载")
        for guide in (workflows, squad):
            for field in ("path:start-end", "dynamic_read_pins", "API_PIN_DRIFT", "REBASE_NON_TEXT_CONFLICT",
                          "local_verify", "join_verify"):
                self.assertIn(field, guide)
        for field in (*VALID_BATCH_EDIT_OPS, "reads", "start_line", "end_line"):
            self.assertIn(f"`{field}`", workflows)
        for guide in (workflows, squad, self._read("agents/bbx-deputy-lead.md")):
            self.assertRegex(guide, r"缺失路径用 `create`[^。\n]*既有 0 字节空文件[^。\n]*用 `replace`")
            self.assertNotRegex(guide, r"0 字节空文件[^。\n]*(?:child_wt|薄接线|勿派)")
            self.assertIn("唯一非空 `old`", guide)
            self.assertIn("1-based 闭区间 `start_line..end_line`", guide)
            self.assertIn("二选一", guide)
        self.assertIn('`new=""` 连行尾删除', workflows)
        self.assertIn("沿用原末行终止符", workflows)

    def test_dispatch_guides_share_batch_and_waiter_limits_only(self):
        pool = get_pool_policy()
        for path in ("rules/GEMINI.md", "agents/bbx-squad-lead.md", "rules/WORKFLOWS.md", "prompts/CODEX.md"):
            with self.subTest(path=path):
                guide = self._read(path)
                self.assertIn(f"单批至多 {F3_MAX_PARALLEL_SLOTS} 片并行", guide)
                self.assertNotIn("写工兵", guide)
                if path == "rules/WORKFLOWS.md":
                    self.assertIn(f"所有分支与委派共用热池，工兵槽软上限为 {pool.max_active_worker_turns}，"
                                  f"总回合槽位为 {pool.max_active_turns}。", guide)
                else:
                    self.assertNotRegex(guide, r"工兵槽软上限|总回合槽位")
                self.assertRegex(guide, r"每条目标分支只设一名 (?:`bbx_wait`|bbx wait) 吸纳者")

    def test_scout_reads_only_caller_listed_absolute_paths(self):
        scout = self._read("agents/bbx-scout.md").split("---", 2)[2]
        self.assertIn("`read_file` 仅读取调用方明确列出的绝对路径。", scout)
        self.assertIn("对未列出的引用只报告、不读取", scout)
        self.assertNotIn("或已读文件内经绝对基路径拼接确认的路径", scout)

    def test_branch_review_schema_is_strict(self):
        schema = loads_strict(self._read(f"prompts/{REVIEW_SCHEMA}"))
        review_fields = {"verdict": "string", "intent_aligned": "boolean", "problem_summary": "string",
                         "issues": "array", "assumptions": "array", "open_items": "array"}
        fields = schema["properties"]
        issue = fields["issues"]["items"]
        issue_fields = dict.fromkeys(("severity", "title", "location", "fix"), "string")
        for obj, expected in ((schema, review_fields), (issue, issue_fields)):
            self.assertEqual(obj["type"], "object")
            self.assertIs(obj["additionalProperties"], False)
            self.assertCountEqual(obj["required"], expected)
            properties = obj["properties"]
            self.assertEqual({key: field["type"] for key, field in properties.items()}, expected)
            self.assertTrue(all(field["description"] for field in properties.values()))
        self.assertEqual(fields["verdict"]["enum"], ["PASS", "ISSUES_FOUND"])
        for name in ("assumptions", "open_items"):
            self.assertEqual(fields[name]["items"], {"type": "string"})
        self.assertEqual(issue["properties"]["severity"]["enum"], ["P0", "P1"])

    def test_branch_review_prompt_uses_pinned_evidence_and_blocking_issues(self):
        review = self._read("prompts/CODE_REVIEW_PROMPT.md")
        self.assertRegex(review, r"`<base_ref> == base_sha`[^\n]*`HEAD == head_sha`[^\n]*"
                                 r"`refs/heads/main`[^\n]*`main_base_sha`[^\n]*`gate`")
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
        for anchor in ("`plan`", "`prior_review`", "严禁新编对抗性探针", "`P2` 和 `open_items` 不阻断 `PASS`",
                       "`intent_aligned` 独立判定", f"自动绑定 [{REVIEW_SCHEMA}]({REVIEW_SCHEMA})"):
            self.assertIn(anchor, review)
        self.assertRegex(review, r"`plan`[^\n]*只读打开该一手计划原件[^\n]*锁定目标、功能边界和设计取舍")
        self.assertRegex(review, r"`prior_review`[^\n]*直接只读打开该一手报告[^\n]*上轮 `P0/P1` 阻断项已闭环")
        self.assertRegex(review, r"`multi_agent`[^\n]*最多 3 个盒内子代理（深度 1 层）[^\n]*根审查者")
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
