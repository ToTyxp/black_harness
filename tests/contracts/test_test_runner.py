"""Contracts for parallel unittest scheduling and the Node test gate."""

from collections import Counter
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from scripts import run_tests_parallel as runner


def _case(name, size, body="pass"):
    return (f"class {name}(unittest.TestCase):\n"
            f"    def test_example(self):\n        {body}  # {'x' * size}\n")


class NodeRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tests = self.root / "bbx-observer/tests"
        self.tests.mkdir(parents=True)

    def run_gate(self, expected):
        script = Path(runner.__file__).with_name("run_node_tests.mjs")
        result = subprocess.run(["node", str(script)], cwd=self.root, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.stdout

    def test_no_files_or_empty_file_alongside_real_tests(self):
        self.run_gate(65)
        (self.tests / "good.test.mjs").write_text("import test from 'node:test'; test('ok', () => {});")
        (self.tests / "empty.test.mjs").touch()
        self.assertIn("empty.test.mjs", self.run_gate(65))

    def test_only_skip_todo_or_containers_do_not_count(self):
        path = self.tests / "pending.test.mjs"
        for body in (
            "test.skip('skip'); test.todo('todo');",
            "describe('empty', () => {});",
            "test('parent', async t => { await t.test('child', t => t.skip('later')); });",
        ):
            with self.subTest(body=body):
                path.write_text("import { describe, test } from 'node:test';\n" + body)
                self.assertIn(path.name, self.run_gate(65))

    def test_nested_leaves_in_imported_helper_count_per_process(self):
        (self.tests / "helper.mjs").write_text(
            "import test from 'node:test';\n"
            "test('parent', async t => { await t.test('leaf', () => {}); });\n"
        )
        for name in ("first", "second"):
            (self.tests / f"{name}.test.mjs").write_text("import './helper.mjs';")
        self.run_gate(0)

    def test_failed_leaf_preserves_failure_and_diagnostic(self):
        (self.tests / "fail.test.mjs").write_text(
            "import test from 'node:test'; test('failure', () => { throw Error('leaf failed'); });"
        )
        self.assertIn("leaf failed", self.run_gate(1))


class ParallelRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        script = self.root / "scripts/run_tests_parallel.py"
        script.parent.mkdir()
        shutil.copyfile(runner.__file__, script)
        self.package = self.root / "tests/sample"
        self.package.mkdir(parents=True)
        (self.root / "tests/__init__.py").touch()
        (self.package / "__init__.py").touch()
        self.write_module("a", _case("Large", 500) + _case("Small", 10))
        self.write_module("b", _case("Medium", 200))
        self.write_module("c", _case("Tiny", 1))

    def write_module(self, name, cases):
        (self.package / f"test_{name}.py").write_text("import unittest\n" + cases)

    def run_cli(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-B", "scripts/run_tests_parallel.py", "--max-workers", "1",
             "tests/sample", *args],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.stdout

    def passed_tasks(self, *args):
        output = self.run_cli(*args)
        self.assertNotIn("FAILED SUMMARY", output)
        return [line.split()[1] for line in output.splitlines() if line.startswith("PASS ")]

    def test_stable_tiers_preserve_all_lpt_tasks(self):
        baseline = self.passed_tasks()
        large, medium, small, tiny = (
            "tests.sample.test_a.Large", "tests.sample.test_b.Medium",
            "tests.sample.test_a.Small", "tests.sample.test_c.Tiny",
        )
        self.assertEqual(baseline, [large, medium, small, tiny])
        ordered = self.passed_tasks("--first", f"tests/sample/test_c.py, {small}",
                                    "--first", "tests.sample.test_a,tests.sample.test_c")
        self.assertEqual(Counter(ordered), Counter(baseline))
        self.assertEqual(ordered, [small, tiny, large, medium])

    def test_module_granularity_maps_class_to_selected_parent(self):
        ordered = self.passed_tasks("--granularity", "module", "--first", "tests.sample.test_c.Tiny",
                                    "--first", "tests/sample/test_b.py")
        self.assertEqual(ordered, ["tests.sample.test_c", "tests.sample.test_b", "tests.sample.test_a"])

    def test_rejects_each_unmatched_selector_and_removed_option(self):
        for args in [
            ("--first", "tests.sample.test_a,tests.sample.test_b.Missing"),
            ("--first", "tests.sample.test_a,"),
            ("--first", "tests/sample/test_missing.py"),
            ("--granularity", "module", "--first", "tests.sample.test_missing.Case"),
            ("--exclude-modules", "tests.sample.test_a"),
        ]:
            with self.subTest(args=args):
                output = self.run_cli(*args, expected=2)
                self.assertIn("error:", output)
                self.assertNotIn("PASS ", output)

    def test_early_failure_survives_verbose_pass_tail(self):
        passes = "".join(_case(f"Passing{i}{'x' * 1000}", 0) for i in range(13))
        self.write_module("failure", _case("Early", 0, "self.fail('first detail')") + passes)
        task = "tests.sample.test_failure.Early"
        output = self.run_cli("--first", task, expected=1)
        header = "=== FAILED SUMMARY (1 failed) ==="
        detail, summary = output.split(header)
        self.assertTrue(detail.startswith(f"FAIL {task} ("))
        self.assertIn("AssertionError: first detail", detail)
        self.assertGreater(len(detail[detail.index("PASS "):].encode()), 12 * 1024)
        self.assertIn(f"FAIL {task} (", summary)
        self.assertIn("FAIL: test_example", summary)
        self.assertTrue(summary.endswith("17/18 test tasks passed\n"))
        self.assertIn((header + summary).encode(), output.encode()[-8192:])

    def test_long_generated_name_leaves_room_for_diagnostic(self):
        self.write_module("long", _case("Early" + "错" * 1600, 0, "self.fail()"))
        output = self.run_cli("--first", "tests.sample.test_long", expected=1)
        summary = output[output.index("=== FAILED SUMMARY"):].removesuffix("4/5 test tasks passed\n")
        self.assertLessEqual(len(summary.encode()), 4096)
        self.assertIn("FAIL tests.sample.test_long.Early", summary)
        self.assertIn("FAIL: test_example", summary)

    def test_summary_budget_counts_utf8_and_complete_lines(self):
        failures = [f"FAIL task{i} (0.10s): {'错' * 200}" for i in range(30)]
        with redirect_stdout(StringIO()) as stream:
            runner._print_failures(failures)
        summary = stream.getvalue()
        self.assertLessEqual(len(summary.encode()), 4096)
        header, *lines = summary.splitlines()
        self.assertEqual(header, "=== FAILED SUMMARY (30 failed) ===")
        self.assertTrue(lines)
        self.assertEqual(lines, failures[:len(lines)])
