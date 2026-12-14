"""Verify V10 cleanroom vocabulary, CLI contract, and static boundary fences."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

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
    def _boundary_root(self) -> Path:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for layer in ("vocab", "contracts", "boxes", "assembly"):
            (root / layer).mkdir()
        (root / "vocab/sample.py").write_text("import os\n", encoding="utf-8")
        return root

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

    def test_production_gates_report_findings_without_a_baseline(self) -> None:
        root = self._boundary_root()
        path = root / "assembly/tool.py"
        path.write_text("CREDENTIAL_ROOTS = ()\nif is_testing:\n    pass\n", encoding="utf-8")
        for gate, scan, line in (
            ("guard-ssot", check_guard_ssot.findings, 1),
            ("no-test-backdoors", check_no_test_backdoors.findings, 2),
        ):
            with self.subTest(gate=gate), redirect_stdout(StringIO()) as output:
                self.assertEqual(plugin_sources.run_gate(gate, scan, ["--root", str(root)]), 1)
                self.assertTrue(output.getvalue().startswith(f"assembly/tool.py:{line}: [{gate}] "))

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

    def test_boundary_fence_skips_gitignored_latin1_sources(self) -> None:
        root = self._boundary_root()
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        (root / ".gitignore").write_text("build/\nignored.py\n", encoding="utf-8")
        (root / "build/stage").mkdir(parents=True)
        for relative in ("build/stage/generated.py", "ignored.py"):
            (root / relative).write_bytes(b"# coding: latin-1\n# caf\xe9\nimport contracts.atlas_contract\n")

        self.assertEqual(check_box_boundaries.scan_repository(root), [])

    def test_boundary_fence_prunes_artifact_directories_without_git(self) -> None:
        root = self._boundary_root()
        for directory in ("build", "dist", ".worktrees"):
            (root / directory).mkdir()
            (root / directory / "generated.py").write_text("import contracts.atlas_contract\n", encoding="utf-8")

        self.assertEqual(check_box_boundaries.scan_repository(root), [])

    def test_boundary_fence_parses_tracked_latin1_sources(self) -> None:
        root = self._boundary_root()
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        relative = "contracts/label.py"
        path = root / relative
        source = b"# -*- coding: latin-1 -*-\nLABEL = 'caf\xe9'\n"
        path.write_bytes(source)
        subprocess.run(["git", "-C", str(root), "add", "--", relative], check=True, capture_output=True)
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        path.write_bytes(source + b"from . import atlas_contract\n")
        issues = check_box_boundaries.scan_repository(root)
        self.assertEqual(
            [(item.file, item.line, item.invariant) for item in issues],
            [(relative, 3, "forbidden retired import 'contracts.atlas_contract'")],
        )

    def test_boundary_fence_caches_box_and_parent_modules_per_scan(self) -> None:
        root = self._boundary_root()
        box = root.resolve() / "boxes/alpha"
        nested = box / "nested"
        package = box / "root_package"
        nested.mkdir(parents=True)
        package.mkdir()
        (package / "__init__.py").touch()
        helper = nested / "local_helper.py"
        helper.touch()
        for name in ("first.py", "second.py"):
            (nested / name).write_text("import root_package\nimport local_helper\n", encoding="utf-8")

        with patch.object(check_box_boundaries, "_sibling_modules", wraps=check_box_boundaries._sibling_modules) as scan:
            self.assertEqual(check_box_boundaries.scan_repository(root), [])
            self.assertEqual(sum(call.args == (box,) for call in scan.call_args_list), 1)
            self.assertEqual(sum(call.args == (nested,) for call in scan.call_args_list), 1)

        helper.unlink()
        self.assertEqual(
            [(issue.file, issue.line, issue.invariant) for issue in check_box_boundaries.scan_repository(root)],
            [(f"boxes/alpha/nested/{name}", 2, "box 'alpha' cannot import 'local_helper'")
             for name in ("first.py", "second.py")],
        )

    def test_boundary_fence_reports_invalid_python_encodings(self) -> None:
        root = self._boundary_root()
        for source in (b"# coding: unknown-codec\n", b"# coding: utf-8\n\n# caf\xe9\n"):
            with self.subTest(source=source):
                (root / "contracts/corrupt.py").write_bytes(source)
                (issue,) = check_box_boundaries.scan_repository(root)
                self.assertEqual((issue.file, issue.line), ("contracts/corrupt.py", 1))
                self.assertIn("cannot read source", issue.invariant)

    def test_boundary_fence_checks_shell_python_heredoc_imports(self) -> None:
        root = self._boundary_root()
        script = root / "publish.sh"
        header = "#!/bin/sh\nset -eu\nexec python3 -B - \"$@\" <<'PY_PUBLISH'\n\n"
        script.write_text(header + "from pathlib import Path\nPY_PUBLISH\n", encoding="utf-8")
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        script.write_text(header + "from contracts import atlas_contract\nPY_PUBLISH\n", encoding="utf-8")
        issues = check_box_boundaries.scan_repository(root)
        self.assertEqual(
            [(item.file, item.line, item.invariant) for item in issues],
            [("publish.sh", 5, "forbidden retired import 'contracts.atlas_contract'")],
        )

    def test_boundary_fence_checks_tab_stripped_heredocs_in_extensionless_shell(self) -> None:
        root = self._boundary_root()
        (root / "publish").write_text(
            '#!/usr/bin/env bash\npython - <<-PY\n\timport boxes.arch_atlas\n\tPY\n'
            'python3 - <<"PY_SYNTAX"\n\nif True\nPY_SYNTAX\n',
            encoding="utf-8",
        )
        retired, syntax = check_box_boundaries.scan_repository(root)
        self.assertEqual((retired.file, retired.line), ("publish", 3))
        self.assertEqual(retired.invariant, "forbidden retired import 'boxes.arch_atlas'")
        self.assertEqual((syntax.file, syntax.line), ("publish", 7))
        self.assertTrue(syntax.invariant.startswith("syntax error:"))

    def test_boundary_fence_keeps_tracked_build_package_in_git_repo(self) -> None:
        root = self._boundary_root()
        subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
        (root / ".gitignore").write_text("/build/\n", encoding="utf-8")
        tracked = root / "contracts/build/task.py"
        tracked.parent.mkdir(parents=True)
        tracked.write_text("import contracts.atlas_contract\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "--", "contracts/build/task.py"], check=True, capture_output=True)
        issues = check_box_boundaries.scan_repository(root)
        self.assertEqual(
            [(item.file, item.line, item.invariant) for item in issues],
            [("contracts/build/task.py", 1, "forbidden retired import 'contracts.atlas_contract'")],
        )

    def test_boundary_fence_handles_shell_line_continuations_and_non_python_heredocs(self) -> None:
        root = self._boundary_root()
        (root / "help.sh").write_text(
            "#!/bin/sh\ncat <<'HELP'\npython3 -B - <<'PY'\n$VARIABLE must be populated.\nPY\nHELP\n",
            encoding="utf-8",
        )
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        (root / "continued.sh").write_text(
            "#!/bin/sh\nexec python3 -B - \\\n<<'PY'\n# comment\nfrom contracts import atlas_contract\nPY\n",
            encoding="utf-8",
        )
        issues = check_box_boundaries.scan_repository(root)
        self.assertEqual(
            [(item.file, item.line, item.invariant) for item in issues],
            [("continued.sh", 5, "forbidden retired import 'contracts.atlas_contract'")],
        )

    def test_isolated_workspace_import_boundaries(self) -> None:
        root = self._boundary_root()
        ws = root / "鱼群模式探索"
        ws.mkdir()
        (ws / "ok.py").write_text("import os\nimport httpx\n", encoding="utf-8")
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        (ws / "bad.py").write_text(
            "import vocab\nfrom contracts import cli_contract\nfrom ..boxes.worktree_occ import engine\n"
            "from ...vocab import ids\n",
            encoding="utf-8",
        )
        (ws / "run.sh").write_text(
            "#!/bin/sh\npython3 - <<'PY'\nimport assembly.bbx_cli\nPY\n",
            encoding="utf-8",
        )
        (root / "scripts").mkdir()
        (root / "scripts/tool.py").write_text("from 鱼群模式探索 import ok\n", encoding="utf-8")
        (root / "assembly/app.py").write_text("import 鱼群模式探索.ok\n", encoding="utf-8")

        issues = check_box_boundaries.scan_repository(root)
        self.assertCountEqual(
            [(item.file, item.line, item.invariant) for item in issues],
            [
                ("鱼群模式探索/bad.py", 1, "isolated workspace '鱼群模式探索' cannot import BBX layer 'vocab'"),
                ("鱼群模式探索/bad.py", 2, "isolated workspace '鱼群模式探索' cannot import BBX layer 'contracts'"),
                (
                    "鱼群模式探索/bad.py",
                    3,
                    "isolated workspace '鱼群模式探索' cannot import BBX layer 'boxes.worktree_occ'",
                ),
                ("鱼群模式探索/bad.py", 4, "relative import escapes isolated workspace '鱼群模式探索'"),
                ("鱼群模式探索/run.sh", 3, "isolated workspace '鱼群模式探索' cannot import BBX layer 'assembly.bbx_cli'"),
                ("scripts/tool.py", 1, "cannot import isolated workspace '鱼群模式探索'"),
                ("assembly/app.py", 1, "cannot import isolated workspace '鱼群模式探索.ok'"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
