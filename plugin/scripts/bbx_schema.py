#!/usr/bin/env python3
"""BBX V7.0 Unified Global Schema, Orthogonal Workspace State, and Security Audit Engine.

Single source of truth for:
1. Shared workspace pause state with one-way handoff from legacy bare repositories.
2. Tasks packet Schema v3 (backward-compatible with v2) & Deny-Overrides directory/glob scope matching
   (`Protected Contracts` strictly override `Allowed Scope`).
3. Per-commit single-parent chain & explicit `(parent_tree, child_tree)` full-status (`A/M/D/R/C/T`) audit.
4. Internal inter-agent `bbx.dispatch.v1` & `bbx.receipt.v1` strict schema + binding verification,
   and frozen `BASE_SHA:<path>` context pointer resolution.
5. All-mode Git commit 3-line micro-card (`Intent / Approach / Verify / [Review-Delta]`), `BBX-*` trailers,
   and dedicated Agent Git Author identity enforcement.
"""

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

from guards.git_fence import (
    HARD_PROTECTED_EXACT, HARD_PROTECTED_PREFIXES, HEX40_RE, LARGE_ASSET_SUFFIXES,
    MAX_STAGED_BLOB_BYTES, RESIDUAL_DEBT_RE, RESIDUAL_TODO_RE, SMELL_RE, SchemaError,
    _audit_object_contents, _audit_tip_entries, _cmd_check_staged, _diff_trees_all_entries,
    _diff_trees_all_entries_with_oid, _is_ancestor, _parse_first_parent_chain, _read_batch_blob,
    _symlink_target_error, _verify_safe_symlink_in_commit, audit_commit_chain, check_path_scope,
    fetch_step_tip, match_scope_pattern, normalize_rel_repo_path, validate_scope,
    verify_single_parent_chain, verify_step_ancestry,
)

UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MODULE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MAX_INTENT_CHARS = 500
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
        p = os.path.realpath(os.path.expanduser("~/.config/codex-blackbox"))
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


def advance_branch(repo_dir: str, ref: str, current: str, tip: str) -> None:
    """Fast-forward a branch and its checkout, or compare-and-swap an unchecked ref."""
    checkouts = [path for path, branch in _worktree_records(repo_dir) if branch == ref]
    if not checkouts:
        require_direct_branch(repo_dir, ref)
        subprocess.run(
            ["git", "-C", repo_dir, "update-ref", "--no-deref", ref, tip, current],
            check=True, capture_output=True,
        )
        return
    if len(checkouts) != 1:
        raise SchemaError("MULTIPLE_CHECKOUTS", f"{ref} has multiple worktree checkouts", 78)
    git = ["git", "-C", checkouts[0]]
    status = subprocess.check_output(
        [*git, "--no-optional-locks", "status", "--porcelain", "--untracked-files=no"]
    )
    require_direct_branch(repo_dir, ref)
    head = subprocess.run(
        [*git, "symbolic-ref", "--no-recurse", "-q", "HEAD"], check=True, capture_output=True, text=True,
    ).stdout.strip()
    if head != ref or _git_ref_oid(checkouts[0], "HEAD") != current or status:
        raise SchemaError("DIRTY_OR_MOVED_WORKTREE", f"Checkout of {ref} has tracked edits or changed HEAD", 78)
    subprocess.run(
        [*git, "merge", "--ff-only", "--quiet", "--no-autostash", "--no-overwrite-ignore", tip],
        check=True, capture_output=True,
    )


def normalize_workspace_entry(raw_entry: Optional[dict], ws_real: str) -> Dict[str, Any]:
    entry = raw_entry if isinstance(raw_entry, dict) else {}
    paused = entry.get("paused")
    if not isinstance(paused, bool):
        paused = entry.get("mode") == "paused"
    mode = "paused" if paused else "active"
    return {
        "schema_version": 3,
        "paused": paused,
        "workspace_mode": mode,
        "effective_mode": mode,
        "governance_mode": "agile",
        "updated_at": str(entry.get("updated_at") or ""),
        "legacy_bare_warning": str(entry.get("legacy_bare_warning") or ""),
    }


def effective_mode_label(norm_entry: Dict[str, Any]) -> str:
    return legacy_compat_mode_label(norm_entry)


def legacy_compat_mode_label(norm_entry: Dict[str, Any]) -> str:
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


