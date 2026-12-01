"""Positive and negative samples for the repository-owned hygiene gates."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.checks.ratchet import Finding, fingerprint, python_fingerprint, verify_inventory
from scripts.gen_cli_reference import BEGIN, END
from scripts import simplification_patrol as patrol
from guards.bbx_cli_spec import BBX_SUBCOMMANDS


ROOT = Path(__file__).resolve().parents[1]
CHECKS = ROOT / "scripts/checks"
SCAFFOLD = ROOT / "plugin/scripts/init_repo_hygiene.py"
PATROL = ROOT / "scripts/simplification_patrol.py"
ARCHIVE = ".agents/notes/archived/process/2026-12-01-first.md"
NOTE = ".agents/notes/implemented/feature/2026-12-01-first.md"
BASELINE = "scripts/checks/baselines/example.baseline.json"
DIGEST = fingerprint("sample")
REPORT = "docs/postmortem/0001-first.md"


class RepositoryTest(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        temp = temporary.name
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
        self.write(file, "# comment\nfrom unittest import (TestCase, mock)\n"
                         "flag = 'PYTEST_CURRENT_TEST'\ndef is_testing(): pass\n"
                         "env = 'CODEX_BLACKBOX_SELFTEST'\n")
        result = self.gate(script)
        for line in (2, 3, 4, 5):
            self.assert_finding(result, file, line, "no-test-backdoors", "inject test doubles")

    def test_ssot_gate_rejects_definitions_outside_guards(self):
        self.write("plugin/guards/policy.py", "CREDENTIAL_ROOTS = ('sample',)\n")
        file = "plugin/scripts/service.py"
        self.write(file, "from guards.policy import CREDENTIAL_ROOTS as ROOTS\nCREDENTIAL_ROOTS = ROOTS\n")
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
        self.write(NOTE, "# Note\n\n**Status:** implemented\n\n## Decision\n\nAdopted the direct path.\n\n"
                         "## Alternatives considered\n\nReviewed two choices.\n")
        self.write(ARCHIVE, "# Note\n\nStatus: archived\n\n## Alternatives considered\n\n"
                           "The old provenance note [had broken links](absent.md)\nand wrapped prose.\n")
        self.write(REPORT, "# Incident\n\n## Executive summary\n\nThe check missed a fallback.\n\n"
                           "## Guardrails\n\n[Regression][check].\n\n"
                           "## Follow-up\n\n[check]: ../../tests/test_guard.py#case\n")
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


class ScaffoldTests(RepositoryTest):
    def scaffold(self, repo):
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(self.repo.parent)}
        return self.command(sys.executable, "-B", SCAFFOLD, "--repo", repo, env=env)

    def test_creates_standalone_make_checks_and_relative_agent_link(self):
        self.write("README.md", "# Existing project\n")
        result = self.scaffold(self.repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.repo / "README.md").read_text(), "# Existing project\n")
        self.assertEqual(os.readlink(self.repo / "CLAUDE.md"), "AGENTS.md")
        for file in ("AGENTS.md", "README.md", "docs/architecture.md", ".agents/notes/README.md",
                     "docs/postmortem/README.md", "doc-budgets.json", "Makefile",
                     "scripts/checks/ratchet.py", "scripts/checks/check_docs_and_notes.py",
                     "scripts/checks/check_repo_layout.py"):
            self.assertTrue((self.repo / file).is_file(), file)
        fast_ok = self.command("make", "check-fast", f"PYTHON={sys.executable}")
        self.assertEqual(fast_ok.returncode, 0, fast_ok.stdout + fast_ok.stderr)
        self.write("docs/bad.md", "# Bad\n\nWrapped response shape\non a second line with [missing](nope.md).\n")
        fast_fail = self.command("make", "check-fast", f"PYTHON={sys.executable}")
        self.assert_finding(fast_fail, "docs/bad.md", 3, "concrete-terms", "name the exact JSON")
        self.assert_finding(fast_fail, "docs/bad.md", 4, "md-wrap", "join the paragraph")
        self.assert_finding(fast_fail, "docs/bad.md", 4, "local-link", "link to an existing")
        (self.repo / "docs/bad.md").unlink()
        for file in ("TODO.md", "IDEAS.md", "LEARNINGS.md"):
            self.write(file, "local only\n")
            self.assertIn("info/exclude", self.git("check-ignore", "-v", file))
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.com")
        archived = self.write(ARCHIVE, "# Archived\n\nStatus: archived\n\n## Alternatives considered\n\nOld choice.\n")
        base = self.commit()
        result = self.scaffold(self.repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(patrol.cursor.read_hygiene_state(self.repo)["last_scanned_main_sha"], base)
        result = self.command("make", "check", f"BASE_SHA={base}", f"PYTHON={sys.executable}")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        archived.unlink()
        result = self.command("make", "check", f"BASE_SHA={base}", f"PYTHON={sys.executable}")
        self.assert_finding(result, ARCHIVE, 1, "archived-notes", "restore")

    def test_adds_layout_check_to_existing_make_targets_once(self):
        existing = "check-fast:\n\t@echo existing check-fast\n\ncheck: check-fast\n\t@echo existing check\n"
        makefile = self.write("Makefile", existing)
        result = self.scaffold(self.repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        contents = makefile.read_text()
        self.assertTrue(contents.startswith(existing))
        self.assertEqual(contents.count("scripts/checks/check_repo_layout.py"), 1)

        fast_ok = self.command("make", "check-fast", f"PYTHON={sys.executable}")
        self.assertEqual(fast_ok.returncode, 0, fast_ok.stdout + fast_ok.stderr)
        self.assertIn("existing check-fast", fast_ok.stdout)
        stray = self.write("stray.py", "")
        fast_fail = self.command("make", "check-fast", f"PYTHON={sys.executable}")
        self.assert_finding(fast_fail, stray.name, 1, "repo-layout", "move it")

        layout = self.repo / "scripts/checks/check_repo_layout.py"
        layout.write_text(layout.read_text() + "\n# project-owned comment\n")
        original_layout = layout.read_bytes()
        result = self.scaffold(self.repo)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(makefile.read_text(), contents)
        self.assertEqual(layout.read_bytes(), original_layout)

    def test_linked_worktree_uses_common_cursor_and_exclude_without_overwriting_files(self):
        self.init_git()
        base = self.commit()
        linked = self.repo.parent / "linked"
        self.git("worktree", "add", "-b", "feature", str(linked))
        exclude = self.repo / ".git/info/exclude"
        exclude.write_text("# existing exclude without newline")
        result = self.scaffold(linked)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(patrol.cursor.state_path(linked), patrol.cursor.state_path(self.repo))
        self.assertEqual(patrol.cursor.read_hygiene_state(linked)["last_scanned_main_sha"], base)
        self.assertEqual(exclude.read_text(), "# existing exclude without newline\n/TODO.md\n/IDEAS.md\n/LEARNINGS.md\n")
        state = patrol.cursor.state_path(linked).read_bytes()
        (linked / "AGENTS.md").write_text("# Owned instructions\n")
        result = self.scaffold(linked)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((linked / "AGENTS.md").read_text(), "# Owned instructions\n")
        self.assertEqual(patrol.cursor.state_path(linked).read_bytes(), state)
        self.assertEqual(exclude.read_text().count("/TODO.md"), 1)

    def test_refuses_symbolic_link_scaffold_directory(self):
        self.init_git()
        outside = self.repo.parent / "external"
        outside.mkdir()
        (self.repo / "docs").symlink_to(outside, target_is_directory=True)
        result = self.scaffold(self.repo)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("uses a symbolic link", result.stderr)
        self.assertEqual(list(outside.iterdir()), [])


class PatrolTests(RepositoryTest):
    def state(self, **entries):
        return self.write_json("workspace_state.json", {"workspaces": entries or {str(self.repo): {"paused": False}}})

    def seed(self):
        self.init_git()
        base = self.commit()
        patrol.cursor.ensure_cursor_initialized(self.repo)
        return base

    def run_patrol(self, state):
        result = self.command(sys.executable, "-B", PATROL, "--run-once", "--workspace-state", state)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_below_threshold_and_same_sha_skip_scan_and_paused_repositories_skip_cursor(self):
        base = self.seed()
        paused = self.repo.parent / "paused"
        state = self.state(**{str(self.repo): {}, str(paused): {"mode": "paused"}})
        for _ in range(9):
            self.commit()
        with patch.object(patrol.cursor, "check_simplification_due",
                          wraps=patrol.cursor.check_simplification_due) as due, patch.object(patrol, "_scan") as scan:
            self.assertEqual(patrol.run_once(state, with_review=True), [])
            due.assert_called_once_with(self.repo)
            scan.assert_not_called()
        self.assertFalse(patrol.cursor.report_path(self.repo).exists())
        self.assertEqual(patrol.cursor.read_hygiene_state(self.repo)["last_scanned_main_sha"], base)
        patrol.cursor.record_scanned(self.repo, self.git("rev-parse", "HEAD"))
        with patch.object(patrol, "_scan") as scan:
            self.assertEqual(patrol.run_once(state, with_review=True), [])
            scan.assert_not_called()

    def test_due_report_reads_main_only_and_records_python_candidates_and_missing_knip(self):
        self.seed()
        self.write_json("plugin/sidecar.json", {"command": "python3", "args": ["entry.py"]})
        self.write("plugin/entry.py", "def host_export():\n    pass\n")
        self.write("api.py", "def _unused():\n    return 1\n\ndef test_used():\n    return 2\n")
        self.write("orphan.py", "VALUE = 1\n")
        self.write("worker.js", "export const run = () => 1;\n")
        self.write("tests/test_api.py", "from api import test_used\nfrom plugin.entry import host_export\n")
        for _ in range(9):
            self.commit()
        head = self.commit()
        self.write("api.py", "def dirty_only():\n    pass\n")
        self.write("untracked.py", "def _untracked():\n    pass\n")
        self.git("switch", "-c", "feature")
        self.commit("Change feature only")
        state = self.state()
        self.run_patrol(state)
        report_path = patrol.cursor.report_path(self.repo)
        report = report_path.read_text()
        self.assertEqual(stat.S_IMODE(report_path.stat().st_mode), 0o600)
        self.assertIn(f"Main commit: {head}", report)
        self.assertIn("First-parent commits since scan: 10", report)
        self.assertIn("api.py:1 · unreferenced private function _unused", report)
        self.assertIn("api.py:4 · export test_used is referenced only by tests", report)
        self.assertIn("orphan.py:1 · no module consumer found", report)
        self.assertNotIn("plugin/entry.py", report)
        self.assertNotIn("dirty_only", report)
        self.assertNotIn("untracked.py", report)
        self.assertIn("缺证 · JavaScript: local node_modules/.bin/knip is unavailable", report)
        markers = patrol.cursor.read_hygiene_state(self.repo)
        self.assertEqual(markers["last_scanned_main_sha"], head)
        self.assertEqual(markers["last_report_sha"], head)
        before = report_path.stat().st_ino
        self.run_patrol(state)
        self.assertEqual(report_path.stat().st_ino, before)

    def test_knip_findings_are_reconciled_with_sidecar_html_and_framework_routes(self):
        self.seed()
        self.write_json("package.json", {"dependencies": {"next": "fixture"}})
        self.write_json("plugin/sidecar.json", {"command": "node", "args": ["main.mjs"]})
        self.write("plugin/main.mjs", "app.page('/', () => readFileSync(join(directory, 'view.html')));\n")
        self.write("plugin/view.html", '<script type="module" src="client.js"></script>\n')
        self.write("plugin/client.js", "export const loadedByHtml = true;\n")
        self.write("app/dashboard/page.ts", "export const page = true;\n")
        self.write("obsolete.js", "export const unused = true;\n")
        for _ in range(10):
            self.commit()
        report = {"files": ["plugin/main.mjs", "plugin/client.js", "app/dashboard/page.ts", "obsolete.js"],
                  "issues": [{"file": "plugin/client.js", "exports": [{"name": "loadedByHtml", "line": 1}]},
                             {"file": "obsolete.js", "exports": [{"name": "unused", "line": 1}]}]}
        knip = self.write("node_modules/.bin/knip",
                          "#!/bin/sh\n[ ! -e .git ] && [ ! -e dirty.txt ] || exit 23\n"
                          + "printf '%s\\n' '" + json.dumps(report) + "'\n")
        knip.chmod(0o700)
        self.write("dirty.txt", "not in the archive\n")
        self.run_patrol(self.state())
        content = patrol.cursor.report_path(self.repo).read_text()
        self.assertIn("obsolete.js:1 · Knip found no module consumer", content)
        self.assertIn("obsolete.js:1 · Knip found no consumer for export unused", content)
        for used in ("plugin/main.mjs", "plugin/client.js", "app/dashboard/page.ts", "缺证"):
            self.assertNotIn(used, content)

    def test_optional_review_requires_warm_pool_and_discards_outputs_with_warning(self):
        scratch = self.repo.parent
        tree = self.repo
        warm = {"ok": True, "health": {"cli": True, "proxy": True},
                "pool": {"running": True, "stopping": False}}
        with patch.object(patrol, "_bbx_json", return_value={}) as invoke:
            self.assertEqual(patrol._review_clean_snapshot(tree, scratch, "report"), "")
            invoke.assert_called_once_with("probe", timeout=15)

        def result(*args, **kwargs):
            if args[0] == "probe":
                return warm
            self.assertEqual(args[:2], ("review", tree))
            self.assertFalse(args[3].is_relative_to(tree))
            self.assertFalse(args[5].is_relative_to(tree))
            self.assertIn("report", args[3].read_text())
            args[5].write_text("optional reviewer output\n")
            return {"ok": True, **warning}

        warning = {"warning": {"reason": "REVIEW_TREE_CHANGED"}}
        with patch.object(patrol, "_bbx_json", side_effect=result):
            self.assertEqual(patrol._review_clean_snapshot(tree, scratch, "report"), "")
            warning.clear()
            self.assertEqual(patrol._review_clean_snapshot(tree, scratch, "report"), "optional reviewer output")

    def test_installs_2200_calendar_plist_at_requested_path(self):
        agents = self.repo.parent / "LaunchAgents"
        state = self.state()
        command = self.command(sys.executable, "-B", PATROL, "--install-launch-agent",
                               "--plist-dir", agents, "--workspace-state", state)
        self.assertEqual(command.returncode, 0, command.stdout + command.stderr)
        path = agents / "com.gemini-codex.simplification-patrol.plist"
        data = plistlib.loads(path.read_bytes())
        self.assertEqual(data["StartCalendarInterval"], {"Hour": 22, "Minute": 0})
        self.assertEqual(data["ProgramArguments"], [sys.executable, "-B", str(PATROL), "--run-once",
                                                   "--workspace-state", str(state)])

        bin_dir = self.repo.parent / "bin"
        bin_dir.mkdir()
        log = self.repo.parent / "launchctl.log"
        loaded_flag = self.repo.parent / "launchctl.loaded"
        fake = bin_dir / "launchctl"
        fake.write_text(
            f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> '{log}'\n"
            f"case \"$1\" in\n"
            f"  bootout) rm -f '{loaded_flag}'; exit 0 ;;\n"
            f"  bootstrap) touch '{loaded_flag}'; exit 0 ;;\n"
            f"  print) [ -f '{loaded_flag}' ] ;;\n"
            f"esac\n",
            encoding="utf-8",
        )
        fake.chmod(0o700)
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}
        loaded = self.command(sys.executable, "-B", PATROL, "--install-launch-agent", "--load",
                              "--plist-dir", agents, "--workspace-state", state, env=env)
        self.assertEqual(loaded.returncode, 0, loaded.stdout + loaded.stderr)
        calls = log.read_text(encoding="utf-8")
        self.assertIn("bootstrap", calls)
        self.assertIn("print", calls)

    def test_review_fixes_for_cursor_scaffold_docs_and_patrol_edges(self):
        from atlas_rows import parse_architecture_rows
        import bbx_delivery
        import bbx_ledger
        from guards import defaults as guard_defaults

        # 1. Pre-manifest V9 snapshot (like ff0134cf, with defaults.py lacking RELEASE_REQUIRED_FILES)
        #    validates V9 baseline entries without demanding post-split runtime files.
        snap = self.repo.parent / "legacy-snap"
        (snap / "rules").mkdir(parents=True)
        (snap / "guards").mkdir(parents=True)
        (snap / "guards" / "defaults.py").write_text("DEFAULT_WORKSPACE_PAUSED = False\n", encoding="utf-8")
        for rule in guard_defaults.RELEASE_RULE_FILES:
            (snap / "rules" / rule).write_text("# V9.0\n", encoding="utf-8")
        (snap / "runtime" / "hooks").mkdir(parents=True)
        for rel in ("plugin.json", "hooks.json", "runtime/bbx.py", "runtime/bbx_git.py",
                    "runtime/bbx_ledger.py", "runtime/bbx_adapters.py", "runtime/bbx_codex_pool.py",
                    "runtime/hooks/commit-msg"):
            (snap / rel).write_text("{}\n", encoding="utf-8")
        for root_dir, dirs, files in os.walk(snap):
            for entry in (Path(root_dir), *(Path(root_dir) / n for n in dirs + files)):
                if entry.is_dir() or entry.name == "commit-msg":
                    entry.chmod(0o555)
                else:
                    entry.chmod(0o444)
        try:
            guard_defaults.validate_release_snapshot(snap)
        finally:
            for root_dir, dirs, files in os.walk(snap):
                for entry in (Path(root_dir), *(Path(root_dir) / n for n in dirs + files)):
                    entry.chmod(0o755 if entry.is_dir() else 0o644)

        # 2. Diverged CLAUDE.md regular file and implemented note missing ## Decision fail fast check.
        self.write_json("doc-budgets.json", {"AGENTS.md": {"max_lines": 20, "max_words": 50}})
        self.write("AGENTS.md", "# Rules\n")
        self.write("CLAUDE.md", "# Separate diverged copy\n")
        self.write(NOTE, "# Note\n\nStatus: implemented\n\n## Alternatives considered\n\nOther.\n")
        res = self.gate("check_docs_and_notes", "--mode", "fast", env={**os.environ, "PATH": ""})
        self.assert_finding(res, "CLAUDE.md", 1, "claude-symlink", "replace CLAUDE.md")
        self.assert_finding(res, NOTE, 1, "note-sections", "add ## Decision")

        # 3. Scaffold preserves legacy ARCHITECTURE.md rows, appends missing Makefile targets,
        #    uses 4-column Atlas header on fresh repos, and defaults check to merge-base with main.
        legacy_repo = self.repo.parent / "legacy-arch"
        legacy_repo.mkdir()
        (legacy_repo / "ARCHITECTURE.md").write_text(
            "# Arch\n\n| 模块 ID | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |\n"
            "| --- | --- | --- | --- |\n| svc | owns data | no ui | req -> db |\n",
            encoding="utf-8",
        )
        (legacy_repo / "Makefile").write_text("build:\n\t@true\n", encoding="utf-8")
        scaf = subprocess.run([sys.executable, "-B", str(SCAFFOLD), "--repo", str(legacy_repo)],
                              capture_output=True, text=True,
                              env={**os.environ, "GIT_CEILING_DIRECTORIES": str(self.repo.parent)})
        self.assertEqual(scaf.returncode, 0, scaf.stdout + scaf.stderr)
        self.assertFalse((legacy_repo / "docs/architecture.md").exists())
        self.assertEqual([r["module_id"] for r in parse_architecture_rows(str(legacy_repo))], ["svc"])
        fast = subprocess.run(["make", "check-fast", f"PYTHON={sys.executable}"],
                              cwd=legacy_repo, capture_output=True, text=True)
        self.assertEqual(fast.returncode, 0, fast.stdout + fast.stderr)
        subprocess.run(["git", "-C", str(legacy_repo), "config", "user.name", "F"], check=True)
        subprocess.run(["git", "-C", str(legacy_repo), "config", "user.email", "f@e"], check=True)
        arch_note = legacy_repo / ARCHIVE
        arch_note.parent.mkdir(parents=True, exist_ok=True)
        arch_note.write_text("# Frozen\n\nStatus: archived\n\n## Alternatives considered\n\nOriginal.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(legacy_repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(legacy_repo), "commit", "-m", "base"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(legacy_repo), "switch", "-c", "feat/edit"], check=True, capture_output=True)
        arch_note.write_text("# Frozen\n\nStatus: archived\n\n## Alternatives considered\n\nTampered.\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(legacy_repo), "commit", "-am", "tamper"], check=True, capture_output=True)
        chk = subprocess.run(["make", "check", f"PYTHON={sys.executable}"],
                             cwd=legacy_repo, capture_output=True, text=True)
        self.assertNotEqual(chk.returncode, 0)
        self.assertIn("existing archive entry", chk.stdout)

        # 3b. Knip v6 issues[*].files schema + Makefile $(PYTHON) entry + archived relative CLAUDE.md symlink.
        knip6_repo = self.repo.parent / "knip6-patrol"
        subprocess.run([sys.executable, "-B", str(SCAFFOLD), "--repo", str(knip6_repo)], check=True,
                       capture_output=True, env={**os.environ, "GIT_CEILING_DIRECTORIES": str(self.repo.parent)})
        subprocess.run(["git", "-C", str(knip6_repo), "config", "user.name", "F"], check=True)
        subprocess.run(["git", "-C", str(knip6_repo), "config", "user.email", "f@e"], check=True)
        (knip6_repo / "package.json").write_text('{"name":"k6","private":true}\n', encoding="utf-8")
        (knip6_repo / "dead6.mjs").write_text("export const x = 1;\n", encoding="utf-8")
        (knip6_repo / "mod6.mjs").write_text("export function unused6() { return 1; }\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(knip6_repo), "add", "."], check=True)
        subprocess.run(["git", "-C", str(knip6_repo), "commit", "-m", "init"], check=True, capture_output=True)
        k6_base = subprocess.check_output(["git", "-C", str(knip6_repo), "rev-parse", "HEAD"], text=True).strip()
        patrol.cursor.ensure_cursor_initialized(knip6_repo, seed_sha=k6_base)
        for idx in range(10):
            subprocess.run(["git", "-C", str(knip6_repo), "commit", "--allow-empty", "-m", f"k{idx+1}"],
                           check=True, capture_output=True)
        k6_json = {
            "issues": [
                {"file": "dead6.mjs", "exports": [], "files": [{"name": "dead6.mjs"}]},
                {"file": "mod6.mjs", "exports": [{"name": "unused6", "line": 1}], "files": []},
            ],
        }
        k6_bin = knip6_repo / "node_modules/.bin/knip"
        k6_bin.parent.mkdir(parents=True, exist_ok=True)
        k6_bin.write_text("#!/bin/sh\nprintf '%s\\n' '" + json.dumps(k6_json) + "'\n", encoding="utf-8")
        k6_bin.chmod(0o700)
        ws_k6 = self.write_json("ws_k6.json", {"workspaces": {str(knip6_repo): {"paused": False}}})
        self.assertEqual(patrol.run_once(ws_k6), [])
        k6_rpt = patrol.cursor.report_path(knip6_repo).read_text(encoding="utf-8")
        self.assertIn("dead6.mjs:1 · Knip found no module consumer", k6_rpt)
        self.assertIn("mod6.mjs:1 · Knip found no consumer for export unused6", k6_rpt)
        self.assertNotIn("CLAUDE.md", k6_rpt)
        self.assertNotIn("scripts/checks/", k6_rpt)

        # 4. Cursor resists stale head rewind & git rev-list error; linked pause governs patrol;
        #    pyproject.toml cli:_run entrypoint protects _run while catching _unused.
        fresh = self.repo.parent / "fresh-patrol"
        fresh.mkdir()
        subprocess.run(["git", "-C", str(fresh), "init", "-b", "main"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(fresh), "config", "user.name", "F"], check=True)
        subprocess.run(["git", "-C", str(fresh), "config", "user.email", "f@e"], check=True)
        (fresh / "pyproject.toml").write_text('[project.scripts]\nexample = "cli:_run"\n', encoding="utf-8")
        (fresh / "cli.py").write_text("def _run():\n    return 1\n\ndef _unused_helper():\n    return 2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(fresh), "add", "."], check=True)
        subprocess.run(["git", "-C", str(fresh), "commit", "-m", "c0"], check=True, capture_output=True)
        old_sha = subprocess.check_output(["git", "-C", str(fresh), "rev-parse", "HEAD"], text=True).strip()
        patrol.cursor.ensure_cursor_initialized(fresh, seed_sha=old_sha)
        for idx in range(10):
            subprocess.run(["git", "-C", str(fresh), "commit", "--allow-empty", "-m", f"c{idx+1}"],
                           check=True, capture_output=True)
        latest_sha = subprocess.check_output(["git", "-C", str(fresh), "rev-parse", "HEAD"], text=True).strip()
        patrol.cursor.record_scanned(fresh, latest_sha, report_sha=latest_sha)
        stale_due = patrol.cursor.check_simplification_due(fresh, head_sha=old_sha)
        self.assertFalse(stale_due["due"])
        self.assertEqual(patrol.cursor.read_hygiene_state(fresh)["last_scanned_main_sha"], latest_sha)

        patrol.cursor.record_scanned(fresh, old_sha, report_sha="")
        linked = self.repo.parent / "fresh-linked"
        subprocess.run(["git", "-C", str(fresh), "worktree", "add", "-b", "wt", str(linked)],
                       check=True, capture_output=True)
        ws_state = self.write_json("ws_paused.json", {
            "workspaces": {str(fresh): {"paused": True}, str(linked): {"paused": False}},
        })
        self.assertEqual(patrol.run_once(ws_state), [])
        self.assertFalse(patrol.cursor.report_path(fresh).exists())

        ws_active = self.write_json("ws_active.json", {"workspaces": {str(linked): {"paused": False}}})
        self.assertEqual(patrol.run_once(ws_active), [])
        rpt_text = patrol.cursor.report_path(fresh).read_text(encoding="utf-8")
        self.assertNotIn("unreferenced private function _run", rpt_text)
        self.assertIn("cli.py:4 · unreferenced private function _unused_helper", rpt_text)

        # 5. Held .hygiene-state.lock does not block non-blocking check_simplification_due used by merge-main.
        lock_file = patrol.cursor.state_path(fresh).parent / ".hygiene-state.lock"
        with bbx_ledger._file_lock(lock_file):
            with self.assertRaises(BlockingIOError):
                patrol.cursor._mutate_state(fresh, lambda s: s, blocking=False)
            self.assertIsNotNone(bbx_delivery)

