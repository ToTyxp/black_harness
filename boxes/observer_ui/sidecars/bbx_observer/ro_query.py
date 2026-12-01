"""Read local BBX ledgers without acquiring locks or changing the files."""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess

_MISSING = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}
_RUN_FIELDS = ("target_ref", "base_sha", "planned_slices", "ts")
_MERGE_FIELDS = ("verified_sha", "target_ref", "main_after", "merged_at", "runs")
_EVENT_FIELDS = ("event_id", "ts", "component", "action", "exit_code", "duration_ms", "is_anomaly", "anomaly_type")


@contextmanager
def _directory(path, parent=None):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as exc:
        if exc.errno not in _MISSING:
            raise
        yield None
    else:
        try:
            yield fd
        finally:
            os.close(fd)


def _entries(directory, suffix):
    if directory is None:
        return []
    with os.scandir(directory) as entries:
        return sorted(entry.name for entry in entries
                      if entry.name.endswith(suffix) and entry.is_file(follow_symlinks=False))


@contextmanager
def _stream(directory, name):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as exc:
        if exc.errno not in _MISSING:
            raise
        yield None
    else:
        with os.fdopen(fd, "rb") as stream:
            yield stream if stat.S_ISREG(os.fstat(fd).st_mode) else None


def _object(raw):
    try:
        record = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return record if isinstance(record, dict) else None


def _journal(directory, name):
    with _stream(directory, name) as stream:
        for line in stream or ():
            if not line.endswith(b"\n"):
                break
            if (record := _object(line)) is not None:
                yield record


def _common_git_dir(repo):
    metadata = repo / ".git"
    try:
        mode = metadata.lstat().st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISDIR(mode):
        return metadata
    if not stat.S_ISREG(mode):
        return None
    # Git resolves the common directory for a linked worktree in a read-only operation.
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--path-format=absolute", "--git-common-dir"],
            capture_output=True, check=True, timeout=3, env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(os.fsdecode(result.stdout).removesuffix("\n"))


def _select(record, fields):
    return {key: record[key] for key in fields if key in record}


def _runs(directory):
    seen = set()
    for name in _entries(directory, ".json"):
        run_id = name.removesuffix(".json")
        with _stream(directory, name) as stream:
            mtime_ns = os.fstat(stream.fileno()).st_mtime_ns if stream else 0
            record = _object(stream.read()) if stream else None
        if record is None or record.get("run_id") != run_id:
            continue
        seen.add(run_id)
        last_evt = "batch_landed" if record.get("landed") else "run_active"
        slices = record.get("slices") if isinstance(record.get("slices"), dict) else {}
        total_slices = len(record.get("planned_slices") or slices)
        staged_slices = sum(1 for item in slices.values() if isinstance(item, dict) and item.get("staged_oid"))
        yield (
            str((record.get("landed") or {}).get("ts") or record.get("ts") or ""),
            mtime_ns,
            {
                "run_id": run_id,
                **_select(record, _RUN_FIELDS),
                "goal": record.get("goal", ""),
                "staged_slices": staged_slices,
                "total_slices": total_slices,
                "last_event": last_evt,
                "updated_at": (record.get("landed") or {}).get("ts") or record.get("ts") or "",
            },
        )
    for name in _entries(directory, ".jsonl"):
        run_id = name.removesuffix(".jsonl")
        if run_id in seen:
            continue
        with _stream(directory, name) as stream:
            mtime_ns = os.fstat(stream.fileno()).st_mtime_ns if stream else 0
        records = _journal(directory, name)
        first = next(records, None)
        if first is None or first.get("type") != "run_created":
            continue
        last = first
        for record in records:
            last = record
        yield (
            str(last.get("ts") or ""),
            mtime_ns,
            {"run_id": run_id, **_select(first, _RUN_FIELDS), "last_event": last.get("type"), "updated_at": last.get("ts")},
        )


def _merges(directory):
    for name in _entries(directory, ".json"):
        with _stream(directory, name) as stream:
            mtime_ns = os.fstat(stream.fileno()).st_mtime_ns if stream else 0
            record = _object(stream.read()) if stream else None
        if record is not None:
            yield (str(record.get("merged_at") or ""), mtime_ns, _select(record, _MERGE_FIELDS))


def _events(directory, repo_hashes, limit):
    recent = []
    for name in reversed(_entries(directory, ".jsonl")):
        matches = deque((
            _select(record, _EVENT_FIELDS) for record in _journal(directory, name)
            if repo_hashes is None or record.get("repo_hash") in repo_hashes
        ), maxlen=limit - len(recent))
        recent.extend(reversed(matches))
        if len(recent) == limit:
            break
    return recent


def _inspect_repo(common, limit):
    if common is None:
        return [], []
    with _directory(common) as git_dir:
        if git_dir is None:
            return [], []
        with _directory("bbx", git_dir) as bbx_dir:
            if bbx_dir is None:
                return [], []
            with _directory("runs", bbx_dir) as directory:
                runs = [row for _, _, row in sorted(_runs(directory), key=lambda item: (item[0], item[1]), reverse=True)]
            with _directory("merges", bbx_dir) as directory:
                merges = [row for _, _, row in sorted(_merges(directory), key=lambda item: (item[0], item[1]), reverse=True)]
    return runs[:limit], merges[:limit]


def query(repo=None, log_dir=None, *, limit=20):
    """Return recent run, merge and event summaries. An omitted repo reads global events."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    workspace = Path(repo).expanduser().resolve() if repo is not None else None
    common = _common_git_dir(workspace) if workspace is not None else None
    runs, merges = _inspect_repo(common, limit)
    repo_hashes = None
    if workspace is not None:
        roots = [workspace]
        if common is not None and common.name == ".git":
            roots.append(common.parent)
        repo_hashes = ["repo_" + sha256(os.fsencode(root)).hexdigest()[:12] for root in roots]
    logs = Path(log_dir or os.environ.get("BBX_LOG_DIR") or os.environ.get("CODEX_BLACKBOX_LOG_DIR") or "~/.gemini-codex-runs/logs").expanduser()
    with _directory(logs) as log_fd:
        if log_fd is None:
            events = []
        else:
            with _directory("events", log_fd) as directory:
                events = _events(directory, repo_hashes, limit)
    return {"runs": runs, "merges": merges, "events": events}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, help="workspace root")
    parser.add_argument("--log-dir", type=Path, help="directory containing events/")
    args = parser.parse_args()
    print(json.dumps(query(args.repo, args.log_dir)))


if __name__ == "__main__":
    main()
