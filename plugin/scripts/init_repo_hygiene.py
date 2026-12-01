#!/usr/bin/env python3
"""Create repository-owned hygiene files and initialize the shared BBX cursor."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

PLUGIN = Path(__file__).resolve().parents[1]
for directory in (PLUGIN, PLUGIN / "runtime"):
    sys.path.insert(0, str(directory))

import bbx_hygiene_cursor as cursor
from bbx_ledger import LedgerError
from guards.git_fence import normalize_rel_repo_path


LOCAL_NOTES = ("TODO.md", "IDEAS.md", "LEARNINGS.md")
DOC_BUDGETS = {
    "AGENTS.md": {"max_words": 250, "max_lines": 40},
    "README.md": {"max_words": 600, "max_lines": 100},
    "docs/architecture.md": {"max_words": 900, "max_lines": 120},
}
DOCS = {
    "AGENTS.md": """# Repository instructions

Read the [architecture](docs/architecture.md) before changing module interfaces.

Run make check-fast during edits and make check before merging. See the [note conventions](.agents/notes/README.md) when recording a decision.
""",
    "README.md": """# Project

Describe what the project does and how to get started.

Read the [architecture](docs/architecture.md) for module responsibilities. Run make check before merging.
""",
    "docs/architecture.md": """# Architecture

Describe the main data flow and show where callers enter the system.

| 模块 ID | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |

## Invariants

Record constraints that apply across modules.
""",
    ".agents/notes/README.md": """# Decision notes

Store dated notes under a state directory (proposed, implemented, rejected, or archived) and a category directory (feature, bug-fix, simplification, architecture, process, or testing).

Name each note yyyy-mm-dd-topic.md, set Status to its directory name, and include an Alternatives considered section. Remove draft sections from implemented notes and preserve archived entries.
""",
    "docs/postmortem/README.md": """# Postmortems

Name each incident note with a four-digit number followed by its title. Include an Executive summary and a Guardrails section that links to the regression test or guard.
""",
}
MAKEFILE = """PYTHON ?= python3
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null || git merge-base HEAD origin/main 2>/dev/null)

.PHONY: check-fast check
check-fast:
\t$(PYTHON) -B scripts/checks/check_docs.py

