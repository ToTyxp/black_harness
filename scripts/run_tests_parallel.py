#!/usr/bin/env python3
"""Run unittest methods, classes or modules from test suites, directories, files, and module names."""

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import ExitStack, suppress
from fnmatch import fnmatchcase
from importlib import import_module
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from time import perf_counter
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tests._support.sandbox import reap_sandbox, sandbox_env, scratch_directory

_TASK_TIMEOUT_SEC = 900
_SUMMARY_BYTES = 4096
# Git fixtures and runtime setup cost more per line, especially when the
# assembly fixture launches release subprocesses. Inherited costs overlap.
_BASE_WEIGHTS = {"RuntimeTestBase": 10, "OccTestBase": 8, "AssemblyTestBase": 8, "LiveRunnerTestBase": 4}


def _modules(directory):
    for current, subdirs, files in os.walk(directory):
        path = Path(current)
        subdirs[:] = [name for name in subdirs if (path / name / "__init__.py").is_file()]
        for name in files:
            if fnmatchcase(name, "test_*.py") and name[:-3].isidentifier():
                yield path / name


def _test_files(target, parser):
    path = Path(target).resolve()
    if path.is_relative_to(ROOT):
        if path.is_dir():
            yield from _modules(path)
            return
        if (path.suffix == ".py" and path.is_file()
                and all(part.isidentifier() for part in path.relative_to(ROOT).with_suffix("").parts)):
            yield path
            return
    if all(part.isidentifier() for part in target.split(".")):
        module_file = ROOT.joinpath(*target.split(".")).with_suffix(".py")
        if module_file.is_file():
            yield module_file
            return
    parser.error(f"expected a test directory, Python file or module inside the repository: {target}")


def _source_sizes(path):
    source = path.read_bytes()
    lines = source.splitlines(keepends=True)

    def size(node):
        return sum(map(len, lines[node.lineno - 1:node.end_lineno]))

    return {
        case.name: (size(case), {
            method.name: size(method) for method in case.body
            if isinstance(method, (ast.FunctionDef, ast.AsyncFunctionDef))
        })
        for case in ast.parse(source, filename=str(path)).body if isinstance(case, ast.ClassDef)
    }


def _test_methods(case, loader):
    if (not isinstance(case, type) or not issubclass(case, unittest.TestCase)
            or case in (unittest.TestCase, unittest.FunctionTestCase)):
        return []
    methods = loader.getTestCaseNames(case)
    if not methods and hasattr(case, "runTest"):
        return ["runTest"]
    return methods


def _class_tasks(module, path):
    size = path.stat().st_size
    try:
        loaded = import_module(module)
    except Exception:
        # Let unittest report the import failure with the other task results.
        return [(False, size, module)]
    if any(hasattr(loaded, name) for name in ("load_tests", "setUpModule", "tearDownModule")):
        return [(False, size, module)]
    sizes = _source_sizes(path)
    loader = unittest.TestLoader()
    tasks = []
    for name in dir(loaded):
        case = getattr(loaded, name)
        methods = _test_methods(case, loader)
        if not methods:
            continue
        weight = max(_BASE_WEIGHTS.get(base.__name__, 1) for base in case.__mro__)
        class_size, method_sizes = sizes.get(case.__name__, (size, {}))
        target = f"{module}.{name}"
        # Class fixtures, including inherited ones, must run once for the whole class.
        if (module.startswith("tests.assembly.") and weight > 1 and len(methods) > 1
                and getattr(case.setUpClass, "__func__", None) is unittest.TestCase.setUpClass.__func__
                and getattr(case.tearDownClass, "__func__", None) is unittest.TestCase.tearDownClass.__func__):
            average = class_size / len(methods)
            tasks.extend((True, (class_size + method_sizes.get(method, average)) * weight, f"{target}.{method}")
                         for method in methods)
        else:
            tasks.append((weight > 1, class_size * weight, target))
    return tasks or [(False, size, module)]


