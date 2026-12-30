"""Contracts for parallel unittest scheduling and the Node test gate."""

from collections import Counter
from contextlib import contextmanager, redirect_stdout, suppress
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from contracts.primitives.runtime_env import resolve_pool_socket_path
from scripts import run_tests_parallel as runner
from tests._support import sandbox
from tests._support.runtime import RuntimeTestBase


def _case(name, size, body="pass"):
    return (f"class {name}(unittest.TestCase):\n"
            f"    def test_example(self):\n        {body}  # {'x' * size}\n")


class NodeRunnerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tests = self.root / "bbx-observer/tests"
        self.tests.mkdir(parents=True)

    def run_gate(self, expected, *node_args):
        script = Path(runner.__file__).with_name("run_node_tests.mjs")
        result = subprocess.run(["node", *node_args, str(script)], cwd=self.root, text=True,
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
            "test('skip', t => t.skip(''));",
            "test('todo', t => t.todo(''));",
            "describe('empty', () => {});",
            "test('parent', async t => { await t.test('child', t => t.skip('later')); });",
        ):
            with self.subTest(body=body):
                path.write_text("import { describe, test } from 'node:test';\n" + body)
                self.assertIn(path.name, self.run_gate(65))

    def test_long_tmpdir_uses_private_short_directory_and_cleans_it(self):
        (self.tests / "tmp.test.mjs").write_text(
            "import test from 'node:test';\n"
            "import { tmpdir } from 'node:os';\n"
            "import { statSync, writeFileSync } from 'node:fs';\n"
            "test('tmpdir', () => {\n"
            "  const dir = tmpdir();\n"
            "  writeFileSync(dir + '/fixture', 'data');\n"
            "  writeFileSync('observed', dir + '\\n' + (statSync(dir).mode & 0o777));\n"
            "});\n"
        )
        for inherited in ("临" * 25, "临" * 25 + "x"):
            with self.subTest(inherited=inherited), patch.dict(os.environ, TMPDIR=inherited):
                (self.root / inherited).mkdir()
                self.run_gate(0)
                directory, mode = (self.root / "observed").read_text().splitlines()
                self.assertTrue((self.root / inherited).is_dir())
                if len(inherited.encode()) == 75:
                    self.assertEqual(directory, inherited)
                else:
                    self.assertEqual(Path(directory).parent, Path("/tmp"))
                    self.assertLessEqual(len(directory.encode()), 75)
                    self.assertEqual(int(mode), 0o700)
                    self.assertFalse(Path(directory).exists())

    def test_inherited_node_test_context_still_runs_files(self):
        (self.tests / "good.test.mjs").write_text("import test from 'node:test'; test('executed', () => {});")
        with patch.dict(os.environ, NODE_TEST_CONTEXT="child-v8"):
            self.assertIn("executed", self.run_gate(0))
            (self.tests / "empty.test.mjs").touch()
            self.assertIn("empty.test.mjs", self.run_gate(65))

    def test_stream_end_rejects_discovered_file_without_events(self):
        for name in ("first", "second"):
            (self.tests / f"{name}.test.mjs").write_text("import test from 'node:test'; test('ok', () => {});")
        preload = self.root / "partial.cjs"
        preload.write_text(
            "const test = require('node:test');\n"
            "const run = test.run;\n"
            "test.run = options => run({ ...options, files: options.files.slice(0, 1) });\n"
        )
        self.assertIn("second.test.mjs", self.run_gate(65, "--require", str(preload)))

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