check: check-fast
\tBASE_SHA="$(BASE_SHA)" $(PYTHON) -B scripts/checks/check_archived_notes.py
"""
# These starter checks travel with the installed plugin and become ordinary repository files.
CHECK_DOCS = r'''"""Check document budgets from the local file tree."""

import json
from pathlib import Path
import re

root = Path(__file__).resolve().parents[2]
budgets = json.loads((root / "doc-budgets.json").read_text(encoding="utf-8"))
words = re.compile(r"[\u3400-\u9fff]|(?:(?![\u3400-\u9fff])[^\W_])+")
failed = False
for name, limits in budgets.items():
    path = (root / name).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        print(f"{name}:1: [doc-budget] document is missing -> Fix: restore it inside the repository")
        failed = True
        continue
    text = path.read_text(encoding="utf-8")
    for key, count in (("max_lines", len(text.splitlines())), ("max_words", len(words.findall(text)))):
        if key in limits and count > limits[key]:
            metric = key.removeprefix("max_")
            print(f"{name}:1: [doc-budget] {count} {metric} exceeds the budget -> Fix: trim to {limits[key]} {metric}")
            failed = True
raise SystemExit(int(failed))
'''
CHECK_ARCHIVE = r'''"""Preserve archived notes that already exist in the selected base."""

import os
from pathlib import Path
import subprocess

root = Path(__file__).resolve().parents[2]
git = ["git", "--no-replace-objects", "--literal-pathspecs", "-C", str(root)]
env = {**os.environ, "GIT_GRAFT_FILE": ""}
raw_base = os.environ.get("BASE_SHA", "").strip()
if not raw_base:
    for candidate in ("refs/heads/main", "origin/main"):
        probe = subprocess.run([*git, "merge-base", "HEAD", candidate], env=env, capture_output=True, text=True)
        if probe.returncode == 0 and probe.stdout.strip():
            raw_base = probe.stdout.strip()
            break
if not raw_base:
    raise SystemExit("Set BASE_SHA to an existing base commit (for example refs/heads/main).")
base = subprocess.run(
    [*git, "rev-parse", "--verify", "--end-of-options", raw_base + "^{commit}"],
    env=env, capture_output=True,
)
if base.returncode:
    raise SystemExit("Set BASE_SHA to an existing base commit.")
changed = subprocess.check_output(
    [*git, "diff", "--no-ext-diff", "--no-renames", "--diff-filter=DMT", "--name-only", "-z",
     base.stdout.decode().strip(), "--", ".agents/notes/archived"], env=env,
)
for name in changed.split(b"\0"):
    if name:
        print(f"{os.fsdecode(name)}:1: [archived-notes] existing archive entry changed -> Fix: restore it from the base")
raise SystemExit(int(bool(changed)))
'''


def _git(repo, *args, check=True):
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True)


def _repository(path):
    root = path.expanduser().resolve()
    root.mkdir(parents=True, exist_ok=True)
    result = _git(root, "rev-parse", "--show-toplevel", check=False)
    if result.returncode:
        if os.path.lexists(root / ".git"):
            raise ValueError(f"{root} has unusable Git metadata")
        _git(root, "init", "-b", "main")
    elif Path(result.stdout.removesuffix("\n")).resolve() != root:
        raise ValueError(f"choose the repository root at {result.stdout.strip()}")
    return root


def _local_excludes(root):
    output = _git(root, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude").stdout
    exclude = Path(output.removesuffix("\n"))
    if exclude.parent.resolve() != exclude.parent:
        raise ValueError("Git info/exclude must have a regular parent directory")
    exclude.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(exclude, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644)
    with os.fdopen(fd, "r+b") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError("Git info/exclude must be a regular file")
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        existing = stream.read()
        lines = set(existing.splitlines())
        missing = [f"/{name}".encode() for name in LOCAL_NOTES
                   if name.encode() not in lines and f"/{name}".encode() not in lines]
        if missing:
            if existing and not existing.endswith(b"\n"):
                stream.write(b"\n")
            stream.write(b"\n".join(missing) + b"\n")


def _destination(root, file):
    path = root / normalize_rel_repo_path(file)
    if path.parent.resolve() != path.parent:
        raise ValueError(f"scaffold directory uses a symbolic link: {path.parent}")
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _ensure_makefile_targets(makefile_path):
    import re

    content = makefile_path.read_text(encoding="utf-8")
    has_fast = bool(re.search(r"(?m)^check-fast\s*:", content))
    has_check = bool(re.search(r"(?m)^check\s*:", content))
    if has_fast and has_check:
        return
    append = []
    if "PYTHON ?=" not in content and "PYTHON:=" not in content and "PYTHON =" not in content:
        append.append("PYTHON ?= python3")
    if not has_check and "BASE_SHA" not in content:
        append.append(
            "BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null "
            "|| git merge-base HEAD origin/main 2>/dev/null)"
        )
    if not has_fast:
        append.append(".PHONY: check-fast\ncheck-fast:\n\t$(PYTHON) -B scripts/checks/check_docs.py")
    if not has_check:
        append.append(
            ".PHONY: check\ncheck: check-fast\n"
            "\tBASE_SHA=\"$(BASE_SHA)\" $(PYTHON) -B scripts/checks/check_archived_notes.py"
        )
    prefix = "" if not content or content.endswith("\n") else "\n"
    makefile_path.write_text(content + prefix + "\n" + "\n\n".join(append) + "\n", encoding="utf-8")


def initialize(path):
    root = _repository(path)
    has_legacy_arch = (root / "ARCHITECTURE.md").is_file() and not (root / "docs/architecture.md").exists()
    budgets = dict(DOC_BUDGETS)
    docs = dict(DOCS)
    if has_legacy_arch:
        # Preserve active legacy ARCHITECTURE.md for Atlas until /bbx-map migrates its table rows.
        docs.pop("docs/architecture.md", None)
        budgets.pop("docs/architecture.md", None)
        budgets["ARCHITECTURE.md"] = {"max_words": 900, "max_lines": 120}
    files = {
        **docs,
        "doc-budgets.json": json.dumps(budgets, indent=2) + "\n",
        "Makefile": MAKEFILE,
        "scripts/checks/check_docs.py": CHECK_DOCS,
        "scripts/checks/check_archived_notes.py": CHECK_ARCHIVE,
    }
    destinations = {file: _destination(root, file) for file in (*files, "CLAUDE.md")}
    _local_excludes(root)
    makefile_existed = destinations["Makefile"].is_file() and not destinations["Makefile"].is_symlink()
    for file, content in files.items():
        try:
            with destinations[file].open("x", encoding="utf-8") as stream:
                stream.write(content)
        except FileExistsError:
            continue
    if makefile_existed:
        _ensure_makefile_targets(destinations["Makefile"])
    try:
        destinations["CLAUDE.md"].symlink_to("AGENTS.md")
    except FileExistsError:
        pass
    state = cursor.read_hygiene_state(root)
    if not state or not state.get("last_scanned_main_sha") and cursor.main_tip(root):
        cursor.ensure_cursor_initialized(root)
    return root


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", nargs="?", type=Path)
    parser.add_argument("--repo", type=Path)
    args = parser.parse_args(argv)
    if args.directory and args.repo:
        parser.error("choose either a directory or --repo")
    try:
        root = initialize(args.repo or args.directory or Path.cwd())
    except (OSError, RuntimeError, ValueError, LedgerError, subprocess.CalledProcessError) as exc:
        print(f"init_repo_hygiene: {getattr(exc, 'stderr', None) or exc}", file=sys.stderr)
        return 1
    print(root)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
