"""Verify V10 cleanroom vocabulary, CLI contract, and static boundary fences."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from contracts import BBX_SUBCOMMANDS, parse_bbx_subcommand_args
from scripts.checks import check_box_boundaries, check_guard_ssot, check_no_test_backdoors, plugin_sources
from vocab import (
    CHILD_WORKTREES_DIR,
    WORKTREE_ROOT_PREFIX,
    BbxError,
    parse_branch_ref,
    parse_commit_oid,
    parse_run_id,
    parse_slice_id,
)

ROOT = Path(__file__).resolve().parents[2]


class CleanroomFenceTests(unittest.TestCase):
    def test_vocab_validators_and_errors(self) -> None:
        self.assertEqual(parse_run_id("run_01"), "run_01")
        self.assertEqual(parse_slice_id("s1-guard"), "s1-guard")
        self.assertEqual(parse_branch_ref("feat/v10"), "refs/heads/feat/v10")
        self.assertEqual(parse_commit_oid("a" * 40), "a" * 40)
        with self.assertRaises(BbxError):
            parse_branch_ref("main")

    def test_worktree_layout_reserves_child_directory_as_run_id(self) -> None:
        self.assertEqual(WORKTREE_ROOT_PREFIX, ".bbx-worktrees-")
        self.assertEqual(CHILD_WORKTREES_DIR, "children")
        for run_id in (CHILD_WORKTREES_DIR, CHILD_WORKTREES_DIR.upper()):
            with self.subTest(run_id=run_id):
                with self.assertRaises(BbxError) as raised:
                    parse_run_id(run_id)
                self.assertEqual(raised.exception.code, "BAD_RUN_ID")

    def test_cli_contract_excludes_legacy_air_flags(self) -> None:
        self.assertNotIn("atlas", BBX_SUBCOMMANDS)
        self.assertNotIn("autopilot", BBX_SUBCOMMANDS)
        self.assertNotIn("retry-report", BBX_SUBCOMMANDS)
        self.assertIn("exec", BBX_SUBCOMMANDS)
        for spec in BBX_SUBCOMMANDS.values():
            flags = {opt.flag for opt in spec.options}
            self.assertNotIn("--backend", flags)
        opts, pos = parse_bbx_subcommand_args("status", ["--pool"])
        self.assertEqual(opts, {"--pool": ""})
        self.assertEqual(pos, [])

    def test_production_source_discovery_is_nonempty(self) -> None:
        discovered = list(plugin_sources.sources(ROOT))
        self.assertGreaterEqual(len(discovered), 8)

    def test_box_boundaries_and_gates_catch_planted_violations(self) -> None:
        self.assertEqual(check_box_boundaries.scan_repository(ROOT), [])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for layer in ("vocab", "contracts", "boxes/alpha", "boxes/beta", "boxes/conductor", "assembly"):
                (root / layer).mkdir(parents=True)
            (root / "vocab/x.py").write_text("import os\n", encoding="utf-8")
            (root / "contracts/c.py").write_text("from boxes.alpha import impl\n", encoding="utf-8")
            (root / "boxes/alpha/impl.py").write_text(
                "from boxes.beta import other\nCREDENTIAL_ROOTS = ('~/.ssh',)\nif is_testing:\n    pass\n",
                encoding="utf-8",
            )
            (root / "boxes/beta/other.py").write_text("FLAG = '--backend'\n", encoding="utf-8")
            (root / "boxes/conductor/bad.py").write_text("X = 1\n", encoding="utf-8")

            boundary_issues = check_box_boundaries.scan_repository(root)
            messages = "\n".join(item.invariant for item in boundary_issues)
            self.assertIn("boxes/conductor must be a 0-line-Python", messages)
            self.assertIn("contracts/ cannot import 'boxes.alpha'", messages)
            self.assertIn("box 'alpha' cannot import 'boxes.beta'", messages)
            self.assertIn("legacy --backend flag is forbidden", messages)

            ssot_issues = list(
                check_guard_ssot.findings("boxes/alpha/impl.py", (root / "boxes/alpha/impl.py").read_text())
            )
            self.assertEqual(len(ssot_issues), 1)
            backdoor_issues = list(
                check_no_test_backdoors.findings("boxes/alpha/impl.py", (root / "boxes/alpha/impl.py").read_text())
            )
            self.assertEqual(len(backdoor_issues), 1)

    def test_retired_imports_are_forbidden_across_repository(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = (
                ("assembly/build_release.py", "from boxes import posthoc_steward", "boxes.posthoc_steward"),
                ("assembly/steward_cli.py", "import boxes.arch_atlas.engine", "boxes.arch_atlas.engine"),
                ("assembly/main.py", "from . import steward_cli", "assembly.steward_cli"),
                ("contracts/__init__.py", "from . import atlas_contract", "contracts.atlas_contract"),
                ("boxes/arch_atlas/client.py", "import boxes.arch_atlas", "boxes.arch_atlas"),
                ("scripts/tool.py", "from contracts import atlas_contract as atlas", "contracts.atlas_contract"),
                ("tests/test_tool.py", "from assembly.steward_cli import main", "assembly.steward_cli"),
                ("tool.py", "from boxes.posthoc_steward import cli", "boxes.posthoc_steward"),
                ("hooks/check", "#!/usr/bin/env python3\nimport boxes.arch_atlas", "boxes.arch_atlas"),
            )
            (root / "vocab").mkdir()
            for relative, source, _ in cases:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(source + "\n", encoding="utf-8")
            issues = check_box_boundaries.scan_repository(root)
            self.assertCountEqual(
                [(item.file, item.invariant) for item in issues],
                [(relative, f"forbidden retired import {module!r}") for relative, _, module in cases],
            )


if __name__ == "__main__":
    unittest.main()
