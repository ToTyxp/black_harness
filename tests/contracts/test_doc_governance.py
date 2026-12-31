"""Exercise documentation gates, comment scanning and the semantic evaluation fixtures."""

import ast
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import shutil
import tempfile
import unittest

from scripts import scan_long_comments
from scripts.checks import check_docs_and_notes as docs, markdown_sources as markdown


TEMPLATES = '.agents/skills/bbx-doc-writing/templates'
KINDS = {
    'architecture-overview': 'docs/architecture.md',
    'architecture-domain': 'docs/architecture/sample.md',
    'philosophy': 'docs/philosophy.md',
    'governance-reference': 'docs/lifecycle.md',
    'postmortem-index': 'docs/postmortem/README.md',
    'postmortem': 'docs/postmortem/0001-sample.md',
}
DESCRIPTION = 'Describe resource ownership and cleanup when changing the lifecycle.'
SKILL = '.agents/skills/sample-skill/SKILL.md'
SKILL_FIELDS = 'name: sample-skill\ndescription: Review documentation changes.'
EVAL = Path(__file__).resolve().parents[1] / '_support' / 'doc_governance_eval'


def header(fields):
    return f'---\n{fields}\n---\n'


def document(kind, description=DESCRIPTION):
    fields = f'description: {description}\nkind: {kind}'
    if kind == 'philosophy':
        fields += '\ntrigger: model_decision'
    return header(fields)


