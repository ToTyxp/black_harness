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
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

PLUGIN_ROOT = str(Path(__file__).resolve().parents[1])
if PLUGIN_ROOT not in sys.path:
    sys.path.insert(0, PLUGIN_ROOT)

from guards.defaults import resolve_entry_autopilot, resolve_entry_paused
from guards.git_fence import HEX40_RE, SchemaError, _cmd_check_staged, _is_ancestor, stamp_round_trailers
from guards.policy import BBX_CONFIG_ROOT

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MODULE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
COMMIT_HEADER_RE = re.compile(
    r"^(?P<type>feat|fix|refactor|test|docs|chore)\((?P<scope>[A-Za-z0-9_.-]+)\):\s+(?P<summary>\S.*)$"
)
DEFAULT_WORKER_NAME = "BBX Sol"
DEFAULT_WORKER_EMAIL = "sol@bbx.local"
DEFAULT_ASTRA_NAME = "BBX Astra"
DEFAULT_ASTRA_EMAIL = "astra@bbx.local"
DEFAULT_CARBON_NAME = "BBX Carbon"
DEFAULT_CARBON_EMAIL = "carbon@bbx.local"

def get_config_dir() -> str:
    override = os.environ.get("CODEX_BLACKBOX_CONFIG_DIR", "").strip()
    if override:
        p = os.path.realpath(os.path.expanduser(override))
    else:
        p = os.path.realpath(os.path.expanduser(BBX_CONFIG_ROOT))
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


