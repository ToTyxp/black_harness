"""Verify cleanroom guard policy, check registration, and repository boundaries."""

from __future__ import annotations

import ast
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.checks import check_box_boundaries, check_fast, check_guard_ssot, check_primitives_ssot
from scripts.checks._common import UNRESOLVED_IMPORT, dynamic_modules
from tests.contracts._cleanroom_fence_base import ROOT, CleanroomFenceBase


class CleanroomBoundaryFenceTests(CleanroomFenceBase):
    def _guard_root(self) -> Path:
        root = self._boundary_root()
        (root / "guard-policy.json").write_bytes((ROOT / "guard-policy.json").read_bytes())
        rules = root / "boxes/conductor/rules"
        rules.mkdir(parents=True)
        (rules / "WORKFLOWS.md").write_text(
            "- **`bbx_update_spec`**：更新规约；主控调用走 `ask`。\n"
            "`bbx_merge_main` 提交 `verified_sha` 触发 `force_ask`。\n"
            "`git reset`、`git push` 触发 `force_ask`。\n"
            "`gc` 查看快照，仅主控可用 `gc --apply`（`force_ask`）。\n",
            encoding="utf-8",
        )
        return root

    def test_guard_fence_validates_target_policy_and_git_permissions(self) -> None:
        root = self._guard_root()
        path = root / "guard-policy.json"
        policy = json.loads(path.read_text())
        self.assertEqual(check_guard_ssot.scan_repository(root), [])
        policy["rpc_roles"]["review"]["sandboxes"]["cow"]["allow_git_write"] = True
        for content, reason in (('{"schema_version": 1}', "Invalid guard policy"),
                                (json.dumps(policy), "allow_git_write")):
            with self.subTest(reason=reason):
                path.write_text(content)
                issue, = check_guard_ssot.scan_repository(root)
                self.assertEqual(issue.file, "guard-policy.json")
                self.assertIn(reason, issue.invariant)

    def test_guard_fence_checks_workflow_confirmation_list_against_policy(self) -> None:
        root = self._guard_root()
        path = root / "boxes/conductor/rules/WORKFLOWS.md"
        original = path.read_text(encoding="utf-8")
        for old, new in (
            ("`ask`", "`force_ask`"),
            ("`bbx_merge_main`", "`bbx_merge_main`、`status`"),
            ("git reset", "git status"),
            ("bbx_merge_main", "bbx_merge_branch"),
            ("gc --apply", "gc --dry-run"),
        ):
            with self.subTest(old=old):
                path.write_text(original.replace(old, new), encoding="utf-8")
                issues = check_guard_ssot.scan_repository(root)
                self.assertEqual({item.file for item in issues}, {path.relative_to(root).as_posix()})
                path.write_text(original, encoding="utf-8")

        path = root / "guard-policy.json"
        policy = json.loads(path.read_text())
        policy["host_confirmation"]["ask_bbx"].append("status")
        path.write_text(json.dumps(policy))
        self.assertEqual([item.file for item in check_guard_ssot.scan_repository(root)],
                         ["boxes/conductor/rules/WORKFLOWS.md"])

    def test_guard_fence_reserves_constants_and_rejects_unsafe_sandboxes(self) -> None:
        root = self._guard_root()
        guard = root / "boxes/security_guard/policy.py"
        turn = root / "boxes/codex_runner/turn.py"
        guard.parent.mkdir()
        turn.parent.mkdir()
        guard.write_text("ASK_BBX = policy.ask_bbx\n")
        check = 'if sandbox.get("type") == "dangerFullAccess":\n    raise ValueError()\n'
        turn.write_text(check)
        self.assertEqual(check_guard_ssot.scan_repository(root), [])

        (root / "assembly/tool.py").write_text(
            "ASK_BBX: tuple = ()\nFORCE_ASK_BBX = ()\n"
            "CREDENTIAL_ROOTS, CODEX_SENSITIVE_PATHS = (), ()\n"
            "settings.RELEASE_RULE_FILES = ()\n"
            'params["sandbox"] = "danger-full-access"\n'
        )
        guard.write_text('sandbox = dict(type="dangerFullAccess")\n')
        turn.write_text(check + 'params = {"sandbox": {"type": "dangerFullAccess"}}\n'
                        'enabled = kind == "dangerFullAccess"\n')
        issues = check_guard_ssot.scan_repository(root)
        self.assertEqual([(item.file, item.line) for item in issues],
                         [("assembly/tool.py", line) for line in (1, 2, 3, 3, 4, 5)]
                         + [("boxes/codex_runner/turn.py", line) for line in (3, 4)]
                         + [("boxes/security_guard/policy.py", 1)])

    def test_check_fast_rejects_registration_drift_before_running_checks(self):
        root = self._boundary_root()
        directory = root / "scripts/checks"
        directory.mkdir(parents=True)
        for path in (ROOT / "scripts/checks").glob("check_*.py"):
            (directory / path.name).touch()
        extra = directory / "check_extra.py"
        extra.touch()
        with patch.object(check_fast, "__file__", str(directory / "check_fast.py")), \
                patch.object(check_fast.check_repo_layout, "main") as first, redirect_stdout(StringIO()) as output:
            self.assertEqual(check_fast.main(), 1)
            self.assertIn("check_extra", output.getvalue())
            extra.unlink()
            reduced = tuple(check for check in check_fast.CHECKS if check is not check_box_boundaries)
            with patch.object(check_fast, "CHECKS", reduced):
                self.assertEqual(check_fast.main(), 1)
            self.assertIn("check_box_boundaries", output.getvalue())
            first.assert_not_called()

    def test_host_paths_and_environment_belong_to_runtime_env(self):
        root = self._boundary_root()
        (root / "scripts/checks").mkdir(parents=True)
        (root / "boxes/sample").mkdir()
        (root / "boxes/sample/tool.py").write_text("from pathlib import Path as P\nP.home()\n")
        (root / "scripts/checks/tool.py").write_text(
            "from os import getenv as read\nread('CODEX_HOME')\nos.path.expanduser('~')\n"
        )
        (root / "scripts/tool.sh").write_text(
            "cat <<EOF\nPath.home()\nEOF\npython3 - <<'PY'\nos.environ['BBX_CONFIG_DIR']\nPY\n"
        )
        issues = check_primitives_ssot.scan_repository(root)
        self.assertEqual([(i.file, i.line) for i in issues], [
            ("boxes/sample/tool.py", 2), ("scripts/checks/tool.py", 2),
            ("scripts/checks/tool.py", 3), ("scripts/tool.sh", 5),
        ])
        for issue in issues:
            self.assertIn(check_primitives_ssot.ENV_OWNER, issue.prescription)

    def test_stateful_operations_have_independent_module_owners(self):
        root = self._boundary_root()
        # The release builder can spawn a process but cannot create a session.
        (root / "assembly/build_release.py").write_text(
            "subprocess.Popen(cmd, start_new_session=False)\nsubprocess.Popen(cmd,\n    start_new_session=True)\n"
        )
        issue, = check_primitives_ssot.scan_repository(root)
        self.assertEqual((issue.file, issue.line), ("assembly/build_release.py", 3))
        self.assertIn("start_new_session", issue.invariant)
        for source, operation in (
            ("from subprocess import Popen as spawn\nspawn(cmd)", "Popen"),
            ("asyncio.create_subprocess_exec(cmd)", "create_subprocess_exec"),
            ("asyncio.create_subprocess_shell(cmd)", "create_subprocess_shell"),
            ("run(cmd, **{'start_new_session': True})", "start_new_session"),
            ("os.setsid()", "setsid"), ("run(cmd, preexec_fn=os.setsid)", "setsid"),
            ("asyncio.start_unix_server(handler)", "start_unix_server"),
            ("lock = fcntl.flock\nlock(fd, mode)", "flock"),
            ("tempfile.TemporaryDirectory()", "TemporaryDirectory"),
            ("tempfile.mkdtemp()", "mkdtemp"), ("tempfile.gettempdir()", "gettempdir"),
        ):
            with self.subTest(source=source):
                issue, = check_primitives_ssot.findings("scripts/tool.py", source)
                self.assertIn(operation, issue.invariant)

    def test_scripts_cannot_import_boxes_in_python_or_shell(self):
        root = self._boundary_root()
        (root / "scripts/checks").mkdir(parents=True)
        (root / "scripts/checks/tool.py").write_text(
            "from assembly import container\nfrom boxes import alpha as a\nimport boxes.beta.api\n"
        )
        (root / "scripts/publish-release.sh").write_text(
            "cat <<EOF\nimport boxes.example\nEOF\nexec python3 - <<'PY'\n"
            "from boxes.alpha import api\n__import__('boxes.beta')\nPY\n"
        )
        issues = check_box_boundaries.scan_repository(root)
        self.assertCountEqual([(i.file, i.line) for i in issues], [
            ("scripts/checks/tool.py", 2), ("scripts/checks/tool.py", 3),
            ("scripts/publish-release.sh", 5), ("scripts/publish-release.sh", 6),
        ])
        for issue in issues:
            self.assertIn("scripts/ cannot import", issue.invariant)

    def test_contract_tests_isolate_boxes_and_assembly_per_file(self):
        root = self._boundary_root()
        directory = root / "tests/contracts"
        directory.mkdir(parents=True)
        (directory / "one.py").write_text("import boxes.alpha.api\nfrom boxes.alpha import impl\n")
        (directory / "other.py").write_text("from assembly import container\nfrom tests._support import fixtures\n")
        self.assertEqual(check_box_boundaries.scan_repository(root), [])
        for source, line, message in (
            ("from boxes import alpha as a, beta", 1, "multiple boxes"),
            ("import boxes.alpha\nfrom importlib import import_module as load\nload('boxes.beta.api')",
             3, "multiple boxes"),
            ("import assembly.container\nfrom boxes import alpha", 2, "mixes assembly"),
            ("import boxes.beta\nfrom assembly import container", 2, "mixes assembly"),
            ("from tests.assembly.fixtures import change", 1, "tests.assembly"),
            ("from .. import assembly", 1, "tests.assembly"),
            ("from tests import assembly as support", 1, "tests.assembly"),
            ("importlib.import_module('..assembly.fixtures', __package__)", 1, "tests.assembly"),
        ):
            with self.subTest(source=source):
                (directory / "_helper.py").write_text(source)
                issue, = check_box_boundaries.scan_repository(root)
                self.assertEqual((issue.file, issue.line), ("tests/contracts/_helper.py", line))
                self.assertIn(message, issue.invariant)

    def test_only_check_fast_can_import_peer_checks(self):
        root = self._boundary_root()
        directory = root / "scripts/checks"
        directory.mkdir(parents=True)
        source = """import check_other
from . import check_other as other
from scripts.checks import check_other
from scripts.checks.check_other import main
from importlib import import_module as load
load("scripts.checks.check_other")
load(".check_other", __spec__.parent)
load(".check_other", package=unknown)
from ._common import Finding
"""
        for name in ("check_fast.py", "check_example.py"):
            (directory / name).write_text(source, encoding="utf-8")
        self.assertCountEqual([(issue.file, issue.line) for issue in check_box_boundaries.scan_repository(root)],
                              [("scripts/checks/check_example.py", line) for line in (1, 2, 3, 4, 6, 7, 8)])

    def test_relative_dynamic_import_preserves_unresolved_target(self):
        parts = Path("scripts/checks/check_example.py").parts
        for package, expected in (
            ("__spec__.parent", ["scripts.checks.check_other"]),
            ("other.parent", [UNRESOLVED_IMPORT, ".check_other"]),
        ):
            with self.subTest(package=package):
                call = ast.parse(f'import_module(".check_other", package={package})', mode="eval").body
                self.assertCountEqual(dynamic_modules(parts, call, "import_module"), expected)

    def test_test_leaves_cannot_be_imported_by_any_module(self):
        root = self._boundary_root()
        directory = root / "tests/contracts"
        directory.mkdir(parents=True)
        source = """import tests.assembly.test_example
from tests.contracts.test_example import helper
from . import test_example as example
import importlib
importlib.import_module("tests.contracts.test_example")
from importlib import import_module as load
load("tests.assembly.test_example")
importlib.import_module(".test_example", "tests.contracts")
load(name="..assembly.test_example", package=__package__)
load("._occ_test_base", __package__)
from tests.contracts import _occ_test_base
from tests._support.fixtures import change
"""
        for name in ("test_consumer.py", "_support.py"):
            (directory / name).write_text(source, encoding="utf-8")
        (root / "tool.py").write_text("from tests.assembly import test_example as example\n", encoding="utf-8")
        issues = check_box_boundaries.scan_repository(root)
        self.assertCountEqual(
            [(issue.file, issue.line) for issue in issues],
            [("tool.py", 1)] + [(f"tests/contracts/{name}", line)
                                for name in ("test_consumer.py", "_support.py") for line in (1, 2, 3, 5, 7, 8, 9)],
        )
        for issue in issues:
            self.assertIn("forbidden test leaf import", issue.invariant)

    def test_box_import_graph_resolves_package_members_individually(self) -> None:
        root = self._boundary_root()
        box = root / "boxes/alpha"
        box.mkdir()
        (box / "__init__.py").write_text("from .api import run\n")
        (box / "api.py").write_text("from . import _helper as h, _other\ndef run(): pass\n")
        (box / "_other.py").touch()
        helper = box / "_helper.py"
        helper.touch()
        self.assertEqual(check_box_boundaries.scan_repository(root), [])
        helper.write_text("async def call():\n    from . import api\n")
        delayed, cycle = check_box_boundaries.scan_repository(root)
        self.assertEqual((delayed.file, delayed.line), ("boxes/alpha/_helper.py", 2))
        self.assertIn("delayed intra-box import", delayed.invariant)
        self.assertIn("import cycle", cycle.invariant)
        self.assertIn("boxes.alpha.api", cycle.invariant)
        self.assertNotIn("'boxes.alpha'", cycle.invariant)
        helper.write_text("from . import run\n")
        cycle, = check_box_boundaries.scan_repository(root)
        self.assertIn("'boxes.alpha'", cycle.invariant)

    def test_contract_top_level_allows_only_initializer_and_standard_packages(self) -> None:
        root = self._boundary_root()
        (root / "contracts/__init__.py").touch()
        for package in ("primitives", "policies", "ports", "cli"):
            (root / "contracts" / package / "example.py").touch()
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        invalid = ("contracts/legacy.py", "contracts/notes.txt", "contracts/extra/__init__.py",
                   "contracts/unknown/nested/module.py")
        for relative in invalid:
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        issues = check_box_boundaries.scan_repository(root)
        self.assertCountEqual([issue.file for issue in issues], invalid)

    def test_contract_imports_follow_package_order(self) -> None:
        root = self._boundary_root()
        for package, source in (
            ("primitives", "from ..policies import config"),
            ("policies", "from contracts import ports"),
            ("ports", "import contracts.cli.commands"),
            ("cli", "from ..ports import sample_contract"),
        ):
            (root / "contracts" / package / "example.py").write_text(source)
        issues = check_box_boundaries.scan_repository(root)
        self.assertCountEqual([issue.file for issue in issues],
                              [f"contracts/{name}/example.py" for name in ("primitives", "policies", "ports")])

    def test_dynamic_imports_follow_layer_and_box_boundaries(self) -> None:
        root = self._boundary_root()
        (root / "boxes/sample").mkdir()
        cases = {
            "vocab/sample.py": ("json", "contracts.primitives"),
            "contracts/primitives/sample.py": ("vocab", "contracts.policies"),
            "contracts/policies/sample.py": ("contracts.primitives", "contracts.cli"),
            "contracts/ports/sample.py": ("contracts.policies", "contracts.cli"),
            "contracts/cli/sample.py": ("contracts.ports", "boxes.sample"),
            "boxes/sample/core.py": ("boxes.sample.helper", "boxes.other"),
            "assembly/sample.py": ("boxes.sample", "external_package"),
        }
        for file, (allowed, forbidden) in cases.items():
            (root / file).write_text(
                "import importlib\n"
                "from importlib import import_module as load\n"
                f"load({allowed!r})\n"
                f"importlib.import_module({forbidden!r})\n"
                f"__import__(name={forbidden!r})\n"
                "load(target)\n"
            )
        issues = check_box_boundaries.scan_repository(root)
        self.assertCountEqual([(issue.file, issue.line) for issue in issues],
                              [(file, line) for file in cases for line in (4, 5, 6)])

    def test_extensionless_python_hooks_follow_box_boundaries(self) -> None:
        root = self._boundary_root()
        hooks = root / "boxes/worktree_occ/hooks"
        hooks.mkdir(parents=True)
        (hooks / "rules.py").write_text("def check(): pass\n")
        header = "#!/usr/bin/env python3\nfrom rules import check\nimport importlib\n"
        (hooks / "pre-commit").write_text(header + "importlib.import_module('rules')\n")
        (hooks / "commit-msg").write_text(header + "__import__('boxes.worktree_occ.hooks.rules')\n")
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        (hooks / "pre-commit").write_text(header + "importlib.import_module('boxes.other')\n")
        (hooks / "commit-msg").write_text(header + "__import__('boxes.other')\n")
        self.assertCountEqual(
            [(issue.file, issue.line, issue.invariant) for issue in check_box_boundaries.scan_repository(root)],
            [(f"boxes/worktree_occ/hooks/{hook}", 4, "box 'worktree_occ' cannot import 'boxes.other'")
             for hook in ("pre-commit", "commit-msg")],
        )

    def test_dynamic_fromlist_checks_contract_levels_and_unresolved_members(self) -> None:
        root = self._boundary_root()
        (root / "contracts/policies/sample.py").write_text(
            "__import__('contracts', fromlist=['primitives', 'policies'])\n"
            "__import__('contracts', None, None, ())\n"
            "__import__('contracts', fromlist=['primitives', 'cli'])\n"
            "__import__('contracts', None, None, ('ports',))\n"
            "__import__('contracts', fromlist=members)\n"
            "__import__('contracts', None, None, ['primitives', member])\n"
        )
        self.assertCountEqual(
            [(issue.line, issue.invariant) for issue in check_box_boundaries.scan_repository(root)],
            [(3, "contracts/policies/ cannot import 'contracts.cli'"),
             (4, "contracts/policies/ cannot import 'contracts.ports'"),
             (5, "contracts/ cannot import '<unresolved dynamic import>'"),
             (6, "contracts/ cannot import '<unresolved dynamic import>'")],
        )

    def test_box_boundaries_and_gates_catch_planted_violations(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for layer in ("vocab", "contracts/ports", "boxes/alpha", "boxes/beta", "boxes/conductor", "assembly"):
                (root / layer).mkdir(parents=True)
            (root / "vocab/x.py").write_text("import os\n", encoding="utf-8")
            (root / "contracts/ports/c.py").write_text("from boxes.alpha import impl\n", encoding="utf-8")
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

    def test_retired_imports_are_forbidden_across_repository(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = (
                ("assembly/ui.py", "from boxes import observer_ui", "boxes.observer_ui"),
                ("assembly/status.py", "from contracts.ports import observer_contract", "contracts.ports.observer_contract"),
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
        relative = "contracts/cli/label.py"
        path = root / relative
        source = b"# -*- coding: latin-1 -*-\nLABEL = 'caf\xe9'\n"
        path.write_bytes(source)
        subprocess.run(["git", "-C", str(root), "add", "--", relative], check=True, capture_output=True)
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

        path.write_bytes(source + b"from .. import atlas_contract\n")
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
                (root / "contracts/cli/corrupt.py").write_bytes(source)
                (issue,) = check_box_boundaries.scan_repository(root)
                self.assertEqual((issue.file, issue.line), ("contracts/cli/corrupt.py", 1))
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

    def test_shell_python_heredocs_follow_layer_boundaries(self) -> None:
        root = self._boundary_root()
        hooks = root / "boxes/sample/hooks"
        hooks.mkdir(parents=True)
        (hooks / "helper.py").touch()
        cases = {
            "vocab/run.sh": ("json", "contracts.ports"),
            "contracts/policies/run.sh": ("contracts.primitives", "contracts.cli"),
            "boxes/sample/hooks/run": ("helper", "boxes.other"),
            "assembly/run.sh": ("boxes.sample", "external_package"),
        }
        for file, (allowed, forbidden) in cases.items():
            (root / file).write_text(
                "#!/bin/sh\npython3 - <<'PY'\nimport importlib\n"
                f"__import__({allowed!r})\n"
                f"importlib.import_module({forbidden!r})\n"
                "__import__(target)\nPY\n"
            )
        self.assertCountEqual(
            [(issue.file, issue.line) for issue in check_box_boundaries.scan_repository(root)],
            [(file, line) for file in cases for line in (5, 6)],
        )

    def test_shell_python_heredocs_do_not_count_as_modules(self) -> None:
        root = self._boundary_root()
        (root / "vocab/sample.py").unlink()
        (root / "vocab/run.sh").write_text("python3 - <<'PY'\nimport json\nPY\n")
        issue, = check_box_boundaries.scan_repository(root)
        self.assertEqual(issue.invariant, "zero Python modules scanned across V10 layers")

        box = root / "boxes/sample"
        box.mkdir()
        (box / "helper.py").touch()
        (box / "run.sh").write_text("python3 - <<'PY'\ndef run():\n    import helper\nPY\n")
        self.assertEqual(check_box_boundaries.scan_repository(root), [])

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
        tracked = root / "contracts/cli/build/task.py"
        tracked.parent.mkdir(parents=True)
        tracked.write_text("import contracts.atlas_contract\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(root), "add", "--", "contracts/cli/build/task.py"], check=True, capture_output=True)
        issues = check_box_boundaries.scan_repository(root)
        self.assertEqual(
            [(item.file, item.line, item.invariant) for item in issues],
            [("contracts/cli/build/task.py", 1, "forbidden retired import 'contracts.atlas_contract'")],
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


if __name__ == "__main__":
    unittest.main()
