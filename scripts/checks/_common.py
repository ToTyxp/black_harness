"""Shared values and Git helpers for repository checks."""

from dataclasses import dataclass
import os
import re
import subprocess


LAYERS = ("vocab", "contracts", "boxes", "assembly")
ISOLATED_WORKSPACES = ("鱼群模式探索",)
LOCAL_NOTES = frozenset({"TODO.md", "IDEAS.md", "LEARNINGS.md"})
NOTES_DIR = ".agents/notes"
ARCHIVED_NOTES_DIR = NOTES_DIR + "/archived"
BASE_IGNORED_DIRS = frozenset({".git", ".task-tmp", "__pycache__", "node_modules", ".venv"})
COMMIT_SHA_RE = re.compile(r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    invariant: str
    prescription: str

    def format(self, gate_name):
        return f"{self.file}:{self.line}: [{gate_name}] {self.invariant} -> Fix: {self.prescription}"


def run_git(root, *args, options=(), env=None, data=None, allowed=(0,)):
    result = subprocess.run(
        ["git", "--no-optional-locks", *options, "-C", str(root), *args],
        input=data, capture_output=True, env=env,
    )
    if result.returncode not in allowed:
        raise ValueError(os.fsdecode(result.stderr).strip() or f"git {' '.join(args)} failed")
    return result.stdout


def nul_records(output):
    return (record for record in output.split(b"\0") if record)


def nul_paths(output):
    return [os.fsdecode(record) for record in nul_records(output)]
