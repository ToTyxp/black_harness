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


class V9PromptContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = {
            name: (ROOT / path).read_text(encoding="utf-8")
            for name, path in PROMPTS.items()
        }

    def test_prompts_drop_legacy_entry_points_and_envelopes(self):
        legacy = (
            "worktree.sh", "codex-bridge.sh", "直通档", "探路档",
            "dispatch.json", "scope.json", "pending-approval.json", "exit 73", "exit 75", "exit 79",
            "bbx.dispatch.v1", "bbx.receipt.v1", "stage-agile", "land-agile",
        )
        for name, doc in self.docs.items():
            with self.subTest(prompt=PROMPTS[name]):
                title = next((line for line in doc.splitlines() if line.startswith("# ")), "")
                self.assertRegex(title, r"\bV9\.0\b")
                self.assertNotRegex(title, r"\bV(?:7\.2|8\.0)\b")
                self.assertEqual([token for token in legacy if token in doc], [])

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
        for command in (
            "child-create <repo> feat/<slug>",
            'batch-init <repo> --branch feat/<slug> --goal "<goal>" --slices-file <slices_file>',
            "run <repo> <run_id> <slice_id> --auto-stage",
            "land-batch <repo> <run_id> --cleanup",
            "merge-main <repo> feat/<slug> <verified_sha> --cleanup",
            "review <repo> --mode reviewer --prompt <review_prompt> --out <review_out>",
            "probe --backend codex --stats",
            "status <repo> <run_id>",
        ):
            with self.subTest(command=command):
                self.assertIn(f"bbx.py {command}", self.docs["workflows"])
        self.assertIn(
            "bbx.py review <repo> --mode plan-audit --prompt <plan> --out <out> --effort <level>",
            self.docs["plan"],
        )

    def test_optimistic_dispatch_requires_one_batch_approval_and_real_verification(self):
        steps = (
            "child-create", "batch-init", "--auto-stage", "SPEC_INCOMPLETE", "land-batch", "merge-main",
        )
        controls = ("一次 `ask`", "verify_cmd", "`allow`", "git_fence", "sandbox-exec", "bbx-squad-lead", "verified_sha")
        for name in ("charter", "workflows", "plan"):
            doc = self.docs[name]
            with self.subTest(prompt=PROMPTS[name]):
                for token in (*steps, *controls):
                    self.assertTrue(token in doc, f"Missing OCC contract term {token!r}")
                positions = [doc.index(step) for step in steps]
                self.assertEqual(positions, sorted(positions), "OCC steps must appear in execution order")
                self.assertLess(doc.index("git_fence"), doc.index("sandbox-exec"))

    def test_batch_acceptance_is_proportionate_to_the_changes(self):
        principle = "影响面决定验收范围，仓库门禁决定执行方式"
        full_repo_triggers = (
            "改动全局依赖或锁文件、构建或工具链配置、测试框架配置、核心运行时基础设施，"
            "或影响面无法按模块或调用方收敛"
        )
        for name in ("charter", "workflows"):
            doc = self.docs[name]
            with self.subTest(prompt=PROMPTS[name]):
                self.assertIn("按变更面做相称验收", doc)
                self.assertIn(principle, doc)
                self.assertIn("高风险批次加一次整批 `bbx.py review`", doc)
                self.assertIn(
                    "整批基线通过验收后，审查修正或后续局部补丁只重跑本次修补的增量 diff 所影响的测试",
                    doc,
                )
                self.assertNotRegex(
                    doc,
                    r"(?:顶层公共守卫|多切片合流)(?:时)?[，、 ]*(?:均|一律|都|必须|须|要|需|应)*"
                    r"(?:跑|运行|执行|做)?全仓",
                )
                after_merge = doc.partition("bbx.py merge-main")[2]
                self.assertRegex(
                    after_merge,
                    r"`git rebase main`[^\n]+解决冲突后按更新后的变更面[^\n]*在最终 HEAD 重跑相称验收"
                    r"[^\n]+核对主干漂移[^\n]+总结[^\n]+请用户确认新的 `verified_sha`",
                )

        workflows = self.docs["workflows"]
        self.assertIn("在最终子分支 HEAD 验收，同时符合多档判据时选覆盖范围最大的一档", workflows)
        self.assertRegex(workflows, r"`git rebase main`[^\n]+与主干新提交的重叠影响[^\n]+重跑相称验收")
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
                f"仅在{full_repo_triggers}时，运行全仓单测、门禁、构建和适用的 E2E",
                "即使仓库提供增量门禁，也须升级到全仓覆盖",
            )),
        )
        for title, tokens in tiers:
            with self.subTest(tier=title):
                rule = next((line for line in workflows.splitlines() if title in line), "")
                for token in tokens:
                    self.assertIn(token, rule)

        charter = self.docs["charter"]
        self.assertIn(f"{principle}，完整判据见 `WORKFLOWS.md`", charter)
        self.assertIn("局部改动走增量验收", charter)
        self.assertIn(
            "共享契约、公共目录、守卫模块或跨模块改动，能界定实际调用方和受影响测试时，"
            "验收受影响子域与上游调用方",
            charter,
        )
        self.assertIn(f"仅在{full_repo_triggers}时跑全仓", charter)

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

    def test_plan_delegates_batch_acceptance_to_workflows(self):
        plan = self.docs["plan"]
        step = next((line for line in plan.splitlines() if line.startswith("3. 全批")), "")
        for token in ("`bbx.py land-batch`", "`WORKFLOWS.md`", "变更面做相称验收", "核对主干漂移"):
            self.assertIn(token, step)

    def test_planning_stays_read_only_until_explicit_release(self):
        for name in ("charter", "workflows", "plan"):
            doc = self.docs[name]
            with self.subTest(prompt=PROMPTS[name]):
                gate = next(
                    (paragraph for paragraph in doc.split("\n\n") if "`Proceed`" in paragraph), ""
                )
                for token in (
                    "`/grill-me`", "`/plan`", "`/bbx-plan-max`", "只读规划态",
                    "RequestFeedback: true", "等待用户明确放行", "明确下达开工指令",
                    "回答完提问", "认可设计方向", "建子工作区", "改代码",
                ):
                    self.assertIn(token, gate)
                self.assertRegex(gate, r"派(?:工|编队)")
                for token in ("`/learn`", "LEARNINGS.md", "TODO.md", "IDEAS.md", ".git/info/exclude", "AGENTS.md"):
                    self.assertIn(token, doc)

    def test_reviews_and_autopilot_use_the_v9_contracts(self):
        for name in ("charter", "workflows"):
            doc = self.docs[name]
            with self.subTest(prompt=PROMPTS[name]):
                for token in (
                    "`plan-audit`", "只读计划核验", "`reviewer`", "一次性隔离副本", "盒内子代理",
                    "--model <astra|sol|model>", "Issue 卡片", "Horizon Tradeoffs", "bbx.py atlas",
                    "立方案或拆片前", "跨盒复用提问不挂 `(Recommended)`", "严禁自动强推可执行复用",
                    "/bbx-auto", "首尾双锚点", "verified_sha", "/bbx-map", "ARCHITECTURE.md",
                ):
                    self.assertIn(token, doc)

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
        actions = {
            "bbx-auto": ('bbx.py autopilot "<workspace>" --state <toggle|on|off|status>',),
            "bbx-map": ('bbx.py atlas "<workspace>" --diagnose', '等待用户',
                        'bbx.py atlas "<workspace>" --refresh', 'bbx_ctl.py render-ui', '<agent-embed'),
        }
        for name, steps in actions.items():
            with self.subTest(skill=name):
                self.assertTrue(any(prompt.split()[0] == f"/{name}" for prompt in manifest["suggestedPrompts"]))
                skill = (ROOT / "plugin/skills" / name / "SKILL.md").read_text(encoding="utf-8")
                self.assertRegex(skill, rf"\A---\nname: {name}\ndescription: >-\n(?:  [^\n]+\n)+---\n")
                positions = [skill.index(step) for step in steps]
                self.assertEqual(positions, sorted(positions))
        panel = (ROOT / "plugin/skills/bbx-panel/SKILL.md").read_text(encoding="utf-8")
        self.assertIn("Autopilot", panel)
        self.assertIn("/bbx-auto", panel)

        docs = [panel, self.docs["charter"], self.docs["workflows"], *(cmd["desc"] for cmd in defaults.SLASH_COMMANDS)]
        for extra in ("ARCHITECTURE.md", "README.md"):
            if (ROOT / extra).is_file():
                docs.append((ROOT / extra).read_text(encoding="utf-8"))
        for doc in docs:
            self.assertNotRegex(doc, r"`scan`|/bbx-panel\s+scan\b|巡检异常日志|\bscan\b")

    def test_direct_edits_stay_in_workspace_and_reserve_child_wt_for_codex_squads(self):
        charter = self.docs["charter"]
        workflows = self.docs["workflows"]
        plan = self.docs["plan"]
        bbx_map = (ROOT / "plugin/skills/bbx-map/SKILL.md").read_text(encoding="utf-8")
        bbx_auto = (ROOT / "plugin/skills/bbx-auto/SKILL.md").read_text(encoding="utf-8")

        for doc in (charter, workflows):
            self.assertNotIn("至多两个文件", doc)
            self.assertNotIn("所有直接改动在独立子工作区完成", doc)
            for token in (
                "不建子工作区",
                "不自动",
                "不挂 `(Recommended)`",
                "批准按当前方案启动 Codex 编队",
                "零切片子工作区",
                "自动创建或复用子工作区并冻结基线",
                "DIRTY_OR_MOVED_WORKTREE",
                "保留现场等对方收尾后重试同一 `verified_sha`",
                "原地同步精简的 `ARCHITECTURE.md`",
            ):
                with self.subTest(token=token):
                    self.assertIn(token, doc)

        self.assertIn("主控原地直改", plan)
        self.assertIn("自动创建或复用子工作区并冻结批次", plan)
        self.assertIn("原地同步精简的 `ARCHITECTURE.md`", bbx_map)
        self.assertIn("不建子工作区", bbx_map)
        self.assertNotIn("在独立子工作区同步精简的 `ARCHITECTURE.md`", bbx_map)
        self.assertIn("经子分支 `merge-main` 合入主干的交付", bbx_auto)
        self.assertIn("均不挂 `(Recommended)`", bbx_auto)

    def test_lead_recovers_from_status_and_reports_staged_truth(self):
        lead = self.docs["lead"]
        for token in (
            "bbx.py status <repo> <run_id>", "SPEC_INCOMPLETE",
            "bbx.py update-spec <repo> <run_id> <slice_id> --patch",
            "bbx.py run <repo> <run_id> <slice_id> --continue",
            "bbx.py run <repo> <run_id> <slice_id> --findings",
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
