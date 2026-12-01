"""Positive and negative samples for the repository-owned hygiene gates."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from scripts.checks.ratchet import Finding, fingerprint, python_fingerprint, verify_inventory
from scripts.gen_cli_reference import BEGIN, END
from guards.bbx_cli_spec import BBX_SUBCOMMANDS


ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "scripts/checks"
ARCHIVE = ".agents/notes/archived/process/2026-12-01-first.md"
NOTE = ".agents/notes/implemented/feature/2026-12-01-first.md"
BASELINE = "scripts/checks/baselines/example.baseline.json"
DIGEST = fingerprint("sample")
REPORT = "docs/postmortem/0001-first.md"


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.repo = Path(temp).resolve() / "repo"
        self.repo.mkdir()

    def write(self, file, content):
        path = self.repo / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    def write_json(self, file, content):
        return self.write(file, json.dumps(content))

    def command(self, *args, env=None):
        return subprocess.run([str(arg) for arg in args], cwd=self.repo, env=env, capture_output=True, text=True)

    def gate(self, script, *args, env=None):
        return self.command(sys.executable, "-B", CHECKS / (script + ".py"), "--root", self.repo, *args, env=env)

    def git(self, *args):
        result = self.command("git", *args)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def init_git(self):
        self.git("init", "-b", "main")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.com")

    def commit(self, title="Fixture"):
        self.git("add", ".")
        self.git("commit", "--allow-empty", "-m", title)
        return self.git("rev-parse", "HEAD")

    def assert_finding(self, result, file, line, rule, fix):
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertRegex(result.stdout, rf"(?m)^{file}:{line}: \[{rule}\].* -> Fix: {fix}")


class RatchetTests(RepositoryTest):
    def test_python_fingerprint_retains_literals_and_suite_boundaries(self):
        compact = python_fingerprint("if ready:\n    f('x')\n    g()")
        self.assertEqual(compact, python_fingerprint("# first\nif ready :\n  f( 'x' ) # comment\n\n  g()\n"))
        self.assertNotEqual(compact, python_fingerprint("if ready:\n    f('y')\n    g()"))
        self.assertNotEqual(compact, python_fingerprint("if ready:\n    f('x')\ng()"))

    def test_inventory_allows_only_count_decreases_and_never_creates_baseline(self):
        path = self.repo / BASELINE
        item = Finding("src/demo.py", 13, "example defect", "remove it", DIGEST)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(verify_inventory("example", path, [item], prune=True), 1)
        self.assertFalse(path.exists())
        self.assertIn("src/demo.py:13: [example] example defect -> Fix: remove it", output.getvalue())

        self.write_json(BASELINE, {item.file: {DIGEST: 2}})
        before = path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(verify_inventory("example", path, [item, item]), 0)
            self.assertEqual(verify_inventory("example", path, [item]), 1)
            changed = Finding("src/other.py", 7, item.invariant, item.prescription, DIGEST)
            self.assertEqual(verify_inventory("example", path, [item, changed], prune=True), 1)
        self.assertIn("--prune", output.getvalue())
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(verify_inventory("example", path, [item], prune=True), 0)
        self.assertEqual(json.loads(path.read_bytes()), {item.file: {DIGEST: 1}})
        self.assertEqual(verify_inventory("example", path, [], prune=True), 0)
        self.assertEqual(json.loads(path.read_bytes()), {})

    def test_malformed_baseline_fails_without_pruning(self):
        path = self.write(BASELINE, '{"a": {"%s": true}}' % DIGEST)
        before = path.read_bytes()
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(verify_inventory("example", path, [], prune=True), 1)
        self.assertIn("invalid baseline", output.getvalue())
        self.assertEqual(path.read_bytes(), before)


class GuardTests(RepositoryTest):
    def test_backdoor_gate_reports_source_line_and_ignores_tests_and_comments(self):
        file = "plugin/scripts/service.py"
        self.write(file, "# PYTEST_CURRENT_TEST is only used in the suite.\nfrom pathlib import Path\n")
        self.write("plugin/tests/test_service.py", "from unittest.mock import patch\n")
        script = "check_no_test_backdoors"
        self.assertEqual(self.gate(script).returncode, 0)
        self.write(file, "# comment\nfrom unittest import mock\nflag = 'PYTEST_CURRENT_TEST'\ndef is_testing(): pass\n")
        result = self.gate(script)
        for line in (2, 3, 4):
            self.assert_finding(result, file, line, "no-test-backdoors", "inject test doubles")

    def test_ssot_gate_rejects_definitions_outside_guards(self):
        self.write("plugin/guards/policy.py", "CREDENTIAL_ROOTS = ('sample',)\n")
        file = "plugin/scripts/service.py"
        self.write(file, "from guards.policy import CREDENTIAL_ROOTS\n")
        self.assertEqual(self.gate("check_guard_ssot").returncode, 0)
        self.write(file, "# comment\nCREDENTIAL_ROOTS: tuple = ('sample',)\nRELEASE_RULE_FILES = ('RULE.md',)\n")
        result = self.gate("check_guard_ssot")
        self.assert_finding(result, file, 2, "guard-ssot", "import CREDENTIAL_ROOTS from plugin/guards/policy.py")
        self.assert_finding(result, file, 3, "guard-ssot", "import RELEASE_RULE_FILES")


class DocsTests(RepositoryTest):
    def fast(self):
        return self.gate("check_docs_and_notes", "--mode", "fast", env={**os.environ, "PATH": ""})

    def history(self, base):
        return self.gate("check_docs_and_notes", "--mode", "history", "--base-sha", base)

    def test_fast_passes_without_git_and_skips_markdown_exceptions(self):
        self.write_json("doc-budgets.json", {"README.md": {"max_lines": 30, "max_words": 120}})
        self.write("tests/test_guard.py", "")
        self.write("docs/architecture.md", "# Architecture\n\nThe app stores a local snapshot.\n")
        self.write("README.md",
                   "---\nlabel: provenance\nother: '../missing.md'\n---\n"
                   "# Title\n\n[Architecture](docs/architecture.md#overview) and \x60tests/test_guard.py\x60.\n\n"
                   "| Col | Label |\n| --- | --- |\n| A | B |\n\n"
                   "> A quote on two\n> physical lines.\n\n- A list item\n  continued on the next line.\n\n"
                   "<!-- invisible\n[skip](absent.md)\n-->\n\n"
                   "\x60\x60\x60bash\n<!-- code\n\x60missing.md\x60\n\x60\x60\x60\n\n"
                   "The historical term is provenance. <!-- concrete-terms: allow provenance -- quoted status -->\n")
        self.write(NOTE, "# Note\n\n**Status:** implemented\n\n## Alternatives considered\n\nReviewed two choices.\n")
        self.write(ARCHIVE, "# Note\n\nStatus: archived\n\n## Alternatives considered\n\n"
                           "The old provenance note [had broken links](absent.md)\nand wrapped prose.\n")
        self.write(REPORT, "# Incident\n\n## Executive summary\n\nThe check missed a fallback.\n\n"
                           "## Guardrails\n\n[Regression](../../tests/test_guard.py#case)\n")
        self.assertFalse((self.repo / ".git").exists())
        result = self.fast()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_fast_reports_precise_paths_lines_and_prescriptions(self):
        self.write_json("doc-budgets.json", {"README.md": {"lines": 2, "words": 2}})
        self.write("README.md", "# Title\n\nA wrapped response shape\nwith [a dead link](docs/dead.md) and \x60src/lost.py\x60.\n")
        self.write(NOTE, "# Note\nStatus: proposed\n\n## Plan\n")
        bad = ".agents/notes/proposed/other/2026-02-30-fault.md"
        self.write(bad, "# Bad note\n")
        self.write("docs/architecture.md", "# Architecture\n")
        self.write(REPORT, "## Guardrails\n\n[Wrong kind](../architecture.md)\n")
        result = self.fast()
        for file, line, gate, fix in [
            ("README.md", 3, "doc-budget", "trim"),
            ("README.md", 3, "concrete-terms", "name the exact JSON"),
            ("README.md", 4, "local-link", "link to an existing"),
            ("README.md", 4, "inline-path", "use the current"),
            ("README.md", 4, "md-wrap", "join the paragraph"),
            (NOTE, 2, "note-status", "set Status"),
            (NOTE, 4, "note-sections", "remove the draft"),
            (bad, 1, "note-path", "move it"),
            (REPORT, 1, "postmortem", "add ## Executive summary"),
            (REPORT, 1, "postmortem", "link to the repository guard"),
        ]:
            with self.subTest(gate=gate, file=file, line=line):
                self.assert_finding(result, file, line, gate, fix)

    def test_history_preserves_old_archive_bytes_and_allows_only_lower_counts(self):
        self.init_git()
        old = self.write(ARCHIVE, "original\n")
        self.write_json(BASELINE, {"src/a.py": {DIGEST: 2}})
        base = self.commit()
        self.write_json(BASELINE, {"src/a.py": {DIGEST: 1}})
        self.write(".agents/notes/archived/feature/2026-12-02-new.md", "new\n")
        result = self.history(base)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.write(ARCHIVE, "edited\n")
        self.write_json(BASELINE, {"src/a.py": {DIGEST: 3, fingerprint("new key"): 1}})
        new_baseline = BASELINE.replace("example.", "new.")
        self.write_json(new_baseline, {"src/b.py": {DIGEST: 1}})
        result = self.history(base)
        self.assert_finding(result, ARCHIVE, 1, "archived-notes", "restore")
        self.assertEqual(result.stdout.count(f"{BASELINE}:1: [ratchet-history]"), 2)
        self.assert_finding(result, new_baseline, 1, "ratchet-history", "remove")
        old.unlink()
        result = self.history(base)
        self.assert_finding(result, ARCHIVE, 1, "archived-notes", "restore")


class GeneratorTests(RepositoryTest):
    def test_check_and_write_preserve_surrounding_content(self):
        target = self.write("CLI.md", f"# CLI\n\n{BEGIN}\nstale\n{END}\n\nTail.\n")
        command = [sys.executable, "-B", ROOT / "scripts/gen_cli_reference.py", "--path", target]
        self.assert_finding(self.command(*command, "--check"), str(target), 1, "cli-reference", "run python3")
        self.assertEqual(self.command(*command, "--write").returncode, 0)
        content = target.read_text()
        self.assertTrue(content.startswith(f"# CLI\n\n{BEGIN}\n"))
        self.assertTrue(content.endswith(f"\n{END}\n\nTail.\n"))
        for name in BBX_SUBCOMMANDS:
            self.assertIn(f"| \x60{name}\x60 |", content)
        self.assertEqual(self.command(*command, "--check").returncode, 0)
