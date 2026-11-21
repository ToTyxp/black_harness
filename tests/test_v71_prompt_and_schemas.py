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
            r"`TODO\.md` \| 本地", r"`IDEAS\.md` \| 本地",
        ):
            self.assertRegex(body, row)
        for term in (
            "四列黑盒职责表", "3~5 条全局红线", ".git/info/exclude", "core.excludesFile", ".gitignore",
            "O(1)", "git status -s", "git ls-tree --name-only HEAD", "git check-ignore -v TODO.md IDEAS.md",
        ):
            self.assertIn(term, body)

    def test_captain_and_worker_use_the_v8_scope_and_recast_contract(self):
        for path in ("agents/bbx-squad-lead.md", "runtime/prompts/WORKER_AGENTS.md"):
            with self.subTest(path=path):
                text = (PLUGIN_ROOT / path).read_text(encoding="utf-8")
                for term in (
                    "BBX V8.0", "`scope.allowed` 中逐个显式点名", "`.task-tmp/`", "回执说明",
                    "worktree.sh recast <repo> <wt> <base_sha>", ".task-tmp/scope.json",
                ):
                    self.assertIn(term, text)
                self.assertNotRegex(text, r"strict|tasks\.md|shared-prelude\.md")

    def test_captain_resumes_a_bound_turn_anomaly_only_once(self):
        text = (PLUGIN_ROOT / "agents" / "bbx-squad-lead.md").read_text(encoding="utf-8")
        self.assertRegex(text, r"(?m)^## [^\n]*exit 73[^\n]*exit 75[^\n]*exit 79")
        self.assertIn("编码员默认无固定总墙钟上限", text)
        self.assertIn("仅按实际触发的钩子中断", text)

        anomaly = re.search(r"(?ms)^- \*\*`exit 75`.*?(?=^- \*\*`exit 79`)", text)
        self.assertIsNotNone(anomaly)
        protocol = anomaly.group()
        for term in (
            "<wt>/.task-tmp/worker-anomaly.json", "`failed`", "`input-required`", "≤ 200 字",
            "`idle_timeout`", "`app_server_disconnect`", "`upstream_network_errors`",
            'kind: "continuation"',
            "codex-bridge.sh resume-worker <tier> <codex_session_id> <wt> <dispatch_json>",
        ):
            with self.subTest(term=term):
                self.assertIn(term, protocol)
        self.assertRegex(protocol, r"`dispatch_id`[^。]*匹配本轮刚发出的派工 ID")
        self.assertRegex(protocol, r'文件缺失[^。]*派工 ID 不匹配[^。]*`phase == "preflight"`[^。]*`codex_session_id`[^。]*非法 UUID[^。]*停火')
        self.assertRegex(protocol, r'仅在 `phase == "turn"`[^。]*首次[^。]*UUID[^。]*`salvaged_head_sha`[^。]*续跑')
        self.assertRegex(protocol, r"全新 `dispatch_id`[^。]*冻结[^。]*派工记录")
        self.assertRegex(protocol, r"沿用原 `base_sha`[^。]*`scope`[^。]*`acceptance_checks`")
        self.assertRegex(protocol, r"`expected_head_sha`[^。]*更新为[^。]*`salvaged_head_sha`")
        self.assertRegex(protocol, r"`salvage_rejected_reason`[^。]*`disambiguation`[^。]*清理[^。]*越界[^。]*半成品")
        self.assertIn("仅续跑一次", protocol)
        self.assertRegex(protocol, r"再次触发 `exit 75`[^。]*停止重试[^。]*报告中文根因")


