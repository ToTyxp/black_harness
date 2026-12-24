"""Manage project-local BBX hooks. Trust decisions belong to Codex and the user."""

import argparse
import fcntl
import os
from pathlib import Path
import shlex
import subprocess
import sys

from assembly._defaults import CODEX_GUARD_TIMEOUT_SEC, HOOK_TIMEOUT_SEC
from contracts.primitives.atomic_io import sync_directory, write_bytes_atomic
from contracts.primitives.json_strict import dumps_strict, loads_strict
from contracts.primitives.runtime_env import clean_git_env, expand_host_path, resolve_releases_dir

HOOKS = ".codex/hooks.json"
ENTRY = "bbx-runtime/assembly/codex_hook.py"
PROMPT = "bbx-conductor/prompts/CODEX.md"
EXCLUDE = f"# BBX Codex mode (local)\n/{HOOKS}\n".encode()


def project_hooks(repo: Path, current: Path) -> dict:
    def group(event, timeout):
        command = shlex.join(["python3", "-B", str(current / ENTRY), "--event", event, "--repo", str(repo)])
        return {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}

    return {
        "SessionStart": {
            "matcher": "^(startup|resume|compact|clear|fork)$",
            **group("SessionStart", HOOK_TIMEOUT_SEC),
        },
        "PreToolUse": group("PreToolUse", CODEX_GUARD_TIMEOUT_SEC),
    }


def installed(hooks: dict, groups: dict) -> bool:
    found = set()
    for event, rows in hooks.items():
        if not isinstance(rows, list):
            raise ValueError(f"Invalid hook list: {event}")
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                raise ValueError(f"Invalid hook group: {event}")
            for item in row["hooks"]:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid hook entry: {event}")
                if ENTRY not in str(item.get("command", "")):
                    continue
                if row != groups.get(event) or event in found:
                    raise ValueError(f"Conflicting BBX hook: {event}")
                found.add(event)
    if found and found != groups.keys():
        raise ValueError("Incomplete BBX hook pair")
    return bool(found)


def parse_config(raw: bytes | None) -> dict:
    config = {} if raw is None else loads_strict(raw)
    if not isinstance(config, dict) or not isinstance(config.get("hooks", {}), dict):
        raise ValueError("Invalid hook configuration")
    return config


def is_enabled(repo: Path, current: Path) -> bool:
    """Recognize our exact local hook pair without touching Codex's trust records."""
    path = repo / HOOKS
    try:
        if path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return False
        config = parse_config(path.read_bytes())
        return installed(config.get("hooks", {}), project_hooks(repo, current))
    except (OSError, ValueError):
        return False


def _git(repo, *args, optional=False):
    result = subprocess.run(["git", "--no-optional-locks", "-C", repo, *args],
                            capture_output=True, env=clean_git_env())
    if result.returncode == 1 and optional:
        return None
    if result.returncode:
        raise ValueError(os.fsdecode(result.stderr).strip())
    return os.fsdecode(result.stdout).rstrip("\n")


def _read(path):
    if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Refusing symlink or non-file: {path}")
    return path.read_bytes() if path.exists() else None


def _replace(path, old, new):
    if _read(path) != old:
        raise ValueError(f"Concurrent change: {path}")
    if old == new:
        return
    if new is None:
        path.unlink()
        return
    path.parent.mkdir(exist_ok=True)
    mode = path.stat().st_mode & 0o777 if old is not None else 0o600
    try:
        write_bytes_atomic(path, new, mode=mode)
    except BaseException:
        # Directory sync can fail after replacement. Only undo our own bytes.
        if _read(path) == new:
            if old is None:
                path.unlink()
                sync_directory(path.parent)
            else:
                write_bytes_atomic(path, old, mode=mode)
        raise


def _is_tracked(repo):
    head = _git(repo, "rev-parse", "--quiet", "--verify", "HEAD", optional=True)
    return bool(_git(repo, "ls-files", *(["--with-tree=HEAD"] if head else []), "--", HOOKS))


def _manage(repo, git_dir, action):
    path = repo / HOOKS
    exclude = git_dir / "info/exclude"
    raw, ignored = _read(path), _read(exclude)
    config = parse_config(raw)
    hooks = config.setdefault("hooks", {})
    current = resolve_releases_dir() / "current"
    groups = project_hooks(repo, current)
    enabled = installed(hooks, groups)
    ready = all(p.is_file() and not p.stat().st_mode & 0o222 for p in (current / ENTRY, current / PROMPT))
    if action == "enable" and not ready:
        raise ValueError(f"Missing read-only Codex release assets in {current}")
    changed = action != "status" and enabled != (action == "enable")
    if changed:
        if _is_tracked(repo):
            raise ValueError(f"Refusing to modify tracked {HOOKS}")
        old = ignored or b""
        if old.count(EXCLUDE) > 1 or (not enabled and EXCLUDE in old):
            raise ValueError("Conflicting BBX info/exclude entry")
        enabled = action == "enable"
        for event, group in groups.items():
            if enabled:
                hooks.setdefault(event, []).append(group)
            else:
                hooks[event].remove(group)
                if not hooks[event]:
                    del hooks[event]
        new = (dumps_strict(config, ensure_ascii=False, indent=2) + "\n").encode()
        updated = ignored
        if raw is None:
            updated = old + b"\n" + EXCLUDE if ignored is not None else EXCLUDE
        elif not enabled and EXCLUDE in old:
            if old.startswith(EXCLUDE):
                updated = old.removeprefix(EXCLUDE) or None
            elif b"\n" + EXCLUDE in old:
                updated = old.replace(b"\n" + EXCLUDE, b"")
            else:
                raise ValueError("Malformed BBX info/exclude entry")
            if config == {"hooks": {}}:
                new = None
        _replace(exclude, ignored, updated)
        try:
            if raw is None and _git(repo, "check-ignore", "--quiet", "--", HOOKS, optional=True) is None:
                raise ValueError(f"Git ignore rules expose {HOOKS}")
            _replace(path, raw, new)
        except BaseException:
            # Keep newly installed ignore rules while an unexpected hook remains.
            if raw is not None or _read(path) is None:
                _replace(exclude, updated, ignored)
            raise

    return {
        "ok": True, "repo": str(repo), "enabled": enabled, "changed": changed, "release_ready": ready,
        "trust": "Use Codex /hooks to review new or changed project hooks." if enabled else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("enable", "disable", "status"))
    parser.add_argument("repo", type=Path)
    args = parser.parse_args()
    try:
        repo = expand_host_path(args.repo).resolve(strict=True)
        top, actual, common = _git(repo, "rev-parse", "--show-toplevel", "--absolute-git-dir",
                                   "--path-format=absolute", "--git-common-dir").splitlines()
        if Path(top) != repo or actual != common:
            raise ValueError("Expected the primary Git checkout root")
        fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            result = _manage(repo, Path(common), args.action)
        finally:
            os.close(fd)
    except (OSError, ValueError) as exc:
        print(dumps_strict({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 1
    print(dumps_strict(result, ensure_ascii=False))
    return 0