@contextmanager
def quarantine_step_bundle(repo_real, step_git, expected_base, pinned, sandbox_exec):
    """Receive an incremental bundle while the caller holds the step repository lock."""
    with tempfile.TemporaryDirectory(prefix="bbx-quarantine-") as q_root:
        bundle_file = os.path.join(q_root, "export.bundle")
        clean_env = {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
            "HOME": q_root,
            "TMPDIR": q_root,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
        sb_prof = (
            '(version 1)(allow default)(deny network*)(deny file-write*)'
            f'(allow file-write* (subpath {json.dumps(os.path.realpath(q_root))}) (literal "/dev/null"))'
        )
        export_cmd = [
            "git",
            "-c", "core.hooksPath=/dev/null",
            "-c", "core.fsmonitor=false",
            "-c", "protocol.allow=never",
            f"--git-dir={step_git}",
            "bundle", "create", bundle_file, f"^{expected_base}", "refs/heads/step",
        ]
        if os.path.exists(sandbox_exec):
            export_cmd = [sandbox_exec, "-p", sb_prof, *export_cmd]
        result = subprocess.run(export_cmd, env=clean_env, capture_output=True)
        if result.returncode or not os.path.isfile(bundle_file):
            raise SchemaError("IMPORT_REJECT", "Failed to export an incremental bundle from step-repo.git", 70)

        q_bare = os.path.join(q_root, "receiver.git")

        def receive(*args):
            return subprocess.run(
                ["git", f"--git-dir={q_bare}", *args], env=clean_env, check=True, capture_output=True, text=True,
            ).stdout.strip()

        try:
            receive("init", "--bare", "--quiet", "--template=")
            receive("fetch", "--quiet", "--no-tags", repo_real, f"{expected_base}:refs/heads/base")
            receive("bundle", "verify", "--quiet", bundle_file)
            receive("fetch", "--quiet", "--no-tags", bundle_file, "refs/heads/step:refs/heads/imported")
            receive("fsck", "--strict", "--no-dangling")
            if receive("rev-parse", "--verify", "refs/heads/imported^{commit}") != pinned:
                raise SchemaError("IMPORT_REJECT", "Bundle tip differs from the locked step tip", 70)
        except subprocess.CalledProcessError as exc:
            raise SchemaError("IMPORT_REJECT", "Quarantine could not verify the incremental bundle", 70) from exc

        if not _is_ancestor(q_bare, expected_base, pinned):
            raise SchemaError("IMPORT_REJECT", f"Imported tip {pinned} does not descend from {expected_base}", 71)
        yield q_bare, clean_env


def _handoff_legacy_bare(repo: str, bare_repo: str) -> str:
    bare_repo = os.path.realpath(os.path.expanduser(bare_repo))
    try:
        os.stat(bare_repo)
    except (FileNotFoundError, NotADirectoryError):
        return ""
    except OSError:
        return "Legacy bare repository could not be inspected safely."
    bare_tip = _git_ref_oid(bare_repo, MAIN_REF, is_bare=True)
    local_tip = _git_ref_oid(repo, MAIN_REF)
    if not bare_tip or not local_tip:
        return "Legacy bare handoff requires readable main refs in both repositories."
    if bare_tip == local_tip or _is_ancestor(repo, bare_tip, local_tip):
        return ""

    try:
        subprocess.run(
            ["git", "-C", repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules",
             "--no-write-fetch-head", "--", bare_repo, bare_tip],
            check=True, capture_output=True,
        )
        if not _is_ancestor(repo, local_tip, bare_tip):
            return "Legacy bare main and local main have diverged."
        advance_branch(repo, MAIN_REF, local_tip, bare_tip)
    except SchemaError as exc:
        return f"Legacy bare main cannot fast-forward: {exc.message}."
    except (subprocess.CalledProcessError, OSError):
        return "Legacy bare main could not be fetched or fast-forwarded safely."
    return ""


def _workspace_state_unlocked(
    ws_real: str, *, persist_migration: bool, paused: Optional[bool] = None, bare_repo: str = "",
) -> Dict[str, Any]:
    data = _load_state_unlocked()
    raw = data["workspaces"].get(ws_real)
    state = normalize_workspace_entry(raw, ws_real)
    if not persist_migration:
        return state

    legacy_bare = (raw or {}).get("bare_repo") if isinstance(raw, dict) else ""
    legacy_bare = str(legacy_bare or bare_repo)
    state["legacy_bare_warning"] = _handoff_legacy_bare(ws_real, legacy_bare) if legacy_bare else ""
    if paused is not None:
        state.update(paused=paused, workspace_mode="paused" if paused else "active")
        state["effective_mode"] = state["workspace_mode"]
    stored = dict(state)
    if legacy_bare and state["legacy_bare_warning"]:
        stored["bare_repo"] = legacy_bare
    if (raw is not None or paused is not None or legacy_bare) and (raw != stored or paused is not None):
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
        return _workspace_state_unlocked(ws_real, persist_migration=persist_migration)


def set_workspace_pause(workspace: str, paused: bool) -> Dict[str, Any]:
    if not workspace:
        return get_workspace_state("")
    ws_real = workspace_root(workspace)
    with acquire_shared_locks(ws_real):
        return _workspace_state_unlocked(ws_real, persist_migration=True, paused=bool(paused))


def sync_and_switch_governance_mode(
    workspace: str, target_mode: str, bare_repo: str = "",
) -> Dict[str, Any]:
    if target_mode != "agile":
        raise SchemaError("INVALID_MODE", f"governance_mode must be 'agile', got {target_mode!r}", 64)
    ws_real = workspace_root(workspace)
    if not os.path.isdir(ws_real):
        raise SchemaError("NO_WORKSPACE", f"Workspace directory does not exist: {ws_real}", 64)
    with acquire_shared_locks(ws_real):
        return _workspace_state_unlocked(ws_real, persist_migration=True, bare_repo=bare_repo)


# ---------------------------------------------------------------------------
# Tasks Packet Schema v3 (backward-compatible with v2) & Deny-Overrides Scope
# ---------------------------------------------------------------------------

def _extract_md_meta(raw: str, labels: Sequence[str]) -> str:
    for label in labels:
        m = re.search(
            rf"^-\s+\*\*{re.escape(label)}\*\*:\s*`?([^`\n]+?)`?\s*(?:<!--.*-->)?$",
            raw,
            re.M,
        )
        if m:
            val = m.group(1).strip()
            if val and not (val.startswith("<") and val.endswith(">")):
                return val
    return ""


def _extract_md_list_section(raw: str, headings: Sequence[str]) -> List[str]:
    items: List[str] = []
    lines = raw.splitlines()
    in_sec = False
    heading_set = {h.lower() for h in headings}
    for ln in lines:
        stripped = ln.strip()
        if stripped.startswith("### ") or stripped.startswith("## "):
            title = re.sub(r"^#+\s*", "", stripped).split("（")[0].split("(")[0].strip().lower()
            in_sec = title in heading_set
            continue
        if in_sec and stripped.startswith("- "):
            item = stripped[2:].strip().strip("`").strip()
            if item and not item.startswith("<"):
                items.append(item)
    return items


def _extract_fenced_cmd(raw: str, patterns: Sequence[str]) -> str:
    fence = "```"
    for pat in patterns:
        m = re.search(rf"{pat}.*?{fence}(?:bash|sh)?\n(.*?){fence}", raw, re.M | re.S)
        if m:
            block = m.group(1).strip()
            non_comment = [
                ln.strip() for ln in block.splitlines() if ln.strip() and not ln.strip().startswith("#")
            ]
            if non_comment and not non_comment[0].startswith("<"):
                return block
    return ""


def parse_tasks_packet(raw: str) -> Dict[str, Any]:
    schema_ver_raw = _extract_md_meta(raw, ("Schema-Version", "Schema Version"))
    schema_version = int(schema_ver_raw) if schema_ver_raw.isdigit() else 2

    mod_id = _extract_md_meta(raw, ("Module-ID", "Module ID"))
    baseline_sha = _extract_md_meta(raw, ("Baseline-SHA", "Approved Baseline (B0)"))
    squad_or_tier = _extract_md_meta(raw, ("Squad", "Worker Tier")).lower()
    if squad_or_tier in ("carbon+sol", "sol"):
        worker_tier = "sol"
    elif squad_or_tier in ("carbon+astra", "astra"):
        worker_tier = "astra"
    else:
        worker_tier = squad_or_tier

    review_policy = _extract_md_meta(raw, ("Review-Policy", "Review Policy"))
    req_mods_raw = _extract_md_meta(raw, ("Required-Modules", "Required Modules"))
    req_modules = [
        x.strip().strip("`")
        for x in req_mods_raw.split(",")
        if x.strip() and not x.strip().startswith("<")
    ]

    allowed_scope = _extract_md_list_section(raw, ("Allowed Scope", "Allowed Files"))
    protected_contracts = _extract_md_list_section(raw, ("Protected Contracts", "Protected Files"))

    mod_gate_cmd = _extract_fenced_cmd(
        raw,
        (r"^##+\s*(?:3\.\s*)?模块自检命令", r"Module Verification Gate"),
    )
    full_gate_cmd = _extract_fenced_cmd(
        raw,
        (r"^##+\s*(?:4\.\s*)?完整候选门禁命令", r"Full Candidate Gate"),
    )

    return {
        "schema_version": schema_version,
        "module_id": mod_id,
        "mode": "agile",
        "baseline_sha": baseline_sha,
        "worker_tier": worker_tier,
        "review_policy": review_policy,
        "required_modules": req_modules,
        "allowed_scope": allowed_scope,
        "protected_contracts": protected_contracts,
        "mod_gate_cmd": mod_gate_cmd,
        "full_gate_cmd": full_gate_cmd,
    }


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

    for req_k in ("Intent", "Approach", "Verify", "BBX-Module", "BBX-Role"):
        if not kv.get(req_k):
            raise SchemaError(
                "MISSING_COMMIT_FIELD",
                f"Commit message missing required V7 micro-card/trailer field '{req_k}: <value>'",
                69,
            )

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


# ---------------------------------------------------------------------------
# Inter-Agent Dispatch & Receipt Envelope Validators + Frozen Context Refs
# ---------------------------------------------------------------------------

def validate_and_resolve_context_refs(repo_dir: str, base_sha: str, context_refs: Sequence[str]) -> List[Dict[str, str]]:
    """Resolve context_refs strictly from frozen git tree BASE_SHA:<path> (zero live worktree TOCTOU!)."""
    resolved: List[Dict[str, str]] = []
    for ref in context_refs:
        norm = normalize_rel_repo_path(ref)
        if norm in HARD_PROTECTED_EXACT or any(norm.startswith(p) for p in HARD_PROTECTED_PREFIXES):
            raise SchemaError("FORBIDDEN_CONTEXT_REF", f"context_ref cannot target protected dir: {norm}", 68)
        # Check mode in BASE_SHA tree (must be regular file 100644/100755, NOT symlink 120000!)
        ls_out = subprocess.check_output(
            ["git", "-C", repo_dir, "ls-tree", base_sha, "--", norm], text=True
        ).strip()
        if not ls_out:
            raise SchemaError("MISSING_CONTEXT_REF", f"context_ref '{norm}' does not exist in frozen base {base_sha[:10]}", 68)
        mode = ls_out.split()[0]
        if mode not in ("100644", "100755"):
            raise SchemaError("SYMLINK_CONTEXT_REF", f"context_ref '{norm}' has non-regular git mode {mode} in {base_sha[:10]}", 68)
        blob_sha = ls_out.split()[2]
        resolved.append({"path": norm, "blob_sha": blob_sha})
    return resolved


def validate_dispatch_envelope(
    payload: Any,
    *,
    repo_dir: str = "",
    expected_session_id: Optional[str] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise SchemaError("BAD_DISPATCH", "Dispatch payload must be a JSON object", 64)
    req_keys = {
        "schema",
        "dispatch_id",
        "task_id",
        "codex_session_id",
        "kind",
        "module_id",
        "base_sha",
        "expected_head_sha",
        "scope",
        "context_refs",
        "acceptance_checks",
        "findings",
    }
    optional_keys = {"mode", "objective", "intent", "verify_cmd", "disambiguation", "tradeoff_bias"}
    extra = payload.keys() - req_keys - optional_keys
    missing = req_keys - payload.keys()
    if missing or extra:
        raise SchemaError("BAD_DISPATCH_KEYS", f"Dispatch keys mismatch: missing={sorted(missing)} extra={sorted(extra)}", 64)
    if payload["schema"] != "bbx.dispatch.v1":
        raise SchemaError("BAD_DISPATCH_SCHEMA", f"Unsupported dispatch schema: {payload['schema']!r}", 64)
    if not UUID_RE.match(str(payload["dispatch_id"])):
        raise SchemaError("BAD_DISPATCH_ID", "dispatch_id must be a canonical UUID", 64)
    if not isinstance(payload["task_id"], str) or not payload["task_id"].strip():
        raise SchemaError("BAD_TASK_ID", "task_id must be a non-empty string", 64)
    if payload.get("mode", "agile") != "agile":
        raise SchemaError("BAD_DISPATCH_MODE", f"Invalid mode: {payload['mode']!r}", 64)
    kind = payload["kind"]
    if kind not in ("initial", "continuation", "review_delta"):
        raise SchemaError("BAD_DISPATCH_KIND", f"Invalid kind: {payload['kind']!r}", 64)
    if not MODULE_ID_RE.match(str(payload["module_id"])):
        raise SchemaError("BAD_MODULE_ID", f"Invalid module_id: {payload['module_id']!r}", 64)
    if not HEX40_RE.match(str(payload["base_sha"])) or not HEX40_RE.match(str(payload["expected_head_sha"])):
        raise SchemaError("BAD_DISPATCH_SHA", "base_sha and expected_head_sha must be 40-char hex SHAs", 64)

    csid = payload["codex_session_id"]
    if kind == "initial":
        if csid is not None:
            raise SchemaError("BAD_INITIAL_SESSION", "initial dispatch must have codex_session_id=null", 64)
    else:
        if not isinstance(csid, str) or not UUID_RE.fullmatch(csid):
            raise SchemaError("BAD_RESUME_SESSION", f"{kind} dispatch requires valid UUID codex_session_id", 64)
        if expected_session_id and csid.lower() != expected_session_id.lower():
            raise SchemaError(
                "SESSION_MISMATCH",
                f"Dispatch codex_session_id ({csid}) does not match bound clone session ({expected_session_id})",
                64,
            )

    scope = payload["scope"]
    validate_scope(scope)

    if "objective" in payload:
        objective = payload["objective"]
        if not isinstance(objective, str) or not objective.strip():
            raise SchemaError("BAD_OBJECTIVE", "objective must be a non-empty string", 64)
    elif "intent" in payload:
        objective = payload["intent"]
    else:
        raise SchemaError("BAD_DISPATCH_KEYS", "Dispatch requires intent or objective", 64)

    if "intent" in payload:
        intent = payload["intent"]
        if not isinstance(intent, str) or not intent.strip() or len(intent) > MAX_INTENT_CHARS:
            raise SchemaError(
                "BAD_INTENT", f"intent must be a non-empty string of at most {MAX_INTENT_CHARS} characters", 64
            )
    else:
        intent = objective.lstrip()[:MAX_INTENT_CHARS]
    if "verify_cmd" in payload and not isinstance(payload["verify_cmd"], str):
        raise SchemaError("BAD_VERIFY_CMD", "verify_cmd must be a string", 64)
    for key, max_chars in (("disambiguation", 500), ("tradeoff_bias", 200)):
        value = payload.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > max_chars):
            raise SchemaError(
                "BAD_DISPATCH_HINT", f"{key} must be null or a string of at most {max_chars} characters", 64
            )
    if not isinstance(payload["context_refs"], list) or not all(isinstance(x, str) for x in payload["context_refs"]):
        raise SchemaError("BAD_CONTEXT_REFS", "context_refs must be an array of paths", 64)

    seen_check_ids: set[str] = set()
    if not isinstance(payload["acceptance_checks"], list):
        raise SchemaError("BAD_CHECKS", "acceptance_checks must be an array", 64)
    for chk in payload["acceptance_checks"]:
        if not isinstance(chk, dict) or set(chk.keys()) != {"id", "criterion", "expected"}:
            raise SchemaError("BAD_CHECKS", f"Invalid acceptance_check item: {chk!r}", 64)
        cid = str(chk["id"]).strip()
        if not cid or cid in seen_check_ids:
            raise SchemaError("DUPLICATE_CHECK_ID", f"Empty or duplicate acceptance_check id: {cid!r}", 64)
        seen_check_ids.add(cid)

    if not isinstance(payload["findings"], list):
        raise SchemaError("BAD_FINDINGS", "findings must be an array", 64)
    if kind == "review_delta" and not payload["findings"]:
        raise SchemaError("EMPTY_DELTA_FINDINGS", "review_delta dispatch must specify at least 1 finding", 64)
    for fd_item in payload["findings"]:
        if not isinstance(fd_item, dict) or set(fd_item.keys()) != {"id", "file", "expected", "actual"}:
            raise SchemaError("BAD_FINDINGS", f"Invalid finding item: {fd_item!r}", 64)

    if repo_dir:
        validate_and_resolve_context_refs(repo_dir, payload["base_sha"], payload["context_refs"])

    return {**payload, "mode": "agile", "intent": intent, "objective": objective}


def _validate_receipt_checks(checks: list, acceptance_checks: list) -> None:
    req_ids = [str(c["id"]) for c in acceptance_checks]
    got_ids = [c.get("id") if isinstance(c, dict) else None for c in checks]
    if (
        any(not isinstance(cid, str) or not cid.strip() for cid in got_ids)
        or len(got_ids) != len(set(got_ids))
        or not set(req_ids).issubset(got_ids)
    ):
        raise SchemaError(
            "ACCEPTANCE_ID_MISMATCH",
            f"Receipt check IDs {got_ids} must be non-empty unique strings and include {req_ids}",
            72,
        )
    if not all(bool(c.get("passed")) for c in checks):
        raise SchemaError("ACCEPTANCE_CHECK_FAILED", "Completed receipt contains failed acceptance check", 72)


def _validate_receipt_text(payload: dict) -> dict:
    diff_summary = payload.get("diff_summary", "")
    if not isinstance(diff_summary, str) or len(diff_summary) > 800:
        raise SchemaError("BAD_DIFF_SUMMARY", "diff_summary must be a string of at most 800 characters", 70)

    completed = payload["state"] == "completed"
    evidence = payload.get("evidence", "" if completed else str(payload["reason_code"])[:200])
    limit = 80 if completed else 200
    if not isinstance(evidence, str) or len(evidence) > limit or (not completed and not evidence.strip()):
        length_rule = "at most 80 characters" if completed else "1 to 200 characters and non-blank"
        raise SchemaError("BAD_EVIDENCE", f"evidence must be a string of {length_rule}", 70)
    if "Traceback (most recent call last):" in evidence:
        raise SchemaError("BAD_EVIDENCE", "evidence must omit raw Python tracebacks", 70)

    risks = payload.get("risks", [])
    if not isinstance(risks, list) or not all(isinstance(item, str) for item in risks):
        raise SchemaError("BAD_RECEIPT_ARRAYS", "risks must be an array of strings", 70)
    assumptions = payload["assumptions"] if "assumptions" in payload else [
        item.strip()[:60] for item in risks if item.strip()
    ]
    if not isinstance(assumptions, list) or not all(
        isinstance(item, str) and item.strip() and len(item) <= 60 for item in assumptions
    ):
        raise SchemaError("BAD_ASSUMPTIONS", "assumptions must be a list of non-blank strings of at most 60 characters", 70)
    return {"evidence": evidence, "assumptions": assumptions}


def is_zero_delta_continuation(dispatch: Dict[str, Any], receipt: Any, pinned: str) -> bool:
    """Match a completed receipt to the pinned head of a previously advanced continuation."""
    return (
        dispatch.get("kind") == "continuation"
        and bool(pinned)
        and pinned == dispatch.get("expected_head_sha")
        and pinned != dispatch.get("base_sha")
        and isinstance(receipt, dict)
        and receipt.get("state") == "completed"
        and receipt.get("commits") == []
        and receipt.get("head_sha") == pinned
    )


def validate_receipt_envelope(
    payload: Any,
    *,
    expected_dispatch: Optional[Dict[str, Any]] = None,
    pinned_tip_oid: str = "",
    actual_new_commits: Optional[Sequence[str]] = None,
) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise SchemaError("BAD_RECEIPT", "Receipt must be a JSON object", 70)
    req_keys = {
        "schema",
        "dispatch_id",
        "module_id",
        "base_sha",
        "head_sha",
        "state",
        "reason_code",
        "commits",
        "regression_tests",
        "verification",
        "evidence",
        "assumptions",
    }
    legacy_keys = {"diff_summary", "risks"}
    missing = req_keys - payload.keys()
    if "risks" in payload:
        missing.difference_update(("evidence", "assumptions"))
    extra = payload.keys() - req_keys - legacy_keys
    if missing or extra:
        raise SchemaError(
            "BAD_RECEIPT_KEYS",
            f"Receipt keys mismatch: missing={sorted(missing)} extra={sorted(extra)}",
            70,
        )
    if payload["schema"] != "bbx.receipt.v1":
        raise SchemaError("BAD_RECEIPT_SCHEMA", f"Unsupported receipt schema: {payload['schema']!r}", 70)
    if payload["state"] not in ("completed", "input-required", "rejected", "failed"):
        raise SchemaError("BAD_RECEIPT_STATE", f"Invalid state: {payload['state']!r}", 70)
    if payload["reason_code"] not in (
        "NONE",
        "BLOCKED_ON_DEPENDENCY",
        "SCOPE_CONFLICT",
        "VERIFICATION_FAILED",
        "INTERNAL_ERROR",
    ):
        raise SchemaError("BAD_REASON_CODE", f"Invalid reason_code: {payload['reason_code']!r}", 70)

    receipt_text = _validate_receipt_text(payload)

    ver = payload["verification"]
    if not isinstance(ver, dict) or set(ver.keys()) != {"executed", "command", "exit_code", "checks"}:
        raise SchemaError("BAD_RECEIPT_VERIFICATION", "Invalid verification block in receipt", 70)
    if not isinstance(ver["executed"], bool) or not isinstance(ver["exit_code"], int) or not isinstance(ver["checks"], list):
        raise SchemaError("BAD_RECEIPT_VERIFICATION", "Invalid types in receipt.verification", 70)

    if not isinstance(payload["commits"], list) or not isinstance(payload["regression_tests"], list):
        raise SchemaError("BAD_RECEIPT_ARRAYS", "commits and regression_tests must be arrays", 70)

    for rt in payload["regression_tests"]:
        if not isinstance(rt, dict) or set(rt.keys()) != {"test_file", "caught_failure"}:
            raise SchemaError("BAD_REGRESSION_ENTRY", f"Invalid regression_tests entry: {rt!r}", 70)
        norm_tf = normalize_rel_repo_path(str(rt["test_file"]))
        if norm_tf.startswith(".task-tmp/") or not str(rt["caught_failure"]).strip():
            raise SchemaError("BAD_REGRESSION_ENTRY", f"Regression test must be outside .task-tmp and describe caught failure: {rt!r}", 70)

    if expected_dispatch is not None:
        for k in ("dispatch_id", "module_id", "base_sha"):
            if str(payload[k]) != str(expected_dispatch[k]):
                raise SchemaError(
                    "RECEIPT_BINDING_MISMATCH",
                    f"Receipt {k}={payload[k]!r} != expected {expected_dispatch[k]!r}",
                    71,
                )

    if payload["state"] == "completed":
        _validate_receipt_checks(ver["checks"], (expected_dispatch or {}).get("acceptance_checks") or [])
        if not HEX40_RE.match(str(payload["head_sha"])):
            raise SchemaError("BAD_HEAD_SHA", f"Completed receipt requires 40-char head_sha, got {payload['head_sha']!r}", 71)
        if pinned_tip_oid and payload["head_sha"] != pinned_tip_oid:
            raise SchemaError(
                "HEAD_OID_MISMATCH",
                f"Receipt head_sha ({payload['head_sha']}) != quarantined imported tip OID ({pinned_tip_oid})",
                71,
            )
        if actual_new_commits is not None:
            if not actual_new_commits and expected_dispatch is not None and not is_zero_delta_continuation(
                expected_dispatch, payload, pinned_tip_oid,
            ):
                raise SchemaError("EMPTY_STEP_DELTA", "Empty completed receipt requires an advanced continuation head", 66)
            rec_shas = [str(c.get("sha")) for c in payload["commits"] if isinstance(c, dict)]
            if rec_shas != list(actual_new_commits):
                raise SchemaError(
                    "COMMIT_SEQUENCE_MISMATCH",
                    f"Receipt commits {rec_shas} != actual single-parent chain from expected_head_sha {list(actual_new_commits)}",
                    71,
                )

    return {**{key: value for key, value in payload.items() if key not in legacy_keys}, **receipt_text}


# ---------------------------------------------------------------------------
# CLI Entrypoint for Git Hooks & Runtime Shell Scripts
# ---------------------------------------------------------------------------

def _cmd_check_commit_msg(args: argparse.Namespace) -> int:
    with open(args.msg_file, encoding="utf-8", errors="replace") as msg_file:
        raw = msg_file.read()
    validate_commit_message(raw, expected_module=args.module_id, expected_mode=args.mode)
    return 0


def _cmd_audit_chain(args: argparse.Namespace) -> int:
    allow_root_files = False
    if args.tasks_file_in_base:
        raw_tasks = subprocess.check_output(
            ["git", "-C", args.repo, "show", f"{args.tasks_ref}:{args.tasks_file_in_base}"],
            text=True,
        )
        pkt = parse_tasks_packet(raw_tasks)
        allowed = pkt["allowed_scope"]
        protected = pkt["protected_contracts"]
    else:
        spec = json.load(open(args.scope_json, encoding="utf-8"))
        allowed = spec["allowed"]
        protected = spec["protected"]
        allow_root_files = spec.get("allow_root_files") is True

    res = audit_commit_chain(
        args.repo,
        args.base_sha,
        args.tip_sha,
        allowed,
        protected,
        fail_on_smells=args.fail_on_smells,
        allow_root_files=allow_root_files,
    )
    if not res["ok"]:
        for v in res["violations"]:
            sys.stderr.write(f"❌ {v}\n")
        return 1
    if args.require_v7_commits:
        validate_commit_range_schema(
            args.repo,
            res["commits"],
            expected_module=args.module_id,
            expected_mode=args.mode,
            require_agent_author=True,
        )
    print(json.dumps(res, ensure_ascii=False))
    return 0


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="BBX V7 Unified Schema & Security Validator")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p_stg = sub.add_parser("check-staged")
    p_stg.add_argument("--git-dir", required=True)
    p_stg.add_argument("--work-tree", required=True)
    p_stg.add_argument("--scope-json", required=True)

    p_msg = sub.add_parser("check-commit-msg")
    p_msg.add_argument("--msg-file", required=True)
    p_msg.add_argument("--module-id", default="")
    p_msg.add_argument("--mode", default="agile")

    p_aud = sub.add_parser("audit-chain")
    p_aud.add_argument("--repo", required=True)
    p_aud.add_argument("--base-sha", required=True)
    p_aud.add_argument("--tip-sha", required=True)
    p_aud.add_argument("--tasks-ref", default="")
    p_aud.add_argument("--tasks-file-in-base", default="")
    p_aud.add_argument("--scope-json", default="")
    p_aud.add_argument("--fail-on-smells", action="store_true")
    p_aud.add_argument("--require-v7-commits", action="store_true")
    p_aud.add_argument("--module-id", default="")
    p_aud.add_argument("--mode", default="agile")

    p_dsp = sub.add_parser("validate-dispatch")
    p_dsp.add_argument("--file", required=True)
    p_dsp.add_argument("--repo", default="")
    p_dsp.add_argument("--expected-session-id", default="")

    p_rcp = sub.add_parser("validate-receipt")
    p_rcp.add_argument("--file", required=True)
    p_rcp.add_argument("--dispatch-file", default="")
    p_rcp.add_argument("--pinned-tip-oid", default="")
    p_rcp.add_argument("--commits-json", default="")

    p_tsk = sub.add_parser("parse-tasks")
    p_tsk.add_argument("--repo", required=True)
    p_tsk.add_argument("--ref", required=True)
    p_tsk.add_argument("--path", required=True)
    return ap


