"""Contract checks for BBX governance, prompt zones, and worker envelopes."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1] / "plugin"
sys.path.insert(0, str(PLUGIN_ROOT / "scripts"))

import bbx_schema


DISPATCH_ID = "12345678-1234-5678-1234-567812345678"
SESSION_ID = "87654321-4321-8765-4321-876543218765"
BASE_SHA = "a" * 40
HEAD_SHA = "b" * 40


def legacy_dispatch():
    return {
        "schema": "bbx.dispatch.v1",
        "dispatch_id": DISPATCH_ID,
        "task_id": "order-cancel",
        "codex_session_id": None,
        "mode": "agile",
        "kind": "initial",
        "module_id": "orders",
        "base_sha": BASE_SHA,
        "expected_head_sha": BASE_SHA,
        "scope": {"allowed": ["orders/**"], "protected": []},
        "context_refs": [],
        "objective": "Roll back stock after an order is cancelled",
        "acceptance_checks": [],
        "findings": [],
    }


def legacy_receipt():
    return {
        "schema": "bbx.receipt.v1",
        "dispatch_id": DISPATCH_ID,
        "module_id": "orders",
        "base_sha": BASE_SHA,
        "head_sha": HEAD_SHA,
        "state": "completed",
        "reason_code": "NONE",
        "commits": [{"sha": HEAD_SHA, "role": "worker", "summary": "Restore stock"}],
        "regression_tests": [],
        "verification": {"executed": True, "command": "pytest", "exit_code": 0, "checks": []},
        "risks": [],
    }


def prepare_publisher_checkout(checkout, pool_script):
    release = checkout / "plugin"
    for sub in ("rules", "runtime", "scripts"):
        (release / sub).mkdir(parents=True, exist_ok=True)
    (checkout / "scripts").mkdir()
    publisher = "publish-plugin-release.sh"
    shutil.copyfile(PLUGIN_ROOT.parent / "scripts" / publisher, checkout / "scripts" / publisher)
    for name in ("plugin.json", "hooks.json"):
        (release / name).write_text("{}")
    for path in (PLUGIN_ROOT / "runtime").glob("bbx_pool*.py"):
        shutil.copyfile(path, release / "runtime" / path.name)
    guards_dir = PLUGIN_ROOT / "guards"
    if guards_dir.is_dir():
        shutil.copytree(guards_dir, release / "guards", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copyfile(pool_script, release / "runtime" / "bbx_codex_pool.py")
    shutil.copyfile(PLUGIN_ROOT / "scripts" / "bbx_schema.py", release / "scripts" / "bbx_schema.py")
    (release / "scripts" / "codex_net_gateway.py").write_text("def clean_gateway_proxy_env(*args): return {}\n")
    (release / "scripts" / "triage_mailer.py").write_text(
        "from bbx_schema import get_config_dir\ndef ensure_triage_env_template(path): return path\n")
    return release


class TestV71PromptZones(unittest.TestCase):
    def test_bridge_inline_python_compiles(self):
        bridge = PLUGIN_ROOT / "runtime" / "codex-bridge.sh"
        source = bridge.read_text(encoding="utf-8")
        blocks = re.findall(r"<<'PY'\n(.*?)^PY$|python3 -c '\n(.*?)^'", source, re.MULTILINE | re.DOTALL)
        self.assertTrue(blocks)
        for index, (heredoc, inline) in enumerate(blocks, start=1):
            with self.subTest(block=index):
                compile(heredoc or inline, f"{bridge.name}:block-{index}", "exec")

    def test_worker_prompt_describes_single_step_commits_for_tracked_paths(self):
        worker = (PLUGIN_ROOT / "runtime" / "prompts" / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("暂存区为空且仅提交明确指定的已跟踪文件时", worker)
        self.assertIn("`./.task-tmp/bbx-step-git commit -m ... -- <paths>`", worker)
        self.assertNotIn("strict", worker)

    def test_worker_prefers_behavior_preserving_splits_when_adding_features(self):
        worker = (PLUGIN_ROOT / "runtime" / "prompts" / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        boundary = worker.split("## 黑盒边界与先拆后改\n", 1)[1].split("\n## ", 1)[0]
        self.assertNotRegex(boundary, r"\d+\s*行")
        self.assertRegex(boundary, r"单一职责[^。\n]*模块小而清晰[^。\n]*对外只暴露公开入口")
        self.assertRegex(
            boundary,
            r"冗长或职责混杂[^。\n]*增加功能[^。\n]*`scope\.allowed` 允许拆出新文件"
            r"[^。\n]*优先[^。\n]*`refactor-split`[^。\n]*行为等价拆分[^。\n]*再叠加功能",
        )
        self.assertRegex(boundary, r"净删减[^。\n]*瘦身重构[^。\n]*局部微改[^。\n]*直接就地改干净")
        self.assertIn("BBX-Role: <refactor-split|worker|review-fix>", worker.splitlines())
        self.assertNotIn("risks", worker)
        self.assertEqual(worker.count("diff_summary"), 1)

    def test_main_rules_worker_and_reviewer_use_separate_paths(self):
        rules = PLUGIN_ROOT / "rules"
        main_rules = {"GEMINI.md", "WORKFLOWS.md"}
        self.assertEqual({path.name for path in rules.iterdir()}, main_rules | {"REPO_HYGIENE.md"})
        for rule in sorted(main_rules):
            with self.subTest(rule=rule):
                text = (rules / rule).read_text(encoding="utf-8")
                for term in ("Chief Architect", "`invoke_subagent`", "`self`", "`bbx-squad-lead`"):
                    self.assertIn(term, text)
                self.assertNotIn("resume-worker", text)
                self.assertNotIn("bbx-step-git", text)

        runtime = PLUGIN_ROOT / "runtime"
        prompts = runtime / "prompts"
        self.assertEqual({path.name for path in prompts.iterdir()}, {"WORKER_AGENTS.md", "REVIEWER_PROMPT.md"})
        schemas = PLUGIN_ROOT / "schemas"
        self.assertEqual({path.name for path in schemas.iterdir()}, {"dispatch.schema.json", "receipt.schema.json"})
        worker = (prompts / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        reviewer = (prompts / "REVIEWER_PROMPT.md").read_text(encoding="utf-8")
        self.assertIn("bbx-step-git", worker)
        self.assertIn("只读", reviewer)
        self.assertNotIn("bbx-step-git", reviewer)


class TestV8Rules(unittest.TestCase):
    def test_security_guards_use_one_directory(self):
        for path in (
            "rules/GEMINI.md", "rules/WORKFLOWS.md", "agents/bbx-squad-lead.md",
            "runtime/prompts/WORKER_AGENTS.md",
        ):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                self.assertRegex(
                    text,
                    r"安全围栏[^。\n]*路径红线[^。\n]*命令守卫[^。\n]*权限判断[^。\n]*统一收敛"
                    r"[^。\n]*唯一安全真理源 `guards/`[^。\n]*母仓为 `plugin/guards/`",
                )
                self.assertRegex(
                    text,
                    r"业务与钩子脚本[^。\n]*复用[^。\n]*严禁[^。\n]*分散复制路径黑名单或守卫"
                    r"[^。\n]*重复手写命令解析器[^。\n]*堆叠对抗式假沙箱",
                )

        captain = (PLUGIN_ROOT / "agents" / "bbx-squad-lead.md").read_text(encoding="utf-8")
        review = captain.split("## 派工与审验\n", 1)[1].split("\n## ", 1)[0]
        self.assertRegex(
            review,
            r"审验发现[^。\n]*局部脚本[^。\n]*重复实现安全守卫或命令解析器"
            r"[^。\n]*真实缺陷[^。\n]*发回 `review_delta`[^。\n]*收敛[^。\n]*`guards/`[^。\n]*复用",
        )

    def test_main_rules_define_the_child_branch_workflow_and_panel_states(self):
        for rule in ("GEMINI.md", "WORKFLOWS.md"):
            with self.subTest(rule=rule):
                text = (PLUGIN_ROOT / "rules" / rule).read_text(encoding="utf-8")
                for term in (
                    "V8.0", "`active`", "`paused`", "`scan`",
                    "worktree.sh child-create <repo> feat/<slug>", "--target-branch", "`land-agile`",
                    "worktree.sh child-merge <repo> feat/<slug> <verified_sha> --cleanup", "git rebase main",
                    "≤ 2 个文件", "`context_refs`", "全仓单测/E2E",
                    "git diff --name-status <base>..HEAD", "公开入口",
                ):
                    self.assertIn(term, text)
                self.assertNotIn("ask_question", text)
                self.assertNotRegex(text, r"strict|K_SHA|tasks\.md|C_SHA|runtime/gate|CAS")
        skill_text = (PLUGIN_ROOT / "skills" / "bbx-plan-max" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("本轮干了什么事", skill_text)
        self.assertNotIn("ask_question", skill_text)

    def test_captain_stages_by_default_and_keeps_single_slice_compatibility(self):
        text = (PLUGIN_ROOT / "agents" / "bbx-squad-lead.md").read_text(encoding="utf-8")
        delivery = text.split("## 交付与主控回报", 1)[1]
        self.assertIn(
            "默认调用 `~/.gemini/config/plugins/codex-blackbox/runtime/worktree.sh stage-agile "
            "<repo> <wt> <dispatch_json> <wt>/.task-tmp/receipt.json --cleanup`",
            delivery,
        )
        for term in (
            "范围与微卡片审计", "固定暂存引用", "回收孙克隆目录", "保持目标子分支指针不动",
            "另起一行输出 `STAGED_AGILE=<sha>`", "worktree.sh land-agile", "`LANDED_AGILE=<sha>`",
            "worktree.sh import-steps", "`PINNED_OID=<sha>`",
        ):
            self.assertIn(term, delivery)

    def test_agile_batch_waits_for_all_staged_slices_on_the_same_base(self):
        for path in (
            "agents/bbx-squad-lead.md", "rules/GEMINI.md", "rules/WORKFLOWS.md", "skills/bbx-plan-max/SKILL.md",
        ):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                self.assertIn("stage-agile", text)
                self.assertRegex(
                    text,
                    r"同一 `run_id` 与 `child_base_sha`[^。]*未全部交卷收回前"
                    r"[^。]*严禁提前合流[^。]*直接改写子分支[^。]*`git rebase main`",
                )
                self.assertRegex(
                    text,
                    r"全部交卷收回[^。]*各自的 `STAGED_AGILE=<sha>` 后[^。]*主控[^。]*1 次 "
                    r"`worktree\.sh land-batch <repo> feat/<slug> --run-id <run_id> --cleanup`"
                    r"[^。]*无重叠提交[^。]*一次性原子合入子分支[^。]*同步子工作区[^。]*禁推 `main`",
                )

    def test_main_advancement_requires_reverification_after_batch_landing(self):
        for path in ("rules/GEMINI.md", "rules/WORKFLOWS.md", "skills/bbx-plan-max/SKILL.md"):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                self.assertIn("全局 `main` 不加锁", text)
                self.assertRegex(
                    text,
                    r"另一窗口[^。]*推进 `main`[^。]*整批合入子分支后[^。]*`git rebase main`"
                    r"[^。]*重跑全测与漂移对账[^。]*本轮干了什么事[^。]*请求用户确认新的 `verified_sha`",
                )

    def test_main_merge_confirmation_follows_redundancy_cleanup_and_verification(self):
        for path, anchor in (
            ("rules/GEMINI.md", "## 1. 主控三大职责\n"),
            ("rules/GEMINI.md", "\n7. "),
            ("rules/WORKFLOWS.md", "\n4. **子验收后快进合入主干**"),
        ):
            with self.subTest(path=path, anchor=anchor):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                section = text.split(anchor, 1)[1].split("\n## ", 1)[0]
                self.assertRegex(
                    section,
                    r"请求用户确认 `verified_sha` 合回 `main` 前[^。\n]*必须先检查本轮改动"
                    r"[^。\n]*冗余[^。\n]*清理[^。\n]*重跑[^。\n]*验证"
                    r"[^\n]*直白[^。\n]*总结[^。\n]*呈请用户确认",
                )

    def test_plan_audit_selects_and_announces_one_of_five_effort_levels(self):
        for path in ("skills/bbx-plan-max/SKILL.md", "rules/GEMINI.md", "rules/WORKFLOWS.md"):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                self.assertRegex(text, r"用户显式指定[^。]*`low`[^。]*`medium`[^。]*`high`[^。]*`xhigh`[^。]*`max`[^。]*按该档执行")
                self.assertRegex(text, r"未指定时，主控[^。]*模块规模[^。]*跨模块耦合度[^。]*风险面[^。]*自动选档")
                self.assertRegex(text, r"启动时[^。]*一句话[^。]*告知[^。]*档位[^。]*原因[^。]*无需追问")
                self.assertIn("`--effort <level>`", text)
                self.assertIn("禁止自动多轮追 `PASS`", text)
                for level, criterion in (
                    ("low", "单文件"), ("medium", "1~2 个模块"), ("high", "公开接口"),
                    ("xhigh", "沙箱隔离"), ("max", "全域重构"),
                ):
                    with self.subTest(level=level):
                        self.assertRegex(text, rf"`{level}`[^。\n]*{criterion}")

    def test_planning_considers_subtraction_and_passes_its_rationale_to_review(self):
        gemini = (PLUGIN_ROOT / "rules" / "GEMINI.md").read_text(encoding="utf-8")
        plan = gemini.split("## 2. 计划与自然交互\n", 1)[1].split("\n## ", 1)[0]
        skill = (PLUGIN_ROOT / "skills" / "bbx-plan-max" / "SKILL.md").read_text(encoding="utf-8")
        audit = skill.split("## 核验后派工\n", 1)[0]
        self.assertIn("滚动薄计划", plan)
        self.assertNotIn("120", plan)
        for path, section in (("GEMINI.md", plan), ("SKILL.md", audit)):
            with self.subTest(path=path):
                self.assertRegex(section, r"立方案前[^。]*优先[^。]*删减冗余[^。]*收敛边界[^。]*替代叠加补丁")
                self.assertRegex(
                    section,
                    r"非主流或减法取舍[^。]*计划开头[^。]*简明自然语言"
                    r"[^。]*为什么这样定、明确不做什么[^。]*随 `/bbx-plan-max`[^。]*一并传入"
                    r"[^。]*避免[^。]*常规先验",
                )
        self.assertRegex(audit, r"(?s)计划工件一并传入核验.*run-plan-audit.*\$plan_artifact_path")

    def test_read_only_planning_waits_for_explicit_execution_approval(self):
        gemini = (PLUGIN_ROOT / "rules" / "GEMINI.md").read_text(encoding="utf-8")
        workflows = (PLUGIN_ROOT / "rules" / "WORKFLOWS.md").read_text(encoding="utf-8")
        skill = (PLUGIN_ROOT / "skills" / "bbx-plan-max" / "SKILL.md").read_text(encoding="utf-8")
        for path, text in (("GEMINI.md", gemini), ("WORKFLOWS.md", workflows), ("SKILL.md", skill)):
            with self.subTest(path=path):
                self.assertNotRegex(text, r"已确认方向直接执行|接到已确认方向的改码任务")

        plan = gemini.split("## 2. 计划与自然交互\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn("`/grill-me`、`/plan`、`/bbx-plan-max` 默认属于只读规划态", plan)
        self.assertRegex(
            plan,
            r"访谈收敛[^。]*计划落盘[^。]*`RequestFeedback: true`[^。]*核验修订完成后"
            r"[^。]*停手等待用户明确放行[^。]*`Proceed`",
        )
        self.assertRegex(
            plan,
            r"严禁把[^。]*回答完提问[^。]*认可设计方向[^。]*动工授权[^。]*建子工作区、改代码或派编队",
        )

        dispatch = workflows.split("## 2. 主 → 子 → 孙\n", 1)[1].split("\n## ", 1)[0]
        self.assertIn(
            "收到用户明确的改码或执行指令后，用 `worktree.sh child-create <repo> feat/<slug>` 建独立子工作区",
            dispatch,
        )

        audited_dispatch = skill.split("## 核验后派工\n", 1)[1]
        self.assertRegex(
            audited_dispatch,
            r"核验与计划修订完成后[^。]*停手呈报结论[^。]*等待用户明确放行[^。]*建子工作区并派工",
        )
        self.assertIn("写计划工件时开启 `RequestFeedback: true`", audited_dispatch)
        self.assertRegex(
            audited_dispatch,
            r"没有 `horizon_tradeoffs`[^。]*修完 `feasibility_gaps`[^。]*仍须等待用户明确放行",
        )

    def test_two_dispatch_tiers_preserve_prepared_envelopes_and_exact_context(self):
        for path in ("rules/GEMINI.md", "rules/WORKFLOWS.md", "agents/bbx-squad-lead.md"):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                straight = re.search(r"\*\*直通档\*\*。([^\n]+)", text)
                exploration = re.search(r"\*\*探路档\*\*。([^\n]+)", text)
                self.assertIsNotNone(straight)
                self.assertIsNotNone(exploration)
                self.assertRegex(straight[1], r"主控已摸清源码与验证细节[^。]*预写")
                for term in ('kind: "initial"', "合规", "<wt>/.task-tmp/dispatch.json", "<wt>/.task-tmp/scope.json"):
                    self.assertIn(term, straight[1])
                self.assertRegex(straight[1], r"`scope`[^。]*原样同步")
                self.assertRegex(
                    straight[1], r"跳过[^。]*重复源码通读[^。]*重写首轮信封[^。]*直接调用"
                    r"[^。]*codex-bridge\.sh run-worker sol <wt> <wt>/\.task-tmp/dispatch\.json",
                )
                self.assertRegex(straight[1], r"交卷后[^。]*diff 审验[^。]*exit 73[^。]*exit 75[^。]*exit 79[^。]*自治")
                self.assertRegex(exploration[1], r"陌生大模块[^。]*队长[^。]*探路组装[^。]*信封")
                self.assertRegex(exploration[1], r"主控[^。]*非主流设计背景原话[^。]*为什么反常规[^。]*旧套路禁止退回")
                self.assertRegex(exploration[1], r"队长[^。]*原样直填 `disambiguation`[^。]*严禁二次缩写")

    def test_workflow_requires_confirmation_for_both_review_seats(self):
        text = (PLUGIN_ROOT / "rules" / "WORKFLOWS.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"Astra × Carbon[^\n]*显式手工触发[^\n]*待审范围与两席思考档位[^\n]*二次确认")
        self.assertIn("`scratch/` 并发启动两席", text)
        self.assertIn("共同硬伤（🔴）+ 独立演进期权（🔵）", text)

    def test_repo_hygiene_is_on_demand_and_defines_the_root_schema(self):
        text = (PLUGIN_ROOT / "rules" / "REPO_HYGIENE.md").read_text(encoding="utf-8")
        _, frontmatter, body = text.split("---\n", 2)
        self.assertRegex(frontmatter, r"(?m)^trigger: model_decision$")
        self.assertRegex(frontmatter, r"(?m)^description: .*明确口头要求整理仓库.*禁止自动打扰、派子编队或深读")
        for row in (
            r"`README\.md` \| Git \| ≤\s*100 行", r"`ARCHITECTURE\.md` \| Git \| ≤\s*120 行",
            r"`TODO\.md` \| 本地", r"`IDEAS\.md` \| 本地", r"`LEARNINGS\.md` \| 本地",
        ):
            self.assertRegex(body, row)
        for term in (
            "四列黑盒职责表", "3~5 条全局红线", ".git/info/exclude", "core.excludesFile", ".gitignore",
            "O(1)", "git status -s", "git ls-tree --name-only HEAD", "git check-ignore -v TODO.md IDEAS.md",
        ):
            self.assertIn(term, body)
        self.assertIn("`git check-ignore -v TODO.md IDEAS.md LEARNINGS.md`", body)

    def test_learnings_stay_local_until_the_user_authorizes_merging(self):
        for rule in ("GEMINI.md", "REPO_HYGIENE.md"):
            with self.subTest(rule=rule):
                text = (PLUGIN_ROOT / "rules" / rule).read_text(encoding="utf-8")
                self.assertRegex(
                    text, r"`/learn`[^。]*会话高价值纠偏[^。]*一律先写入工作区本地 `LEARNINGS\.md`"
                    r"[^。]*平时零常驻读取",
                )
                isolation = re.search(r"(?m)^.*一并用 `\.git/info/exclude` 隔离.*$", text)
                self.assertIsNotNone(isolation)
                for name in ("TODO.md", "IDEAS.md", "LEARNINGS.md"):
                    self.assertIn(f"`{name}`", isolation[0])
                self.assertIn("未经用户显式允许，严禁直改 `AGENTS.md` 或全局规则", text)
                self.assertRegex(
                    text, r"仅当用户显式允许合并时[^。]*主控才从 `LEARNINGS\.md`[^。]*项目根 `AGENTS\.md`"
                    r"[^。]*Gemini 与 Codex 共读[^。]*BBX 插件机制[^。]*母仓 `plugin/` 演进",
                )
                self.assertRegex(
                    text, r"合并时改旧替新[^。]*用自然语言写约束[^。]*禁堆死板硬编码。"
                    r"合入后清理 `LEARNINGS\.md` 中已合入条目",
                )

    def test_captain_and_worker_use_the_v8_scope_and_recast_contract(self):
        for path in ("agents/bbx-squad-lead.md", "runtime/prompts/WORKER_AGENTS.md"):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                for term in (
                    "BBX V8.0", "`scope.allowed` 中逐个显式点名", "`.task-tmp/`", "回执说明",
                    "worktree.sh recast <repo> <wt> <base_sha>", ".task-tmp/scope.json",
                ):
                    self.assertIn(term, text)
                self.assertNotRegex(text, r"strict|tasks\.md|shared-prelude\.md|risks")

    def test_captain_resumes_a_bound_turn_anomaly_only_once(self):
        text = (PLUGIN_ROOT / "agents" / "bbx-squad-lead.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^## [^\n]*exit 73[^\n]*exit 75[^\n]*exit 79")
        self.assertIn("编码员默认无固定总墙钟上限", text)
        self.assertIn("仅按实际触发的钩子中断", text)

        anomaly = re.search(r"(?ms)^- \*\*`exit 75`.*?(?=^- \*\*`exit 79`)", text)
        self.assertIsNotNone(anomaly)
        protocol = anomaly.group()
        for term in (
            "<wt>/.task-tmp/worker-anomaly.json", "`failed`", "`input-required`", "简明中文根因",
            "`idle_timeout`", "`app_server_disconnect`", "`upstream_network_errors`",
            'kind: "continuation"',
            "codex-bridge.sh resume-worker <tier> <codex_session_id> <wt> <dispatch_json>",
        ):
            with self.subTest(term=term):
                self.assertIn(term, protocol)
        self.assertRegex(protocol, r"`dispatch_id`[^。]*匹配本轮刚发出的派工 ID")
        self.assertRegex(protocol, r'文件缺失[^。]*派工 ID 不匹配[^。]*`phase == "preflight"`[^。]*`codex_session_id`[^。]*非法 UUID[^。]*停火')
        self.assertRegex(protocol, r"停火[^。]*简明中文根因[^。]*严禁附带原始堆栈")
        self.assertRegex(protocol, r'仅在 `phase == "turn"`[^。]*首次[^。]*UUID[^。]*`salvaged_head_sha`[^。]*续跑')
        self.assertRegex(protocol, r"全新 `dispatch_id`[^。]*冻结[^。]*派工记录")
        self.assertRegex(protocol, r"沿用原 `base_sha`[^。]*`scope`[^。]*`acceptance_checks`")
        self.assertRegex(protocol, r"`expected_head_sha`[^。]*更新为[^。]*`salvaged_head_sha`")
        self.assertRegex(protocol, r"`salvage_rejected_reason`[^。]*`disambiguation`[^。]*清理[^。]*越界[^。]*半成品")
        self.assertIn("仅续跑一次", protocol)
        self.assertRegex(protocol, r"再次触发 `exit 75`[^。]*停止重试[^。]*报告中文根因")

    def test_worker_prompt_defines_the_chinese_reef(self):
        prompt = (PLUGIN_ROOT / "runtime" / "prompts" / "WORKER_AGENTS.md").read_text(encoding="utf-8")
        for rule in (
            "严格复用既有依赖，未获派工明示不新增外部包", "中文暗礁",
            "`diff_summary` 仅供盒内不提交代码的 `explorer` 子代理向根编码线程内部汇报时使用",
            "completed | input-required | failed",
        ):
            self.assertIn(rule, prompt)
        self.assertEqual(prompt.count("diff_summary"), 1)
        self.assertNotIn("risks", prompt)

    def test_prompt_communications_use_plain_language_without_character_caps(self):
        for path in (
            "rules/GEMINI.md", "rules/WORKFLOWS.md", "skills/bbx-plan-max/SKILL.md",
            "agents/bbx-squad-lead.md", "runtime/prompts/WORKER_AGENTS.md",
        ):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                self.assertNotRegex(text, r"\b(?:500|200|80|60)\b")
                self.assertRegex(text, r'`completed`[^。\n]*留空 `""`[^。\n]*一句[^。\n]*看板外的关键实测')
                self.assertRegex(
                    text, r"`input-required`[^。\n]*简明中文[^。\n]*根因[^。\n]*严禁附带原始堆栈",
                )

    def test_assumptions_capture_context_decisions_blind_spots_and_alternatives(self):
        for path in (
            "rules/GEMINI.md", "rules/WORKFLOWS.md", "skills/bbx-plan-max/SKILL.md",
            "agents/bbx-squad-lead.md", "runtime/prompts/WORKER_AGENTS.md",
        ):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                report = next(
                    (line for line in text.splitlines() if line.lstrip().startswith("- `assumptions`")),
                    "",
                )
                for term in (
                    "无实质暗礁或替代建议时填 `[]`", "未定接口或极端边界的默认行为",
                    "同过测试的方案或依赖取舍", "未覆盖的外部环境或未测盲区", "必须如实记录",
                    "一两句直白短话", "结论与依据", "禁长篇大论", "复述 Git 改动", "已明写的事实",
                    "空泛免责", "常识性环境前提", "已知缺陷", "`input-required`", "上游真冲突",
                ):
                    self.assertIn(term, report)
                self.assertRegex(
                    report, r"现场发现[^。]*`scope` 或保护契约[^。]*未直接改动[^。]*更简或非主流替代解法",
                )

        captain = (PLUGIN_ROOT / "agents" / "bbx-squad-lead.md").read_text(encoding="utf-8")
        delivery = captain.split("## 交付与主控回报", 1)[1]
        self.assertRegex(delivery, r"编码员回执[^。]*`assumptions`[^。]*原样保留[^。]*上报主控收口审阅")


class TestV71Audit(unittest.TestCase):
    def test_auditor_can_scan_its_source_and_still_reports_residual_markers(self):
        scope = ["plugin/guards/git_fence.py", "plugin/scripts/bbx_schema.py"]
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", tmp, "-c", "user.name=BBX Test", "-c", "user.email=test@bbx.local", *args],
                    text=True,
                ).strip()

            def commit():
                git("add", *scope)
                git("commit", "--quiet", "-m", "Audit fixture")
                return git("rev-parse", "HEAD")

            git("init", "--quiet")
            git("commit", "--allow-empty", "--quiet", "-m", "Audit baseline")
            base = git("rev-parse", "HEAD")
            for path in scope:
                target = repo / path
                target.parent.mkdir(parents=True)
                target.write_text((PLUGIN_ROOT.parent / path).read_text(encoding="utf-8"), encoding="utf-8")
            tip = commit()
            clean = bbx_schema.audit_commit_chain(tmp, base, tip, scope, [], fail_on_smells=True)
            self.assertFalse(clean["violations"], clean["violations"])

            todo = "TODO" + "(codex)"
            debt = "@coupling" + "-debt"
            for path in scope:
                with (repo / path).open("a", encoding="utf-8") as target:
                    target.write(f"\n# {todo}\n# {debt}\n")
            report = bbx_schema.audit_commit_chain(tmp, tip, commit(), scope, [], fail_on_smells=True)
            self.assertEqual(
                [":".join(item.split(":", 2)[:2]) for item in report["violations"]],
                [f"{code}: {path}" for path in scope for code in ("RESIDUAL_TODO", "RESIDUAL_DEBT")],
            )


if __name__ == "__main__":
    unittest.main()
