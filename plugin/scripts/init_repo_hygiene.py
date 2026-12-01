#!/usr/bin/env python3
"""Create repository-owned hygiene files and initialize the shared BBX cursor."""

import argparse
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

PLUGIN = Path(__file__).resolve().parents[1]
HYGIENE_TEMPLATES = PLUGIN / "scripts/hygiene_checks"
for directory in (PLUGIN, PLUGIN / "runtime"):
    sys.path.insert(0, str(directory))

import bbx_hygiene_cursor as cursor
from bbx_ledger import LedgerError
from guards.git_fence import normalize_rel_repo_path


LOCAL_NOTES = ("TODO.md", "IDEAS.md", "LEARNINGS.md")
TEMPLATE_CHECKS = (
    "ratchet.py", "markdown_sources.py", "docs_history.py", "check_docs_and_notes.py", "check_repo_layout.py",
)
LAYOUT_CHECK = "$(PYTHON) -B scripts/checks/check_repo_layout.py"
FAST_RULE = re.compile(r"(?m)^check-fast[ \t]*(::?)[^\n]*(?:\n(?:\t[^\n]*|[ \t]*#[^\n]*|[ \t]*(?=\n|$)))*")
DOC_BUDGETS = {
    "AGENTS.md": {"max_words": 250, "max_lines": 40},
    "README.md": {"max_words": 600, "max_lines": 100},
    "docs/architecture.md": {"max_words": 900, "max_lines": 120},
}
MAKEFILE = f"""PYTHON ?= python3
BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null || git merge-base HEAD origin/main 2>/dev/null || git rev-parse --verify HEAD 2>/dev/null)

.PHONY: check-fast check
check-fast:
\t$(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode fast
\t{LAYOUT_CHECK}

check: check-fast
\t$(if $(BASE_SHA),$(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha "$(BASE_SHA)",@true)
"""


def _docs(arch_doc):
    docs = {
        "AGENTS.md": f"""# Repository instructions

Read the [architecture]({arch_doc}) before changing module interfaces.

Run make check-fast during edits and make check before merging. See the [note conventions](.agents/notes/README.md) when recording a decision.
""",
        "README.md": f"""# Project

Describe what the project does and how to get started.

Read the [architecture]({arch_doc}) for module responsibilities. Run make check before merging.
""",
        ".agents/notes/README.md": """# Decision notes

Store dated notes under a state directory (proposed, implemented, rejected, or archived) and a category directory (feature, bug-fix, simplification, architecture, process, or testing).

Name each note yyyy-mm-dd-topic.md, set Status to its directory name, and include an Alternatives considered section. Remove draft sections from implemented notes and preserve archived entries.
""",
        "docs/postmortem/README.md": """# Postmortems

Name each incident note with a four-digit number followed by its title. Include an Executive summary and a Guardrails section that links to the regression test or guard.
""",
    }
    if arch_doc == "docs/architecture.md":
        docs["docs/architecture.md"] = """# Architecture

Describe the main data flow and show where callers enter the system.

| 模块 ID | 一句话只管什么 | 明确不管什么 | 上游 -> 下游 |
| :--- | :--- | :--- | :--- |

## Invariants

Record constraints that apply across modules.
"""
    return docs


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
    content = makefile_path.read_text(encoding="utf-8")
    fast_rules = list(FAST_RULE.finditer(content))
    has_check = bool(re.search(r"(?m)^check\s*:", content))
    append = []
    if not fast_rules:
        append.append(
            ".PHONY: check-fast\ncheck-fast:\n"
            "\t$(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode fast\n"
            f"\t{LAYOUT_CHECK}"
        )
    elif not any("scripts/checks/check_repo_layout.py" in rule[0]
                 or "bbx-check-repo-layout" in rule[0].splitlines()[0].split()
                 for rule in fast_rules):
        append.append(
            f".PHONY: bbx-check-repo-layout\ncheck-fast{fast_rules[0][1]} bbx-check-repo-layout\n"
            f"bbx-check-repo-layout:\n\t{LAYOUT_CHECK}"
        )
    if not has_check:
        append.append(
            ".PHONY: check\ncheck: check-fast\n"
            "\t$(if $(BASE_SHA),$(PYTHON) -B scripts/checks/check_docs_and_notes.py --mode history --base-sha \"$(BASE_SHA)\",@true)"
        )
        if "BASE_SHA" not in content:
            append.insert(
                0,
                "BASE_SHA ?= $(shell git merge-base HEAD refs/heads/main 2>/dev/null "
                "|| git merge-base HEAD origin/main 2>/dev/null || git rev-parse --verify HEAD 2>/dev/null)",
            )
    if not append:
        return
    if not re.search(r"(?m)^PYTHON[ \t]*[:?+]?=", content):
        append.insert(0, "PYTHON ?= python3")
    prefix = "" if not content or content.endswith("\n") else "\n"
    makefile_path.write_text(content + prefix + "\n" + "\n\n".join(append) + "\n", encoding="utf-8")


def initialize(path):
    root = _repository(path)
    has_legacy_arch = (root / "ARCHITECTURE.md").is_file() and not (root / "docs/architecture.md").exists()
    arch_doc = "ARCHITECTURE.md" if has_legacy_arch else "docs/architecture.md"
    budgets = dict(DOC_BUDGETS)
    if has_legacy_arch:
        # Preserve active legacy ARCHITECTURE.md for Atlas until /bbx-map migrates its table rows.
        budgets.pop("docs/architecture.md", None)
        budgets["ARCHITECTURE.md"] = {"max_words": 900, "max_lines": 120}
    template_files = {
        f"scripts/checks/{name}": (HYGIENE_TEMPLATES / name).read_text(encoding="utf-8")
        for name in TEMPLATE_CHECKS
    }
    files = {
        **_docs(arch_doc),
        "doc-budgets.json": json.dumps(budgets, indent=2) + "\n",
        "Makefile": MAKEFILE,
        **template_files,
    }
    destinations = {file: _destination(root, file) for file in (*files, "CLAUDE.md")}
    _local_excludes(root)
    makefile_existed = destinations["Makefile"].is_file() and not destinations["Makefile"].is_symlink()
    for file, content in files.items():
        try:
            with destinations[file].open("x", encoding="utf-8") as stream:
                stream.write(content)
            if file in {"scripts/checks/check_docs_and_notes.py", "scripts/checks/check_repo_layout.py"}:
                destinations[file].chmod(0o755)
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