class TestV71Envelopes(unittest.TestCase):
    def test_dispatch_normalizes_long_legacy_objective_idempotently(self):
        for objective in ("验" * 501, " " * 501 + "Restore stock"):
            with self.subTest(objective_start=objective[:10]):
                dispatch = {**legacy_dispatch(), "objective": objective}
                normalized = bbx_schema.validate_dispatch_envelope(dispatch)
                self.assertEqual(bbx_schema.validate_dispatch_envelope(normalized), normalized)
                self.assertEqual(normalized["intent"], objective.lstrip()[:500])
                self.assertEqual(normalized["objective"], objective)
                self.assertNotIn("intent", dispatch)

    def test_dispatch_rejects_explicit_intent_over_limit(self):
        with self.assertRaises(bbx_schema.SchemaError) as error:
            bbx_schema.validate_dispatch_envelope({**legacy_dispatch(), "intent": "意" * 501})
        self.assertEqual(error.exception.code, "BAD_INTENT")

    def test_dispatch_accepts_intent_and_preserves_distinct_objective(self):
        dispatch = legacy_dispatch()
        dispatch.pop("objective")
        dispatch.update(
            intent="Restore stock asynchronously",
            verify_cmd="pytest tests/contract/test_order_cancel.py",
            disambiguation="Use the active order state machine",
            tradeoff_bias="Minimal Diff > 抽象重构",
        )
        normalized = bbx_schema.validate_dispatch_envelope(dispatch)
        self.assertEqual(normalized, {**dispatch, "objective": dispatch["intent"]})

        dispatch.update(objective="A detailed long-form objective", disambiguation=None, tradeoff_bias=None)
        self.assertEqual(bbx_schema.validate_dispatch_envelope(dispatch), dispatch)

    def test_dispatch_validates_explicit_fields(self):
        for key, value in (
            ("objective", None),
            ("intent", " "),
            ("verify_cmd", None),
            ("disambiguation", "版" * 501),
            ("tradeoff_bias", "权" * 201),
            ("unknown", ""),
        ):
            with self.subTest(key=key), self.assertRaises(bbx_schema.SchemaError):
                bbx_schema.validate_dispatch_envelope({**legacy_dispatch(), key: value})

        dispatch = legacy_dispatch()
        dispatch.pop("objective")
        with self.assertRaises(bbx_schema.SchemaError):
            bbx_schema.validate_dispatch_envelope(dispatch)

    def test_continuation_requires_bound_uuid_and_allows_empty_findings(self):
        dispatch = {
            **legacy_dispatch(),
            "kind": "continuation",
            "codex_session_id": SESSION_ID,
        }
        normalized = bbx_schema.validate_dispatch_envelope(dispatch, expected_session_id=SESSION_ID)
        self.assertEqual(normalized["findings"], [])

        for invalid_session in (None, "invalid", SESSION_ID + "\n"):
            with self.subTest(session=invalid_session), self.assertRaisesRegex(bbx_schema.SchemaError, "valid UUID"):
                bbx_schema.validate_dispatch_envelope({**dispatch, "codex_session_id": invalid_session})
        with self.assertRaisesRegex(bbx_schema.SchemaError, "does not match bound"):
            bbx_schema.validate_dispatch_envelope(dispatch, expected_session_id=DISPATCH_ID)

        dispatch["kind"] = "review_delta"
        with self.assertRaisesRegex(bbx_schema.SchemaError, "at least 1 finding"):
            bbx_schema.validate_dispatch_envelope(dispatch)
        dispatch["findings"] = [{"id": "cancel", "file": "orders/cancel.py", "expected": "one rollback", "actual": "two"}]
        self.assertEqual(bbx_schema.validate_dispatch_envelope(dispatch)["findings"], dispatch["findings"])

    def test_receipt_defaults_legacy_fields_and_accepts_compact_receipt(self):
        receipt = legacy_receipt()
        compact = {key: value for key, value in receipt.items() if key != "risks"}
        normalized = bbx_schema.validate_receipt_envelope(receipt)
        self.assertEqual(normalized, {**compact, "evidence": "", "assumptions": []})

        compact.update(evidence="验" * 80, assumptions=["假" * 60])
        normalized = bbx_schema.validate_receipt_envelope(
            compact, expected_dispatch=legacy_dispatch(), pinned_tip_oid=HEAD_SHA, actual_new_commits=[HEAD_SHA]
        )
        self.assertEqual(normalized, compact)

    def test_receipt_accepts_extra_passing_checks(self):
        receipt = legacy_receipt()
        receipt["verification"]["checks"] = [
            {"id": "chk_mul", "measured": "product matched", "passed": True},
            {"id": "chk_add", "measured": "sum matched", "passed": True},
        ]
        dispatch = {
            **legacy_dispatch(),
            "acceptance_checks": [{"id": "chk_mul", "criterion": "Check multiplication", "expected": "Product matches"}],
        }
        for expected_dispatch in (None, legacy_dispatch(), dispatch):
            with self.subTest(expected_dispatch=expected_dispatch):
                normalized = bbx_schema.validate_receipt_envelope(receipt, expected_dispatch=expected_dispatch)
                self.assertEqual(normalized["verification"], receipt["verification"])

    def test_receipt_rejects_missing_duplicate_invalid_or_failed_checks(self):
        receipt = legacy_receipt()
        dispatch = {
            **legacy_dispatch(),
            "acceptance_checks": [{"id": "chk_mul", "criterion": "Check multiplication", "expected": "Product matches"}],
        }
        passing = {"measured": "result matched", "passed": True}
        required = {**passing, "id": "chk_mul"}
        extra = {**passing, "id": "chk_add"}
        invalid_ids = {
            "required check omitted": [extra],
            "id omitted": [required, passing],
            "empty id": [required, {**passing, "id": ""}],
            "blank id": [required, {**passing, "id": " "}],
            "non-string id": [required, {**passing, "id": []}],
            "duplicate extra id": [required, extra, extra],
            "non-object check": [required, None],
        }
        for case, checks in invalid_ids.items():
            with self.subTest(case=case):
                receipt["verification"]["checks"] = checks
                with self.assertRaises(bbx_schema.SchemaError) as error:
                    bbx_schema.validate_receipt_envelope(receipt, expected_dispatch=dispatch)
                self.assertEqual((error.exception.code, error.exception.exit_code), ("ACCEPTANCE_ID_MISMATCH", 72))

        for failed_id in (required["id"], extra["id"]):
            with self.subTest(failed_id=failed_id):
                receipt["verification"]["checks"] = [
                    {**item, "passed": item["id"] != failed_id} for item in (required, extra)
                ]
                with self.assertRaises(bbx_schema.SchemaError) as error:
                    bbx_schema.validate_receipt_envelope(receipt, expected_dispatch=dispatch)
                self.assertEqual((error.exception.code, error.exception.exit_code), ("ACCEPTANCE_CHECK_FAILED", 72))

    def test_receipt_rejects_invalid_compact_fields(self):
        for key, value in (
            ("diff_summary", "x" * 801),
            ("evidence", "验" * 81),
            ("evidence", "Check failed\nTraceback (most recent call last):\n..."),
            ("evidence", None),
            ("assumptions", "Assume feature enabled"),
            ("assumptions", ["x" * 61]),
            ("assumptions", [False]),
        ):
            with self.subTest(key=key), self.assertRaisesRegex(bbx_schema.SchemaError, key):
                bbx_schema.validate_receipt_envelope({**legacy_receipt(), key: value})

    def test_structured_receipt_schema_requires_every_property(self):
        schema = json.loads((PLUGIN_ROOT / "schemas" / "receipt.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(schema["properties"]), (legacy_receipt().keys() - {"risks"}) | {"evidence", "assumptions"})

        def assert_strict(node):
            if node["type"] == "object":
                self.assertIs(node["additionalProperties"], False)
                self.assertEqual(set(node["required"]), set(node["properties"]))
                for prop in node["properties"].values():
                    assert_strict(prop)
            elif node["type"] == "array":
                assert_strict(node["items"])
            elif node["type"] == "string":
                self.assertFalse({"minLength", "maxLength", "pattern"} & node.keys())

        assert_strict(schema)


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
