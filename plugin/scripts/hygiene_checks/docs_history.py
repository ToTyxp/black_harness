"""Compare immutable notes and one-way baselines with a pinned Git tree."""

import os
from pathlib import Path
import re
import stat
import subprocess

if __package__:
    from .ratchet import Finding, read_inventory
else:
    from ratchet import Finding, read_inventory


ARCHIVED = ".agents/notes/archived"
BASELINES = "scripts/checks/baselines"
_SHA = re.compile(r"(?:[a-fA-F0-9]{40}|[a-fA-F0-9]{64})")


def _git(root, *args):
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "--literal-pathspecs", "-C", str(root), *args],
        capture_output=True, env={**os.environ, "GIT_GRAFT_FILE": ""},
    )
    if result.returncode:
        raise ValueError(os.fsdecode(result.stderr).strip() or f"git {args[0]} failed")
    return result.stdout


def _pinned_entries(root, base_sha):
    if not _SHA.fullmatch(base_sha):
        raise ValueError("--base-sha must name a full commit SHA")
    commit = _git(root, "rev-parse", "--verify", f"{base_sha}^{{commit}}").decode().strip()
    entries = _git(root, "ls-tree", "-rz", commit, "--", ARCHIVED, BASELINES)
    for entry in entries.split(b"\0"):
        if entry:
            metadata, name = entry.split(b"\t", 1)
            mode, kind, oid = metadata.decode("ascii").split()
            yield os.fsdecode(name), mode, kind, oid


def _current_entry(root, file):
    path = root / file
    if path.parent.resolve() != path.parent:
        return "", b""
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return "", b""
    if stat.S_ISLNK(mode):
        return "120000", os.fsencode(os.readlink(path))
    if stat.S_ISREG(mode):
        return ("100755" if mode & stat.S_IXUSR else "100644"), path.read_bytes()
    return "", b""


def _baseline_findings(root, file, old):
    mode, data = _current_entry(root, file)
    if not mode and not os.path.lexists(root / file):
        return
    try:
        if mode not in {"100644", "100755"}:
            raise ValueError("expected a regular repository file")
        current = read_inventory(data.decode("utf-8"))
    except ValueError as exc:
        yield Finding(file, 1, f"invalid baseline ({exc})", "restore the valid baseline")
        return
    for source, counts in sorted(current.items()):
        for digest, count in sorted(counts.items()):
            if count > old.get(source, {}).get(digest, 0):
                yield Finding(file, 1, f"baseline count increased for {source} ({digest})",
                              "remove the added allowance and fix the finding")


def findings(root: Path, base_sha: str):
    seen = set()
    for file, mode, kind, oid in _pinned_entries(root, base_sha):
        if file == ARCHIVED or file.startswith(ARCHIVED + "/"):
            current_mode, current_data = _current_entry(root, file)
            if kind != "blob" or current_mode != mode or current_data != _git(root, "cat-file", "blob", oid):
                yield "archived-notes", Finding(file, 1, "existing archive entry was changed or removed",
                                                f"restore the archived entry from {base_sha}")
        elif file.startswith(BASELINES + "/") and file.endswith(".baseline.json"):
            seen.add(file)
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise ValueError(f"invalid baseline in the base tree: {file}")
            old = read_inventory(_git(root, "cat-file", "blob", oid).decode("utf-8"))
            for finding in _baseline_findings(root, file, old):
                yield "ratchet-history", finding
    for path in sorted((root / BASELINES).glob("*.baseline.json")):
        file = path.relative_to(root).as_posix()
        if file not in seen:
            for finding in _baseline_findings(root, file, {}):
                yield "ratchet-history", finding
