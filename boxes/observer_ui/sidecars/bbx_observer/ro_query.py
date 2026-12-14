"""Read local BBX ledgers without acquiring locks or changing files."""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess

# The observer bundle ships independently of contracts.worktree_contract.
OPEN_LEASE_STATES = ("ACTIVE", "SUBMITTED", "UNKNOWN", "ORPHAN_PARKED")
_TOKEN_FIELDS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")
_MISSING = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}
_MERGE_FIELDS = ("verified_sha", "target_ref", "main_after", "run_ids")
_EVENT_FIELDS = ("event_id", "ts", "component", "action", "exit_code", "is_anomaly", "anomaly_type")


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


def _mtime_utc(mtime_ns):
    seconds, nanoseconds = divmod(mtime_ns, 1_000_000_000)
    return datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=nanoseconds // 1000).isoformat()


def _runs(directory, leases):
    for name in _entries(directory, ".json"):
        run_id = name.removesuffix(".json")
        with _stream(directory, name) as stream:
            mtime_ns = os.fstat(stream.fileno()).st_mtime_ns if stream else 0
            record = _object(stream.read()) if stream else None
        if record is None or record.get("run_id") != run_id:
            continue
        landed = record.get("landed")
        partial = record.get("partial_landed")
        if landed:
            last_evt = "batch_landed"
        elif partial:
            last_evt = "batch_partial_landed"
        else:
            last_evt = "run_active"
        landing = landed or partial
        landing_ts = landing.get("ts") if isinstance(landing, dict) else None
        updated_at = landing_ts or record.get("ts") or _mtime_utc(mtime_ns)
        slices = record.get("slices") if isinstance(record.get("slices"), dict) else {}
        leases.extend(_leases(slices, record.get("publication_leases")))
        total_slices = len(record.get("planned_slices") or slices)
        staged_slices = sum(1 for item in slices.values() if isinstance(item, dict) and item.get("staged_oid"))
        yield (
            str(updated_at),
            mtime_ns,
            {
                "run_id": run_id,
                "goal": record.get("goal", ""),
                "staged_slices": staged_slices,
                "total_slices": total_slices,
                "last_event": last_evt,
                "updated_at": updated_at,
            },
        )


def _merges(directory):
    for name in _entries(directory, ".json"):
        with _stream(directory, name) as stream:
            mtime_ns = os.fstat(stream.fileno()).st_mtime_ns if stream else 0
            record = _object(stream.read()) if stream else None
        if record is not None:
            merged_at = record.get("merged_at") or _mtime_utc(mtime_ns)
            yield str(merged_at), mtime_ns, {**_select(record, _MERGE_FIELDS), "merged_at": merged_at}


def _host_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        pass
    return True


def _leases(slices, publication_leases):
    # The run snapshot carries host identity. The disposable index can outlive the host.
    records = [item.get("lease") for item in slices.values() if isinstance(item, dict)]
    if isinstance(publication_leases, list):
        records.extend(publication_leases)
    for record in records:
        if not isinstance(record, dict) or record.get("state") not in OPEN_LEASE_STATES:
            continue
        if not isinstance(record.get("lease_id"), str) or not record["lease_id"]:
            continue
        row = {key: record[key] for key in ("lease_id", "state", "branch", "run_id", "slice_id")
               if isinstance(record.get(key), str)}
        if type(record.get("generation")) is int:
            row["generation"] = record["generation"]
        if row["state"] == "ACTIVE" and not _host_alive(record.get("job_pid")):
            row["state"] = "UNKNOWN"
        yield row


def _total(samples, field):
    # A partial sum would understate usage when a response lacks this measurement.
    values = [item.get(field) for item in samples]
    return sum(values) if all(type(v) is int and v >= 0 for v in values) else None


def _usage(events):
    rows = []
    for provider, actions in (("codex", ("turn_complete", "turn_failed")), ("agy", ("agy_response",))):
        samples = [event for event in events if event.get("provider") == provider
                   and event.get("action") in actions]
        if not samples:
            continue
        row = {"provider": provider, "count": len(samples)}
        metrics = [event["metrics"] if isinstance(event.get("metrics"), dict) else {} for event in samples]
        for field in _TOKEN_FIELDS:
            row[field] = _total(metrics, field)
        if provider == "agy":
            row["duration_ms"] = _total(metrics, "response_duration_ms")
        else:
            row["duration_ms"] = _total(samples, "duration_ms")
        rows.append(row)
    return rows


def _events(directory, repo_hashes, limit):
    recent = []
    for name in reversed(_entries(directory, ".jsonl")):
        matches = deque((
            record for record in _journal(directory, name)
            if repo_hashes is None or record.get("repo_hash") in repo_hashes
        ), maxlen=limit - len(recent))
        recent.extend(reversed(matches))
        if len(recent) == limit:
            break
    return recent


def _inspect_repo(common, limit):
    if common is None:
        return [], [], []
    with _directory(common) as git_dir:
        if git_dir is None:
            return [], [], []
        with _directory("bbx", git_dir) as bbx_dir:
            if bbx_dir is None:
                return [], [], []
            leases = []
            with _directory("runs", bbx_dir) as directory:
                runs = [row for _, _, row in sorted(_runs(directory, leases), key=lambda item: (item[0], item[1]), reverse=True)]
            with _directory("merges", bbx_dir) as directory:
                merges = [row for _, _, row in sorted(_merges(directory), key=lambda item: (item[0], item[1]), reverse=True)]
            leases.sort(key=lambda row: row["state"] != "UNKNOWN")
    return runs[:limit], merges[:limit], leases[:limit]


def query(repo=None, log_dir=None, limit=20):
    """Return recent ledger rows for the workspace."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be between 1 and 100")
    workspace = Path(repo).expanduser().resolve() if repo is not None else None
    common = _common_git_dir(workspace) if workspace is not None else None
    runs, merges, leases = _inspect_repo(common, limit)
    repo_hashes = None
    if workspace is not None:
        roots = [workspace]
        if common is not None and common.name == ".git":
            roots.append(common.parent)
        repo_hashes = ["repo_" + sha256(os.fsencode(root)).hexdigest()[:12] for root in roots]
    logs = Path(log_dir or os.environ.get("BBX_LOG_DIR") or "~/.gemini-codex-runs/logs").expanduser()
    with _directory(logs) as log_fd:
        if log_fd is None:
            events = []
        else:
            with _directory("events", log_fd) as directory:
                events = _events(directory, repo_hashes, limit)
    result = {"runs": runs, "merges": merges, "events": [_select(row, _EVENT_FIELDS) for row in events]}
    if usage := _usage(events):
        result["usage"] = usage
    if leases:
        result["leases"] = leases
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, help="workspace root")
    parser.add_argument("--log-dir", type=Path, help="directory containing events/")
    args = parser.parse_args()
    print(json.dumps(query(args.repo, args.log_dir)))


if __name__ == "__main__":
    main()
