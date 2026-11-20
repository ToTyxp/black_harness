import json
import os
from pathlib import Path
import re
import sys
import tomllib
import unittest
from unittest.mock import patch


if __package__:
    from .test_v71_pool_and_probes import PoolFixture
else:
    from test_v71_pool_and_probes import PoolFixture


ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PATHS = [str(ROOT / "plugin" / directory) for directory in ("runtime", "scripts")]
with patch.object(sys, "path", PLUGIN_PATHS + sys.path):
    from bbx_pool_turn import ROLES, role_settings
    from bbx_schema import SMELL_RE, validate_dispatch_envelope


REVIEWER_PROMPT = "plugin/runtime/prompts/REVIEWER_PROMPT.md"
POOL_TURN = "plugin/runtime/bbx_pool_turn.py"
SQUAD_LEAD = "plugin/agents/bbx-squad-lead.md"
GOVERNANCE_DOCS = (
    "plugin/skills/bbx-plan-max/SKILL.md",
    "plugin/rules/GEMINI.md",
    "plugin/rules/WORKFLOWS.md",
    SQUAD_LEAD,
    "openspec/atlas.md",
)


class AstraReviewTests(unittest.TestCase):
    def test_readonly_roles_default_to_medium_and_allow_explicit_effort(self):
        expected = ("gpt-6.2-astra", "medium", "fast")
        with patch.dict(os.environ):
            os.environ.pop("CODEX_ASTRA_MODEL", None)
            for role in ("reviewer", "plan-audit"):
                with self.subTest(role=role):
                    self.assertEqual(ROLES[role], expected)
                    model, effort, tier, readonly = role_settings(role, None)
                    self.assertEqual((model, effort, tier), expected)
                    self.assertIs(readonly, True)
                    for override in ("low", "medium", "high", "xhigh", "max"):
                        self.assertEqual(role_settings(role, override), (model, override, tier, True))

    def test_reviewer_uses_three_dimensions_and_two_columns(self):
        prompt = (ROOT / REVIEWER_PROMPT).read_text(encoding="utf-8")
        for term in (
            "物理与协议可行性",
            "未来演进弹性",
            "反臃肿正则",
            "高安全对抗场景",
            "精确文件与行号",
            "真实触发路径",
            "化繁为简的最小改法",
            "未来收益 vs 当下代价",
        ):
            with self.subTest(term=term):
                self.assertIn(term, prompt)
        for column in ("feasibility_gaps", "horizon_tradeoffs"):
            self.assertRegex(prompt, rf"`{column}`[^\n]*`无`")
        self.assertRegex(prompt, r"显式指定输出 Schema 时按该结构返回")
        self.assertNotRegex(prompt, r"\b(?:P[01](?:_BLOCKED)?|BLOCKED|PASS)\b|-100")