def _selector_tasks(tasks, modules, name):
    module = name
    members = []
    while module not in modules:
        module, sep, part = module.rpartition(".")
        if not sep or not part.isidentifier() or len(members) == 2:
            return []
        members.insert(0, part)
    if members:
        try:
            loaded = import_module(module)
        except Exception:
            # An unimportable module cannot establish membership for a selector.
            return []
        methods = _test_methods(getattr(loaded, members[0], None), unittest.TestLoader())
        if not methods or (len(members) == 2 and members[1] not in methods):
            return []

    # A fixture can keep a whole class or module in a single scheduled task.
    while name != module and name not in tasks:
        children = [task for task in tasks if task.startswith(name + ".")]
        if children:
            return children
        name = name.rpartition(".")[0]
    return [task for task in tasks if task == name or task.startswith(name + ".")]


def _prioritize(tasks, modules, tiers, parser):
    paths = {path.relative_to(ROOT).as_posix(): name for name, path in modules.items()}
    ranks = {}
    for rank, csv in enumerate(tiers):
        for raw in csv.split(","):
            selector = raw.strip()
            name = paths.get(selector, selector)
            matches = _selector_tasks(tasks, modules, name)
            if not matches:
                parser.error(f"--first selector matches no selected tasks: {selector!r}")
            for task in matches:
                ranks.setdefault(task, rank)
    tasks.sort(key=lambda task: ranks.get(task, len(tiers)))


def _with_cleanup_failure(code, detail, diagnostic):
    # Keep the original test diagnostic first when both operations fail.
    if code:
        return code, f"{detail}\n{diagnostic}"
    return 1, diagnostic + detail


def _run(target, suite_scratch, extra_env, *, keep_pass_output=True):
    start = perf_counter()
    result = None
    try:
        with scratch_directory(prefix="task-", parent=suite_scratch) as task_scratch:
            result = _run_in_scratch(target, task_scratch, extra_env)
    except Exception as exc:
        if result is None:
            raise
        diagnostic = f"Scratch directory cleanup failed for {target}: {type(exc).__name__}: {exc}\n"
        result = _with_cleanup_failure(*result, diagnostic)
    if not keep_pass_output and result[0] == 0:
        result = (0, "")
    return *result, perf_counter() - start


def _run_in_scratch(target, task_scratch, extra_env):
    env = {**sandbox_env(task_scratch), **extra_env}
    # A detached child retaining stdout must never delay detection of the test's exit.
    with tempfile.TemporaryFile(dir=task_scratch) as output:
        diagnostic = ""
        cleanup_error = ""
        try:
            process = subprocess.Popen(
                [sys.executable, "-B", "-m", "unittest", target], cwd=ROOT,
                stdout=output, stderr=subprocess.STDOUT, env=env, start_new_session=True,
            )
            try:
                code = process.wait(timeout=_TASK_TIMEOUT_SEC)
            except subprocess.TimeoutExpired:
                code = -signal.SIGKILL
                diagnostic = f"Timeout after {_TASK_TIMEOUT_SEC}s: {target}\n"
            finally:
                # macOS can report EPERM for a group containing only zombies.
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait()
        finally:
            # Pool daemons and fake AppServers each register a separate session
            # outside the unittest process group. Reap both before removing scratch.
            try:
                reap_sandbox(task_scratch)
            except Exception as exc:
                cleanup_error = f"Sandbox cleanup failed for {target}: {type(exc).__name__}: {exc}\n"
        output.seek(0)
        if code < 0 and not diagnostic:
            diagnostic = f"Test task terminated by signal {-code}\n"
        detail = diagnostic + output.read().decode(errors="replace")
        if cleanup_error:
            return _with_cleanup_failure(code, detail, cleanup_error)
        return code, detail


def _failure_line(output):
    first = ""
    for line in output.splitlines():
        if line.startswith(("FAIL:", "ERROR:")):
            return line
        if not first and line.strip():
            first = line.strip()
    return first


def _print_failures(failures):
    header = f"=== FAILED SUMMARY ({len(failures)} failed) ===\n"
    remaining = _SUMMARY_BYTES - len(header.encode())
    print(header, end="")
    for line in failures:
        size = len(line.encode()) + 1
        if size > remaining:
            break
        print(line)
        remaining -= size


