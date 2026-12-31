"""Manage project-local BBX hooks. Trust decisions belong to Codex and the user."""

import argparse
import fcntl
import os
from pathlib import Path
import shlex
import subprocess
from time import monotonic, sleep

from assembly import egress
from assembly._defaults import CODEX_GUARD_TIMEOUT_SEC, HOOK_TIMEOUT_SEC
from contracts.primitives.atomic_io import sync_directory, write_bytes_atomic
from contracts.primitives.json_strict import dumps_strict, loads_strict
from contracts.primitives.runtime_env import clean_git_env, expand_host_path, resolve_canonical_path, resolve_releases_dir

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


def main_checkout(repo: Path, cwd: Path) -> bool:
    """Only a primary root with its own Git directory can own the project hook."""
    if not cwd.is_relative_to(repo):
        return False
    for directory in (cwd, *cwd.parents):
        marker = directory / ".git"
        if os.path.lexists(marker):
            return directory == repo and marker.is_dir() and not marker.is_symlink()
    return False


def _managed_group(row, expected):
    # Only the generated path operands and timeout may drift.
    if expected is None or len(row["hooks"]) != 1:
        return False
    item = row["hooks"][0]
    if {**row, "hooks": expected["hooks"]} != expected or item.keys() != expected["hooks"][0].keys():
        return False
    if not isinstance(item["command"], str):
        return False
    argv = shlex.split(item["command"])
    return (item["type"] == "command" and len(argv) == 7 and argv[:2] == ["python3", "-B"]
            and Path(argv[2]).is_absolute() and argv[2].endswith("/" + ENTRY)
            and argv[3:6] == shlex.split(expected["hooks"][0]["command"])[3:6]
            and Path(argv[6]).is_absolute())


def _inspect_hooks(hooks: dict, groups: dict, *, repair=False) -> tuple[bool, bool]:
    found = set()
    repaired = False
    for event, rows in hooks.items():
        if not isinstance(rows, list):
            raise ValueError(f"Invalid hook list: {event}")
        for index, row in enumerate(rows):
            if not isinstance(row, dict) or not isinstance(row.get("hooks"), list):
                raise ValueError(f"Invalid hook group: {event}")
            for item in row["hooks"]:
                if not isinstance(item, dict):
                    raise ValueError(f"Invalid hook entry: {event}")
                if ENTRY not in str(item.get("command", "")):
                    continue
                if event in found:
                    raise ValueError(f"Conflicting BBX hook: {event}")
                if row != groups.get(event):
                    if not repair or not _managed_group(row, groups.get(event)):
                        raise ValueError(f"Conflicting BBX hook: {event}")
                    rows[index] = groups[event]
                    repaired = True
                found.add(event)
    if found and found != groups.keys():
        raise ValueError("Incomplete BBX hook pair")
    return bool(found), repaired


def parse_config(raw: bytes | None) -> dict:
    config = {} if raw is None else loads_strict(raw)
    if not isinstance(config, dict) or not isinstance(config.get("hooks", {}), dict):
        raise ValueError("Invalid hook configuration")
    return config


def is_enabled(repo: Path, current: Path) -> bool:
    """Recognize our exact local hook pair without touching Codex's trust records."""
    path = repo / HOOKS
    try:
        if not main_checkout(repo, repo) or path.parent.is_symlink() or path.is_symlink() or not path.is_file():
            return False
        config = parse_config(path.read_bytes())
        enabled, _ = _inspect_hooks(config.get("hooks", {}), project_hooks(repo, current))
        return enabled
    except (OSError, ValueError):
        return False


def _git(repo, *args, optional=False):
    with subprocess.Popen(["git", "--no-optional-locks", "-C", repo, *args],
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_git_env()) as proc:
        try:
            output, diagnostic = proc.communicate(timeout=HOOK_TIMEOUT_SEC)
        except BaseException:
            proc.kill()
            raise
        if proc.returncode == 1 and optional:
            return None
        if proc.returncode:
            raise ValueError(os.fsdecode(diagnostic).strip())
    return os.fsdecode(output).rstrip("\n")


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


