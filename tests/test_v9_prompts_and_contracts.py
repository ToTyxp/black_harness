import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))

from guards import defaults


PROMPTS = {
    "charter": "plugin/rules/GEMINI.md",
    "workflows": "plugin/rules/WORKFLOWS.md",
    "lead": "plugin/agents/bbx-squad-lead.md",
    "worker": "plugin/runtime/prompts/WORKER_AGENTS.md",
    "plan": "plugin/skills/bbx-plan-max/SKILL.md",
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
                self.assertIn("V9.0", doc)
                self.assertEqual([token for token in legacy if token in doc], [])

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
        for name in ("charter", "workflows"):
            doc = self.docs[name]
            with self.subTest(prompt=PROMPTS[name]):
                self.assertIn("按变更面做相称验收", doc)
                local = next((line for line in doc.splitlines() if "单切片或局部改动" in line), "")
                for token in (
                    "未跨模块", "未涉及公开契约、共享接口、依赖或构建配置",
                    "变更文件增量检查", "类型检查", "受影响单测", "适用的 E2E", "沿用宿主刚通过且仍适用",
                ):
                    self.assertIn(token, local)
                full = next((line for line in doc.splitlines() if "跨模块改动" in line), "")
                for token in ("公开契约", "共享接口", "依赖", "构建配置", "多切片合流", "全仓单测、门禁、构建"):
                    self.assertIn(token, full)
                self.assertIn("高风险批次加一次整批 `bbx.py review`", doc)
                after_merge = doc.partition("bbx.py merge-main")[2]
                self.assertRegex(after_merge, r"`git rebase main`[^\n]+重跑全仓单测、门禁、构建[^\n]+核对主干漂移")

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
