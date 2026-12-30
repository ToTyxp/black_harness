"""Verify V10 cleanroom vocabulary, CLI contract, and static boundary fences."""

from __future__ import annotations

import ast
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from contracts.cli.cli_contract import BBX_SUBCOMMANDS, parse_bbx_subcommand_args
from scripts.checks import (
    check_box_boundaries, check_docs_and_notes, check_fast, check_guard_ssot, check_handoff_contracts, check_hardcoding_ssot,
    check_no_test_backdoors, check_primitives_ssot, check_review_ssot, plugin_sources,
)
from scripts.checks._common import UNRESOLVED_IMPORT, dynamic_modules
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
    def test_core_test_files_exist(self) -> None:
        for path in (
            "tests/assembly/test_handoff_integrity_scenarios.py",
            "tests/contracts/test_port_conformance.py",
            "tests/contracts/test_codex_protocol_schema.py",
            "tests/contracts/test_runtime_env.py",
            "tests/contracts/test_vocab_protocol.py",
            "tests/contracts/test_receipt_contract.py",
            "tests/contracts/test_test_runner.py",
        ):
            with self.subTest(path=path):
                self.assertTrue((ROOT / path).is_file(), path)

    def _boundary_root(self) -> Path:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for layer in ("vocab", "contracts", "boxes", "assembly"):
            (root / layer).mkdir()
        for package in ("primitives", "policies", "ports", "cli"):
            (root / "contracts" / package).mkdir()
        (root / "vocab/sample.py").write_text("import os\n", encoding="utf-8")
        return root

    def test_conductor_links_must_resolve_inside_plugin_even_without_budget(self) -> None:
        root = self._boundary_root().resolve()
        (root / "doc-budgets.json").write_text("{}")
        rules = root / "boxes/conductor/rules"
        rules.mkdir(parents=True)
        (rules.parent / "guide.md").touch()
        (root / "docs").mkdir()
        (root / "docs/design.md").touch()
        (rules / "alias.md").symlink_to("../../../docs/design.md")
        (rules / "entry.md").write_text(
            "- [Guide](../guide.md#usage) `src/search.py` `scratch/`\n"
            "- [Design](../../../docs/design.md)\n"
            "- [Alias](alias.md)\n"
            "- [Missing](missing.md)\n"
        )
        self.assertEqual(
            [(gate, item.file, item.line) for gate, item in check_docs_and_notes._fast_findings(root)],
            [("local-link", "boxes/conductor/rules/entry.md", line) for line in (2, 3, 4)],
        )

    def test_conductor_examples_only_skip_inline_path_checks(self) -> None:
        root = self._boundary_root().resolve()
        guide = "boxes/conductor/guide.md"
        (root / guide).parent.mkdir()
        (root / "doc-budgets.json").write_text(json.dumps({guide: {"max_lines": 1}}))
        example = "`src/search.py` and `scratch/`"
        (root / guide).write_text(f"Example paths include {example}\nand provenance.\n")
        (root / "README.md").write_text(example)
        self.assertCountEqual(
            [(gate, item.file) for gate, item in check_docs_and_notes._fast_findings(root)],
            [("doc-budget", guide), ("md-wrap", guide), ("concrete-terms", guide),
             ("inline-path", "README.md"), ("inline-path", "README.md")],
        )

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

    def test_backdoor_fence_skips_javascript_comments_without_hiding_controls(self):
        clean = ("// is_testing and PYTEST_CURRENT_TEST\n"
                 "const ready = true; // BBX_SELFTEST\n"
                 "/* unittest.mock\n   is_testing */ const value = 1; /* BBX_SELFTEST */\n"
                 "const name = 'safe'; // unittest.mock\n")
        controls = ("const url = 'https://example.org'; is_testing(); // BBX_SELFTEST\n"
                    "/* PYTEST_CURRENT_TEST\n   is_testing */ const flag = process.env['BBX_SELFTEST'];\n"
                    "const text = `// example`; PYTEST_CURRENT_TEST; // is_testing\n"
                    "unittest./* BBX_SELFTEST */mock();\n")
        for file in ("assembly/tool.js", "assembly/tool.mjs", "assembly/tool.cjs", "assembly/tool.ts",
                     "assembly/hooks/pre-commit"):
            with self.subTest(file=file):
                header = "#!/usr/bin/env node\n" if "/hooks/" in file else ""
                scan = check_no_test_backdoors.findings
                self.assertFalse(list(scan(file, header + clean)))
                issues = list(scan(file, header + controls))
                offset = header.count("\n")
                self.assertEqual([(i.line - offset, i.invariant) for i in issues], [
                    (1, "production code uses is_testing"),
                    (3, "production code uses BBX_SELFTEST"),
                    (4, "production code uses PYTEST_CURRENT_TEST"),
                    (5, "production code uses unittest.mock"),
                ])

    def test_backdoor_fence_scans_javascript_after_quoted_comment_delimiters(self):
        root = self._boundary_root()
        path = root / "assembly/tool.mjs"
        path.write_text('const start = "/*"; BBX_SELFTEST; const end = "*/"; // is_testing\n'
                        'const pattern = /https?:\\/\\//; is_testing(); // PYTEST_CURRENT_TEST\n',
                        encoding="utf-8")
        issues = plugin_sources.scan_sources(root, check_no_test_backdoors.findings)
        self.assertEqual([(i.file, i.line, i.invariant) for i in issues], [
            ("assembly/tool.mjs", 1, "production code uses BBX_SELFTEST"),
            ("assembly/tool.mjs", 2, "production code uses is_testing"),
        ])

    def test_hardcoding_fence_folds_literals_and_reserves_layout_without_claiming_wire_keys(self):
        file = "boxes/sample/tool.py"
        for source in (
            "MAX_BLOB_BYTES = 2 * 1024 * 1024", "MIB = 1 << 20\nlimit = 2 * MIB", "if size > 2 ** 21: pass",
            "version = (0, 6 * 8)", "sys.exit(120 + 4)", "exit_code = 75",
            "TURN_TIMEOUT_EXIT_CODE = 125", "MIN_JJ_VERSION = (0, 49)",
            "policy = root / ('approval_' + 'policy.json')", "lock = '.policy.lock'",
            "root / 'runs'", "root.joinpath('leases')", "state.subdir('slices')", "root / 'gate-slots'",
            "state.subdir('jj', create=True)", "state.records('jj')", "state.iter_records_with_mtime('jj')",
            "state.subdir(name='jj')", "state.records(name='runs')", "state.iter_records_with_mtime(name='merges')",
            "open('.git/bbx/requests/one')", "JOBS_SUBDIR = 'jobs'",
        ):
            with self.subTest(source=source):
                issue, = check_hardcoding_ssot.findings(file, source)
                self.assertEqual(issue.line, len(source.splitlines()))
        clean = ("from vocab import JJ_SUBDIR, JOBS_SUBDIR, TURN_TIMEOUT_EXIT_CODE\n"
                 "state.subdir(JJ_SUBDIR)\nsubprocess.run(['jj', '--version'])\n"
                 "root / JOBS_SUBDIR\npayload = {'runs': result['slices'], 'jobs': data.get('jobs')}\n"
                 "sys.exit(TURN_TIMEOUT_EXIT_CODE)\nmask = 1 << 1000000000")
        self.assertFalse(list(check_hardcoding_ssot.findings(file, clean)))
        owner = check_hardcoding_ssot.PROTOCOL_OWNER
        self.assertFalse(list(check_hardcoding_ssot.findings(owner, (ROOT / owner).read_bytes())))

    def test_hardcoding_fence_requires_validated_policy_fields(self):
        root = self._boundary_root()
        path = root / "assembly/tool.py"
        path.write_text("metrics.get('elapsed', 0)\npolicy.timeouts['turn_sec']\n"
                        "limits.get('max_blob_bytes', 4096)\ntimeouts.get('turn_sec', 600)\n"
                        "getattr(budget, 'window_rounds', 1)\npolicy.get('branch_max_rounds') or 5\n"
                        "NESTED_SHELL_MAX_DEPTH = 3\n")
        self.assertEqual([i.line for i in check_hardcoding_ssot.scan_repository(root)], [3, 4, 5, 6, 7])
        path.write_text("invalid (")
        issue, = check_hardcoding_ssot.scan_repository(root)
        self.assertIn("cannot scan source", issue.invariant)

    def test_gate_execution_policy_fields(self):
        file = "boxes/example/tool.py"
        budgets = ("idle_timeout_sec", "wall_timeout_sec", "queue_timeout_sec", "max_host_slots")
        for key in budgets:
            with self.subTest(budget=key):
                for source in (f"configure({key}=2 * 6)", f"{key.upper()} = 12"):
                    issue, = check_hardcoding_ssot.findings(file, source)
                    self.assertEqual(issue.invariant, f"hardcoded {key}")
                clean = f"configure({key}=rules.gate_execution.{key})"
                self.assertFalse(list(check_hardcoding_ssot.findings(file, clean)))
        for key in (*budgets, "gate_execution"):
            with self.subTest(field=key):
                for source in (f"policy.get('{key}', None)", f"value = policy.{key} or defaults"):
                    issue, = check_hardcoding_ssot.findings(file, source)
                    self.assertEqual(issue.invariant, f"hardcoded policy default for {key}")

    def test_pool_and_denied_subpath_policy_fields(self):
        file = "boxes/example/tool.py"
        pool = ("max_threads", "max_depth", "max_active_turns", "max_active_worker_turns", "soft_max_rss_mb")
        budgets = (*pool, "detach_sec", "stalled_detach_sec", "detach_timeout_sec", "stalled_detach_timeout_sec")
        for key in pool:
            with self.subTest(keyword=key):
                issue, = check_hardcoding_ssot.findings(file, f"configure({key}=2 * 6)")
                self.assertIn(key, issue.invariant)
                self.assertFalse(list(check_hardcoding_ssot.findings(file, f"configure({key}=policy.pool.{key})")))
        for key in budgets:
            with self.subTest(budget=key):
                issue, = check_hardcoding_ssot.findings(file, f"{key.upper()} = 2 * 6")
                self.assertIn(key, issue.invariant)
        for key in (*budgets, "pool", "non_coordinator_denied_subpaths"):
            with self.subTest(field=key):
                issue, = check_hardcoding_ssot.findings(file, f"policy.get('{key}', None)")
                self.assertIn(key, issue.invariant)
        self.assertTrue(list(check_hardcoding_ssot.findings(file, "value = policy.pool or defaults")))
        self.assertTrue(list(check_hardcoding_ssot.findings(file, "if policy.get('max_depth') or 1: pass")))
        self.assertFalse(list(check_hardcoding_ssot.findings(file, "if args.pool or args.repo is None: pass")))

    def test_policy_defaults_distinguish_truth_tests_from_value_selection(self):
        file = "boxes/sample/tool.py"
        for source in (
            "if args.pool or args.verbose: pass",
            "while pool or ready(): break",
            "if args.pool or args.repo is None or args.force: pass",
            "if not (args.pool or args.local): pass",
            "if enabled and (args.pool or args.local): pass",
            "mode = 'on' if args.pool or args.local else 'off'",
            "assert args.pool or args.local",
            "selected = [x for x in items if x.pool or x.local]",
            "enabled = bool(args.pool or args.local)",
        ):
            with self.subTest(condition=source):
                self.assertFalse(list(check_hardcoding_ssot.findings(file, source)))
        for source, key in (
            ("value = policy.pool or defaults", "pool"),
            ("configure(policy['pool'] or {})", "pool"),
            ("value = (policy.pool or defaults) if enabled else None", "pool"),
            ("if policy.get('max_depth') or 1: pass", "max_depth"),
            ("if policy.pool or {}: pass", "pool"),
            ("if policy.get('pool', {}) or ready(): pass", "pool"),
        ):
            with self.subTest(default=source):
                issue, = check_hardcoding_ssot.findings(file, source)
                self.assertEqual(issue.invariant, f"hardcoded policy default for {key}")

    def test_observer_diagnostic_fields_require_member_access(self):
        file = "bbx-observer/core.mjs"
        clean = ('const fields = ["message"];\n'
                 "const keys = [ 'stderr' ];\n"
                 'send(["message"], [["stderr"]]);\n'
                 'function fieldsForError() { return ["message"]; }\n'
                 'const labels = ok ? ["message"] : ["stderr"];\n'
                 'if (err["message"] === "UNAVAILABLE") return ["stderr"];\n')
        self.assertFalse(list(check_hardcoding_ssot.findings(file, clean)))
        reads = ('return err["message"];\n'
                 "return err?.['stderr'];\n"
                 'return errors[0]["message"];\n'
                 'return getError()["stderr"];\n'
                 'return err /* detail */ [ /* field */ "message" ];\n'
                 'return `${err.message}`;\n')
        self.assertEqual([i.line for i in check_hardcoding_ssot.findings(file, reads)],
                         [1, 2, 3, 4, 5, 6])

    def test_hardcoding_fence_rejects_silent_catches_and_raw_diagnostics(self):
        for file in ("bbx-observer/core.mjs", "bbx-observer/app.js", "bbx-observer/bin/bbx-observer"):
            with self.subTest(file=file):
                source = ("// catch {} and err.message\nconst text = 'stderr';\n"
                          "try {} catch (err) { /* ignore */ }\ntry {} catch {\n}\n"
                          "return {error: err.message};\nreturn error?.stderr;\n"
                          "query().catch(() => {});\nreturn err['message'];\n"
                          "if (error.message === 'POOL_UNREACHABLE') return {error: 'POOL_UNREACHABLE'};\n"
                          "return errors[0]?.message;")
                self.assertCountEqual([i.line for i in check_hardcoding_ssot.findings(file, source)],
                                      [3, 4, 6, 7, 8, 9, 11])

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

    def test_handoff_and_review_fences_accept_repository(self) -> None:
        for gate in (check_handoff_contracts, check_review_ssot):
            with self.subTest(gate=gate.__name__):
                self.assertEqual(gate.scan_repository(ROOT), [])

    def _handoff_root(self) -> Path:
        root = self._boundary_root()
        (root / "contracts/ports/sample_contract.py").write_text(
            "@dataclass(frozen=True)\n"
            "class Receipt:\n    ok: bool\n"
            "class SamplePort(Protocol):\n"
            "    def lookup(self, repo, /, key, *, limit=1) -> Mapping[str, Receipt]: ...\n"
            "    def finish(self, *, identity): ...\n"
            "    def verify(self, repo) -> Receipt: ...\n"
            "class LogPort(typing.Protocol):\n"
            "    def emit(self, event): ...\n"
        )
        box = root / "boxes/sample"
        box.mkdir()
        (box / "base.py").write_text("class Base:\n    def finish(self, *, identity): pass\n")
        (box / "engine.py").write_text(
            "from .base import Base\n"
            "from .helpers import verify\n"
            "class SampleEngine(Base):\n"
            "    def lookup(self, repo, key, *, limit=1, extra=None): pass\n"
            "    verify = staticmethod(verify)\n"
            "class Writer(LogPort):\n"
            "    def emit(self, event, debug=False): pass\n"
        )
        (box / "helpers.py").write_text("def verify(repo, *, strict=False): pass\n")
        (root / "assembly/container.py").write_text(
            "class RuntimeContainer:\n"
            "    service: SampleEngine\n"
            "    sink: LogPort\n"
            "    def stop(self): self.service.finish(identity=0)\n"
            "def make():\n"
            "    writer = Writer()\n"
            "    writer.emit(42)\n"
        )
        (root / "assembly/caller.py").write_text(
            "def run(rt: RuntimeContainer, port: SamplePort):\n"
            "    alias = rt.service\n"
            "    alias.lookup(repo, key=1, limit=2)\n"
            "    port.finish(identity=1)\n"
            "    rt.sink.emit(event=1)\n"
            "    build_runtime().service.verify(repo)\n"
        )
        return root

    def test_handoff_fence_reparses_unchanged_sources_on_each_scan(self) -> None:
        root = self._handoff_root()
        self.assertEqual(check_handoff_contracts.scan_repository(root), [])
        with patch.object(check_handoff_contracts.ast, "parse", wraps=check_handoff_contracts.ast.parse) as parse:
            self.assertEqual(check_handoff_contracts.scan_repository(root), [])
        parsed = {call.args[1] for call in parse.call_args_list}
        for path in ("contracts/ports/sample_contract.py", "boxes/sample/engine.py", "assembly/caller.py"):
            self.assertIn(path, parsed)

    def test_handoff_fence_binds_assembly_calls_to_declared_ports(self) -> None:
        root = self._handoff_root()
        self.assertEqual(check_handoff_contracts.scan_repository(root), [])
        caller = root / "assembly/caller.py"
        original = caller.read_text()
        for call, method in (
            ("rt.service.private()", "SamplePort.private"),
            ("rt.missing.lookup()", "RuntimeContainer.missing"),
            ("rt.stop(1)", "RuntimeContainer.stop"),
            ("alias.lookup(repo)", "SamplePort.lookup"),
            ("alias.lookup(repo, 1, 2)", "SamplePort.lookup"),
            ("alias.lookup(repo, 1, extra=None)", "SamplePort.lookup"),
            ("alias.lookup(repo=repo, key=1)", "SamplePort.lookup"),
            ("alias.lookup(repo, 1, key=2)", "SamplePort.lookup"),
            ("port.finish(1)", "SamplePort.finish"),
            ("rt.sink.emit()", "LogPort.emit"),
            ("Writer().emit(debug=False)", "LogPort.emit"),
            ("build_runtime().service.verify(repo, strict=False)", "SamplePort.verify"),
        ):
            with self.subTest(call=call):
                caller.write_text(original + f"    {call}\n")
                issue, = check_handoff_contracts.scan_repository(root)
                self.assertEqual((issue.file, issue.line), ("assembly/caller.py", 7))
                self.assertIn(method, issue.invariant)
        caller.write_text(
            "from contracts.ports.sample_contract import SamplePort as Public\n"
            "def run(client: Public):\n"
            "    lookup = client.lookup\n"
            "    lookup(repo)\n"
        )
        issue, = check_handoff_contracts.scan_repository(root)
        self.assertEqual((issue.file, issue.line), ("assembly/caller.py", 4))
        self.assertIn("SamplePort.lookup", issue.invariant)
        caller.write_text(original)
        path = root / "assembly/container.py"
        path.write_text(path.read_text().replace("identity=0", "typo=0").replace("writer.emit(42)", "writer.emit()"))
        self.assertEqual([i.line for i in check_handoff_contracts.scan_repository(root)], [4, 7])

    def test_handoff_fence_distinguishes_typed_receipts_from_mapping_projections(self) -> None:
        root = self._handoff_root()
        caller = root / "assembly/caller.py"
        caller.write_text(
            "from contracts.ports.sample_contract import Receipt as Result\n"
            "def run(rt, repo):\n"
            "    verify = rt.service.verify\n"
            "    result = verify(repo)\n"
            "    alias = result\n"
            "    alias.get('ok')\n"
            "    rt.service.verify(repo)['ok']\n"
            "    isinstance(result, (dict, Mapping))\n"
            "    'ok' in result\n"
            "    result.ok\n"
            "    payload = asdict(result)\n"
            "    payload.get('ok')\n"
            "    result = rt.service.lookup(repo, 'key')\n"
            "    result['key']\n"
            "def launch(receipt: Result):\n"
            "    receipt.keys()\n"
            "    receipt = dict(receipt)\n"
            "def batch(results: list[Result]):\n"
            "    return results[0].ok\n"
            "class Receipt(dict): pass\n"
            "def ordinary(value: Receipt):\n"
            "    return value.get('ok')\n"
        )
        issues = check_handoff_contracts.scan_repository(root)
        self.assertEqual([issue.line for issue in issues], [6, 7, 8, 9, 16, 17])
        for issue in issues:
            self.assertEqual(issue.file, "assembly/caller.py")
            self.assertIn("typed receipt Receipt", issue.invariant)

    def test_handoff_fence_checks_every_implementation_and_inherited_signature(self) -> None:
        root = self._handoff_root()
        for file, old, new, method in (
            ("base.py", "finish", "other", "finish"),
            ("helpers.py", "strict=False", "strict", "verify"),
            ("engine.py", "limit=1", "limit", "lookup"),
            ("engine.py", "extra=None", "extra", "lookup"),
            ("engine.py", "key, *", "other, *", "lookup"),
            ("engine.py", "event, debug=False", "event, debug", "emit"),
        ):
            with self.subTest(new=new):
                path = root / "boxes/sample" / file
                original = path.read_text()
                path.write_text(original.replace(old, new))
                issue, = check_handoff_contracts.scan_repository(root)
                self.assertIn(method, issue.invariant)
                path.write_text(original)
        (root / "contracts/ports/new_contract.py").write_text("class NewPort(Protocol):\n    def read(self): ...\n")
        issue, = check_handoff_contracts.scan_repository(root)
        self.assertIn("NewPort", issue.invariant)

    def test_handoff_fence_reserves_storage_for_its_owner(self) -> None:
        root = self._handoff_root()
        for owner, expression in (
            ("worktree_occ", "open('.git/bbx/runs/id.json')"),
            ("worktree_occ", "(repo / '.git' / 'bbx' / 'merges').iterdir()"),
            ("worktree_occ", "os.path.join(repo, '.git', 'bbx', 'runs')"),
            ("fact_ledger", "logs.glob('events/*.jsonl')"),
            ("fact_ledger", "(logs / 'events').glob('*.jsonl')"),
            ("codex_runner", "(config / 'pool-state.json').read_text()"),
            ("codex_runner", "(config / 'pool-observer.json').read_text()"),
            ("codex_runner", "open('pool.lock')"),
            ("codex_runner", "open('.pool-launch.lock')"),
            ("codex_runner", "(config / 'codex-home').iterdir()"),
            ("codex_runner", "open('turn-starts/name.json')"),
            ("codex_runner", "open('turn-stops/name.json')"),
        ):
            with self.subTest(expression=expression):
                path = root / "boxes" / owner / "store.py"
                path.parent.mkdir(exist_ok=True)
                path.write_text(expression)
                outsider = root / "assembly/read.py"
                outsider.write_text("# " + expression)
                self.assertEqual(check_handoff_contracts.scan_repository(root), [])
                outsider.write_text(expression)
                issue, = check_handoff_contracts.scan_repository(root)
                self.assertEqual(issue.file, "assembly/read.py")
                self.assertIn(owner, issue.invariant)

    def test_handoff_fence_forbids_observer_scripts_and_private_launches(self) -> None:
        root = self._handoff_root()
        ui = root / "bbx-observer"
        (ui / "bin").mkdir(parents=True)
        core = ui / "reader.mjs"
        (ui / "tests").mkdir()
        (ui / "tests/reader.mjs").write_text("readFile('pool-state.json');")
        core.write_text("readFile('pool-observer.json');\nreadFile('.git/bbx');")
        self.assertEqual(check_handoff_contracts.scan_repository(root), [])
        core.write_text("readFile('.git/bbx');\nreadFile('pool-state.json');")
        issue, = check_handoff_contracts.scan_repository(root)
        self.assertEqual((issue.file, issue.line), ("bbx-observer/reader.mjs", 2))
        self.assertIn("pool-state.json", issue.invariant)
        (ui / "private.py").touch()
        core.write_text("spawn('node', ['private.js']);\nexecFile('bbx', ['status']);\nfork(script);\n"
                        "runner.spawnSync?.('bbx');")
        (ui / "bin/bbx-observer").write_text("import { spawn as run } from 'node:child_process';")
        issues = check_handoff_contracts.scan_repository(root)
        self.assertCountEqual([(issue.file, issue.line) for issue in issues], [
            ("bbx-observer/private.py", 1), ("bbx-observer/bin/bbx-observer", 1),
            *(("bbx-observer/reader.mjs", line) for line in (1, 2, 3, 4)),
        ])
        core.write_text("try {} catch {}\nreturn err.message;")
        issues = check_hardcoding_ssot.scan_repository(root)
        self.assertEqual([i.line for i in issues if i.file == "bbx-observer/reader.mjs"], [1, 2])

    def _review_root(self) -> Path:
        root = self._boundary_root()
        for relative in ("review-policy.json", "contracts/ports/review_contract.py",
                         "boxes/conductor/rules/GEMINI.md",
                         "boxes/conductor/agents/bbx-squad-lead.md", "boxes/conductor/prompts/CODEX.md",
                         "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md",
                         "boxes/conductor/prompts/CODE_REVIEW_SCHEMA.json"):
            path = root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((ROOT / relative).read_bytes())
        engine = root / "boxes/review_engine"
        engine.mkdir()
        (engine / "modes.py").write_text(
            'def choose_route(review, modes, reusable, children, last, full_suite_verified):\n'
            '    if last.review_mode in ("incremental", "gate_only_skip"): pass\n'
            '    if (review.base_ref == "refs/heads/main" and reusable and review.zero_overlap_sync_proven\n'
            '            and full_suite_verified and review.merge_base_sha == review.main_base_sha):\n'
            '        return Route(modes["gate_only_skip"], children, last.reviewed_sha)\n'
            '    if reusable: return Route(modes["incremental"], children)\n'
            '    return Route(modes["trunk_final"], children)\n'
        )
        (engine / "envelope.py").write_text(
            'def build_envelope(mode, multi_agent):\n'
            '    objective = {}\n'
            '    if goal: objective["branch_goal"] = goal\n'
            '    scope = {"diff_range": frozen}\n'
            '    if mode.name == "incremental": scope.update(diff_range=delta)\n'
            '    return ReviewEnvelope(scope=scope, objective=objective, multi_agent=multi_agent)\n'
        )
        return root

    def test_review_fence_checks_each_repair_budget_declaration(self) -> None:
        root = self._review_root()
        for guide, clause in (("rules/GEMINI.md", "用尽"), ("rules/GEMINI.md", "自主续批至多"),
                              ("agents/bbx-squad-lead.md", "每次获派最多补派"), ("prompts/CODEX.md", "累计")):
            with self.subTest(guide=guide):
                file = "boxes/conductor/" + guide
                path = root / file
                original = path.read_text()
                path.write_text(re.sub(clause + r"\s*(?:\d+|[一二两三四五六七八九])", clause + " 99", original, count=1))
                issue, = check_review_ssot.scan_repository(root)
                self.assertEqual(issue.file, file)
                self.assertIn("repair_budget", issue.invariant)
                self.assertGreater(issue.line, 1)
                path.write_text(original)
        path = root / "review-policy.json"
        policy = json.loads(path.read_bytes())
        policy["repair_budget"]["branch_max_rounds"] += 1
        path.write_text(json.dumps(policy))
        issues = check_review_ssot.scan_repository(root)
        self.assertEqual({i.file for i in issues if "branch_max_rounds" in i.invariant}, {
            "boxes/conductor/rules/GEMINI.md", "boxes/conductor/agents/bbx-squad-lead.md",
            "boxes/conductor/prompts/CODEX.md",
        })

    def test_review_fence_checks_policy_routes_and_prompt_entries(self) -> None:
        root = self._review_root()
        self.assertEqual(check_review_ssot.scan_repository(root), [])
        router = root / "boxes/review_engine/modes.py"
        envelope = root / "boxes/review_engine/envelope.py"
        prompt = root / "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md"
        router.write_text(router.read_text(encoding="utf-8").replace('"trunk_final"', '"other"') + '\n# "trunk_final"\n',
                          encoding="utf-8")
        envelope.write_text(envelope.read_text(encoding="utf-8").replace('"incremental"', '"typo"'), encoding="utf-8")
        prompt.write_text(prompt.read_text(encoding="utf-8") + '\n- `extra`：unexpected mode\n', encoding="utf-8")
        issues = check_review_ssot.scan_repository(root)
        self.assertCountEqual([item.file for item in issues],
                              [path.relative_to(root).as_posix() for path in (router, router, envelope, prompt)])
        self.assertIn("trunk_final", " ".join(item.invariant for item in issues))
        (root / "review-policy.json").write_text('{"schema_version": 1}')
        self.assertEqual([item.file for item in check_review_ssot.scan_repository(root)], ["review-policy.json"])

    def test_review_fence_requires_envelope_fields_and_prompt_consumption(self) -> None:
        root = self._review_root()
        prompt = "boxes/conductor/prompts/CODE_REVIEW_PROMPT.md"
        builder = "boxes/review_engine/envelope.py"
        contract = "contracts/ports/review_contract.py"
        for file, old, new, field in (
            (contract, "multi_agent: bool = False", "other: bool = False", "multi_agent"),
            (contract, "**vars(self)", '"scope": {}, "objective": {}', "multi_agent"),
            (builder, "multi_agent=multi_agent", "multi_agent=False", "multi_agent"),
            (builder, ", multi_agent=multi_agent", "", "multi_agent"),
            (builder, 'objective["branch_goal"]', 'other["branch_goal"]', "branch_goal"),
            (builder, '"diff_range": frozen', '"range": frozen', "diff_range"),
            (builder, "scope=scope", "scope={}", "diff_range"),
            (prompt, "multi_agent == true", "multi_agent == false", "multi_agent"),
            (prompt, "Map-Reduce", "optional", "multi_agent"),
            (prompt, "scope.diff_range", "HEAD", "diff_range"),
            (prompt, "branch_goal", "goal", "branch_goal"),
            (prompt, "Map-Reduce", "Map-Reduce (file_count >= 12)", "threshold"),
        ):
            with self.subTest(file=file, old=old, new=new):
                path = root / file
                original = path.read_text()
                path.write_text(original.replace(old, new))
                issue, = check_review_ssot.scan_repository(root)
                self.assertEqual(issue.file, file)
                self.assertIn(field, issue.invariant)
                path.write_text(original)

    def test_review_fence_requires_suite_and_ancestry_even_when_router_omits_both(self) -> None:
        root = self._review_root()
        path = root / "boxes/review_engine/modes.py"
        path.write_text(path.read_text().replace(", full_suite_verified", "").replace(
            " and full_suite_verified and review.merge_base_sha == review.main_base_sha", ""))
        issue, = check_review_ssot.scan_repository(root)
        self.assertIn("full_suite_verified", issue.invariant)
        self.assertIn("review.merge_base_sha == review.main_base_sha", issue.invariant)

    def test_review_fence_rejects_aggregation_skip_even_alongside_valid_sync(self) -> None:
        root = self._review_root()
        path = root / "boxes/review_engine/modes.py"
        original = path.read_text()
        self.assertEqual(check_review_ssot.scan_repository(root), [])
        for condition, args in (
            ("all_reviewed and not seams", ""),
            ("all_reviewed", ", last.reviewed_sha"),
            ("reusable or review.zero_overlap_sync_proven", ", last.reviewed_sha"),
            ("reusable and not review.zero_overlap_sync_proven", ", last.reviewed_sha"),
            ("reusable and review.zero_overlap_sync_proven", ", None"),
        ):
            with self.subTest(condition=condition):
                path.write_text(original + '    if full_suite_verified and review.merge_base_sha == review.main_base_sha'
                                f' and ({condition}): return Route(modes["gate_only_skip"], children{args})\n')
                issue, = check_review_ssot.scan_repository(root)
                self.assertEqual((issue.file, issue.line),
                                 ("boxes/review_engine/modes.py", len(original.splitlines()) + 1))
                self.assertIn("gate_only_skip", issue.invariant)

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

    def test_check_fast_rejects_registration_drift_before_running_checks(self):
        root = self._boundary_root()
        self.assertEqual(check_box_boundaries.scan_repository(root), [])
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
        self.assertEqual(check_box_boundaries.scan_repository(ROOT), [])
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