def workspace_root(workspace: str) -> str:
    """Identify the primary worktree for a checkout, or resolve a plain folder."""
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    if _repo_common_git(ws_real):
        records = _worktree_records(ws_real)
        if records:
            return records[0][0]
    return ws_real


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
    st_path = os.path.join(get_config_dir(), "workspace_state.json")
    if not os.path.isfile(st_path):
        return {"workspaces": {}}
    try:
        with open(st_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        if isinstance(loaded, dict) and isinstance(loaded.get("workspaces"), dict):
            return loaded
    except Exception:
        pass
    return {"workspaces": {}}


def _save_state_unlocked(data: Dict[str, Any]) -> None:
    st_path = os.path.join(get_config_dir(), "workspace_state.json")
    _atomic_write_json(st_path, data)


MAIN_REF = "refs/heads/main"


def _git_ref_oid(git_target: str, ref: str, is_bare: bool = False) -> str:
    git = ["git", f"--git-dir={git_target}"] if is_bare else ["git", "-C", git_target]
    result = subprocess.run([*git, "rev-parse", "--verify", ref], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else ""


def _workspace_state_unlocked(
    ws_real: str, *, paused: Optional[bool] = None, autopilot: Optional[bool] = None, persist: bool = False,
) -> Dict[str, Any]:
    data = _load_state_unlocked()
    raw = data["workspaces"].get(ws_real)
    state = normalize_workspace_entry(raw, ws_real)
    if paused is not None:
        mode = "paused" if paused else "active"
        state.update(paused=paused, workspace_mode=mode, effective_mode=mode)
    if autopilot is not None:
        state["autopilot"] = bool(autopilot)
    stored = state.copy()
    # Pause changes and migrations keep an implicit Autopilot setting tied to the default.
    if autopilot is None and (not isinstance(raw, dict) or "autopilot" not in raw):
        del stored["autopilot"]
    if paused is not None or autopilot is not None or (persist and raw is not None and raw != stored):
        state["updated_at"] = stored["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        data["workspaces"][ws_real] = stored
        _save_state_unlocked(data)
    return state


def get_workspace_state(workspace: str, persist_migration: bool = True) -> Dict[str, Any]:
    if not workspace:
        state = normalize_workspace_entry(None, "")
        state.update(workspace_mode="unscoped", effective_mode="unscoped", governance_mode="unscoped")
        return state
    ws_real = workspace_root(workspace)
    with acquire_shared_locks(ws_real):
        return _workspace_state_unlocked(ws_real, persist=persist_migration)


def set_workspace_pause(workspace: str, paused: bool) -> Dict[str, Any]:
    if not workspace:
        return get_workspace_state("")
    ws_real = workspace_root(workspace)
    with acquire_shared_locks(ws_real):
        return _workspace_state_unlocked(ws_real, paused=bool(paused))


def set_workspace_autopilot(workspace: str, autopilot: Optional[bool] = None) -> Dict[str, Any]:
    if not workspace:
        return get_workspace_state("")
    ws_real = workspace_root(workspace)
    with acquire_shared_locks(ws_real):
        current = _workspace_state_unlocked(ws_real, persist=False)
        target = (not current["autopilot"]) if autopilot is None else bool(autopilot)
        return _workspace_state_unlocked(ws_real, autopilot=target)


# ---------------------------------------------------------------------------
# All-Mode Git Commit Micro-Card & Agent Identity Validator
# ---------------------------------------------------------------------------

def allowed_agent_emails() -> set[str]:
    base = {DEFAULT_WORKER_EMAIL, DEFAULT_ASTRA_EMAIL, DEFAULT_CARBON_EMAIL}
    extra = os.environ.get("BBX_ALLOWED_AGENT_EMAILS", "").strip()
    for item in extra.split(","):
        if item.strip():
            base.add(item.strip().lower())
    for k in ("BBX_WORKER_GIT_EMAIL", "BBX_CARBON_GIT_EMAIL"):
        v = os.environ.get(k, "").strip()
        if v:
            base.add(v.lower())
    return base


def validate_commit_message(
    raw_msg: str,
    *,
    expected_module: str = "",
    expected_mode: str = "agile",
    v9: bool = False,
) -> Dict[str, str]:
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
            f"Header must match '<feat|fix|refactor|test|docs|chore>(<module-id>): <summary>', got: {lines[0]!r}",
            69,
        )
    ctype = m_hdr.group("type")
    cscope = m_hdr.group("scope")
    if expected_module and cscope != expected_module:
        raise SchemaError(
            "COMMIT_SCOPE_MISMATCH",
            f"Commit scope '{cscope}' does not match expected module '{expected_module}'",
            69,
        )

    kv: Dict[str, str] = {"BBX-Mode": "agile"}
    for ln in lines[1:]:
        s = ln.strip()
        if not s or ":" not in s:
            continue
        k, v = s.split(":", 1)
        key = k.strip()
        val = v.strip()
        if v9 and key not in ("Intent", "Approach", "Verify"):
            continue
        if key == "BBX-Mode" and val != "agile":
            raise SchemaError("BAD_BBX_MODE", f"Invalid BBX-Mode: {val!r}", 69)
        if key in (
            "Intent",
            "Approach",
            "Verify",
            "Review-Delta",
            "BBX-Mode",
            "BBX-Module",
            "BBX-Role",
            "Reviewed-By",
        ):
            kv[key] = val

    required = ("Intent", "Approach", "Verify")
    if not v9:
        required += ("BBX-Module", "BBX-Role")
    for req_k in required:
        if not kv.get(req_k):
            raise SchemaError(
                "MISSING_COMMIT_FIELD",
                f"Commit message missing required field '{req_k}: <value>'",
                69,
            )

    if v9:
        return {"type": ctype, "scope": cscope}
    if kv["BBX-Mode"] != expected_mode:
        raise SchemaError("MODE_MISMATCH", f"BBX-Mode '{kv['BBX-Mode']}' != expected '{expected_mode}'", 69)
    if expected_module and kv["BBX-Module"] != expected_module:
        raise SchemaError("MODULE_MISMATCH", f"BBX-Module '{kv['BBX-Module']}' != expected '{expected_module}'", 69)
    if kv["BBX-Role"] not in ("refactor-split", "worker", "review-fix", "contract"):
        raise SchemaError("BAD_BBX_ROLE", f"Invalid BBX-Role: {kv['BBX-Role']!r}", 69)
    if kv["BBX-Role"] == "review-fix" and not kv.get("Review-Delta"):
        raise SchemaError("MISSING_REVIEW_DELTA", "BBX-Role: review-fix requires non-empty 'Review-Delta:' line", 69)

    return {
        "type": ctype,
        "scope": cscope,
        "role": kv["BBX-Role"],
        "mode": kv["BBX-Mode"],
        "module": kv["BBX-Module"],
    }


def validate_commit_range_schema(
    repo_dir: str,
    commits: Sequence[str],
    *,
    expected_module: str = "",
    expected_mode: str = "agile",
    require_agent_author: bool = True,
) -> List[Dict[str, str]]:
    if not commits:
        return []
    raw_meta = subprocess.check_output(
        ["git", "-C", repo_dir, "log", "--no-walk=unsorted", "--stdin", "-z", "--format=%H%x00%an%x00%ae%x00%B"],
        input="".join(csha + "\n" for csha in commits), text=True,
    )
    fields = iter(raw_meta.removesuffix("\x00").split("\x00"))
    records = {sha: (name, email, body) for sha, name, email, body in zip(fields, fields, fields, fields, strict=True)}
    valid_emails = allowed_agent_emails()
    parsed_list: List[Dict[str, str]] = []
    for csha in commits:
        key = csha.lower()
        if len(key) < 40 and re.fullmatch(r"[0-9a-f]{4,39}", key):
            # Git accepts unambiguous abbreviated object IDs and emits their full IDs.
            key = next((sha for sha in records if sha.startswith(key)), key)
        aname, aemail, body = records[key]
        if require_agent_author:
            em_low = aemail.strip().lower()
            if not (em_low in valid_emails or em_low.endswith("@bbx.local")):
                raise SchemaError(
                    "PERSONAL_AUTHOR_FORBIDDEN",
                    f"Commit {csha[:10]} authored by non-agent identity '{aname} <{aemail}>'; dedicated BBX agent identity required",
                    69,
                )
        parsed = validate_commit_message(body, expected_module=expected_module, expected_mode=expected_mode)
        parsed["sha"] = csha
        parsed["author_email"] = aemail.strip()
        parsed_list.append(parsed)
    return parsed_list


def _cmd_check_commit_msg(args: argparse.Namespace) -> int:
    path = Path(args.msg_file)
    raw = path.read_bytes().decode("utf-8", errors="surrogateescape")
    ids = (args.run_id, args.slice_id, args.round_id)
    validate_commit_message(raw, expected_module=args.slice_id or args.module_id,
                            expected_mode=args.mode, v9=any(ids))
    if any(ids):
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
    message.add_argument("--module-id", default="")
    message.add_argument("--mode", default="agile")
    for key in ("run", "slice", "round"):
        message.add_argument(f"--{key}-id", default="")

    args = parser.parse_args()
    try:
        sys.exit(_cmd_check_staged(args) if args.subcmd == "check-staged" else _cmd_check_commit_msg(args))
    except SchemaError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.exit(exc.exit_code)


if __name__ == "__main__":
    main()
