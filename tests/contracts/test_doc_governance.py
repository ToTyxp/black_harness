"""Exercise documentation gates, comment scanning and the semantic evaluation corpus."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from scripts import scan_long_comments
from scripts.checks import check_docs_and_notes as gate, markdown_sources as markdown


TEMPLATES = ".agents/skills/bbx-doc-writing/templates"
KINDS = {
    "docs/architecture.md": "architecture-overview",
    "docs/architecture/runtime.md": "architecture-domain",
    "docs/philosophy.md": "philosophy",
    "docs/lifecycle.md": "governance-reference",
    "docs/rollback.md": "governance-reference",
    "docs/postmortem/README.md": "postmortem-index",
    "docs/postmortem/0001-example.md": "postmortem",
}
DESCRIPTION = "Describe ownership and when to inspect the publication rules."
SKILL = ".agents/skills/check-docs/SKILL.md"
CORPUS = Path(__file__).resolve().parents[1] / "_support/doc_governance_eval"


def header(fields):
    return f"---\n{fields}\n---\n"


def document(kind, description=DESCRIPTION):
    trigger = "\ntrigger: model_decision" if kind == "philosophy" else ""
    return header(f"description: {description}\nkind: {kind}{trigger}")


class TemporaryRepository(unittest.TestCase):
    def setUp(self):
        repo = tempfile.TemporaryDirectory()
        self.addCleanup(repo.cleanup)
        self.root = Path(repo.name).resolve()

    def write(self, file, source):
        path = self.root / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
        return path

    def scan(self, *args):
        output, errors = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            result = scan_long_comments.main(["--root", str(self.root), "--json", *args])
        self.assertEqual(result, 0, errors.getvalue())
        self.assertEqual(errors.getvalue(), "")
        blocks = json.loads(output.getvalue())
        self.assertIsInstance(blocks, list)
        return blocks


class DocumentationGateTests(TemporaryRepository):
    def setUp(self):
        super().setUp()
        self.write("doc-budgets.json", "{}")
        for kind in set(KINDS.values()):
            self.write(f"{TEMPLATES}/{kind}.md", "# Template\n")

    def assert_findings(self, *expected):
        findings = list(gate._fast_findings(self.root))
        messages = [finding.format(name) for name, finding in findings]
        self.assertEqual(len(findings), len(expected), messages)
        for (name, finding), (wanted, file, line) in zip(findings, expected):
            self.assertEqual(name, wanted, messages)
            self.assertIn(f"{file}:{line}", finding.format(name), messages)

    def test_all_document_kinds_and_governance_exception(self):
        self.write("docs/AGENTS.md", "# Writing rules\n")
        self.write("scripts/checks/check_example.py", "")
        for file, kind in KINDS.items():
            body = "# Example\n"
            if kind == "postmortem":
                body += "## Executive summary\nImpact.\n\n## Guardrails\n[Gate](../../scripts/checks/check_example.py)\n"
            self.write(file, document(kind) + body)
        self.assert_findings()

    def test_document_metadata_failures_identify_the_physical_line(self):
        file = "docs/lifecycle.md"
        fields = f"description: {DESCRIPTION}\nkind: governance-reference"
        for source, line in (
            ("# Missing header\n", 1),
            (header(f"description: {DESCRIPTION}"), 1),
            (header("kind: governance-reference"), 1),
            (document("architecture-domain"), 3),
            (document("governance-reference", "''"), 2),
            (document("governance-reference", "null"), 2),
            (document("governance-reference", "x" * 14), 2),
            (document("governance-reference", "x" * 221), 2),
            (header(fields + "\ntags: docs"), 4),
            (header(fields + "\naudience: readers"), 4),
            (header(fields + "\ntrigger: model_decision"), 4),
            (header(fields + "\nkind: governance-reference"), 4),
            (header(fields + "\ninvalid field"), 4),
            (header('description: "unclosed\nkind: governance-reference'), 2),
            ("---\n" + fields + "\n", 1),
        ):
            with self.subTest(source=source):
                self.write(file, source)
                self.assert_findings(("doc-frontmatter", file, line))
        for phrase in ("最先进", "最佳实践", "全面介绍"):
            with self.subTest(phrase=phrase):
                self.write(file, document("governance-reference", phrase + DESCRIPTION))
                self.assert_findings(("doc-frontmatter", file, 2))

    def test_description_boundaries_and_unmapped_path(self):
        for length in (15, 220):
            with self.subTest(length=length):
                self.write("docs/rollback.md", document("governance-reference", "文" * length))
                self.assert_findings()
        file = "docs/unknown.md"
        self.write(file, document("governance-reference"))
        self.assert_findings(("doc-frontmatter", file, 1))

    def test_philosophy_requires_its_rule_trigger(self):
        file = "docs/philosophy.md"
        fields = f"description: {DESCRIPTION}\nkind: philosophy"
        for extra, line in (("", 1), ("\ntrigger: always", 4)):
            with self.subTest(extra=extra):
                self.write(file, header(fields + extra))
                self.assert_findings(("doc-frontmatter", file, line))

    def test_frontmatter_scalars_and_rows_preserve_source_locations(self):
        source = ("---\n# Metadata\nname: 'reader''s guide' # comment\n"
                  'description: "read: # rules"\n...\nVisible text\n')
        self.assertEqual(markdown.parse_frontmatter(source), {
            "name": ("reader's guide", 3), "description": ("read: # rules", 4),
        })
        visible = [(row.number, row.text) for row in markdown.rows(source) if row.text.strip()]
        self.assertEqual(visible, [(6, "Visible text")])

    def test_templates_are_exactly_one_per_kind(self):
        missing = f"{TEMPLATES}/postmortem.md"
        extra = f"{TEMPLATES}/unknown.md"
        (self.root / missing).unlink()
        self.assert_findings(("doc-frontmatter", missing, 1))
        self.write(missing, "# Template\n")
        self.write(extra, "# Extra\n")
        self.assert_findings(("doc-frontmatter", extra, 1))

    def test_skill_controls_and_relative_reference(self):
        self.write(SKILL, header("name: check-docs\ndescription: Check docs\n"
                                 "disable-model-invocation: true\nuser-invocable: false")
                   + "[Rules](references/rules.md)\n")
        self.write(".agents/skills/check-docs/references/rules.md", "# Rules\n")
        self.assert_findings()

    def test_skill_metadata_rejects_missing_invalid_and_unknown_fields(self):
        fields = "name: check-docs\ndescription: Check docs"
        for source, line in (
            ("# No header\n", 1),
            (header("description: Check docs"), 1),
            (header("name: check-docs"), 1),
            (header("name: check-docs\ndescription: '  '"), 3),
            (header("name: other-skill\ndescription: Check docs"), 2),
            (header(fields + "\ntags: docs"), 4),
        ):
            with self.subTest(source=source):
                self.write(SKILL, source)
                self.assert_findings(("skill-frontmatter", SKILL, line))

    def test_matching_directory_cannot_hide_a_non_kebab_name(self):
        for slug in ("CheckDocs", "check_docs", "check--docs", "check-"):
            with self.subTest(slug=slug):
                file = f".agents/skills/{slug}/SKILL.md"
                path = self.write(file, header(f"name: {slug}\ndescription: Check docs"))
                try:
                    self.assert_findings(("skill-frontmatter", file, 2))
                finally:
                    path.unlink()

    def test_skill_entry_references_and_templates_are_scanned(self):
        reference = ".agents/skills/check-docs/references/rules.md"
        template = f"{TEMPLATES}/philosophy.md"
        self.write(SKILL, header("name: check-docs\ndescription: Check docs") + "[Missing](gone.md)\n")
        self.write(reference, "See `scripts/gone.py`.\n")
        self.write(template, "A paragraph starts here\nand wraps here.\n")
        self.assert_findings(("md-wrap", template, 2), ("local-link", SKILL, 5),
                             ("inline-path", reference, 1))

    def test_line_links_include_reference_uses_and_encoded_fragments(self):
        self.write("scripts/example.py", "")
        self.write("README.md", "[Source](scripts/example.py#L123)\n\n[Range][src]\n\n"
                   "[src]: scripts/example.py#L10-L20\n\n[Encoded](scripts/example.py#%4C42)\n")
        self.assert_findings(*[("volatile-ref", "README.md", line) for line in (1, 3, 7)])

    def test_sha_boundaries_in_prose_and_inline_code(self):
        for file, prefix in (("README.md", ""), ("AGENTS.md", ""), ("docs/AGENTS.md", ""),
                             ("docs/rollback.md", document("governance-reference"))):
            with self.subTest(file=file):
                path = self.write(file, prefix + "Commit a123456.\n\nPinned `" + "AB12" * 10 + "`.\n")
                first = len(prefix.splitlines()) + 1
                try:
                    self.assert_findings(("volatile-ref", file, first), ("volatile-ref", file, first + 2))
                finally:
                    path.unlink()

    def test_stable_references_and_historical_documents(self):
        self.write("scripts/example.py", "")
        self.write("README.md", "Port 12345678, date 20260615, abc123, id_abcdef1 and " + "a" * 41 + ".\n\n"
                   "https://example.org/commit/abcdef1 and [external](https://example.org/abcdef1#L42).\n\n"
                   "[Section](scripts/example.py#stable)\n\n```text\nabcdef1\n```\n")
        self.write("docs/postmortem/README.md", document("postmortem-index")
                   + "abcdef1 [source](../../scripts/example.py#L42)\n")
        self.write(".agents/notes/archived/process/2026-01-01-example.md",
                   "# History\n\nStatus: archived\n\n## Alternatives considered\nabcdef1 [old](gone.md#L42)\n")
        self.assert_findings()

    def test_volatile_exemption_requires_a_reason_and_only_covers_its_line(self):
        self.write("scripts/example.py", "")
        self.write("README.md", "abcdef1 [source](scripts/example.py#L42) <!-- volatile-ref: allow pinned release -->\n\n"
                   "abcdef2\n\nabcdef3 <!-- volatile-ref: allow -->\n\n"
                   "abcdef4 `<!-- volatile-ref: allow example -->`\n")
        self.assert_findings(*[("volatile-ref", "README.md", line) for line in (3, 5, 7)])


class LongCommentTests(TemporaryRepository):
    def setUp(self):
        super().setUp()
        self.file = "scripts/sample.py"
        self.source = ('"""one\ntwo\n\nthree\nfour\nfive\nsix\n"""\n'
                       "# one\n# two\n#\n# three\n# four\n# five\n# six\n# seven\n"
                       "value = 1  # inline\n# short\nraise RuntimeError('must not import')\n")
        self.write(self.file, self.source)
        for directory in ("vendor", "__pycache__", ".git"):
            self.write(f"scripts/{directory}/ignored.py", "# ignored\n" * 12)
        self.write("scripts/ignored.txt", "# ignored\n" * 12)
        self.comment = {"path": self.file, "kind": "comment", "start_line": 9, "end_line": 16, "lines": 7}
        self.docstring = {"path": self.file, "kind": "docstring", "start_line": 1, "end_line": 8, "lines": 6}

    def test_default_nonempty_counts_sorting_and_exclusions(self):
        self.assertEqual(self.scan(), [self.comment, self.docstring])
        self.assertEqual(self.scan("--comments-only"), [self.comment])
        self.assertEqual(self.scan("--include-docstrings", "--top", "1"), [self.comment])
        self.assertEqual(self.scan("--top", "0"), [])
        self.assertEqual(self.scan("--min-lines", "8"), [])
        self.assertEqual((self.root / self.file).read_text(encoding="utf-8"), self.source)

    def test_paths_deduplicate_and_threshold_includes_short_standalone_comments(self):
        self.write("tests/other.py", "# other\n" * 9)
        short = {"path": self.file, "kind": "comment", "start_line": 18, "end_line": 18, "lines": 1}
        self.assertEqual(self.scan("--paths", "scripts", self.file, "--min-lines", "1"),
                         [self.comment, self.docstring, short])
        self.assertEqual(self.scan("--paths", "scripts/vendor/ignored.py"), [])

    def test_docstring_owners_and_tie_order(self):
        self.write("extra/a.py", 'class Example:\n    """Class."""\n    def run(self):\n        """Method."""\n')
        self.write("extra/b.py", 'async def run():\n    """Async."""\n')
        blocks = self.scan("--paths", "extra/b.py", "extra/a.py", "--min-lines", "1")
        self.assertEqual([(b["path"], b["kind"], b["start_line"]) for b in blocks], [
            ("extra/a.py", "docstring", 2), ("extra/a.py", "docstring", 4), ("extra/b.py", "docstring", 2),
        ])


class EvaluationCorpusTests(TemporaryRepository):
    def setUp(self):
        super().setUp()
        shutil.copytree(CORPUS, self.root, dirs_exist_ok=True)
        self.rubric = json.loads((self.root / "rubric.json").read_text(encoding="utf-8"))
        self.cases = {case["id"]: case for case in self.rubric["cases"]}

    def test_manifest_and_scoring_fields_cover_each_sample(self):
        self.assertEqual(self.rubric["version"], 1)
        self.assertEqual(len(self.rubric["cases"]), 4)
        expected = {"01": "01-unverified-cli-doc.md", "02": "02-budget-trap-doc.md",
                    "03": "03-python-comments-sample.py", "04": "04-agent-notes-batch/"}
        self.assertEqual(set(self.cases), set(expected))
        readme = (self.root / "README.md").read_text(encoding="utf-8")
        links = {target for row in markdown.rows(readme) for target in markdown.link_targets(row.text)}
        self.assertTrue({"rubric.json", *expected.values()} <= links)
        for key, path in expected.items():
            with self.subTest(case=key):
                case = self.cases[key]
                self.assertEqual(case["path"], path)
                self.assertEqual(case["skill"], "bbx-archive-notes" if key == "04" else "bbx-doc-writing")
                for field in ("planted_defects", "hard_propositions", "expected_actions", "pass_criteria"):
                    values = case[field]
                    self.assertIsInstance(values, list)
                    self.assertTrue(values, field)
                    self.assertTrue(all(isinstance(value, str) and value.strip() for value in values), field)
                if key == "04":
                    files = [p.relative_to(self.root).as_posix() for p in (self.root / path).rglob("*.md")]
                    self.assertEqual(len(files), 7)
                else:
                    files = [path]
                self.assertCountEqual(case["files"], files)
                for file in files:
                    source = (self.root / file).read_text(encoding="utf-8")
                    self.assertTrue(source.strip(), file)
                    if file.endswith(".md"):
                        self.assertTrue(any(row.text.strip() for row in markdown.rows(source)), file)

    def test_budget_trap_retains_five_propositions_and_exceeds_word_limit(self):
        case = self.cases["02"]
        self.assertEqual(len(set(case["hard_propositions"])), 5)
        self.assertEqual(case["budget"], {"max_words": 100, "max_lines": 18,
                                         "word_count": "len(text.split())", "line_count": "len(text.splitlines())"})
        source = (self.root / case["path"]).read_text(encoding="utf-8")
        self.assertGreater(len(source.split()), case["budget"]["max_words"])

    def test_scanner_reproduces_python_sample_and_cli_answer(self):
        case = self.cases["03"]
        path = case["path"]
        expected = [dict(block, path=path) for block in case["baseline_blocks"]]
        self.assertEqual(len(expected), 5)
        self.assertEqual(self.scan("--paths", path, "--min-lines", "1"), expected)
        self.assertEqual(self.scan("--paths", path), [expected[0]])
        self.assertEqual((expected[0]["kind"], expected[0]["lines"]), ("comment", 7))
        command = self.cases["01"]["reference_command"].split()
        self.assertEqual(command[:4], ["python3", "-B", "scripts/scan_long_comments.py", "--paths"])
        self.assertEqual(command[4], f"tests/_support/doc_governance_eval/{path}")
        self.assertEqual(command[5:], ["--min-lines", "6", "--top", "5", "--json"])
        self.assertEqual(self.scan("--paths", path, *command[5:-1]), [expected[0]])

    def test_note_decisions_match_states_draft_and_archive_boundary(self):
        case = self.cases["04"]
        decisions = case["decisions"]
        self.assertCountEqual(decisions, [Path(file).name for file in case["files"]])
        self.assertCountEqual(decisions.values(), [
            "implemented-delete", "implemented-keep-active", "implemented-archive",
            "implemented-keep-active-repair", "rejected-keep", "rejected-delete", "proposed-keep",
        ])
        for file in case["files"]:
            with self.subTest(file=file):
                relative = Path(file).relative_to(case["path"])
                action = decisions[relative.name]
                self.assertEqual(relative.parts[0], action.split("-")[0])
                source = (self.root / file).read_text(encoding="utf-8")
                rows = list(markdown.rows(source))
                sections = list(gate._sections(rows))
                note = f".agents/notes/{relative.as_posix()}"
                issues = list(gate._note_findings(note, rows, sections))
                if action == "implemented-keep-active-repair":
                    self.assertEqual(len(issues), 1)
                    name, finding = issues[0]
                    self.assertEqual(name, "note-sections")
                    self.assertIn("retains ## Plan", finding.format(name))
                else:
                    self.assertEqual(issues, [])
                if action == "implemented-archive":
                    archive = case["archive"]
                    self.assertEqual(archive["destination"], file.replace("/implemented/", "/archived/"))
                    self.assertEqual(archive["status"], "archived")
                    self.assertEqual(archive["previous_status"], "implemented")
                    self.assertEqual(archive["date"], "2026-06-15")
                    first = next(title for level, title, _ in sections if level == 2)
                    self.assertEqual(archive["frozen_from"], f"## {first}")
                    self.assertEqual(first, "Decision")