def _run_tasks(tasks, suite_scratch, extra_env, granularity, max_workers):
    failures = []
    with ThreadPoolExecutor(max_workers=min(len(tasks), max_workers)) as pool:
        pending = {
            pool.submit(_run, task, suite_scratch, extra_env, keep_pass_output=False): task
            for task in tasks
        }
        for future in as_completed(pending):
            task = pending.pop(future)
            code, output, elapsed = future.result()
            status = "FAIL" if code else "PASS"
            print(f"{status} {task} ({elapsed:.2f}s)", flush=True)
            if code:
                print(output.rstrip(), flush=True)
                # Leave room for the first diagnostic even with a generated class name.
                failures.append(f"FAIL {task:.768} ({elapsed:.2f}s): {_failure_line(output):.200}")

    if failures:
        _print_failures(failures)
    label = "modules" if granularity == "module" else "test tasks"
    print(f"{len(tasks) - len(failures)}/{len(tasks)} {label} passed")
    return int(bool(failures))


def _suite_targets(selections, parser):
    from scripts.checks.test_suites import load_suites

    try:
        config = load_suites(ROOT)
    except (OSError, ValueError) as exc:
        parser.error(f"--suite: {exc}")
    for csv in selections:
        for raw in csv.split(","):
            suite_id = raw.strip()
            if not suite_id:
                parser.error("--suite requires a nonempty suite ID")
            if suite_id not in config.suites:
                parser.error(f"unknown suite: {suite_id!r}")
            suite = config.suites[suite_id]
            if suite.runtime == "node":
                parser.error(f"--suite {suite_id!r} contains Node tests; use scripts/run_node_tests.mjs")
            for relative in suite.files:
                yield str(ROOT / relative)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--granularity", choices=("class", "module"), default="class")
    parser.add_argument("--first", action="append", default=[], metavar="CSV",
                        help="prioritize methods, classes, modules or repository-relative files "
                             "(comma-separated; repeat for successive priority tiers)")
    parser.add_argument("--max-workers", type=int, default=os.cpu_count() or 1,
                        help="maximum concurrent test tasks (default: CPU count or 1)")
    parser.add_argument("--suite", action="append", default=[], metavar="CSV",
                        help="include Python suites from tests/suites.json (comma-separated, repeatable)")
    parser.add_argument("targets", nargs="*")
    args = parser.parse_intermixed_args()
    if args.max_workers < 1:
        parser.error("--max-workers must be a positive integer")
    if not args.targets and not args.suite:
        parser.error("provide at least one target or --suite")
    if args.suite:
        args.targets.extend(_suite_targets(args.suite, parser))

    modules = {}
    for target in args.targets:
        for path in _test_files(target, parser):
            relative = path.relative_to(ROOT)
            module = ".".join(relative.with_suffix("").parts)
            modules[module] = path
    if not modules:
        parser.error("no test modules found")

    with ExitStack() as stack:
        suite_scratch = stack.enter_context(scratch_directory(prefix="bbx-suite-"))
        env = sandbox_env(suite_scratch)
        stack.enter_context(patch.dict(os.environ, env, clear=True))
        stack.enter_context(patch.object(tempfile, "tempdir", env["TMPDIR"]))
        stack.callback(reap_sandbox, suite_scratch)
        return _schedule(args, parser, modules, suite_scratch, stack)


def _schedule(args, parser, modules, suite_scratch, stack):
    # Queue integration fixtures first, then prefer longer tasks within each group.
    if args.granularity == "module":
        estimates = [(False, path.stat().st_size, name) for name, path in modules.items()]
    else:
        estimates = [task for name, path in sorted(modules.items()) for task in _class_tasks(name, path)]
    estimates.sort(key=lambda item: (not item[0], -item[1], item[2]))
    tasks = [name for _, _, name in estimates]
    if args.first:
        _prioritize(tasks, modules, args.first, parser)
    extra_env = {}
    if any(module.startswith("tests.assembly.") for module in modules):
        from tests.assembly._assembly_test_base import SHARED_RELEASE_DIR_ENV, release_snapshot

        extra_env[SHARED_RELEASE_DIR_ENV] = str(stack.enter_context(release_snapshot()))
        if (ROOT / ".git").exists():
            from tests.assembly._assembly_test_base import SHARED_STABLE_RELEASES_DIR_ENV, stable_release_snapshots

            extra_env[SHARED_STABLE_RELEASES_DIR_ENV] = str(stack.enter_context(stable_release_snapshots()))
    return _run_tasks(tasks, suite_scratch, extra_env, args.granularity, args.max_workers)


if __name__ == "__main__":
    raise SystemExit(main())
