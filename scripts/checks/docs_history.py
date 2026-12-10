"""Compare immutable notes with a pinned Git tree."""

import os
from pathlib import Path
import stat

if __package__:
    from ._common import ARCHIVED_NOTES_DIR, COMMIT_SHA_RE, Finding, nul_records, run_git
else:
    from _common import ARCHIVED_NOTES_DIR, COMMIT_SHA_RE, Finding, nul_records, run_git


def _git(root, *args):
    return run_git(
        root, *args, options=("--no-replace-objects", "--literal-pathspecs"),
        env={**os.environ, "GIT_GRAFT_FILE": ""},
    )


def _pinned_entries(root, base_sha):
    if not COMMIT_SHA_RE.fullmatch(base_sha):
        raise ValueError("--base-sha must name a full commit SHA")
    commit = _git(root, "rev-parse", "--verify", f"{base_sha}^{{commit}}").decode().strip()
    entries = _git(root, "ls-tree", "-rz", commit, "--", ARCHIVED_NOTES_DIR)
    for entry in nul_records(entries):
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


def findings(root: Path, base_sha: str):
    for file, mode, kind, oid in _pinned_entries(root, base_sha):
        current_mode, current_data = _current_entry(root, file)
        if kind != "blob" or current_mode != mode or current_data != _git(root, "cat-file", "blob", oid):
            yield "archived-notes", Finding(file, 1, "existing archive entry was changed or removed",
                                            f"restore the archived entry from {base_sha}")
