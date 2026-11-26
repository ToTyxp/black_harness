#!/usr/bin/env python3
"""BBX workspace state, branch coordination, and commit validation."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from typing import Any, Dict, Iterator, List, Optional, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

PLUGIN_ROOT = str(Path(__file__).resolve().parents[1])
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from guards.defaults import resolve_entry_autopilot, resolve_entry_paused
from guards.git_fence import HEX40_RE, SchemaError, _cmd_check_staged, _is_ancestor, stamp_round_trailers
from guards.policy import read_workspace_state, resolve_workspace_entry, workspace_config_dir, workspace_root

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MODULE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
COMMIT_HEADER_RE = re.compile(
    r"^(?P<type>feat|fix|refactor|test|docs|chore)\((?P<scope>[A-Za-z0-9_.-]+)\):\s+(?P<summary>\S.*)$"
)
DEFAULT_WORKER_NAME = "BBX Sol"
DEFAULT_WORKER_EMAIL = "sol@bbx.local"

def get_config_dir() -> str:
    p = workspace_config_dir()
    os.makedirs(p, mode=0o700, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass
    return p


def _atomic_write_json(path: str, payload: Any) -> None:
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_p = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_p, path)
    finally:
        if os.path.exists(tmp_p):
            os.unlink(tmp_p)


def _repo_common_git(repo_real: str) -> Optional[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", repo_real, "rev-parse", "--show-prefix", "--git-common-dir"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        prefix, _, common = out.partition("\n")
        if not prefix and common:
            return os.path.realpath(os.path.join(repo_real, common.removesuffix("\n")))
    except (OSError, subprocess.CalledProcessError):
        return None
    return None


def _worktree_records(repo_dir: str) -> List[Tuple[str, str]]:
    raw = subprocess.check_output(["git", "-C", repo_dir, "worktree", "list", "--porcelain", "-z"])
    records = []
    for record in raw.split(b"\x00\x00"):
        fields = dict(field.split(b" ", 1) for field in record.split(b"\x00") if b" " in field)
        if b"worktree" in fields:
            records.append((os.path.realpath(os.fsdecode(fields[b"worktree"])), os.fsdecode(fields.get(b"branch", b""))))
    return records


def require_direct_branch(repo_dir: str, ref: str) -> None:
    result = subprocess.run(
        ["git", "-C", repo_dir, "symbolic-ref", "--no-recurse", "-q", ref],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if result.returncode == 0:
        raise SchemaError("SYMBOLIC_BRANCH_DENY", f"{ref} must directly name a commit", 64)


def _checkout_matches_tip(git: List[str], checkout: str, current: str, tip: str) -> bool:
    flags = ("--quiet", "--no-ext-diff", "--ignore-submodules=none")
    tracked = subprocess.check_output([*git, "ls-files", "-v", "-z"])
    if any(entry.startswith(b"S ") or entry[:1].islower() for entry in tracked.split(b"\0")):
        return False
    for args in (("diff-index", "--cached", *flags, tip, "--"), ("diff", *flags, "--")):
        if subprocess.run([*git, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode:
            return False
    deleted = subprocess.check_output(
        [*git, "diff-tree", "-r", "--name-only", "--no-renames", "--diff-filter=D", "-z", current, tip, "--"]
    )
    if not deleted:
        return True
    tip_paths = subprocess.check_output([*git, "ls-tree", "-r", "-t", "--name-only", "-z", tip])
    removed = set(deleted.split(b"\0")) - set(tip_paths.split(b"\0")) - {b""}
    return not any(os.path.lexists(os.path.join(checkout, os.fsdecode(path))) for path in removed)


def advance_branch(repo_dir: str, ref: str, current: str, tip: str) -> None:
    """Fast-forward a branch and its checkout, or compare-and-swap an unchecked ref."""
    if (
        not HEX40_RE.fullmatch(current) or not HEX40_RE.fullmatch(tip)
        or not ref.startswith("refs/heads/")
        or subprocess.run(["git", "check-ref-format", ref], capture_output=True).returncode
    ):
        raise SchemaError("BAD_BRANCH_ADVANCE", "Expected a branch ref and two full commit IDs", 78)
    if not _is_ancestor(repo_dir, current, tip):
        raise SchemaError("NON_FAST_FORWARD", f"{current} is not an ancestor of {tip}", 78)
    require_direct_branch(repo_dir, ref)
    checkouts = [path for path, branch in _worktree_records(repo_dir) if branch == ref]
    if not checkouts:
        subprocess.run(
            ["git", "-C", repo_dir, "update-ref", "--no-deref", ref, tip, current],
            check=True, capture_output=True,
        )
        return
    if len(checkouts) != 1:
        raise SchemaError("MULTIPLE_CHECKOUTS", f"{ref} has multiple worktree checkouts", 78)
    checkout = checkouts[0]
    git = ["git", "--no-replace-objects", "--no-optional-locks", "-C", checkout, "-c", "core.fsmonitor=false"]
    with subprocess.Popen(
        [*git, "update-ref", "--no-deref", "--stdin"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    ) as transaction:
        def request(command, response):
            transaction.stdin.write(command)
            transaction.stdin.flush()
            if transaction.stdout.readline().strip() != response:
                raise SchemaError("BRANCH_CAS_FAILED", f"Cannot advance {ref} from {current}", 78)

        try:
            request("start\n", "start: ok")
            request(f"update {ref} {tip} {current}\nprepare\n", "prepare: ok")
            status = subprocess.check_output(
                [*git, "status", "--porcelain", "--untracked-files=no"]
            )
            head = subprocess.run(
                [*git, "symbolic-ref", "--no-recurse", "-q", "HEAD"], capture_output=True, text=True,
            ).stdout.strip()
            recovered = bool(head == ref and status and tip != current
                             and _checkout_matches_tip(git, checkout, current, tip))
            if head != ref or (status and not recovered):
                raise SchemaError("DIRTY_OR_MOVED_WORKTREE", f"Checkout of {ref} has tracked edits or changed HEAD", 78)
            if tip != current and not recovered:
                subprocess.run([*git, "read-tree", "-m", "-u", current, tip], check=True, capture_output=True)
            try:
                request("commit\n", "commit: ok")
            except (OSError, SchemaError):
                if tip != current and _git_ref_oid(checkout, "HEAD") == current:
                    subprocess.run([*git, "read-tree", "-m", "-u", tip, current], check=True, capture_output=True)
                raise
        finally:
            transaction.stdin.close()


def normalize_workspace_entry(raw_entry: Optional[dict], ws_real: str) -> Dict[str, Any]:
    entry = raw_entry if isinstance(raw_entry, dict) else {}
    paused = resolve_entry_paused(entry)
    autopilot = resolve_entry_autopilot(entry, has_workspace=bool(ws_real))
    mode = "paused" if paused else "active"
    return {
        "schema_version": 3,
        "paused": paused,
        "autopilot": autopilot,
        "workspace_mode": mode,
        "effective_mode": mode,
        "governance_mode": "agile",
        "updated_at": str(entry.get("updated_at") or ""),
    }


def effective_mode_label(norm_entry: Dict[str, Any]) -> str:
    return "paused" if norm_entry.get("paused") else "active"


@contextmanager
def acquire_shared_locks(workspace_or_repo: str = "") -> Iterator[None]:
    """Acquire workspace_state lock -> repo .policy.lock in fixed global order to prevent deadlocks."""
    cfg_dir = get_config_dir()
    ws_lock_path = os.path.join(cfg_dir, ".workspace_state.lock")
    fds: List[int] = []
    ws_fd = os.open(ws_lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(ws_fd, fcntl.LOCK_EX)
    fds.append(ws_fd)
    try:
        if workspace_or_repo:
            ws_real = os.path.realpath(os.path.expanduser(workspace_or_repo))
            common_git = _repo_common_git(ws_real)
            if common_git and os.path.isdir(common_git):
                r_root = os.path.join(common_git, "gate-receipts")
                os.makedirs(r_root, exist_ok=True)
                pol_fd = os.open(os.path.join(r_root, ".policy.lock"), os.O_CREAT | os.O_RDWR, 0o600)
                fcntl.flock(pol_fd, fcntl.LOCK_EX)
                fds.append(pol_fd)
        yield
    finally:
        for fd in reversed(fds):
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _load_state_unlocked() -> Dict[str, Any]:
    path = os.path.join(workspace_config_dir(), "workspace_state.json")
    try:
        return read_workspace_state(path)
    except OSError as exc:
        code = "WORKSPACE_STATE_UNREADABLE"
        raise SchemaError(code, f"{code}: {exc}") from exc
    except (ValueError, RecursionError) as exc:
        code = "WORKSPACE_STATE_CORRUPT"
        raise SchemaError(code, f"{code}: {path}: {exc}") from exc


def _save_state_unlocked(data: Dict[str, Any]) -> None:
    st_path = os.path.join(workspace_config_dir(), "workspace_state.json")
    _atomic_write_json(st_path, data)


MAIN_REF = "refs/heads/main"


def _git_ref_oid(git_target: str, ref: str, is_bare: bool = False) -> str:
    git = ["git", f"--git-dir={git_target}"] if is_bare else ["git", "-C", git_target]
    result = subprocess.run([*git, "rev-parse", "--verify", ref], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def _workspace_state_unlocked(
    workspace: str, *, paused: Optional[bool] = None, autopilot: Optional[bool] = None,
    toggle_autopilot: bool = False, persist: bool = False,
) -> Dict[str, Any]:
    data = _load_state_unlocked()
    workspaces = data["workspaces"]
    if not workspaces and paused is None and autopilot is None and not toggle_autopilot:
        return normalize_workspace_entry(None, workspace)
    ws_real, raw = resolve_workspace_entry(workspace, workspaces)
    state = normalize_workspace_entry(raw, ws_real)
    if paused is not None:
        mode = "paused" if paused else "active"
        state.update(paused=paused, workspace_mode=mode, effective_mode=mode)
    if toggle_autopilot:
        autopilot = not state["autopilot"]
    if autopilot is not None:
        state["autopilot"] = bool(autopilot)
    stored = {key: state[key] for key in ("schema_version", "paused", "updated_at")}
    # Pause changes and migrations keep an implicit Autopilot setting tied to the default.
    if autopilot is not None or (isinstance(raw, dict) and "autopilot" in raw):
        stored["autopilot"] = state["autopilot"]
    if paused is not None or autopilot is not None or (persist and raw is not None and workspaces.get(ws_real) != stored):
        state["updated_at"] = stored["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        workspaces[ws_real] = stored
        _save_state_unlocked(data)
    return state


def get_workspace_state(workspace: str, persist_migration: bool = True) -> Dict[str, Any]:
    if not workspace:
        state = normalize_workspace_entry(None, "")
        state.update(workspace_mode="unscoped", effective_mode="unscoped", governance_mode="unscoped")
        return state
    if not persist_migration:
        return _workspace_state_unlocked(workspace)
    with acquire_shared_locks():
        return _workspace_state_unlocked(workspace, persist=True)


def set_workspace_pause(workspace: str, paused: bool) -> Dict[str, Any]:
    if not workspace:
        return get_workspace_state("")
    with acquire_shared_locks():
        return _workspace_state_unlocked(workspace, paused=bool(paused))


def set_workspace_autopilot(workspace: str, autopilot: Optional[bool] = None) -> Dict[str, Any]:
    if not workspace:
        return get_workspace_state("")
    with acquire_shared_locks():
        return _workspace_state_unlocked(workspace, autopilot=autopilot, toggle_autopilot=autopilot is None)


def validate_commit_message(raw_msg: str, *, slice_id: str) -> Dict[str, str]:
    lines = [ln.rstrip("\r") for ln in raw_msg.splitlines() if not ln.lstrip().startswith("#")]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        raise SchemaError("EMPTY_COMMIT_MSG", "Commit message cannot be empty", 69)

    m_hdr = COMMIT_HEADER_RE.match(lines[0].strip())
    if not m_hdr:
        raise SchemaError(
            "BAD_COMMIT_HEADER",
            f"Header must match '<feat|fix|refactor|test|docs|chore>(<slice-id>): <summary>', got: {lines[0]!r}",
            69,
        )
    ctype = m_hdr.group("type")
    cscope = m_hdr.group("scope")
    if cscope != slice_id:
        raise SchemaError(
            "COMMIT_SCOPE_MISMATCH",
            f"Commit scope '{cscope}' does not match expected slice '{slice_id}'",
            69,
        )

    required = ("Intent", "Approach", "Verify")
    fields: Dict[str, str] = {}
    for line in lines[1:]:
        key, separator, value = line.partition(":")
        key = key.strip()
        if separator and key in required:
            fields[key] = value.strip()

    for key in required:
        if not fields.get(key):
            raise SchemaError(
                "MISSING_COMMIT_FIELD",
                f"Commit message missing required field '{key}: <value>'",
                69,
            )

    return {"type": ctype, "scope": cscope}


def _cmd_check_commit_msg(args: argparse.Namespace) -> int:
    path = Path(args.msg_file)
    raw = path.read_bytes().decode("utf-8", errors="surrogateescape")
    validate_commit_message(raw, slice_id=args.slice_id)
    stamped = stamp_round_trailers(raw, run_id=args.run_id, slice_id=args.slice_id, round_id=args.round_id)
    if stamped != raw:
        path.write_bytes(stamped.encode("utf-8", errors="surrogateescape"))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="BBX commit and staged-path guards")
    commands = parser.add_subparsers(dest="subcmd", required=True)

    staged = commands.add_parser("check-staged")
    staged.add_argument("--git-dir", required=True)
    staged.add_argument("--work-tree", required=True)
    staged.add_argument("--scope-json", required=True)

    message = commands.add_parser("check-commit-msg")
    message.add_argument("--msg-file", required=True)
    for key in ("run", "slice", "round"):
        message.add_argument(f"--{key}-id", required=True)

    args = parser.parse_args()
    try:
        sys.exit(_cmd_check_staged(args) if args.subcmd == "check-staged" else _cmd_check_commit_msg(args))
    except SchemaError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.exit(exc.exit_code)


if __name__ == "__main__":
    main()
