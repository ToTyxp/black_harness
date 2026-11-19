import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "plugin" / directory) for directory in ("runtime", "scripts")]

from bbx_pool_turn import ROLES, role_settings
from bbx_schema import SMELL_RE


REVIEWER_PROMPT = "plugin/runtime/prompts/REVIEWER_PROMPT.md"
POOL_TURN = "plugin/runtime/bbx_pool_turn.py"
GOVERNANCE_DOCS = (
    "plugin/skills/bbx-plan-max/SKILL.md",
    "plugin/rules/GEMINI.md",
    "plugin/rules/WORKFLOWS.md",
    "plugin/agents/bbx-squad-lead.md",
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
            "feasibility_gaps",
            "horizon_tradeoffs",
            "未来收益 vs 当下代价",
            "Schema",
        ):
            with self.subTest(term=term):
                self.assertIn(term, prompt)
        self.assertNotRegex(prompt, r"\b(?:P[01](?:_BLOCKED)?|BLOCKED|PASS)\b|-100")


class ScopeTests(unittest.TestCase):
    def test_all_eight_scope_files_are_free_of_schema_smells(self):
        test_file = Path(__file__).resolve().relative_to(ROOT)
        for path in (REVIEWER_PROMPT, POOL_TURN, *GOVERNANCE_DOCS, test_file):
            with self.subTest(path=path):
                self.assertNotRegex((ROOT / path).read_text(encoding="utf-8"), SMELL_RE)
