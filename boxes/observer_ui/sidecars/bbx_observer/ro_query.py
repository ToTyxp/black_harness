"""Read local BBX ledgers and atlas artifacts without acquiring locks or changing files."""

from __future__ import annotations

import argparse
from collections import deque
from contextlib import contextmanager, ExitStack
import errno
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from shlex import quote
import stat
import subprocess
import sys

_MISSING = {errno.ENOENT, errno.ENOTDIR, errno.ELOOP}
_RUN_FIELDS = ("target_ref", "base_sha", "planned_slices", "ts")
_MERGE_FIELDS = ("verified_sha", "target_ref", "main_after", "merged_at", "runs")
_EVENT_FIELDS = ("event_id", "ts", "component", "action", "exit_code", "duration_ms", "is_anomaly", "anomaly_type")
_VERSION_ID = re.compile(r"[A-Za-z0-9._-]{1,120}")
_ATLAS_ARTIFACTS = {"audit": "atlas.audit.json", "html": "atlas.html", "delta_html": "atlas.delta.html", "ir": None}
_ATLAS_HTML_LIMIT = 12 * 1024 * 1024


@contextmanager
def _directory(path, parent=None, *, missing=_MISSING):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError as exc:
        if exc.errno not in missing:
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
def _stream(directory, name, *, missing=_MISSING):
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as exc:
        if exc.errno not in missing:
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


def _steward_registry(directory):
    for name in ("registry.json", "repos.json"):
        try:
            with _stream(directory, name, missing=()) as stream:
                return _object(stream.read()) if stream else None
        except FileNotFoundError:
            continue
    return None


def _atlas_parts(manifest, kind, filename, version):
    prefix = ["builds", version]
    default = "/".join([*prefix, filename]) if filename else None
    keys = [k for k in (f"{kind}_rel", f"{kind}_path", kind) if k in manifest]
    values = {manifest[k] for k in keys}
    if len(values) > 1:
        raise ValueError("Conflicting atlas artifact paths")
    path = manifest[keys[0]] if keys else default
    if path is None:
        return None
    if not isinstance(path, str) or "\x00" in path or "\\" in path:
        raise ValueError("Invalid atlas artifact path")
    parts = path.split("/")
    if parts[:2] != prefix or len(parts) < 3 or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("Invalid atlas artifact path")
    return parts[2:]


def _atlas_stream(stack, directory, parts):
    if parts is None:
        return None
    for part in parts[:-1]:
        directory = stack.enter_context(_directory(part, directory, missing=(errno.ENOENT,)))
        if directory is None:
            return None
    return stack.enter_context(_stream(directory, parts[-1], missing=(errno.ENOENT,)))


@contextmanager
def _atlas_files(workspace, steward_dir, version=None):
    root = Path(steward_dir or os.environ.get("BBX_STEWARD_STATE_DIR") or "~/.local/state/bbx/steward").expanduser()
    repo_hash = "repo_" + sha256(str(workspace).encode("utf-8", "surrogatepass")).hexdigest()[:12]
    with ExitStack() as stack:
        root_fd = stack.enter_context(_directory(root, missing=()))
        registry = _steward_registry(root_fd)
        repos = (registry or {}).get("repos")
        entry = repos.get(repo_hash) if isinstance(repos, dict) else None
        if not isinstance(entry, dict) or entry.get("enabled") is not True:
            raise ValueError("Steward is disabled for this repository")

        atlas_fd = root_fd
        for part in (repo_hash, "atlas"):
            atlas_fd = stack.enter_context(_directory(part, atlas_fd, missing=()))
        with _stream(atlas_fd, "current.json", missing=()) as stream:
            manifest = _object(stream.read()) if stream else None
        if manifest is None:
            raise ValueError("Invalid atlas manifest")
        current = manifest.get("version_id")
        if not isinstance(current, str) or not _VERSION_ID.fullmatch(current) or current in {".", ".."}:
            raise ValueError("Invalid atlas version")
        if version is not None and version != current:
            raise ValueError("Atlas version is no longer current")

        build_fd = atlas_fd
        for part in ("builds", current):
            build_fd = stack.enter_context(_directory(part, build_fd, missing=()))
        files = {
            kind: _atlas_stream(stack, build_fd, _atlas_parts(manifest, kind, filename, current))
            for kind, filename in _ATLAS_ARTIFACTS.items()
        }
        yield manifest, files


def _atlas_summary(workspace, steward_dir):
    if workspace is None:
        return None
    try:
        with _atlas_files(workspace, steward_dir) as (manifest, files):
            audit = _object(files["audit"].read()) if files["audit"] else None
            if audit is None:
                return None
            modules = audit.get("modules", [])
            violations = audit.get("violations", [])
            if any(not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows)
                   for rows in (modules, violations)):
                return None
            head = manifest.get("head_oid") or audit.get("head_oid", "")
            reviews = audit.get("reviews")
            if not isinstance(reviews, dict):
                reviews = {}
            root = Path(steward_dir or os.environ.get("BBX_STEWARD_STATE_DIR") or "~/.local/state/bbx/steward").expanduser()
            repo_hash = "repo_" + sha256(str(workspace).encode("utf-8", "surrogatepass")).hexdigest()[:12]
            html_path = (
                str(root / repo_hash / "atlas" / "builds" / manifest["version_id"] / "atlas.html")
                if files["html"] is not None else ""
            )
            return {
                "version_id": manifest["version_id"],
                "checked_oid": manifest.get("checked_oid") or head,
                "head_oid": head,
                "mode": manifest.get("mode") or audit.get("mode", ""),
                "summary": audit.get("summary", {}),
                "modules": modules,
                "violations": violations,
                "reviews": reviews,
                "html_available": files["html"] is not None,
                "delta_available": files["delta_html"] is not None,
                "html_path": html_path,
                "steward_cmd": f"bbx-steward atlas {quote(str(workspace))}",
            }
    except (OSError, ValueError):
        return None


def _atlas_html(repo, steward_dir, variant, version):
    workspace = Path(repo).expanduser().resolve()
    with _atlas_files(workspace, steward_dir, version) as (_, files):
        stream = files["html" if variant == "latest" else "delta_html"]
        if stream is None:
            raise ValueError("Atlas HTML is missing")
        raw = stream.read(_ATLAS_HTML_LIMIT + 1)
        if len(raw) > _ATLAS_HTML_LIMIT:
            raise ValueError("Atlas HTML exceeds the size limit")
        raw.decode("utf-8")
        return raw


def query(repo=None, log_dir=None, limit=20, steward_dir=None):
    """Return recent ledger rows and the published atlas summary for the workspace."""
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
    return {"runs": runs, "merges": merges, "events": events, "atlas": _atlas_summary(workspace, steward_dir)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, help="workspace root")
    parser.add_argument("--log-dir", type=Path, help="directory containing events/")
    parser.add_argument("--steward-dir", type=Path, help="steward state directory")
    parser.add_argument("--atlas-html", choices=("latest", "delta"), help="write the selected atlas HTML to stdout")
    parser.add_argument("--version", help="require this atlas version to be current")
    args = parser.parse_args()
    if args.atlas_html:
        if args.repo is None:
            parser.error("--atlas-html requires --repo")
        try:
            raw = _atlas_html(args.repo, args.steward_dir, args.atlas_html, args.version)
        except (OSError, RuntimeError, ValueError):
            parser.exit(1, "Atlas HTML unavailable\n")
        sys.stdout.buffer.write(raw)
        return
    print(json.dumps(query(args.repo, args.log_dir, steward_dir=args.steward_dir)))


if __name__ == "__main__":
    main()
