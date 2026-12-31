"""Exercise the suite index and static fences against isolated repository trees."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.checks import check_docs_and_notes, check_test_suites, test_suites


_INDEX = "tests/suites.json"
_CONTRACT = "tests/contracts/test_alpha.py"
_ASSEMBLY = "tests/assembly/test_beta.py"
_NODE = "bbx-observer/tests/reader.test.mjs"


def _suite(*patterns):
    return {"domain": "example", "summary": "Example tests", "patterns": list(patterns)}


def _methods(count):
    return "".join(f"    def test_case_{i}(self): pass\n" for i in range(count))


class _SuiteFixture(unittest.TestCase):
    def setUp(self):
        super().setUp()
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.index = self.root / _INDEX
        self.data = {
            "schema_version": 1,
            "limits": {"max_file_bytes": 46080, "max_occ_class_tests": 20},
            "suites": {"sample-1": _suite(_CONTRACT)},
        }
        self.write(_CONTRACT)
        self.save()

    def write(self, relative, source=""):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(source.encode("utf-8"))
        return path

    def save(self):
        self.index.write_text(json.dumps(self.data), encoding="utf-8")

    def assert_index_error(self, message):
        with self.assertRaises(ValueError) as caught:
            test_suites.load_suites(self.root)
        self.assertIn(message, str(caught.exception))
        issues = check_test_suites.scan(self.root)
        self.assertEqual(len(issues), 1, issues)
        issue = issues[0]
        self.assertEqual((issue.file, issue.line), (_INDEX, 1))
        self.assertEqual(issue.invariant, str(caught.exception))

    def assert_invalid(self, message):
        self.save()
        self.assert_index_error(message)

    def assert_clean(self):
        self.assertEqual(check_test_suites.scan(self.root), [])


class SuiteSchemaTests(_SuiteFixture):
    def test_missing_unreadable_and_malformed_index(self):
        self.index.unlink()
        self.assert_index_error(_INDEX)
        for raw in (b"", b"{", b'{"x": 1,}', b"{} {}", b"\xff"):
            with self.subTest(raw=raw):
                self.index.write_bytes(raw)
                self.assert_index_error(_INDEX)

    def test_duplicate_keys_at_multiple_depths(self):
        valid = self.index.read_text(encoding="utf-8")
        for key, value in (("schema_version", "1"), ("max_file_bytes", "46080"),
                           ("domain", '"example"')):
            with self.subTest(key=key):
                field = f'"{key}": {value}'
                self.index.write_text(valid.replace(field, f"{field}, {field}"), encoding="utf-8")
                self.assert_index_error(f"duplicate JSON key: {key!r}")

    def test_nonfinite_constants_are_rejected_during_parsing(self):
        for value, token in ((float("nan"), "NaN"), (float("inf"), "Infinity"),
                             (float("-inf"), "-Infinity")):
            with self.subTest(token=token):
                self.data["limits"]["max_file_bytes"] = value
                self.assert_invalid(f"invalid JSON constant: {token!r}")

    def test_version_requires_integer_one(self):
        for value in (True, False, 1.0, "1", 0, 2, None):
            with self.subTest(value=value):
                self.data["schema_version"] = value
                self.assert_invalid("schema_version must be the integer 1")

    def test_limits_require_positive_integers(self):
        limits = self.data["limits"]
        for key, original in list(limits.items()):
            for value in (True, False, 1.0, "1", 0, -1, None):
                with self.subTest(key=key, value=value):
                    limits[key] = value
                    self.assert_invalid(f"limits.{key} must be a positive integer")
            limits[key] = original

    def test_exact_fields_at_each_level(self):
        for mapping, key in ((self.data, "schema_version"), (self.data["limits"], "max_file_bytes"),
                             (self.data["suites"]["sample-1"], "domain")):
            with self.subTest(key=key):
                original = mapping.pop(key)
                self.assert_invalid("expected an object with fields")
                mapping[key] = original
                mapping["extra"] = True
                self.assert_invalid("expected an object with fields")
                del mapping["extra"]

    def test_suites_must_be_nonempty_object(self):
        for value in ({}, [], None, "sample"):
            with self.subTest(value=value):
                self.data["suites"] = value
                self.assert_invalid("suites must be a nonempty object")

    def test_suite_ids_are_lowercase_hyphenated_ascii(self):
        for name in ("", "Upper", "a_b", "-abc", "abc-", "a--b", "a/b", "é", "a\n"):
            with self.subTest(name=name):
                self.data["suites"] = {name: _suite(_CONTRACT)}
                self.assert_invalid("invalid suite-id")
        self.data["suites"] = {"0-a2-3": _suite(_CONTRACT)}
        self.save()
        self.assert_clean()

    def test_nonempty_domain_and_summary(self):
        for key in ("domain", "summary"):
            for value in ("", " \t", None, 1):
                with self.subTest(key=key, value=value):
                    entry = _suite(_CONTRACT)
                    entry[key] = value
                    self.data["suites"]["sample-1"] = entry
                    self.assert_invalid(f"expected nonempty {key}")

    def test_patterns_require_nonempty_array_of_nonblank_strings(self):
        entry = self.data["suites"]["sample-1"]
        for value in ([], _CONTRACT, None, {}):
            with self.subTest(value=value):
                entry["patterns"] = value
                self.assert_invalid("empty suite or invalid patterns array")
        for value in ("", " \n", None, False, 1):
            with self.subTest(value=value):
                entry["patterns"] = [_CONTRACT, value]
                self.assert_invalid("empty or invalid pattern")


class SuiteOwnershipTests(_SuiteFixture):
    def test_filename_globs_deduplicate_and_sort_across_python_directories(self):
        other = "tests/contracts/test_zeta.py"
        for path in (other, _ASSEMBLY, _NODE, "tests/contracts/_helper.py",
                     "tests/contracts/test_bad-name.py", "tests/contracts/sub/test_nested.py",
                     "tests/_support/test_support.py", "bbx-observer/tests/.hidden.test.mjs",
                     "bbx-observer/tests/sub/nested.test.mjs", "bbx-observer/tests/other.mjs"):
            self.write(path)
        (self.root / "tests/contracts/test_directory.py").mkdir()
        self.data["suites"] = {
            "python": _suite("tests/contracts/test_[az]*.py", "tests/assembly/test_?eta.py",
                             _CONTRACT, _CONTRACT),
            "node": _suite("bbx-observer/tests/*.test.mjs"),
        }
        self.save()
        self.assert_clean()
        config = test_suites.load_suites(self.root)
        self.assertEqual(tuple(config.suites), ("node", "python"))
        self.assertEqual(config.suites["node"].runtime, "node")
        self.assertEqual(config.suites["node"].files, (_NODE,))
        self.assertEqual(config.suites["python"].runtime, "python")
        expected = (_ASSEMBLY, _CONTRACT, other)
        self.assertEqual(config.suites["python"].files, expected)
        self.assertEqual(test_suites.resolve_suite_files(self.root, config, "python"),
                         tuple(self.root / rel for rel in expected))

    def test_discoverable_subpackage_tests_are_orphans_even_with_broad_globs(self):
        self.write(_ASSEMBLY)
        self.data["suites"] = {"python": _suite("tests/contracts/*.py", "tests/assembly/*.py")}
        self.save()
        contract = "tests/contracts/sub/deep/test_nested.py"
        assembly = "tests/assembly/sub/test_nested.py"
        self.write(contract)
        self.write(assembly)
        self.write("tests/contracts/sub/deep/__init__.py")
        self.write("tests/contracts/sub/test_bad-name.py")
        self.write("tests/assembly/sub/_helper.py")
        self.assert_clean()
        self.write("tests/contracts/sub/__init__.py")
        self.assert_index_error(f"orphan test files: {contract}")
        self.write("tests/assembly/sub/__init__.py")
        self.assert_index_error(f"orphan test files: {assembly}, {contract}")

    def test_resolution_uses_frozen_ownership_and_checks_root_and_id(self):
        config = test_suites.load_suites(self.root)
        self.index.unlink()
        self.write("tests/contracts/test_later.py")
        self.assertEqual(test_suites.resolve_suite_files(self.root, config, "sample-1"),
                         (self.root / _CONTRACT,))
        with self.assertRaises(TypeError):
            config.suites["added"] = config.suites["sample-1"]
        with self.assertRaisesRegex(ValueError, "unknown suite: absent"):
            test_suites.resolve_suite_files(self.root, config, "absent")
        with self.assertRaisesRegex(ValueError, "different repository root"):
            test_suites.resolve_suite_files(self.root / "tests", config, "sample-1")

    def test_globs_cannot_escape_or_match_directory_segments(self):
        for pattern in ("*.py", "tests/*/test_*.py", "tests/**/test_*.py",
                        "tests/contracts/*/*.py", "tests/contracts/../assembly/test_*.py",
                        "tests/contracts/", "tests/contracts/.", "tests/contracts/..",
                        "tests/contracts/test_\\*.py", "tests/contracts/test_\x00.py",
                        "tests/_support/*.py", "bbx-observer/*/*.test.mjs", "/" + _CONTRACT):
            with self.subTest(pattern=pattern):
                self.data["suites"]["sample-1"] = _suite(_CONTRACT, pattern)
                self.assert_invalid("invalid test pattern")

    def test_each_pattern_needs_a_case_sensitive_candidate(self):
        self.write("tests/contracts/_helper.py")
        self.write("tests/contracts/sub/test_nested.py")
        for pattern in ("tests/contracts/test_Alpha.py", "tests/contracts/test_missing*.py",
                        "tests/contracts/_helper.py", "tests/contracts/*nested.py"):
            with self.subTest(pattern=pattern):
                self.data["suites"]["sample-1"] = _suite(_CONTRACT, pattern)
                self.assert_invalid(f"pattern matches no test files: {pattern}")

    def test_collision_after_unicode_decomposition_and_casefold(self):
        # Preserve both directory spellings even on normalization-insensitive volumes.
        first = self.write("tests/contracts/test_Écho.py")
        second = self.write("tests/contracts/test_e\u0301CHO.py")
        self.data["suites"]["sample-1"] = _suite("tests/contracts/test_*.py")
        self.save()
        with patch.object(Path, "iterdir", return_value=[first, second, self.root / _CONTRACT]):
            self.assert_index_error("NFD + casefold path collision")

    def test_mixed_runtimes_are_rejected(self):
        self.write(_NODE)
        self.data["suites"]["sample-1"] = _suite(_CONTRACT, _NODE)
        self.assert_invalid("cannot mix Python and Node tests")

    def test_orphans_include_both_runtimes_in_sorted_order(self):
        self.write(_ASSEMBLY)
        self.write(_NODE)
        self.assert_index_error(f"orphan test files: {_NODE}, {_ASSEMBLY}")

    def test_overlap_reports_both_owners_and_file(self):
        self.data["suites"]["other"] = _suite("tests/contracts/test_*.py")
        self.assert_invalid(f"overlapping suites for {_CONTRACT}: other and sample-1")

    def test_concrete_source_recognition(self):
        for path in (_CONTRACT, _ASSEMBLY, _NODE, "tests/_support/nested/helper.py",
                     "tests/contracts/_base.py", "tests/__init__.py"):
            with self.subTest(path=path):
                self.assertTrue(test_suites.is_test_source_path(path))
        for path in ("tests/contracts/", "tests/contracts/test_*.py", "tests/../other.py",
                     "tests//test_a.py", "tests/./test_a.py", "tests/contracts/test_?.py",
                     "bbx-observer/tests/*.test.mjs", "bbx-observer/tests/sub/a.test.mjs",
                     "scripts/checks/test_suites.py", _INDEX):
            with self.subTest(path=path):
                self.assertFalse(test_suites.is_test_source_path(path))

    def test_module_recognition_accepts_qualified_test_names(self):
        for token in ("tests.contracts.test_alpha", "tests.assembly.test_beta.Exam.test_one"):
            self.assertTrue(test_suites.is_test_module_name(token), token)
        for token in ("tests.contracts", "tests.contracts.test_", "tests.contracts.test_*",
                      "tests.contracts._base", "tests._support.test_alpha", "tests.assembly.test_a.",
                      "tests.contracts.test_a.invalid-name", "other.contracts.test_alpha"):
            self.assertFalse(test_suites.is_test_module_name(token), token)


class SuiteDocumentationTests(_SuiteFixture):
    guide = "docs/lifecycle.md"
    postmortem = "docs/postmortem/0001-example.md"

    def setUp(self):
        super().setUp()
        self.write("doc-budgets.json", "{}")
        for kind in ("architecture-overview", "architecture-domain", "philosophy",
                     "governance-reference", "postmortem-index", "postmortem"):
            self.write(f".agents/skills/bbx-doc-writing/templates/{kind}.md", f"# {kind}\n")
        self.write(_ASSEMBLY)
        self.write(_NODE)
        self.write("tests/_support/nested/helper.py")
        self.data["suites"]["assembly"] = _suite(_ASSEMBLY)
        self.data["suites"]["observer-node"] = _suite(_NODE)
        self.save()

    def assert_findings(self, *expected):
        findings = list(check_docs_and_notes._fast_findings(self.root))
        actual = [(gate, issue.file, issue.line) for gate, issue in findings]
        self.assertCountEqual(actual, expected, findings)

    def write_guide(self, content):
        self.write(self.guide, "---\ndescription: Check resource lifecycle rules and test suites.\n"
                   "kind: governance-reference\n---\n" + content)

    def write_postmortem(self, guards):
        self.write(self.postmortem, "---\ndescription: Review the example incident and its guardrails.\n"
                   "kind: postmortem\n---\n"
                   "## Executive summary\n\nExample incident.\n\n"
                   "## Guardrails\n\n" + guards + "\n")

    def test_concrete_python_and_node_links_are_rejected_at_use(self):
        for target in (_CONTRACT, _ASSEMBLY, _NODE, "tests/_support/nested/helper.py"):
            for link, gates in ((f"[source](../{target}#L1)", ("test-doc-link", "volatile-ref")),
                                (f"[source][ref]\n\n[ref]: ../{target}", ("test-doc-link",))):
                with self.subTest(link=link):
                    self.write_guide(f"# Guide\n\n{link}\n")
                    self.assert_findings(*((gate, self.guide, 7) for gate in gates))

    def test_reference_followed_by_chinese_prose_checks_target_at_use(self):
        for target, gate in ((_NODE, "test-doc-link"), (_CONTRACT, "test-doc-link"),
                             (f"{_INDEX}#absent", "test-suite-anchor"),
                             (_INDEX, "test-suite-anchor")):
            with self.subTest(target=target):
                self.write_guide(f"# Guide\n\n[读取器测试][ref]检查数据。\n\n[ref]: ../{target}\n")
                self.assert_findings((gate, self.guide, 7))

    def test_concrete_paths_and_modules_in_prose_and_commands(self):
        for content, line in ((f"`{_CONTRACT}:12`", 1),
                              (f"`../{_ASSEMBLY}`", 1),
                              (f"`node --test {_NODE}`", 1),
                              ("`tests.contracts.test_alpha`", 1),
                              ("Run tests.assembly.test_beta.Exam.test_one", 1),
                              ("`python3 -m unittest tests.contracts.test_alpha`", 1),
                              (f"```sh\npython3 {_ASSEMBLY}\n```", 2),
                              ("```sh\npython3 -m unittest tests.assembly.test_beta\n```", 2)):
            with self.subTest(content=content):
                self.write_guide(content + "\n")
                self.assert_findings(("test-doc-link", self.guide, line + 4))

    def test_root_documents_and_active_notes_enforce_both_rules(self):
        expected = []
        for file in ("README.md", "AGENTS.md"):
            self.write(file, f"`{_CONTRACT}`\n\n[suite]({_INDEX}#absent)\n")
            expected.extend((("test-doc-link", file, 1), ("test-suite-anchor", file, 3)))
        for state in ("implemented", "rejected"):
            file = f".agents/notes/{state}/architecture/2026-12-01-example.md"
            self.write(file, f"Status: {state}\n\n## Alternatives considered\n\n## Decision\n\n"
                       f"`{_CONTRACT}`\n\n[suite](../../../../{_INDEX}#absent)\n")
            expected.extend((("test-doc-link", file, 7), ("test-suite-anchor", file, 9)))
        self.assert_findings(*expected)

    def test_directories_globs_and_suite_commands_are_allowed(self):
        self.write_guide("[contracts](../tests/contracts/) and `tests/assembly/`\n\n"
                         "`tests/contracts/test_*.py` and `tests.contracts.test_*`\n\n"
                         "```sh\nnode --test bbx-observer/tests/*.test.mjs\n"
                         "python3 scripts/run_tests_parallel.py --suite sample-1\n```\n")
        self.assert_findings()

    def test_archived_notes_and_conductor_examples_are_exempt(self):
        self.write(".agents/notes/archived/architecture/2026-12-01-example.md",
                   "Status: archived\n\n## Alternatives considered\n\n"
                   f"[source](../../../../{_CONTRACT}) and [suite](../../../../{_INDEX}#absent)\n")
        self.write("boxes/conductor/README.md", f"`{_CONTRACT}` and `tests.assembly.test_beta`\n")
        self.assert_findings()

    def test_suite_links_require_known_fragments_at_the_use_line(self):
        for fragment in ("", "#", "#absent", "#Sample-1"):
            target = f"../{_INDEX}{fragment}"
            for link in (f"[suite]({target})", f"[suite][ref]\n\n[ref]: {target}"):
                with self.subTest(link=link):
                    self.write_guide(f"# Guide\n\n{link}\n")
                    self.assert_findings(("test-suite-anchor", self.guide, 7))

    def test_populated_python_and_node_suite_links_are_allowed(self):
        self.write_guide(f"[Python](../{_INDEX}#sample-1) and [Node][observer]\n\n"
                         f"[observer]: ../{_INDEX}#observer-node\n")
        self.assert_findings()

    def test_postmortem_accepts_direct_and_used_reference_suite_links(self):
        target = f"../../{_INDEX}#sample-1"
        for guards in (f"[suite]({target})",
                       f"[suite][ref]\n\n[ref]: {target}",
                       f"[suite][]\n\n[suite]: {target}",
                       f"[读取器测试][ref]检查数据。\n\n[ref]: {target}",
                       f"[读取器测试][]检查数据。\n\n[读取器测试]: {target}",
                       f"[suite]\n\n## Details\n\n[suite]: {target}"):
            with self.subTest(guards=guards):
                self.write_postmortem(guards)
                self.assert_findings()

    def test_postmortem_rejects_images_unused_definitions_and_outside_links(self):
        target = f"../../{_INDEX}#sample-1"
        for guards in (f"![image]({target})",
                       f"![image][ref]\n\n[ref]: {target}",
                       f"![读取器测试][ref]检查数据。\n\n[ref]: {target}",
                       f"[ref]检查数据。\n\n[ref]: {target}",
                       f"[unused]: {target}",
                       f"`[suite]({target})`",
                       f"## Details\n\n[suite]({target})",
                       f"[ref]: {target}\n\n## Details\n\n[suite][ref]"):
            with self.subTest(guards=guards):
                self.write_postmortem(guards)
                self.assert_findings(("postmortem", self.postmortem, 9))

    def test_postmortem_invalid_anchors_fail_both_checks(self):
        for fragment in ("", "#absent"):
            target = f"../../{_INDEX}{fragment}"
            for guards in (f"[suite]({target})", f"[suite][ref]\n\n[ref]: {target}"):
                with self.subTest(guards=guards):
                    self.write_postmortem(guards)
                    self.assert_findings(("test-suite-anchor", self.postmortem, 11),
                                         ("postmortem", self.postmortem, 9))

    def test_postmortem_suite_must_match_a_real_test_file(self):
        self.write_postmortem(f"[suite](../../{_INDEX}#sample-1)")
        (self.root / _CONTRACT).unlink()
        self.assert_findings(("test-suite-anchor", self.postmortem, 11),
                             ("postmortem", self.postmortem, 9))

    def test_postmortem_test_source_is_not_a_guard(self):
        self.write_postmortem(f"[source](../../{_CONTRACT})")
        self.assert_findings(("test-doc-link", self.postmortem, 11),
                             ("postmortem", self.postmortem, 9))

    def test_documents_and_static_guards_without_suite_index(self):
        self.index.unlink()
        self.write_guide("See `tests/contracts/`.\n")
        with patch.object(test_suites, "load_suites") as load:
            for guard in ("scripts/checks/check_example.py", "hooks/pre-commit"):
                with self.subTest(guard=guard):
                    self.write(guard)
                    self.write_postmortem(f"[guard](../../{guard})")
                    self.assert_findings()
            load.assert_not_called()


class SuiteFenceTests(_SuiteFixture):
    def test_byte_limit_includes_helpers_support_assembly_and_node(self):
        self.data["suites"] = {"python": _suite(_CONTRACT, _ASSEMBLY), "node": _suite(_NODE)}
        self.data["limits"]["max_file_bytes"] = 32
        self.save()
        sources = (_CONTRACT, _ASSEMBLY, "tests/contracts/_base.py",
                   "tests/_support/nested/helper.py", "tests/other.py", _NODE)
        for relative in sources:
            prefix = "//" if relative == _NODE else "#"
            self.write(relative, prefix + "é" + "x" * (30 - len(prefix)))
        self.assert_clean()
        for relative in sources:
            with self.subTest(relative=relative):
                path = self.root / relative
                original = path.read_bytes()
                self.assertEqual(len(original), 32)
                path.write_bytes(original + b"x")
                issues = check_test_suites.scan(self.root)
                self.assertEqual(len(issues), 1, issues)
                self.assertEqual((issues[0].file, issues[0].line), (relative, 1))
                self.assertIn("33 bytes exceeds max_file_bytes=32 by 1 bytes", issues[0].invariant)
                path.write_bytes(original)

    def test_syntax_error_is_reported_at_source_line(self):
        self.write(_CONTRACT, "# fixture\nclass Broken(:\n")
        issues = check_test_suites.scan(self.root)
        self.assertEqual(len(issues), 1, issues)
        self.assertEqual((issues[0].file, issues[0].line), (_CONTRACT, 2))

    def install_roots(self):
        self.write("tests/contracts/_occ_test_base.py", "class OccTestBase: pass\n")
        self.write("tests/_support/lease.py", "class LeaseKernelBase: pass\n")

    def assert_class_limit(self, source, line, limit=20):
        self.write(_CONTRACT, source)
        self.assert_clean()
        self.write(_CONTRACT, source + "    async def test_extra(self): pass\n")
        issues = check_test_suites.scan(self.root)
        self.assertEqual(len(issues), 1, issues)
        self.assertEqual((issues[0].file, issues[0].line), (_CONTRACT, line))
        self.assertIn(f"tests.contracts.test_alpha.Exam has {limit + 1} tests, "
                      f"max_occ_class_tests={limit}", issues[0].invariant)

    def test_direct_occ_and_lease_boundaries(self):
        self.install_roots()
        for imports, base in (("from tests.contracts._occ_test_base import OccTestBase", "OccTestBase"),
                              ("import tests._support.lease as lease", "lease.LeaseKernelBase")):
            with self.subTest(base=base):
                self.assert_class_limit(f"{imports}\nclass Exam({base}):\n" + _methods(20), 2)

    def test_transitive_occ_and_lease_boundaries_through_relative_imports(self):
        self.install_roots()
        for statement in ("from ._occ_test_base import OccTestBase as Root",
                          "from .._support.lease import LeaseKernelBase as Root"):
            with self.subTest(statement=statement):
                self.write("tests/contracts/_shared.py", f"{statement}\nclass Shared(Root): pass\n")
                self.write("tests/contracts/_bridge.py", "from ._shared import Shared as Parent\n")
                self.assert_class_limit(
                    "from ._bridge import Parent\nclass Local(Parent): pass\nclass Exam(Local):\n"
                    + _methods(20), 3)

    def test_diamond_mixins_overrides_and_async_methods_count_once(self):
        self.install_roots()
        self.write("tests/_support/mixins.py",
                   "class Common:\n"
                   "    async def test_inherited(self): pass\n"
                   "    def test_overridden(self): pass\n"
                   "class Left(Common): pass\n"
                   "class Right(Common): pass\n")
        self.assert_class_limit(
            "from tests._support.mixins import Left, Right\n"
            "from ._occ_test_base import OccTestBase\n"
            "class Exam(Left, Right, OccTestBase):\n"
            "    def test_overridden(self): pass\n"
            "    def helper(self): pass\n" + _methods(18), 3)

    def test_configured_class_limit_applies_only_to_qualified_roots(self):
        self.install_roots()
        self.data["limits"]["max_occ_class_tests"] = 2
        self.save()
        self.assert_class_limit(
            "from tests._support.lease import LeaseKernelBase as Root\n"
            "class LeaseKernelBase: pass\n"
            "class Unrelated(LeaseKernelBase):\n" + _methods(21)
            + "class Exam(Root):\n" + _methods(2), 25, limit=2)

    def test_shared_contract_base_cannot_define_sync_or_async_tests(self):
        helper = "tests/contracts/_shared.py"
        self.write(helper, "class Shared:\n"
                   "    def helper(self): pass\n"
                   "    def test_sync(self): pass\n"
                   "    async def test_async(self): pass\n")
        issues = check_test_suites.scan(self.root)
        self.assertEqual([(issue.file, issue.line) for issue in issues], [(helper, 3), (helper, 4)])
        for issue, method in zip(issues, ("test_sync", "test_async")):
            self.assertIn(f"shared base defines tests.contracts._shared.Shared.{method}", issue.invariant)