class SandboxTests(unittest.TestCase):
    def test_case_restores_host_paths_and_cached_git_seed_outlives_first_checkout(self):
        seed = {"README.md": "unchanged"}
        with patch.dict(os.environ, BBX_RUNTIME_BIN="/foreign", CODEX_HOME="/foreign"):
            for _ in range(2):
                case = RuntimeTestBase()
                try:
                    case.setUp()
                    self.assertNotIn("BBX_RUNTIME_BIN", os.environ)
                    for key in ("HOME", "XDG_CACHE_HOME", "BBX_CACHE_DIR", "CODEX_HOME", "TMPDIR",
                                "BBX_CONFIG_DIR", "BBX_LOG_DIR", "BBX_SMOKE_TMPDIR"):
                        self.assertTrue(Path(os.environ[key]).is_relative_to(case.tmp), key)
                    self.assertEqual(tempfile.gettempdir(), os.environ["TMPDIR"])
                    self.assertEqual(case.runtime.runner.turn_tmp_root, Path(os.environ["BBX_CACHE_DIR"]) / "bbx-turn-tmp")
                    checkout = case.tmp / "repo"
                    case.init_repo(checkout, seed)
                    self.assertEqual((checkout / "README.md").read_text(), "unchanged")
                    (checkout / "README.md").write_text("edited")
                finally:
                    case.doCleanups()
                self.assertFalse(case.tmp.exists())
                self.assertEqual(os.environ["CODEX_HOME"], "/foreign")
                self.assertEqual(os.environ["BBX_RUNTIME_BIN"], "/foreign")

    def test_short_socket_cleanup_uses_lock_parent_and_never_follows_links(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        task = root / "task"
        config = task / ("c" * 110)
        config.mkdir(parents=True)
        (config / "pool.lock").touch()
        external = root / ("e" * 110)
        external.mkdir()
        (external / "pool.lock").touch()
        (task / "outside").symlink_to(external)
        owned = resolve_pool_socket_path(config, root)
        foreign = resolve_pool_socket_path(external, root)
        owned.parent.mkdir(mode=0o700)
        foreign.parent.mkdir(mode=0o700)
        (config / "pool-state.json").write_text(f'{{"socket_path":"{foreign}"}}')

        def endpoint(path):
            return resolve_pool_socket_path(path, root)

        with patch.object(sandbox, "resolve_pool_socket_path", side_effect=endpoint):
            sandbox.reap_sandbox(task)
            self.assertFalse(owned.parent.exists())
            self.assertTrue(foreign.parent.is_dir())
            owned.parent.symlink_to(foreign.parent)
            with self.assertRaisesRegex(RuntimeError, "Invalid test socket directory"):
                sandbox.reap_sandbox(task)
            self.assertTrue(foreign.parent.is_dir())


class ParallelRunnerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        script = self.root / "scripts/run_tests_parallel.py"
        script.parent.mkdir()
        shutil.copyfile(runner.__file__, script)
        for package in ("contracts", "vocab"):
            (self.root / package).symlink_to(runner.ROOT / package)
        self.package = self.root / "tests/sample"
        self.package.mkdir(parents=True)
        (self.root / "tests/__init__.py").touch()
        (self.root / "tests/_support").symlink_to(runner.ROOT / "tests/_support")
        (self.package / "__init__.py").touch()
        self.write_module("a", _case("Large", 500) + _case("Small", 10))
        self.write_module("b", _case("Medium", 200))
        self.write_module("c", _case("Tiny", 1))

    def write_module(self, name, cases):
        (self.package / f"test_{name}.py").write_text("import unittest\n" + cases)

    def run_cli(self, *args, expected=0):
        return self.run_targets("tests/sample", *args, expected=expected)

    def run_targets(self, *args, expected=0):
        result = subprocess.run(
            [sys.executable, "-B", "scripts/run_tests_parallel.py", "--max-workers", "1", *args],
            cwd=self.root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )
        self.assertEqual(result.returncode, expected, result.stdout)
        return result.stdout

    def passed_tasks(self, *args):
        output = self.run_cli(*args)
        self.assertNotIn("FAILED SUMMARY", output)
        return [line.split()[1] for line in output.splitlines() if line.startswith("PASS ")]

    def write_suite_index(self):
        checks = self.root / "scripts/checks"
        checks.mkdir()
        (checks.parent / "__init__.py").touch()
        (checks / "__init__.py").touch()
        shutil.copyfile(runner.ROOT / "scripts/checks/test_suites.py", checks / "test_suites.py")
        shutil.copytree(self.package, self.root / "tests/contracts")
        (self.root / "tests/assembly").mkdir()
        node = self.root / "bbx-observer/tests"
        node.mkdir(parents=True)
        (node / "sample.test.mjs").touch()
        patterns = {"alpha": "tests/contracts/test_a.py", "beta": "tests/contracts/test_b.py",
                    "gamma": "tests/contracts/test_c.py", "observer-node": "bbx-observer/tests/*.test.mjs"}
        index = {
            "schema_version": 1,
            "limits": {"max_file_bytes": 46080, "max_occ_class_tests": 20},
            "suites": {name: {"domain": "sample", "summary": name, "patterns": [pattern]}
                       for name, pattern in patterns.items()},
        }
        (self.root / "tests/suites.json").write_text(json.dumps(index))

    def test_suite_only_selects_requested_classes_and_honors_first(self):
        self.write_suite_index()
        output = self.run_targets("--suite", "alpha", "--first", "tests.contracts.test_a.Small")
        self.assertEqual([line.split()[1] for line in output.splitlines() if line.startswith("PASS ")],
                         ["tests.contracts.test_a.Small", "tests.contracts.test_a.Large"])

    def test_repeated_csv_suites_and_positional_targets_share_module_deduplication(self):
        self.write_suite_index()
        output = self.run_targets("tests.contracts.test_a", "--suite", "alpha, beta",
                                  "tests/sample/test_c.py", "--suite", "beta,gamma",
                                  "--granularity", "module")
        self.assertCountEqual([line.split()[1] for line in output.splitlines() if line.startswith("PASS ")],
                              ["tests.contracts.test_a", "tests.contracts.test_b",
                               "tests.contracts.test_c", "tests.sample.test_c"])

    def test_suite_rejects_unknown_empty_and_node_selections_before_scheduling(self):
        self.write_suite_index()
        for selection, diagnostic in (("alpha,missing", "unknown suite: 'missing'"),
                                      ("alpha,", "nonempty suite ID"),
                                      ("observer-node", "Node tests")):
            with self.subTest(selection=selection):
                output = self.run_cli("--suite", selection, expected=2)
                self.assertIn(diagnostic, output)
                self.assertNotIn("PASS ", output)

    def test_requires_target_or_suite_without_loading_index(self):
        self.assertIn("at least one target or --suite", self.run_targets(expected=2))

    def test_invalid_suite_index_is_a_cli_error(self):
        self.write_suite_index()
        (self.root / "tests/suites.json").write_text("{")
        output = self.run_targets("--suite", "alpha", expected=2)
        self.assertIn("error: --suite:", output)
        self.assertIn("tests/suites.json", output)
        self.assertNotIn("Traceback", output)

    def test_parent_reaps_detached_pools_when_task_is_killed(self):
        marker = self.root / "sessions"
        launch = "from tests.contracts._codex_runner_test_base import hold_detached_pool; hold_detached_pool()"
        self.write_module("crash", f"""
import os, signal, subprocess, sys
from pathlib import Path

class Crash(unittest.TestCase):
    def test_crash(self):
        task = Path(os.environ["HOME"]).parent
        with open({str(marker)!r}, "w") as record:
            print(task, file=record, flush=True)
            for name in ("one", "two"):
                config = task / name
                config.mkdir(mode=0o700)
                pool = subprocess.Popen([sys.executable, "-B", "-c", {launch!r}], start_new_session=True,
                                        cwd={str(runner.ROOT)!r}, stdout=subprocess.PIPE,
                                        env=dict(os.environ, BBX_CONFIG_DIR=str(config)))
                app = int(pool.stdout.readline())
                self.assertEqual(os.getsid(pool.pid), pool.pid)
                self.assertEqual(os.getsid(app), app)
                self.assertNotEqual(app, pool.pid)
                print(pool.pid, app, file=record, flush=True)
        os.kill(os.getpid(), signal.SIGKILL)
""")
        output = self.run_cli(expected=1)
        self.assertIn("FAIL tests.sample.test_crash.Crash", output)
        self.assertIn(f"Test task terminated by signal {signal.SIGKILL}", output)
        task, *sessions = marker.read_text().splitlines()
        self.assertEqual(len(sessions), 2, output)
        groups = [int(pid) for line in sessions for pid in line.split()]
        try:
            self.assertFalse(Path(task).exists())
            deadline = time.monotonic() + 3
            while groups:
                group = groups[-1]
                with suppress(ProcessLookupError):
                    while True:
                        os.killpg(group, 0)
                        self.assertLess(time.monotonic(), deadline, f"Detached group {group} survived SIGKILL")
                        time.sleep(0.02)
                groups.pop()
        finally:
            for group in groups:
                with suppress(ProcessLookupError):
                    os.killpg(group, signal.SIGKILL)

    def test_exited_group_cleanup_preserves_task_result(self):
        for error in (ProcessLookupError, PermissionError):
            with (self.subTest(error=error), patch.object(runner, "ROOT", self.root),
                  patch.object(os, "killpg", side_effect=error) as killpg):
                code, detail, _ = runner._run("tests.sample.test_c", self.root, {})
                killpg.assert_called_once()
                self.assertEqual(code, 0, detail)
                self.assertIn("OK", detail)
                self.assertFalse(list(self.root.glob("task-*")))

    def test_cleanup_failure_preserves_test_output_and_remaining_results(self):
        self.write_module("failure", _case("Broken", 0, "print('captured output'); self.fail('original failure')"))
        self.write_module("other", _case("Other", 0, "self.fail('independent failure')"))
        broken = "tests.sample.test_failure.Broken"
        other = "tests.sample.test_other.Other"
        passing = "tests.sample.test_c.Tiny"
        for error in (TimeoutError("reap timed out"), OSError("reap denied"), None):
            with self.subTest(error=error):
                def reap(task_scratch):
                    sandbox.reap_sandbox(task_scratch)
                    if error is not None and cleanup.call_count == 1:
                        raise error

                with (patch.object(runner, "ROOT", self.root),
                      patch.object(runner, "reap_sandbox", side_effect=reap) as cleanup,
                      redirect_stdout(StringIO()) as stream):
                    status = runner._run_tasks([broken, passing, other], self.root, {}, "class", 1)
                output = stream.getvalue()
                self.assertEqual(status, 1, output)
                self.assertEqual(cleanup.call_count, 3)
                detail, summary = output.split("=== FAILED SUMMARY (2 failed) ===")
                self.assertIn("captured output", detail)
                self.assertIn("AssertionError: original failure", detail)
                self.assertIn(f"PASS {passing} (", detail)
                self.assertIn("AssertionError: independent failure", detail)
                if error is None:
                    self.assertNotIn("Sandbox cleanup failed", output)
                else:
                    self.assertIn(f"Sandbox cleanup failed for {broken}: {type(error).__name__}: {error}", detail)
                for task in (broken, other):
                    line, = [line for line in summary.splitlines() if line.startswith(f"FAIL {task} (")]
                    self.assertIn("FAIL: test_example", line)
                self.assertTrue(summary.endswith("1/3 test tasks passed\n"))
                self.assertFalse(list(self.root.glob("task-*")))

    def test_cleanup_failure_alone_fails_passing_task(self):
        task = "tests.sample.test_c.Tiny"
        with (patch.object(runner, "ROOT", self.root),
              patch.object(runner, "reap_sandbox", side_effect=OSError("reap denied")),
              redirect_stdout(StringIO()) as stream):
            status = runner._run_tasks([task], self.root, {}, "class", 1)
        output = stream.getvalue()
        self.assertEqual(status, 1, output)
        detail, summary = output.split("=== FAILED SUMMARY (1 failed) ===")
        self.assertIn(f"FAIL {task} (", detail)
        self.assertIn("OK", detail)
        self.assertIn(f"Sandbox cleanup failed for {task}: OSError: reap denied", summary)
        self.assertTrue(summary.endswith("0/1 test tasks passed\n"))
        self.assertFalse(list(self.root.glob("task-*")))

    def test_scratch_exit_failure_preserves_results_and_summary(self):
        self.write_module("failure", _case("Broken", 0, "self.fail('original failure')"))
        broken = "tests.sample.test_failure.Broken"
        passing = "tests.sample.test_c.Tiny"
        remaining = "tests.sample.test_b.Medium"
        scratch_directory = runner.scratch_directory

        @contextmanager
        def fail_on_exit(**kwargs):
            with scratch_directory(**kwargs) as directory:
                yield directory
            if scratch.call_count <= 2:
                raise PermissionError("directory removal denied")

        with (patch.object(runner, "ROOT", self.root),
              patch.object(runner, "scratch_directory", side_effect=fail_on_exit) as scratch,
              redirect_stdout(StringIO()) as stream):
            status = runner._run_tasks([passing, broken, remaining], self.root, {}, "class", 1)
        output = stream.getvalue()
        self.assertEqual(status, 1, output)
        self.assertEqual(scratch.call_count, 3)
        detail, summary = output.split("=== FAILED SUMMARY (2 failed) ===")
        self.assertIn("OK", detail)
        self.assertIn("AssertionError: original failure", detail)
        self.assertIn(f"PASS {remaining} (", detail)
        for task in (passing, broken):
            diagnostic = f"Scratch directory cleanup failed for {task}: PermissionError: directory removal denied"
            self.assertIn(diagnostic, detail)
            line, = [line for line in summary.splitlines() if line.startswith(f"FAIL {task} (")]
            self.assertIn(diagnostic if task == passing else "FAIL: test_example", line)
        self.assertTrue(summary.endswith("1/3 test tasks passed\n"))
        self.assertFalse(list(self.root.glob("task-*")))

    def test_hard_timeout_kills_the_task_group(self):
        self.write_module("hang", _case("Hang", 1, "import time; time.sleep(30)"))
        with (patch.object(runner, "ROOT", self.root), patch.object(runner, "_TASK_TIMEOUT_SEC", 0.5)):
            code, detail, elapsed = runner._run("tests.sample.test_hang", self.root, {})
        self.assertEqual(code, -signal.SIGKILL)
        self.assertIn("Timeout", detail)
        self.assertLess(elapsed, 5)
        self.assertFalse(list(self.root.glob("task-*")))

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

    def write_assembly_suite(self):
        package = self.root / "tests/assembly"
        package.mkdir()
        (package / "__init__.py").touch()
        (package / "_assembly_test_base.py").write_text('''
from tempfile import TemporaryDirectory

SHARED_RELEASE_DIR_ENV = "SAMPLE_CURRENT"
SHARED_STABLE_RELEASES_DIR_ENV = "SAMPLE_STABLE"
release_snapshot = TemporaryDirectory
stable_release_snapshots = TemporaryDirectory
''')
        (package / "test_bulk.py").write_text('''
import os
from pathlib import Path
import unittest

class RuntimeTestBase(unittest.TestCase):
    def setUp(self):
        self.assertTrue(Path(os.environ["SAMPLE_CURRENT"]).is_dir())
        if Path(".git").exists():
            self.assertTrue(Path(os.environ["SAMPLE_STABLE"]).is_dir())
        else:
            self.assertNotIn("SAMPLE_STABLE", os.environ)

class Heavy(RuntimeTestBase):
    def test_a(self): pass
    def test_b(self): self.assertEqual("abcd", "abcd")
    def test_z(self): self.assertEqual("中文", "中文")

class HeavyExtra(RuntimeTestBase):
    def test_only(self): pass

class Fixture(RuntimeTestBase):
    @classmethod
    def setUpClass(cls): pass

class WithSetup(Fixture):
    def test_a(self): pass
    def test_b(self): pass

class WithTeardown(RuntimeTestBase):
    @classmethod
    def tearDownClass(cls): pass
    def test_a(self): pass
    def test_b(self): pass

class Light(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
''')

    def test_heavy_assembly_methods_and_four_selector_levels(self):
        self.write_assembly_suite()
        (self.root / ".git").mkdir()
        self.write_module("outside", """
class RuntimeTestBase(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
""")
        module = "tests.assembly.test_bulk"
        heavy = f"{module}.Heavy"
        ordered = self.passed_tasks("tests/assembly", "--first", f"{heavy}.test_a",
                                    "--first", heavy, "--first", "tests.sample.test_c",
                                    "--first", "tests/assembly/test_bulk.py")
        # The remaining methods retain byte-weight order within their class tier.
        self.assertEqual(ordered[:4], [f"{heavy}.test_a", f"{heavy}.test_z", f"{heavy}.test_b",
                                       "tests.sample.test_c.Tiny"])
        self.assertCountEqual(ordered[4:8], [f"{module}.{name}" for name in
                                            ("HeavyExtra", "WithSetup", "WithTeardown", "Light")])
        self.assertEqual(ordered[8:], ["tests.sample.test_outside.RuntimeTestBase",
                                       "tests.sample.test_a.Large", "tests.sample.test_b.Medium",
                                       "tests.sample.test_a.Small"])
        self.assertIn("matches no selected tasks", self.run_cli(
            "tests/assembly", "--first", f"{heavy}.test_missing", expected=2))

    def test_heavy_assembly_short_wrappers_inherit_class_weight_ahead_of_smaller_classes(self):
        self.write_assembly_suite()
        (self.root / "tests/assembly/test_wrappers.py").write_text('''
import unittest

class RuntimeTestBase(unittest.TestCase):
    pass

class LargeRollback(RuntimeTestBase):
    def helper(self):
        return "''' + ("x" * 600) + '''"
    def test_wrap_a(self): return self.helper()
    def test_wrap_b(self): return self.helper()

class SmallBase(RuntimeTestBase):
    def test_only(self):
        return "''' + ("y" * 200) + '''"
''')
        ordered = self.passed_tasks("tests/assembly")
        wrap_a = ordered.index("tests.assembly.test_wrappers.LargeRollback.test_wrap_a")
        wrap_b = ordered.index("tests.assembly.test_wrappers.LargeRollback.test_wrap_b")
        small = ordered.index("tests.assembly.test_wrappers.SmallBase")
        self.assertLess(wrap_a, small)
        self.assertLess(wrap_b, small)

    def test_assembly_module_without_git_has_only_current_snapshot(self):
        self.write_assembly_suite()
        ordered = self.passed_tasks("tests/assembly", "--granularity", "module",
                                    "--first", "tests.assembly.test_bulk.Heavy.test_a")
        self.assertEqual(ordered, ["tests.assembly.test_bulk", "tests.sample.test_a",
                                   "tests.sample.test_b", "tests.sample.test_c"])

    def test_module_granularity_maps_class_and_method_to_selected_parent(self):
        ordered = self.passed_tasks("--granularity", "module", "--first", "tests.sample.test_c.Tiny",
                                    "--first", "tests.sample.test_b.Medium.test_example",
                                    "--first", "tests/sample/test_a.py")
        self.assertEqual(ordered, ["tests.sample.test_c", "tests.sample.test_b", "tests.sample.test_a"])

    def test_first_validates_members_before_mapping_to_scheduled_tasks(self):
        contracts = self.root / "tests/contracts"
        contracts.mkdir()
        (contracts / "__init__.py").touch()
        (contracts / "test_priority.py").write_text('''
import unittest

class Ordinary(unittest.TestCase):
    def test_a(self): pass
    def test_b(self): pass
''')
        self.write_assembly_suite()
        (self.root / "tests/assembly/test_bulk.py").write_text('''
import unittest
from pathlib import Path

class RuntimeTestBase(unittest.TestCase):
    pass

class Split(RuntimeTestBase):
    def test_a(self): self.assertEqual("longer method", "longer method")
    def test_b(self): pass

class Shared(RuntimeTestBase):
    @classmethod
    def setUpClass(cls):
        with Path("fixture_calls").open("a") as stream:
            print("setup", file=stream)

    def test_a(self): pass
    def test_b(self): pass
''')
        ordinary = "tests.contracts.test_priority"
        bulk = "tests.assembly.test_bulk"
        marker = self.root / "fixture_calls"
        for module, granularity, member, expected in (
            (ordinary, "class", "Ordinary", f"{ordinary}.Ordinary"),
            (ordinary, "class", "Ordinary.test_b", f"{ordinary}.Ordinary"),
            (ordinary, "class", "Ordinary.test_unknown", None),
            (bulk, "class", "Split.test_b", f"{bulk}.Split.test_b"),
            (bulk, "class", "Shared.test_b", f"{bulk}.Shared"),
            (bulk, "class", "Split.test_unknown", None),
            (ordinary, "module", "Ordinary.test_b", ordinary),
            (ordinary, "module", "Ordinary.test_unknown", None),
        ):
            selector = f"{module}.{member}"
            with self.subTest(granularity=granularity, selector=selector):
                args = (module, "--granularity", granularity)
                marker.unlink(missing_ok=True)
                if expected is None:
                    output = self.run_cli(*args, "--first", selector, expected=2)
                    self.assertIn(f"matches no selected tasks: {selector!r}", output)
                    self.assertNotIn("PASS ", output)
                    self.assertFalse(marker.exists())
                    continue
                baseline = self.passed_tasks(*args)
                marker.unlink(missing_ok=True)
                ordered = self.passed_tasks(*args, "--first", selector,
                                            "--first", "tests.sample.test_c")
                tiny = "tests.sample.test_c" if granularity == "module" else "tests.sample.test_c.Tiny"
                self.assertEqual(ordered, [expected, tiny] + [
                    task for task in baseline if task not in (expected, tiny)
                ])
                self.assertCountEqual(ordered, baseline)
                if module == bulk:
                    self.assertEqual(marker.read_text().splitlines(), ["setup"])

    def test_rejects_each_unmatched_selector_and_removed_option(self):
        for args in [
            ("--first", "tests.sample.test_a,tests.sample.test_b.Missing"),
            ("--first", "tests.sample.test_a,"),
            ("--first", "tests/sample/test_missing.py"),
            ("--granularity", "module", "--first", "tests.sample.test_missing.Case"),
            ("--granularity", "module", "--first", "tests.sample.test_a.Missing"),
            ("--granularity", "module", "--first", "tests.sample.test_a.Large.setUp"),
            ("--granularity", "module", "--first", "tests.sample.test_a.Large."),
            ("--first", "tests.sample"),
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

    def test_scheduled_passing_tasks_release_output_while_preserving_failures(self):
        self.write_module("noisy", _case("LoudPass", 0, "print('x' * 65536)")
                          + _case("Broken", 0, "print('failure marker'); self.fail('boom')"))
        loud = "tests.sample.test_noisy.LoudPass"
        broken = "tests.sample.test_noisy.Broken"
        returned = {}
        real_run = runner._run

        def spy_run(target, suite_scratch, extra_env, *, keep_pass_output=True):
            result = real_run(target, suite_scratch, extra_env, keep_pass_output=keep_pass_output)
            returned[target] = (keep_pass_output, result[0], result[1])
            return result

        with (patch.object(runner, "ROOT", self.root),
              patch.object(runner, "_run", side_effect=spy_run),
              redirect_stdout(StringIO()) as stream):
            status = runner._run_tasks([loud, broken], self.root, {}, "class", 2)
        self.assertEqual(status, 1)
        self.assertEqual(returned[loud], (False, 0, ""))
        self.assertEqual(returned[broken][:2], (False, 1))
        self.assertIn("failure marker", returned[broken][2])
        self.assertIn("AssertionError: boom", returned[broken][2])
        output = stream.getvalue()
        self.assertIn(f"PASS {loud} (", output)
        self.assertIn(f"FAIL {broken} (", output)
        self.assertIn("=== FAILED SUMMARY (1 failed) ===", output)
