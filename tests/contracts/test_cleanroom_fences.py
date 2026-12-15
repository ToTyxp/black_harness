"""Verify V10 cleanroom vocabulary, CLI contract, and static boundary fences."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from contracts import BBX_SUBCOMMANDS, parse_bbx_subcommand_args
from scripts.checks import (
    check_box_boundaries, check_guard_ssot, check_no_test_backdoors, check_review_ssot, plugin_sources,
)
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
        path.write_text("CREDENTIAL_ROOTS = ()\nif is_testing:\n    pass\nmode = 'trunk_final'\n", encoding="utf-8")
        for gate, scan, line in (
            ("guard-ssot", check_guard_ssot.findings, 1),
            ("no-test-backdoors", check_no_test_backdoors.findings, 2),
            ("review-ssot", check_review_ssot.findings, 4),
        ):
            with self.subTest(gate=gate), redirect_stdout(StringIO()) as output:
                self.assertEqual(plugin_sources.run_gate(gate, scan, ["--root", str(root)]), 1)
                self.assertTrue(output.getvalue().startswith(f"assembly/tool.py:{line}: [{gate}] "))

    def _guard_root(self) -> Path:
        root = self._boundary_root()
        (root / "guard-policy.json").write_bytes((ROOT / "guard-policy.json").read_bytes())
        rules = root / "boxes/conductor/rules"
        rules.mkdir(parents=True)
        (rules / "GEMINI.md").write_text(
            "主控的 `update-spec` 返回宿主 `ask`。`merge-main`、`git reset`、`git push`、`gc --apply` 触发 `force_ask`。\n",
            encoding="utf-8",
        )
        (rules / "WORKFLOWS.md").write_text(
            "- **`bbx_update_spec`**：更新规约；主控调用走 `ask`。\n"
            "`bbx_merge_main` 提交 `verified_sha` 触发 `force_ask`。\n"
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

    def test_guard_fence_checks_each_confirmation_list_against_policy(self) -> None:
        root = self._guard_root()
        for name, old, new in (
            ("GEMINI.md", "`ask`", "`force_ask`"),
            ("GEMINI.md", "`merge-main`", "`merge-main`、`status`"),
            ("GEMINI.md", "git reset", "git status"),
            ("WORKFLOWS.md", "bbx_merge_main", "bbx_merge_branch"),
            ("WORKFLOWS.md", "gc --apply", "gc --dry-run"),
        ):
            with self.subTest(name=name, old=old):
                path = root / "boxes/conductor/rules" / name
                original = path.read_text(encoding="utf-8")
                path.write_text(original.replace(old, new), encoding="utf-8")
                issues = check_guard_ssot.scan_repository(root)
                self.assertEqual({item.file for item in issues}, {path.relative_to(root).as_posix()})
                path.write_text(original, encoding="utf-8")

        path = root / "guard-policy.json"
        policy = json.loads(path.read_text())
        policy["host_confirmation"]["ask_bbx"].append("status")
        path.write_text(json.dumps(policy))
        self.assertEqual([item.file for item in check_guard_ssot.scan_repository(root)],
                         ["boxes/conductor/rules/GEMINI.md", "boxes/conductor/rules/WORKFLOWS.md"])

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

    def _review_root(self) -> Path:
        root = self._boundary_root()
        for relative in ("review-policy.json", "boxes/review_engine/modes.py", "boxes/review_engine/envelope.py",
                         "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md",
                         "boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json"):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / relative).read_bytes())
        return root

    def test_review_fence_checks_policy_routes_and_prompt_entries(self) -> None:
        self.assertEqual(check_review_ssot.scan_repository(ROOT), [])
        root = self._review_root()
        router = root / "boxes/review_engine/modes.py"
        envelope = root / "boxes/review_engine/envelope.py"
        prompt = root / "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md"
        router.write_text(router.read_text(encoding="utf-8").replace('"subbranch"', '"other"') + '\n# "subbranch"\n',
                          encoding="utf-8")
        envelope.write_text(envelope.read_text(encoding="utf-8").replace('"incremental"', '"typo"'), encoding="utf-8")
        prompt.write_text(prompt.read_text(encoding="utf-8") + '\n- `extra`：unexpected mode\n', encoding="utf-8")
        issues = check_review_ssot.scan_repository(root)
        self.assertCountEqual([item.file for item in issues],
                              [path.relative_to(root).as_posix() for path in (router, router, envelope, prompt)])
        self.assertIn("subbranch", " ".join(item.invariant for item in issues))
        (root / "review-policy.json").write_text('{"schema_version": 1}')
        self.assertEqual([item.file for item in check_review_ssot.scan_repository(root)], ["review-policy.json"])

    def test_review_fence_checks_required_fields_and_blocking_severities(self) -> None:
        root = self._review_root()
        relative = "boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json"
        path = root / relative
        schema = json.loads(path.read_text(encoding="utf-8"))
        schema["required"].reverse()
        levels = schema["properties"]["issues"]["items"]["properties"]["severity"]["enum"]
        levels.reverse()
        path.write_text(json.dumps(schema))
        self.assertEqual(check_review_ssot.scan_repository(root), [])
        for field, values, extra in (("required_fields", schema["required"], "extra"),
                                     ("blocking_severities", levels, "P2")):
            with self.subTest(field=field):
                values.append(extra)
                path.write_text(json.dumps(schema))
                values.pop()
                issue, = check_review_ssot.scan_repository(root)
                self.assertEqual(issue.file, relative)
                self.assertIn(field, issue.invariant)

    def test_review_fence_reserves_templates_modes_and_envelopes_for_engine(self) -> None:
        root = self._review_root()
        (root / "boxes/worktree_occ").mkdir()
        (root / "assembly/tool.py").write_text(
            'prompt = (directory / "CODE_REVIEW_PROMPT.md").read_text()\n'
            'payload = {"review_mode": mode, "preflight_checks": checks}\n'
            'if mode == "gate_only_skip": pass\n'
            'from boxes.review_engine.envelope import build_envelope as build\n'
            'build(snapshot, route, checks)\n'
        )
        (root / "boxes/worktree_occ/helper.py").write_text(
            'schema = open("prompts/CODE_REVIEW_SCHEMA.json")\n'
            'payload = dict(review_mode=mode, objective=goal, scope=scope)\n'
            'payload = contracts.ReviewEnvelope()\n'
            'evidence = {"review_mode": record.review_mode, "prior_reviewed_sha": sha}\n'
            '# "trunk_final"\n'
            'message = {}\n'
            'message["review_mode"] = record.review_mode\n'
            'message["preflight_checks"] = checks\n'
            'evidence = {}\n'
            'evidence["scope"] = scope\n'
            'payload = {"review_mode": mode}\n'
            'payload["objective"] = goal\n'
        )
        issues = check_review_ssot.scan_repository(root)
        self.assertEqual([(item.file, item.line) for item in issues],
                         [("assembly/tool.py", line) for line in (1, 2, 3, 5)]
                         + [("boxes/worktree_occ/helper.py", line) for line in (1, 2, 3, 8, 12)])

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


if __name__ == "__main__":
    unittest.main()
