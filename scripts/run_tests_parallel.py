#!/usr/bin/env python3
"""Run unittest modules from the given test directories in parallel."""

import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
from fnmatch import fnmatchcase
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter


ROOT = Path(__file__).resolve().parents[1]


def _modules(directory):
    for current, subdirs, files in os.walk(directory):
        path = Path(current)
        subdirs[:] = [name for name in subdirs if (path / name / "__init__.py").is_file()]
        for name in files:
            if fnmatchcase(name, "test_*.py") and name[:-3].isidentifier():
                test_file = path / name
                module = ".".join(test_file.relative_to(ROOT).with_suffix("").parts)
                try:
                    size = test_file.stat().st_size
                except OSError:
                    size = 0
                yield module, size


def _run(module):
    start = perf_counter()
    result = subprocess.run(
        [sys.executable, "-B", "-m", "unittest", module],
        cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
    )
    return result.returncode, result.stdout, perf_counter() - start


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directories", nargs="+", type=Path)
    modules = {}
    for directory in parser.parse_args().directories:
        directory = directory.resolve()
        if not directory.is_relative_to(ROOT) or not directory.is_dir():
            parser.error(f"expected a test directory inside the repository: {directory}")
        modules.update(_modules(directory))
    if not modules:
        parser.error("no test modules found")

    # Use source size as a rough estimate so heavier modules enter the queue first.
    ordered = sorted(modules, key=lambda module: (-modules[module], module))
    failures = 0
    with ProcessPoolExecutor(max_workers=min(len(modules), os.cpu_count() or 1)) as pool:
        pending = {pool.submit(_run, module): module for module in ordered}
        for future in as_completed(pending):
            code, output, elapsed = future.result()
            status = "FAIL" if code else "PASS"
            print(f"{status} {pending[future]} ({elapsed:.2f}s)", flush=True)
            if code:
                failures += 1
                print(output.rstrip(), flush=True)

    print(f"{len(modules) - failures}/{len(modules)} modules passed")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
