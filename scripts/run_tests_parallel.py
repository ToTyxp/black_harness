#!/usr/bin/env python3
"""Run unittest classes or modules from test directories, files, and module names."""

import argparse
import ast
from concurrent.futures import ProcessPoolExecutor, as_completed
from fnmatch import fnmatchcase
from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter
import unittest


ROOT = Path(__file__).resolve().parents[1]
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


def _class_tasks(module, path):
    size = path.stat().st_size
    try:
        loaded = import_module(module)
    except Exception:
        # Let unittest report the import failure with the other task results.
        return [(False, size, module)]
    if any(hasattr(loaded, name) for name in ("load_tests", "setUpModule", "tearDownModule")):
        return [(False, size, module)]
    source = path.read_bytes()
    lines = source.splitlines(keepends=True)
    sizes = {
        node.name: sum(map(len, lines[node.lineno - 1:node.end_lineno]))
        for node in ast.parse(source, filename=str(path)).body if isinstance(node, ast.ClassDef)
    }
    loader = unittest.TestLoader()
    tasks = []
    for name in dir(loaded):
        case = getattr(loaded, name)
        if (isinstance(case, type) and issubclass(case, unittest.TestCase)
                and case not in (unittest.TestCase, unittest.FunctionTestCase)
                and (loader.getTestCaseNames(case) or hasattr(case, "runTest"))):
            weight = max(_BASE_WEIGHTS.get(base.__name__, 1) for base in case.__mro__)
            tasks.append((weight > 1, sizes.get(case.__name__, size) * weight, f"{module}.{name}"))
    return tasks or [(False, size, module)]


def _run(target, extra_env):
    start = perf_counter()
    result = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", target],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
        env={**os.environ, **extra_env},
    )
    return result.returncode, result.stdout, perf_counter() - start


def _run_tasks(tasks, extra_env, granularity, max_workers):
    failures = 0
    with ProcessPoolExecutor(max_workers=min(len(tasks), max_workers)) as pool:
        pending = {pool.submit(_run, task, extra_env): task for task in tasks}
        for future in as_completed(pending):
            code, output, elapsed = future.result()
            status = "FAIL" if code else "PASS"
            print(f"{status} {pending[future]} ({elapsed:.2f}s)", flush=True)
            if code:
                failures += 1
                print(output.rstrip(), flush=True)

    label = "modules" if granularity == "module" else "test tasks"
    print(f"{len(tasks) - failures}/{len(tasks)} {label} passed")
    return int(failures > 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--granularity", choices=("class", "module"), default="class")
    parser.add_argument("--exclude-modules", action="append", default=[],
                        help="module names or file paths to skip, optionally comma-separated")
    parser.add_argument("--max-workers", type=int, default=os.cpu_count() or 1,
                        help="maximum concurrent test tasks (default: CPU count or 1)")
    parser.add_argument("targets", nargs="+")
    args = parser.parse_intermixed_args()
    if args.max_workers < 1:
        parser.error("--max-workers must be a positive integer")

    excluded = {name.strip() for values in args.exclude_modules for name in values.split(",")}
    modules = {}
    for target in args.targets:
        for path in _test_files(target, parser):
            relative = path.relative_to(ROOT)
            module = ".".join(relative.with_suffix("").parts)
            if excluded.isdisjoint((module, path.stem, path.name, relative.as_posix())):
                modules[module] = path
    if not modules:
        parser.error("no test modules found")

    sys.path.insert(0, str(ROOT))
    # Queue integration fixtures first, then prefer longer tasks within each group.
    if args.granularity == "module":
        estimates = [(False, path.stat().st_size, name) for name, path in modules.items()]
    else:
        estimates = [task for name, path in sorted(modules.items()) for task in _class_tasks(name, path)]
    estimates.sort(key=lambda item: (not item[0], -item[1], item[2]))
    tasks = [name for _, _, name in estimates]
    if any(module.startswith("tests.assembly.") for module in modules):
        from tests.assembly._assembly_test_base import SHARED_RELEASE_DIR_ENV, release_snapshot

        with release_snapshot() as snapshot:
            return _run_tasks(tasks, {SHARED_RELEASE_DIR_ENV: str(snapshot)}, args.granularity,
                              args.max_workers)
    return _run_tasks(tasks, {}, args.granularity, args.max_workers)


if __name__ == "__main__":
    raise SystemExit(main())
