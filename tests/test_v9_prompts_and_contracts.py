import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = ROOT / "plugin"
sys.path[:0] = [str(PLUGIN), str(PLUGIN / "runtime")]

import bbx_pool_turn
from guards import defaults


PROMPTS = {
    "charter": "plugin/rules/GEMINI.md",
    "workflows": "plugin/rules/WORKFLOWS.md",
    "repo_hygiene": "plugin/rules/REPO_HYGIENE.md",
    "lead": "plugin/agents/bbx-squad-lead.md",
    "worker": "plugin/runtime/prompts/WORKER_AGENTS.md",
    "plan": "plugin/skills/bbx-plan-max/SKILL.md",
    "reviewer": "plugin/runtime/prompts/REVIEWER_PROMPT.md",
    "code_review": "plugin/runtime/prompts/CODE_REVIEW_PROMPT.md",
}


def command_examples(markdown):
    return "\n".join(re.findall(
        r"^[ \t]*```(?:bash|sh|text)[ \t]*\n(.*?)^[ \t]*```[ \t]*$",
        markdown, re.MULTILINE | re.DOTALL,
    ))


class V9PromptContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = {
            name: (ROOT / path).read_text(encoding="utf-8")
            for name, path in PROMPTS.items()
        }

    def section(self, name, heading):
        match = re.search(
            rf"^## {re.escape(heading)}[^\n]*\n(.*?)(?=^## |\Z)",
            self.docs[name], re.MULTILINE | re.DOTALL,
        )
        self.assertIsNotNone(match, f"Missing section {heading!r} in {PROMPTS[name]}")
        return match.group(1)

    def test_prompt_source_titles_use_v9(self):
        for name, doc in self.docs.items():
            with self.subTest(prompt=PROMPTS[name]):
                title = next((line for line in doc.splitlines() if line.startswith("# ")), "")
                self.assertRegex(title, r"\bV9\.0\b")
                self.assertNotRegex(title, r"\bV(?:7\.2|8\.0)\b")

    def test_prompts_and_skills_drop_legacy_terms(self):
        legacy = (
            "worktree.sh", "codex-bridge.sh", "直通档", "探路档",
            "dispatch.json", "scope.json", "pending-approval.json", "exit 73", "exit 75", "exit 79",
            "bbx.dispatch.v1", "bbx.receipt.v1", "stage-agile", "land-agile",
        )
        docs = {PROMPTS[name]: doc for name, doc in self.docs.items()}
        for path in sorted((PLUGIN / "skills").glob("*/SKILL.md")):
            docs[str(path.relative_to(ROOT))] = path.read_text(encoding="utf-8")
        for extra in ("docs/architecture.md", "ARCHITECTURE.md", "README.md"):
            if (ROOT / extra).is_file():
                docs[extra] = (ROOT / extra).read_text(encoding="utf-8")
        docs.update({command["cmd"]: command["desc"] for command in defaults.SLASH_COMMANDS})

        for source, doc in docs.items():
            with self.subTest(source=source):
                self.assertEqual([token for token in legacy if token in doc], [])
                self.assertNotRegex(doc, r"(?i)`scan`|/bbx-panel\s+scan\b|巡检异常日志|\bscan\b")

    def test_loaded_prompt_titles_use_v9(self):
        for role, readonly, prompt in (
            ("plan-audit", True, "reviewer"),
            ("reviewer", False, "code_review"),
            ("sol", False, "worker"),
            ("astra", False, "worker"),
        ):
            with self.subTest(role=role, readonly=readonly):
                title = bbx_pool_turn.instructions(readonly=readonly, role=role).partition("\n")[0]
                self.assertRegex(title, r"\bV9\.0\b")
                self.assertNotRegex(title, r"\bV(?:7\.2|8\.0)\b")
                self.assertEqual(title, self.docs[prompt].partition("\n")[0])

    def test_workflows_publish_frozen_cli_command_templates(self):
        for section, commands in (
            ("2. ", (
                "child-create <repo> feat/<slug>",
                'batch-init <repo> --branch feat/<slug> --goal "<goal>" --slices-file <slices_file>',
                "run <repo> <run_id> <slice_id> --auto-stage",
            )),
            ("3. ", ("status <repo> <run_id>", "probe --backend codex --stats")),
            ("4. ", (
                "land-batch <repo> <run_id> --cleanup",
                "merge-main <repo> feat/<slug> <verified_sha> --cleanup",
            )),
            ("5. ", ("review <repo> --mode reviewer --prompt <review_prompt> --out <review_out>",)),
        ):
            with self.subTest(section=section):
                examples = command_examples(self.section("workflows", section))
                positions = []
                for command in commands:
                    template = f"bbx.py {command}"
                    self.assertIn(template, examples)
                    positions.append(examples.index(template))
                self.assertEqual(positions, sorted(positions), "CLI examples must follow execution order")

    def test_plan_publishes_read_only_review_command_template(self):
        self.assertIn(
            "bbx.py review <repo> --mode plan-audit --prompt <plan> --out <out> --effort <level>",
            command_examples(self.docs["plan"]),
        )

    def test_optimistic_dispatch_requires_one_batch_approval_and_real_verification(self):
        dispatch = self.section("workflows", "2. ")
        for token in ("`scope.allowed`", "`scope.protected`", "`context_refs`", "`allow`", "`staged_oid`"):
            self.assertIn(token, dispatch)
        self.assertRegex(
            dispatch,
            r"`verify_cmd`[^\n]+一次\s*`ask`[^\n]+用户[^\n]*批准[^\n]+`batch-init`[^\n]+冻结",
        )
        self.assertRegex(
            dispatch, r"`git_fence`[^\n]+`sandbox-exec`[^\n]+冻结的\s*`verify_cmd`[^\n]+`staged_oid`",
        )
        recovery = self.section("workflows", "3. ")
        self.assertRegex(recovery, r"`SPEC_INCOMPLETE`[^\n]+`bbx-squad-lead`")
        self.assertRegex(recovery, r"人工\s*`ask`[^\n]+确认")
        self.assertIn(
            "bbx.py update-spec <repo> <run_id> <slice_id> --patch", command_examples(recovery),
        )
        landing = self.section("workflows", "4. ")
        self.assertRegex(landing, r"`staged_oid`[^\n]+禁止提前合流[^\n]+`land-batch`")
        self.assertRegex(
            landing, r"用户确认\s*`verified_sha`[^\n]+获批后[^\n]+快进[\s\S]*?bbx\.py merge-main",
        )

    def test_entrypoints_reference_runbook_and_require_batch_and_merge_approval(self):
        for name, heading in (("charter", "3. "), ("plan", "核验后派工")):
            with self.subTest(prompt=PROMPTS[name]):
                delivery = self.section(name, heading)
                self.assertIn("`WORKFLOWS.md`", delivery)
                self.assertRegex(
                    delivery,
                    r"(?m)^(?=[^\n]*`verify_cmd`)(?=[^\n]*一次\s*`ask`)"
                    r"[^\n]*用户[^\n]*(?:批准|确认|同意)[^\n]*`bbx\.py batch-init`[^\n]*(?:冻结|锁定)",
                )
                self.assertRegex(
                    delivery,
                    r"用户\s*(?:明确\s*)?(?:确认|批准|同意)\s*`verified_sha`[^\n]*"
                    r"(?:获批|确认|同意)后[^\n]*`bbx\.py merge-main`",
                )

    def test_batch_acceptance_is_proportionate_to_the_changes(self):
        landing = self.section("workflows", "4. ")
        for token in (
            "影响面决定验收范围，仓库门禁决定执行方式",
            "在最终子分支 HEAD 验收，同时符合多档判据时选覆盖范围最大的一档",
            "高风险批次加一次整批 `bbx.py review`",
            "整批基线通过验收后，审查修正或后续局部补丁只重跑本次修补的增量 diff 所影响的测试",
        ):
            self.assertIn(token, landing)
        self.assertNotRegex(
            landing,
            r"(?:顶层公共守卫|多切片合流)(?:时)?[，、 ]*(?:均|一律|都|必须|须|要|需|应)*"
            r"(?:跑|运行|执行|做)?全仓",
        )
        self.assertRegex(
            landing,
            r"`git rebase main`[^\n]+与主干新提交的重叠影响[^\n]+在最终 HEAD 重跑相称验收"
            r"[^\n]+核对主干漂移[^\n]+总结[^\n]+请用户确认新的\s*`verified_sha`",
        )
        tiers = (
            ("第一档（局部 / 增量验收）", (
                "局部改动", "未触及跨子域契约", "单切片或多切片合流",
                "仓库自带的增量门禁或变更相关测试", "类型检查、构建和适用的 E2E",
                "单切片且合流后 HEAD 未再改动", "沿用宿主刚通过且仍适用的切片验测结果",
            )),
            ("第二档（受影响子域验收）", (
                "业务域内共享契约", "模块间接口", "跨模块调用",
                "公共目录或守卫模块的改动，能界定实际调用方和受影响测试时归本档",
                "仅运行受影响子域与上游调用方的相关单测、类型检查、门禁、构建和适用的 E2E",
            )),
            ("第三档（全仓验收）", (
                "全局依赖或锁文件", "构建或工具链配置", "测试框架配置", "核心运行时基础设施",
                "影响面无法按模块或调用方收敛", "运行全仓单测、门禁、构建和适用的 E2E",
                "即使仓库提供增量门禁，也须升级到全仓覆盖",
            )),
        )
        for title, tokens in tiers:
            with self.subTest(tier=title):
                rule = next((line for line in landing.splitlines() if title in line), "")
                for token in tokens:
                    self.assertIn(token, rule)

    def test_code_review_verification_follows_the_reviewed_diff(self):
        review = self.docs["code_review"]
        rule = next((line for line in review.splitlines() if line.startswith("1. **实证优先**")), "")
        for token in (
            "默认仅运行与待审差异直接相关的测试、CLI 或构建检查",
            "在 `.task-tmp/` 编写并运行与待审差异直接相关的最小复现探针",
            "仅当待审差异触及全局依赖、构建或工具链配置、发布脚本，或影响面无法按模块或调用方收敛时，"
            "才可扩大到全仓测试套件或完整自检脚本",
        ):
            self.assertIn(token, rule)

    def test_planning_stays_read_only_until_explicit_release(self):
        planning = self.section("workflows", "1. ")
        gate = next((paragraph for paragraph in planning.split("\n\n") if "`Proceed`" in paragraph), "")
        for token in (
            "`/grill-me`", "`/plan`", "`/bbx-plan-max`", "只读规划态",
            "RequestFeedback: true", "等待用户明确放行", "明确下达开工指令",
            "回答完提问", "认可设计方向", "建子工作区", "改代码", "派工",
        ):
            self.assertIn(token, gate)
        for token in ("`/learn`", "LEARNINGS.md", "TODO.md", "IDEAS.md", ".git/info/exclude", "AGENTS.md"):
            self.assertIn(token, planning)
        self.assertIn("`GEMINI.md`", planning)

        for name, heading in (("charter", "2. "), ("plan", "核验后派工")):
            with self.subTest(prompt=PROMPTS[name]):
                entrypoint = self.section(name, heading)
                self.assertIn("RequestFeedback: true", entrypoint)
                self.assertRegex(entrypoint, r"(?:等|待)[^\n]*用户[^\n]*放行[^\n]*`Proceed`")

    def test_reviews_and_autopilot_use_the_v9_contracts(self):
        for section, tokens in (
            ("1. ", (
                "/bbx-auto", "首尾双锚点", "verified_sha", "bbx.py atlas",
                "立方案或拆片前", "跨盒复用提问不挂 `(Recommended)`", "严禁自动强推可执行复用",
            )),
            ("5. ", (
                "`plan-audit`", "只读计划核验", "`reviewer`", "一次性隔离副本", "盒内子代理",
                "--model <astra|sol|model>", "Issue 卡片", "Horizon Tradeoffs",
            )),
            ("6. ", ("/bbx-map", "docs/architecture.md", "--diagnose", "--refresh")),
        ):
            with self.subTest(section=section):
                for token in tokens:
                    self.assertIn(token, self.section("workflows", section))
        self.assertIn("`WORKFLOWS.md`", self.section("charter", "4. "))
        self.assertIn("`guards/defaults.py`", self.section("charter", "2. "))
        self.assertIn("`GEMINI.md`", self.section("plan", "核验后派工"))

    def test_plan_audit_preserves_locked_goals_focus_and_clean_plan(self):
        reviewer = self.docs["reviewer"]
        for token in (
            "尊重计划开头已声明的锁定目标、功能边界与取舍",
            "退化为仅修补现状",
            "本次审阅焦点",
            "锁定不调整范围",
            "完整计划仅作只读背景上下文",
            "不得借本栏推翻或缩水原定目标与锁定决策",
            "更轻替代方向或范围取舍建议",
        ):
            self.assertIn(token, reviewer)

        scenarios = self.section("plan", "两种核验场景")
        for token in (
            "场景 A · 全案核验",
            "场景 B · 定向焦点核验",
            "本次审阅焦点",
            "锁定不调整范围",
            "完整计划作为只读背景上下文",
            "仅按焦点所涉复杂度定档",
        ):
            self.assertIn(token, scenarios)

        synthesis = self.section("plan", "核验结果吸收与干净定稿")
        for token in (
            "仅自动吸收符合本次核验范围的工程可行性硬伤",
            "升格为待拍板项交用户决定",
            "严禁静默缩水计划或丢弃原方案模块",
            "聊天正文",
            "补丁清单",
            "暂不落盘半成品补丁版计划",
            "一次性把「原方案 + 工程硬伤修补 + 获采纳项」合并重整为干净终稿",
        ):
            self.assertIn(token, synthesis)

        for name, heading in (("charter", "4. "), ("workflows", "5. ")):
            with self.subTest(prompt=PROMPTS[name]):
                section = self.section(name, heading)
                for token in (
                    "显式置顶",
                    "仅自动吸收",
                    "升格交用户拍板",
                    "聊天正文",
                    "一次性",
                    "干净终稿" if name == "workflows" else "干净完整终稿",
                ):
                    self.assertIn(token, section)

    def test_workspace_and_runtime_defaults_are_exposed(self):
        self.assertIs(defaults.resolve_entry_autopilot({}), defaults.DEFAULT_WORKSPACE_AUTOPILOT)
        self.assertIs(defaults.resolve_entry_paused({}), defaults.DEFAULT_WORKSPACE_PAUSED)
        self.assertFalse(defaults.resolve_entry_autopilot({}, has_workspace=False))
        self.assertEqual(defaults.AUTOPILOT_CONFIRM_SUBCMDS, frozenset({"merge-main"}))
        self.assertEqual(defaults.AUTOPILOT_CONFIRM_SCRIPTS, frozenset({"publish-plugin-release.sh"}))
        self.assertEqual(defaults.AUTOPILOT_CONFIRM_GIT_SUBCMDS, frozenset({"push"}))
        self.assertEqual(defaults.ROLE_DEFAULTS["sol"][0], defaults.DEFAULT_SOL_MODEL)
        for role in ("astra", "reviewer", "plan-audit"):
            self.assertEqual(defaults.ROLE_DEFAULTS[role][0], defaults.DEFAULT_ASTRA_MODEL)
        for limit in (defaults.ATLAS_MAX_NODES, defaults.ATLAS_DISPLAY_TEXT_LIMIT,
                      defaults.ATLAS_RAW_CELL_LIMIT, defaults.ATLAS_SIGNATURE_PREVIEW_LIMIT):
            self.assertGreater(limit, 0)

    def test_bbx_auto_description_uses_the_workspace_autopilot_default(self):
        self.assertEqual(defaults.SLASH_COMMANDS, defaults.default_slash_commands())
        with patch.object(defaults, "DEFAULT_WORKSPACE_AUTOPILOT", False):
            description = next(command["desc"] for command in defaults.default_slash_commands()
                               if command["cmd"] == "/bbx-auto")
        self.assertIn("默认 off，支持 /bbx-auto on 开启", description)
        self.assertNotIn("默认 on", description)

    def test_new_slash_skills_are_registered_and_use_the_public_cli(self):
        manifest = json.loads((ROOT / "plugin/plugin.json").read_text(encoding="utf-8"))
        skills = {}
        for name in ("bbx-auto", "bbx-map"):
            with self.subTest(skill=name):
                self.assertTrue(any(prompt.split()[0] == f"/{name}" for prompt in manifest["suggestedPrompts"]))
                skill = (ROOT / "plugin/skills" / name / "SKILL.md").read_text(encoding="utf-8")
                self.assertRegex(skill, rf"\A---\nname: {name}\ndescription: >-\n(?:  [^\n]+\n)+---\n")
                skills[name] = skill

        auto = skills["bbx-auto"]
        self.assertIn('bbx.py autopilot "<workspace>" --state <toggle|on|off|status>', command_examples(auto))
        self.assertRegex(auto, r"`merge-main`[^\n]*用户[^\n]*(?:确认|批准)\s*`verified_sha`")
        self.assertRegex(auto, r"(?:等|待)用户[^\n]*`Proceed`")
        self.assertIn("`/bbx-panel`", auto)

        bbx_map = skills["bbx-map"]
        diagnose = 'bbx.py atlas "<workspace>" --diagnose'
        refresh = 'bbx.py atlas "<workspace>" --refresh'
        steps = re.split(r"(?m)^\d+\. ", bbx_map)[1:]
        self.assertGreaterEqual(len(steps), 4)
        diagnose_step, approval_step, refresh_step, display_step = steps[:4]
        self.assertIn(diagnose, command_examples(diagnose_step))
        self.assertIn("兼容旧版诊断输出", diagnose_step)
        self.assertRegex(
            approval_step, r"`\(Recommended\)`[^\n]*(?:等|待)用户[^\n]*(?:确认|批准)[^\n]*`docs/architecture\.md`",
        )
        self.assertIn("删除已迁移的旧根 `ARCHITECTURE.md`", approval_step)
        examples = command_examples(refresh_step)
        self.assertIn(refresh, examples)
        self.assertIn("bbx_ctl.py render-ui", examples)
        self.assertLess(examples.index(refresh), examples.index("bbx_ctl.py render-ui"))
        self.assertIn("<agent-embed", display_step)

        panel = (ROOT / "plugin/skills/bbx-panel/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Autopilot", panel)
        self.assertIn("/bbx-auto", panel)

    def test_implicit_skills_use_frontmatter_without_slash_registration(self):
        manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
        slash_commands = {command["cmd"] for command in defaults.SLASH_COMMANDS}
        for name in ("bbx-doc-standard", "bbx-find-simplifications"):
            with self.subTest(skill=name):
                skill = (PLUGIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
                self.assertRegex(skill, rf"\A---\nname: {name}\ndescription: >-\n(?:  [^\n]+\n)+---\n")
                self.assertNotIn(f"/{name}", skill)
                self.assertNotIn(f"/{name}", slash_commands)
                for prompt in manifest["suggestedPrompts"]:
                    self.assertNotIn(name, prompt)

    def test_direct_edits_stay_in_workspace_and_reserve_child_wt_for_codex_squads(self):
        intro = self.docs["workflows"].partition("\n## 1. ")[0]
        for token in ("原地直改", "不建子工作区", "不自动提交", "不挂 `(Recommended)`", "零切片子工作区"):
            self.assertIn(token, intro)
        self.assertNotIn("至多两个文件", intro)
        self.assertNotIn("所有直接改动在独立子工作区完成", intro)
        planning = self.section("workflows", "1. ")
        self.assertRegex(planning, r"不挂\s*`\(Recommended\)`[^\n]+批准按当前方案启动 Codex 编队")
        self.assertIn("自动创建或复用子工作区并冻结基线", self.section("workflows", "2. "))
        self.assertRegex(
            self.section("workflows", "4. "),
            r"`DIRTY_OR_MOVED_WORKTREE`[^\n]+保留现场[^\n]+重试同一\s*`verified_sha`",
        )
        self.assertIn("当前工作区原地同步精简的 `docs/architecture.md`", self.section("workflows", "6. "))

    def test_lead_recovers_from_status_and_reports_staged_truth(self):
        lead = self.docs["lead"]
        for token in (
            "bbx.py status <repo> <run_id>", "bbx.py status <repo> <run_id> <slice_id>",
            "必须单条直接执行", "查源码用 `read_file`", "SPEC_INCOMPLETE",
            "bbx.py update-spec <repo> <run_id> <slice_id> --patch",
            "bbx.py run <repo> <run_id> <slice_id> --continue",
            "bbx.py run <repo> <run_id> <slice_id> --findings",
            '[{"code":"VERIFY_FAILED"',
            "bbx.py recast <repo> <run_id> <slice_id>", "--tier astra",
            "bbx.py stage <repo> <run_id> <slice_id> --cleanup",
            "{status, summary, assumptions}", "`board`", "`staged_oid`",
        ):
            with self.subTest(token=token):
                self.assertIn(token, lead)

    def test_worker_reads_explicit_context_without_expanding_write_scope(self):
        worker = self.docs["worker"]
        boundary = next((line for line in worker.splitlines() if "仅约束业务写入" in line), "")
        for token in ("scope.allowed", "scope.protected", "显式列入 `context_refs`", "仓内", "只读"):
            self.assertIn(token, boundary)
        self.assertIn("保护契约优先", boundary)

    def test_worker_verification_is_bounded_by_the_frozen_command(self):
        verification = self.docs["worker"].split("## 切片与验证\n", 1)[1].split("\n## ", 1)[0]
        self.assertRegex(verification, r"冻结的 `verify_cmd`[^\n]+验证上限[^\n]+Seatbelt 沙箱中复验")
        self.assertRegex(
            verification, r"`AGENTS.md` 仅作领域与代码规范参考[^\n]+全仓门禁、全量构建和 E2E 由主控在合流阶段负责",
        )
        self.assertRegex(verification, r"按需自检[^\n]+最小回归测试")
        self.assertRegex(verification, r"沙箱限制[^\n]+立即停止[^\n]+轮询")
        self.assertRegex(verification, r"可选自检受阻[^\n]+`assumptions`[^\n]+继续切片交付")
        self.assertRegex(
            verification, r"冻结的 `verify_cmd` 受阻[^\n]+立即中止[^\n]+`state`[^\n]+`blocked`"
            r"[^\n]+`summary`[^\n]+命令、报错与所需的上游调整",
        )

    def test_worker_uses_three_field_receipt_and_automatic_trailers(self):
        worker = self.docs["worker"]
        example = re.search(r"```json\s*(.*?)\s*```", worker, re.DOTALL)
        self.assertIsNotNone(example)
        receipt = json.loads(example.group(1))
        self.assertEqual(set(receipt), {"state", "summary", "assumptions"})
        self.assertIn(receipt["state"], {"completed", "blocked", "failed"})
        self.assertIsInstance(receipt["summary"], str)
        self.assertIsInstance(receipt["assumptions"], list)
        self.assertTrue(all(isinstance(item, str) for item in receipt["assumptions"]))
        self.assertRegex(worker, r"`completed`[^\n]+`blocked`[^\n]+`failed`")
        for token in ("commit-msg", "BBX-Run", "BBX-Slice", "BBX-Round", "自动", "未提交"):
            self.assertIn(token, worker)
        for legacy in ("reason_code", "regression_tests", "BBX-Mode", "BBX-Module", "BBX-Role"):
            self.assertNotIn(legacy, worker)


if __name__ == "__main__":
    unittest.main()