def _parse_commit_msg_fast(argv: Sequence[str]) -> Optional[argparse.Namespace]:
    options = {"--msg-file": "msg_file", "--module-id": "module_id", "--mode": "mode"}
    args = argparse.Namespace(subcmd="check-commit-msg", module_id="", mode="agile")
    tokens = iter(argv)
    for token in tokens:
        option, separator, value = token.partition("=")
        if option not in options:
            return None
        if not separator:
            value = next(tokens, None)
            if value is None or value.startswith("-"):
                return None
        setattr(args, options[option], value)
    return args if hasattr(args, "msg_file") else None


def main() -> None:
    args = _parse_commit_msg_fast(sys.argv[2:]) if sys.argv[1:2] == ["check-commit-msg"] else None
    if args is None:
        args = _build_parser().parse_args()
    try:
        if args.subcmd == "check-staged":
            sys.exit(_cmd_check_staged(args))
        elif args.subcmd == "check-commit-msg":
            sys.exit(_cmd_check_commit_msg(args))
        elif args.subcmd == "audit-chain":
            sys.exit(_cmd_audit_chain(args))
        elif args.subcmd == "validate-dispatch":
            payload = json.load(open(args.file, encoding="utf-8"))
            out = validate_dispatch_envelope(
                payload,
                repo_dir=args.repo,
                expected_session_id=args.expected_session_id or None,
            )
            print(json.dumps(out, ensure_ascii=False))
        elif args.subcmd == "validate-receipt":
            payload = json.load(open(args.file, encoding="utf-8"))
            disp = json.load(open(args.dispatch_file, encoding="utf-8")) if args.dispatch_file else None
            c_list = json.loads(args.commits_json) if args.commits_json else None
            out = validate_receipt_envelope(
                payload,
                expected_dispatch=disp,
                pinned_tip_oid=args.pinned_tip_oid,
                actual_new_commits=c_list,
            )
            print(json.dumps(out, ensure_ascii=False))
        elif args.subcmd == "parse-tasks":
            raw = subprocess.check_output(["git", "-C", args.repo, "show", f"{args.ref}:{args.path}"], text=True)
            print(json.dumps(parse_tasks_packet(raw), ensure_ascii=False))
    except SchemaError as exc:
        sys.stderr.write(f"{exc.code}: {exc.message}\n")
        sys.exit(exc.exit_code)


if __name__ == "__main__":
    main()
