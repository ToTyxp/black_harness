"""Verify V10 cleanroom vocabulary, CLI contract, and static boundary fences."""

from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import re
from unittest.mock import patch

from contracts.cli.cli_contract import BBX_SUBCOMMANDS, parse_bbx_subcommand_args
from scripts.checks import (
    check_docs_and_notes, check_guard_ssot, check_handoff_contracts, check_hardcoding_ssot,
    check_no_test_backdoors, check_review_ssot, plugin_sources,
)
from tests.contracts._cleanroom_fence_base import ROOT, CleanroomFenceBase
from vocab import (
    CHILD_WORKTREES_DIR,
    WORKTREE_ROOT_PREFIX,
    BbxError,
    parse_branch_ref,
    parse_commit_oid,
    parse_run_id,
    parse_slice_id,
)


class CleanroomFenceTests(CleanroomFenceBase):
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

    def _docs_root(self) -> Path:
        root = self._boundary_root().resolve()
        templates = root / check_docs_and_notes._TEMPLATES
        templates.mkdir(parents=True)
        for kind in check_docs_and_notes._DOC_KINDS:
            (templates / f"{kind}.md").touch()
        return root

    def test_conductor_links_must_resolve_inside_plugin_even_without_budget(self) -> None:
        root = self._docs_root()
        (root / "doc-budgets.json").write_text("{}")
        rules = root / "boxes/conductor/rules"
        rules.mkdir(parents=True)
        (rules.parent / "guide.md").touch()
        (root / "docs").mkdir()
        (root / "docs/architecture.md").write_text(
            "---\ndescription: Repository architecture and plugin boundaries\n"
            "kind: architecture-overview\n---\n# Architecture\n",
            encoding="utf-8",
        )
        (rules / "alias.md").symlink_to("../../../docs/architecture.md")
        (rules / "entry.md").write_text(
            "- [Guide](../guide.md#usage) `src/search.py` `scratch/`\n"
            "- [Design](../../../docs/architecture.md)\n"
            "- [Alias](alias.md)\n"
            "- [Missing](missing.md)\n"
        )
        self.assertEqual(
            [(gate, item.file, item.line) for gate, item in check_docs_and_notes._fast_findings(root)],
            [("local-link", "boxes/conductor/rules/entry.md", line) for line in (2, 3, 4)],
        )

    def test_conductor_examples_only_skip_inline_path_checks(self) -> None:
        root = self._docs_root()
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

    def test_policy_defaults_distinguish_truth_tests_from_value_selection(self):
        file = "boxes/sample/tool.py"
        for source in (
            "if args.pool or args.verbose: pass",
            "while pool or ready(): break",
            "if args.pool or args.repo is None: pass",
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