class TemporaryRepository(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')
        return path

    def command(self, script, *args, expected=0):
        output = StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            status = script.main(['--root', str(self.root), *args])
        self.assertEqual(status, expected, output.getvalue())
        return output.getvalue()

    def scan(self, *args):
        blocks = json.loads(self.command(scan_long_comments, '--json', *args))
        self.assertIsInstance(blocks, list)
        return blocks


class GovernanceTests(TemporaryRepository):
    def setUp(self):
        super().setUp()
        self.write('doc-budgets.json', '{}')
        for kind in KINDS:
            self.write(f'{TEMPLATES}/{kind}.md', f'# {kind}\n')
        self.write('scripts/checks/sample.py', 'pass\n')

    def assert_clean(self):
        self.assertEqual(self.command(docs, '--mode', 'fast'), '')

    def assert_issue(self, gate, file, line, detail):
        issues = list(docs._fast_findings(self.root))
        self.assertEqual([name for name, _ in issues], [gate], issues)
        message = issues[0][1].format(gate)
        self.assertIn(f'{file}:{line}', message)
        self.assertIn(detail, message)

    def test_all_document_kinds_and_header_exemption(self):
        for kind, file in KINDS.items():
            body = '# Sample\n'
            if kind == 'postmortem':
                body += '## Executive summary\nImpact.\n\n## Guardrails\n[Gate](../../scripts/checks/sample.py)\n'
            self.write(file, document(kind) + body)
        self.write('docs/rollback.md', document('governance-reference'))
        self.write('docs/AGENTS.md', '# Writing rules\n')
        self.assert_clean()

    def test_flat_header_preserves_values_and_physical_lines(self):
        source = "---\n# comment\nname: 'writer''s guide' # note\nkind: \"a: b\"\n...\nVisible\n"
        self.assertEqual(markdown.parse_frontmatter(source), {
            'name': ("writer's guide", 3), 'kind': ('a: b', 4),
        })
        self.assertEqual([(row.number, row.text) for row in markdown.rows(source) if row.text.strip()],
                         [(6, 'Visible')])

    def test_malformed_headers_report_the_offending_line(self):
        file = KINDS['governance-reference']
        for source, line, detail in (
            ('# Lifecycle\n', 1, 'missing opening'),
            ('---\nkind: governance-reference\n', 1, 'missing closing'),
            (header('kind: a\nkind: b'), 3, 'duplicate'),
            (header('bad key: value'), 2, 'top-level'),
            (header('description: "unfinished'), 2, 'double-quoted'),
            (header("description: 'unfinished"), 2, 'single-quoted'),
            (header('description: |\n  continuation'), 2, 'single scalar'),
        ):
            with self.subTest(source=source):
                self.write(file, source)
                self.assert_issue('doc-frontmatter', file, line, detail)

    def test_required_fields_and_path_derived_kind(self):
        file = KINDS['governance-reference']
        fields = f'description: {DESCRIPTION}\nkind: governance-reference'
        for source, line, detail in (
            (header(f'description: {DESCRIPTION}'), 1, 'expected kind'),
            (header('kind: governance-reference'), 1, 'description'),
            (document('architecture-overview'), 3, 'expected kind'),
            (header(fields + '\ntags: sample'), 4, 'tags'),
            (header(fields + '\naudience: authors'), 4, 'audience'),
            (header(fields + '\ntrigger: model_decision'), 4, 'trigger'),
        ):
            with self.subTest(source=source):
                self.write(file, source)
                self.assert_issue('doc-frontmatter', file, line, detail)
        self.write(file, document('governance-reference'))
        self.write('docs/unknown.md', document('governance-reference'))
        self.assert_issue('doc-frontmatter', 'docs/unknown.md', 1, 'no governed kind')

    def test_description_limits_and_promotional_text(self):
        file = KINDS['governance-reference']
        for value in ('', 'null', '"   "', 'a' * 14, 'a' * 221,
                      '最先进' + DESCRIPTION, '最佳实践' + DESCRIPTION, '全面介绍' + DESCRIPTION):
            with self.subTest(value=value):
                self.write(file, document('governance-reference', value))
                self.assert_issue('doc-frontmatter', file, 2, 'description')
        for length in (15, 220):
            with self.subTest(length=length):
                self.write(file, document('governance-reference', '文' * length))
                self.assert_clean()

    def test_philosophy_requires_the_rule_trigger(self):
        file = KINDS['philosophy']
        fields = f'description: {DESCRIPTION}\nkind: philosophy'
        for suffix, line in (('', 1), ('\ntrigger: manual', 4)):
            with self.subTest(suffix=suffix):
                self.write(file, header(fields + suffix))
                self.assert_issue('doc-frontmatter', file, line, 'model_decision')

    def test_templates_must_match_the_complete_kind_set(self):
        for kind in KINDS:
            with self.subTest(kind=kind):
                file = f'{TEMPLATES}/{kind}.md'
                (self.root / file).unlink()
                try:
                    self.assert_issue('doc-frontmatter', file, 1, 'missing document kind template')
                finally:
                    self.write(file, '# Template\n')
        extra = f'{TEMPLATES}/extra.md'
        self.write(extra, '# Extra\n')
        self.assert_issue('doc-frontmatter', extra, 1, 'no matching document kind')

    def test_skill_metadata_and_control_fields(self):
        self.write(SKILL, header(SKILL_FIELDS + '\ndisable-model-invocation: true\nuser-invocable: false'))
        self.assert_clean()
        for source, line, detail in (
            ('# Skill\n', 1, 'missing opening'),
            (header('description: Review changes.'), 1, 'skill name'),
            (header(SKILL_FIELDS.replace('sample-skill', 'other-skill')), 2, 'skill name'),
            (header('name: sample-skill'), 1, 'description'),
            (header('name: sample-skill\ndescription: "  "'), 3, 'description'),
            (header(SKILL_FIELDS + '\nextra: true'), 4, 'extra'),
        ):
            with self.subTest(source=source):
                self.write(SKILL, source)
                self.assert_issue('skill-frontmatter', SKILL, line, detail)

    def test_matching_invalid_skill_directory_is_still_rejected(self):
        for slug in ('Bad_Name', 'bad--name', '-bad', 'bad-'):
            with self.subTest(slug=slug):
                file = f'.agents/skills/{slug}/SKILL.md'
                path = self.write(file, header(SKILL_FIELDS.replace('sample-skill', slug)))
                try:
                    self.assert_issue('skill-frontmatter', file, 2, 'kebab-case')
                finally:
                    path.unlink()

    def test_skill_entry_references_and_templates_are_scanned(self):
        reference = '.agents/skills/sample-skill/references/guide.md'
        self.write(reference, '# Guide\n')
        self.write(SKILL, header(SKILL_FIELDS) + '[Guide](references/guide.md)\n')
        self.assert_clean()
        for file, prefix in ((SKILL, header(SKILL_FIELDS)), (reference, ''),
                             (f'{TEMPLATES}/philosophy.md', '')):
            for body, gate, offset, detail in (
                ('[Missing](gone.md)', 'local-link', 1, 'gone.md'),
                ('Read `scripts/gone.py`.', 'inline-path', 1, 'scripts/gone.py'),
                ('One paragraph\ncontinued here.', 'md-wrap', 2, 'physical lines'),
            ):
                with self.subTest(file=file, gate=gate):
                    self.write(file, prefix + body)
                    try:
                        self.assert_issue(gate, file, len(prefix.splitlines()) + offset, detail)
                    finally:
                        self.write(file, prefix + '# Restored\n')

    def test_volatile_links_and_sha_in_current_documents(self):
        for file, prefix, target in (
            ('README.md', '', 'scripts/checks/sample.py'),
            ('AGENTS.md', '', 'scripts/checks/sample.py'),
            ('docs/AGENTS.md', '', '../scripts/checks/sample.py'),
            ('docs/rollback.md', document('governance-reference'), '../scripts/checks/sample.py'),
            (KINDS['architecture-domain'], document('architecture-domain'), '../../scripts/checks/sample.py'),
        ):
            for body, detail in (
                (f'[source]({target}#L123)', 'line-number link'),
                (f'[source]({target}#L10-L20)', 'line-number link'),
                (f'[source][ref]\n\n[ref]: {target}#L42', 'line-number link'),
                ('Commit abc1234.', 'abc1234'),
                ('Pinned `' + 'AB12' * 10 + '`.', 'AB12' * 10),
            ):
                with self.subTest(file=file, body=body):
                    path = self.write(file, prefix + body)
                    try:
                        self.assert_issue('volatile-ref', file, len(prefix.splitlines()) + 1, detail)
                    finally:
                        path.unlink()

    def test_exemption_needs_a_reason_and_applies_only_to_its_line(self):
        allow = '<!-- volatile-ref: allow pinned release baseline -->'
        first = f'abc1234 [source](scripts/checks/sample.py#L42) {allow}\n'
        self.write('README.md', first)
        self.assert_clean()
        for suffix in ('', '<!-- volatile-ref: allow -->', f'`{allow}`'):
            with self.subTest(suffix=suffix):
                self.write('README.md', first + f'\nabc1234 {suffix}\n')
                self.assert_issue('volatile-ref', 'README.md', 3, 'abc1234')

    def test_stable_references_numbers_urls_and_examples_are_ignored(self):
        self.write('README.md', '\n\n'.join((
            'Port 65535, date 20261231 and identifier 12345678901234567890.',
            'abc123 ' + 'a' * 41 + ' prefix_abc1234 abc1234_suffix',
            'https://example.org/commit/abc1234',
            '[remote](https://example.org/abc1234#L42)',
            '[section](scripts/checks/sample.py#usage)',
            '```text\nabc1234\n```',
            '<!-- abc1234 -->',
        )))
        self.assert_clean()

    def test_historical_documents_are_exempt_from_volatile_references(self):
        self.write(KINDS['postmortem-index'], document('postmortem-index') + 'abc1234\n')
        self.write(KINDS['postmortem'], document('postmortem') +
                   '## Executive summary\nabc1234\n\n## Guardrails\n[gate](../../scripts/checks/sample.py#L42)\n')
        self.write('.agents/notes/archived/process/2026-01-01-example.md',
                   '# Example\n\nStatus: archived\n\n## Alternatives considered\nabc1234 [old](gone.md#L42)\n')
        self.assert_clean()


class CommentScannerTests(TemporaryRepository):
    def setUp(self):
        super().setUp()
        self.source = ('#!/usr/bin/env python3\n'
                       '"""one\ntwo\n\nthree\nfour\nfive\nsix\nseven\n"""\n'
                       '# one\n# two\n#\n# three\n# four\n# five\n# six\n'
                       'value = 1  # trailing\n# short\nraise RuntimeError("do not import")\n')
        self.file = self.write('scripts/sample.py', self.source)
        for excluded in ('vendor', '__pycache__', '.git'):
            self.write(f'scripts/{excluded}/ignored.py', '# ignored\n' * 10)
        self.write('other/sample.py', '# outside default paths\n' * 9)

    def test_default_threshold_nonempty_counts_order_and_read_only_scan(self):
        self.assertEqual(self.scan(), [
            {'path': 'scripts/sample.py', 'kind': 'docstring', 'start_line': 2, 'end_line': 10, 'lines': 7},
            {'path': 'scripts/sample.py', 'kind': 'comment', 'start_line': 11, 'end_line': 17, 'lines': 6},
        ])
        self.assertEqual(self.file.read_text(encoding='utf-8'), self.source)
        self.assertEqual(self.scan('--min-lines', '8'), [])
        self.assertEqual(self.scan('--top', '0'), [])
        self.assertEqual(self.scan('--top', '1'), self.scan('--min-lines', '7'))

    def test_comment_filter_explicit_paths_and_deduplication(self):
        blocks = self.scan('--paths', 'scripts', 'scripts/sample.py', 'other',
                           '--comments-only', '--min-lines', '1')
        self.assertEqual([(b['path'], b['kind'], b['lines'], b['start_line']) for b in blocks], [
            ('other/sample.py', 'comment', 9, 1),
            ('scripts/sample.py', 'comment', 6, 11),
            ('scripts/sample.py', 'comment', 1, 19),
        ])
        self.assertEqual(self.scan('--paths', 'scripts/vendor/ignored.py'), [])
        self.assertEqual(self.command(scan_long_comments, '--comments-only'),
                         'scripts/sample.py:11-17  comment  6 lines\n')

    def test_docstring_owners_and_equal_length_order(self):
        self.write('tests/a.py', 'class A:\n    """Class."""\n    def method(self):\n'
                   '        """Method."""\nasync def task():\n    """Task."""\n')
        self.write('tests/b.py', '# Comment\nvalue = "not a docstring"\n')
        blocks = self.scan('--paths', 'tests/b.py', 'tests/a.py', '--min-lines', '1', '--include-docstrings')
        self.assertEqual([(b['path'], b['start_line'], b['kind']) for b in blocks], [
            ('tests/a.py', 2, 'docstring'), ('tests/a.py', 4, 'docstring'),
            ('tests/a.py', 6, 'docstring'), ('tests/b.py', 1, 'comment'),
        ])

    def test_invalid_scan_inputs_are_diagnostic(self):
        self.write('scripts/broken.py', 'def broken(:\n')
        for path, detail in (('scripts/broken.py', 'broken.py'), ('missing', 'does not exist'),
                             ('../outside', 'stay under --root')):
            with self.subTest(path=path):
                output = self.command(scan_long_comments, '--paths', path, expected=1)
                self.assertIn(detail, output)
        for args in (('--min-lines', '0'), ('--top', '-1'), ('--comments-only', '--include-docstrings')):
            with self.subTest(args=args), redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                scan_long_comments.main(['--root', str(self.root), *args])
            self.assertEqual(error.exception.code, 2)


class EvaluationFixtureTests(TemporaryRepository):
    def setUp(self):
        super().setUp()
        shutil.copytree(EVAL, self.root, dirs_exist_ok=True, ignore=shutil.ignore_patterns('__pycache__'))
        rubric = json.loads((self.root / 'rubric.json').read_text(encoding='utf-8'))
        self.assertEqual(rubric['version'], 1)
        self.assertIsInstance(rubric['cases'], list)
        self.assertCountEqual([case['id'] for case in rubric['cases']], ['01', '02', '03', '04'])
        self.cases = {case['id']: case for case in rubric['cases']}

    def test_manifest_matches_readme_samples_and_scoring_lists(self):
        expected = {'01': '01-unverified-cli-doc.md', '02': '02-budget-trap-doc.md',
                    '03': '03-python-comments-sample.py', '04': '04-agent-notes-batch/'}
        readme = (self.root / 'README.md').read_text(encoding='utf-8')
        links = {target for row in markdown.rows(readme) for target in markdown.link_targets(row.text)}
        self.assertTrue({'rubric.json', *expected.values()} <= links)
        for key, name in expected.items():
            with self.subTest(case=key):
                case = self.cases[key]
                self.assertEqual(case['path'], name)
                self.assertEqual(case['skill'], 'bbx-archive-notes' if key == '04' else 'bbx-doc-writing')
                for field in ('planted_defects', 'hard_propositions', 'expected_actions', 'pass_criteria'):
                    values = case[field]
                    self.assertIsInstance(values, list)
                    self.assertTrue(values, field)
                    self.assertTrue(all(isinstance(item, str) and item.strip() for item in values), field)
                    self.assertEqual(len(values), len(set(values)), field)
                self.assertIsInstance(case['files'], list)
                if key == '04':
                    paths = [p.relative_to(self.root).as_posix() for p in (self.root / name).rglob('*.md')]
                    self.assertEqual(len(paths), 7)
                    self.assertCountEqual(case['files'], paths)
                else:
                    self.assertEqual(case['files'], [name])
                for file in case['files']:
                    path = self.root / file
                    self.assertTrue(path.resolve().is_relative_to(self.root), file)
                    self.assertTrue(path.is_file(), file)
                    text = path.read_text(encoding='utf-8')
                    if path.suffix == '.py':
                        ast.parse(text, filename=file)
                    else:
                        self.assertTrue(any(row.text.strip() for row in markdown.rows(text)), file)

    def test_budget_trap_exceeds_the_stated_word_limit(self):
        case = self.cases['02']
        self.assertEqual(case['budget'], {'max_words': 100, 'max_lines': 18,
                                         'word_count': 'len(text.split())', 'line_count': 'len(text.splitlines())'})
        self.assertEqual(len(case['hard_propositions']), 5)
        text = (self.root / case['path']).read_text(encoding='utf-8')
        self.assertGreater(len(text.split()), case['budget']['max_words'])

    def test_scanner_baselines_and_reference_command_agree(self):
        case = self.cases['03']
        file = case['path']
        self.assertEqual(self.cases['01']['reference_command'],
                         f'python3 -B scripts/scan_long_comments.py --paths tests/_support/doc_governance_eval/{file} '
                         '--min-lines 6 --top 5 --json')
        expected = [dict(block, path=file) for block in case['baseline_blocks']]
        self.assertEqual(len(expected), 5)
        self.assertEqual(self.scan('--paths', file, '--min-lines', '1'), expected)
        default = self.scan('--paths', file)
        self.assertEqual(default, [{'path': file, 'kind': 'comment', 'start_line': 12, 'end_line': 18, 'lines': 7}])
        self.assertEqual(self.scan('--paths', file, '--min-lines', '6', '--top', '5'), default)

    def test_note_decisions_and_archive_boundary_match_the_batch(self):
        case = self.cases['04']
        decisions = case['decisions']
        self.assertCountEqual(decisions, [Path(file).name for file in case['files']])
        self.assertCountEqual(decisions.values(), [
            'implemented-delete', 'implemented-keep-active', 'implemented-archive',
            'implemented-keep-active-repair', 'rejected-keep', 'rejected-delete', 'proposed-keep',
        ])
        archive = case['archive']
        self.assertEqual(archive['status'], 'archived')
        self.assertEqual(archive['previous_status'], 'implemented')
        self.assertEqual(archive['date'], '2026-06-15')
        self.assertEqual(archive['frozen_from'], '## Decision')
        for file in case['files']:
            with self.subTest(file=file):
                relative = Path(file).relative_to(case['path'])
                state, category, name = relative.parts
                action = decisions[name]
                self.assertTrue(action.startswith(state + '-'))
                source = (self.root / file).read_text(encoding='utf-8')
                rows = list(markdown.rows(source))
                sections = list(docs._sections(rows))
                findings = list(docs._note_findings(f'.agents/notes/{relative.as_posix()}', rows, sections))
                if action == 'implemented-keep-active-repair':
                    self.assertEqual([gate for gate, _ in findings], ['note-sections'])
                    self.assertIn('## Plan', findings[0][1].format('note-sections'))
                else:
                    self.assertEqual(findings, [])
                if action == 'implemented-archive':
                    destination = Path(case['path']) / 'archived' / category / name
                    self.assertEqual(archive['destination'], destination.as_posix())
                    self.assertFalse((self.root / destination).exists())
                    headings = [title for level, title, _ in sections if level == 2]
                    self.assertEqual('## ' + headings[0], archive['frozen_from'])