class PoolPromptTests(PoolFixture, unittest.TestCase):
    def test_sterile_home_catalog_and_matching_gateway_env(self):
        from bbx_pool_home import clean_gateway_proxy_env

        for name in ("skills", "memories", "sessions"):
            (self.source / name).mkdir()
        for name in ("auth.json", "version.json", "config.toml"):
            (self.source / name).write_text("{}")
        proxy = clean_gateway_proxy_env(self.gateway["bind_host"], self.gateway["bridge_port"])
        (self.source / ".env").write_text("".join(f"{k}={v}\n" for k, v in proxy.items()))
        source_sessions = self.source / "sessions"
        (source_sessions / "personal-session").touch()
        result = self.worker("stream")
        self.assertEqual(result.returncode, 0, result.stderr)
        home = self.config / "codex-home"
        self.assertTrue((home / "sessions").is_dir())
        self.assertFalse((home / "sessions").is_symlink())
        self.assertFalse((home / "sessions" / "personal-session").exists())
        self.assertTrue((home / "auth.json").is_file())
        self.assertFalse((home / "auth.json").is_symlink())
        self.assertTrue((home / "version.json").is_file())
        for name in ("skills", "memories", "models_cache.json"):
            self.assertFalse((home / name).exists())
        model = json.loads((home / "catalog_sanitized.json").read_text())["models"][0]
        self.assertEqual(model["input_modalities"], ["text"])
        self.assertEqual(model["additional_speed_tiers"], ["ultrafast", "fast"])
        self.assertEqual([value for key, value in model.items() if key.startswith("include_")], [False] * 3)
        config = tomllib.loads((home / "config.toml").read_text())
        self.assertEqual(config["default_permissions"], "bbx_isolated")
        self.assertEqual(config["shell_environment_policy"], {"inherit": "core"})
        self.assertEqual(config["agents"], {"max_depth": 1, "max_threads": 3})
        self.assertIs(config["skills"]["bundled"]["enabled"], False)
        filesystem = config["permissions"]["bbx_isolated"]["filesystem"]
        self.assertEqual(filesystem["~/.codex"], "none")
        self.assertEqual(filesystem["~/.gemini/antigravity"], "none")
        self.assertEqual((home / ".env").read_text(), (self.source / ".env").read_text())

    def test_silent_exec_fallback_has_same_feature_and_effort_settings(self):
        (self.root / "rpc-disabled").touch()
        output = self.root / "last-message.txt"
        result = self.bridge_command("run-plan-audit", "--effort", "medium", self.reader_target, self.task("plan"), output)
        self.assertEqual((result.returncode, result.stdout), (0, "fallback-final"), result.stderr)
        self.assertEqual(output.read_text(), "fallback-final")
        self.assertNotIn("intermediate", result.stderr)
        argv = json.loads((self.root / "exec_args.json").read_text())
        self.assertIn('service_tier="fast"', argv)
        self.assertIn('model_reasoning_effort="medium"', argv)
        self.assertFalse(any(arg.startswith("shell_environment_policy.set.TMPDIR=") for arg in argv))
        self.assertFalse((self.reader_target / ".task-tmp").exists())
        self.assertIn("view_image", argv)
        self.assertIn("image_generation", argv)
        self.assertIn("omit_skill_descriptions", [name for flag, name in zip(argv, argv[1:]) if flag == "--enable"])
        self.assertIn("multi_agent", [name for flag, name in zip(argv, argv[1:]) if flag == "--disable"])
        self.assertTrue(any(arg.startswith("model_catalog_json=") for arg in argv))
        self.assertGreater(self.stats()["suppressed_output_bytes"], 500)

    def test_exec_only_disables_multi_agent_for_readonly_roles(self):
        from bbx_pool_bridge import exec_arguments

        for role, readonly in (("sol", False), ("astra", False), ("reviewer", True), ("plan-audit", True)):
            with self.subTest(role=role):
                target = self.reader_target if readonly else self.target
                argv = exec_arguments(str(self.fake), self.source, str(target), role, None, "", self.root / "final", None)
                disabled = [name for flag, name in zip(argv, argv[1:]) if flag == "--disable"]
                self.assertEqual("multi_agent" in disabled, readonly)


class GovernanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = {path: (ROOT / path).read_text(encoding="utf-8") for path in GOVERNANCE_DOCS}

    def test_captain_has_valid_dispatch_and_synchronizes_scope(self):
        doc = self.docs[SQUAD_LEAD]
        match = re.search(r"```json\n(.*?)\n```", doc, re.DOTALL)
        self.assertIsNotNone(match)
        dispatch = json.loads(match.group(1))
        validate_dispatch_envelope(dispatch)
        self.assertEqual((dispatch["schema"], dispatch["kind"]), ("bbx.dispatch.v1", "initial"))
        self.assertIsNone(dispatch["codex_session_id"])
        self.assertEqual(dispatch["expected_head_sha"], dispatch["base_sha"])
        self.assertTrue(dispatch["intent"] and dispatch["verify_cmd"] and dispatch["acceptance_checks"])
        self.assertEqual(set(dispatch["scope"]), {"allowed", "protected"})
        self.assertRegex(doc, r"发信前[^。]*`scope`[^。]*`<wt>/\.task-tmp/scope\.json`[^。]*`allowed`[^。]*`protected`")

    def test_captain_uses_installed_commands_and_handles_bound_gray_zone_requests(self):
        doc = self.docs[SQUAD_LEAD]
        runtime = "~/.gemini/config/plugins/codex-blackbox/runtime"
        for script, subcommands in (
            ("codex-bridge", ("run-worker", "resume-worker")),
            ("worktree", ("create", "recast", "land-agile", "import-steps")),
        ):
            for subcommand in subcommands:
                with self.subTest(subcommand=subcommand):
                    self.assertIn(f"`{runtime}/{script}.sh {subcommand} ", doc)
        self.assertRegex(doc, r"严禁读取[^。]*`schemas/`[^。]*`runtime/`[^。]*`scripts/`[^。]*源码")
        gray_zone = re.search(r"^- \*\*`exit 73`[^\n]+", doc, re.MULTILINE)
        self.assertIsNotNone(gray_zone)
        decision = gray_zone.group()
        self.assertRegex(decision, r"pending-approval\.json.*会话绑定.*captain-approval-decision\.json.*resume-worker")
        for field in ("request_id", "command_sha256", "decision", "approve", "deny"):
            self.assertIn(f"`{field}`", decision)

    def test_orthogonal_squads_start_in_parallel_with_one_goal(self):
        for path, doc in self.docs.items():
            with self.subTest(path=path):
                self.assertIn("正交默认齐发", doc)
                self.assertRegex(doc, r"≥ 2 个无重叠 `Allowed Scope`")
                self.assertIn('worktree.sh create ... --goal "<一句话总目标>"', doc)
                self.assertRegex(doc, r"同一回合[^。]*并发唤起[^。]*`bbx-squad-lead`")
                self.assertIn("共享入口胶水", doc)
                self.assertIn("先打薄桩或收尾合入", doc)
                self.assertRegex(doc, r"`land-agile`[^。]*自动线性重放")

    def test_one_medium_review_routes_the_two_columns(self):
        for path, doc in self.docs.items():
            with self.subTest(path=path):
                self.assertRegex(doc, r"`--effort medium` 单发点射")
                self.assertIn("`--effort high`", doc)
                self.assertIn("`--effort max`", doc)
                self.assertIn("禁止自动多轮追 `PASS`", doc)
                self.assertNotRegex(doc, r"(?:最多|至多)\s*[2两]\s*轮(?:收敛|评审)|\bP[01](?:_BLOCKED)?\b")
                self.assertRegex(doc, r"`feasibility_gaps`[^。]*主控直接修正|主控直接修正 `feasibility_gaps`")
                self.assertRegex(doc, r"`horizon_tradeoffs`[^。]*未来收益 vs 当下代价[^。]*用户拍板")

    def test_captain_returns_three_fields_board_and_available_sha(self):
        for path, doc in self.docs.items():
            with self.subTest(path=path):
                self.assertIn("`{status, evidence, assumptions}`", doc)
                self.assertNotRegex(doc, r"\{[^{}\n]*(?:diff_summary|risks)[^{}\n]*\}")
                self.assertIn("脚本合成的 3 秒追踪看板 `board`", doc)
                for label in ("🎯 发信冻结", "📦 Git 真值", "⚠️ 中文暗礁"):
                    self.assertIn(label, doc)
                self.assertIn("`LANDED_AGILE=<sha>`", doc)
                self.assertIn("`PINNED_OID=<sha>`", doc)
                self.assertRegex(doc, r"未取得(?:交付)? SHA[^。]*三字段[^。]*可用看板")

    def test_captain_budgets_evidence_by_status_and_limits_assumptions(self):
        for path, doc in self.docs.items():
            with self.subTest(path=path):
                self.assertRegex(doc, r'`completed`[^。]*`evidence`[^。]*`""`[^。]*≤ 80 字符[^。]*看板外')
                self.assertRegex(doc, r"`failed`[^。]*`input-required`[^。]*`rejected`[^。]*≤ 200 字符")
                self.assertRegex(doc, r"≤ 200 字符[^。]*中文根因[^。]*(?:省略|严禁附带)原始堆栈")
                self.assertRegex(doc, r"`assumptions` 优先 `\[\]`[^。]*每条 ≤ 60 字符")
                self.assertRegex(doc, r"3 准写[^。]*未定接口[^。]*默认约定[^。]*实际[^。]*取舍[^。]*外部环境前提")
                self.assertRegex(doc, r"3 禁写[^。]*复述 Git[^。]*改动[^。]*空泛免责[^。]*已知缺陷[^。]*假设")

    def test_recast_uses_sol_for_dispatch_problems_and_astra_for_deadlocks(self):
        for path, doc in self.docs.items():
            with self.subTest(path=path):
                self.assertIn("两轮修补未过", doc)
                self.assertRegex(doc, r"`exit 79`[^。]*压缩额度用尽")
                self.assertIn("`worktree.sh recast`", doc)
                self.assertRegex(doc, r"需求歧义或切片过大[^。]*提纯派工[^。]*Sol")
                self.assertRegex(doc, r"仅在确认高耦合并发或复杂算法死结时[^。]*精准点射 Astra[^。]*编码救援")


class ScopeTests(unittest.TestCase):
    def test_all_eight_scope_files_are_free_of_schema_smells(self):
        test_file = Path(__file__).resolve().relative_to(ROOT)
        for path in (REVIEWER_PROMPT, POOL_TURN, *GOVERNANCE_DOCS, test_file):
            with self.subTest(path=path):
                self.assertNotRegex((ROOT / path).read_text(encoding="utf-8"), SMELL_RE)