def _remove_exclude(old: bytes) -> bytes | None:
    before, _, after = old.partition(EXCLUDE)
    if not before:
        return after or None
    if not before.endswith(b"\n"):
        raise ValueError("Malformed BBX info/exclude entry")
    # Keep the installation newline only when it separates two user rules.
    original = before[:-1]
    if original and after and not original.endswith(b"\n") and not after.startswith((b"\n", b"\r\n")):
        return before + after
    return original + after


def _manage(repo, git_dir, action):
    path = repo / HOOKS
    exclude = git_dir / "info/exclude"
    raw, ignored = _read(path), _read(exclude)
    config = parse_config(raw)
    hooks = config.setdefault("hooks", {})
    current = resolve_releases_dir() / "current"
    groups = project_hooks(repo, current)
    enabled, repaired = _inspect_hooks(hooks, groups, repair=action != "status")
    ready = all(p.is_file() and not p.stat().st_mode & 0o222 for p in (current / ENTRY, current / PROMPT))
    if action == "enable" and not ready:
        raise ValueError(f"Missing read-only Codex release assets in {current}")
    old = ignored or b""
    toggle = enabled != (action == "enable")
    changed = action != "status" and (toggle or repaired or enabled != (EXCLUDE in old))
    if changed:
        if _is_tracked(repo):
            raise ValueError(f"Refusing to modify tracked {HOOKS}")
        if old.count(EXCLUDE) > 1:
            raise ValueError("Conflicting BBX info/exclude entry")
        enabled = action == "enable"
        for event, group in groups.items():
            if enabled and toggle:
                hooks.setdefault(event, []).append(group)
            elif not enabled and toggle:
                hooks[event].remove(group)
                if not hooks[event]:
                    del hooks[event]
        new = raw
        if toggle or repaired:
            new = (dumps_strict(config, ensure_ascii=False, indent=2) + "\n").encode()
        updated = ignored
        if enabled and EXCLUDE not in old:
            updated = old + b"\n" + EXCLUDE if ignored is not None else EXCLUDE
        elif not enabled and EXCLUDE in old:
            updated = _remove_exclude(old)
        if not enabled and toggle and config == {"hooks": {}}:
            new = None
        _replace(exclude, ignored, updated)
        try:
            if enabled and _git(repo, "check-ignore", "--quiet", "--", HOOKS, optional=True) is None:
                raise ValueError(f"Git ignore rules expose {HOOKS}")
            _replace(path, raw, new)
        except BaseException:
            # Keep newly installed ignore rules while an unexpected hook remains.
            if _read(path) == raw:
                _replace(exclude, updated, ignored)
            raise

    return {
        "ok": True, "repo": str(repo), "enabled": enabled, "changed": changed, "release_ready": ready,
        "trust": "Use Codex /hooks to review new or changed project hooks." if enabled else None,
    }


def _lock_project(fd):
    deadline = monotonic() + HOOK_TIMEOUT_SEC
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if monotonic() >= deadline:
                raise TimeoutError("Timed out locking the Codex project")
            sleep(0.05)


class _ProjectParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        egress.emit_diag_stderr({"ok": False, "error": message})
        raise SystemExit(2)


def main():
    parser = _ProjectParser(description=__doc__, add_help=False)
    parser.add_argument("action", choices=("enable", "disable", "status"))
    parser.add_argument("repo", type=Path)
    args = parser.parse_args()
    try:
        repo = resolve_canonical_path(expand_host_path(args.repo).resolve(strict=True))
        top, actual, common = _git(repo, "rev-parse", "--show-toplevel", "--absolute-git-dir",
                                   "--path-format=absolute", "--git-common-dir").splitlines()
        if Path(top) != repo or actual != common or Path(actual) != repo / ".git" or not main_checkout(repo, repo):
            raise ValueError("Expected the primary Git checkout root")
        fd = os.open(common, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            _lock_project(fd)
            result = _manage(repo, Path(common), args.action)
        finally:
            os.close(fd)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        egress.emit_diag_stderr({"ok": False, "error": str(exc)})
        return 1
    egress.emit_hook_json(result)
    return 0
