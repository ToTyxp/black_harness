#!/usr/bin/env python3
"""BBX V7.0 Unified Global Schema, Orthogonal Workspace State, and Security Audit Engine.

Single source of truth for:
1. Orthogonal workspace state (`governance_mode`: agile|strict, `paused`: bool, `mode_epoch`: int)
   with zero-downgrade migration for legacy V6 workspaces and bidirectional trunk tip handoff.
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
import fnmatch
import json
import os
import posixpath
import re
import subprocess
import sys
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

HEX40_RE = re.compile(r"^[0-9a-f]{40}$")
UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MODULE_ID_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
MAX_INTENT_CHARS = 500
COMMIT_HEADER_RE = re.compile(
    r"^(?P<type>feat|fix|refactor|test|docs|chore)\((?P<scope>[A-Za-z0-9_.-]+)\):\s+(?P<summary>\S.*)$"
)
SMELL_RE = re.compile(
    r"(/Users/|/home/|localhost:[0-9]+|127\.0\.0\.1:[0-9]+|_old\b|_v2\b|Deprecated|debugger)"
)

DEFAULT_WORKER_NAME = "BBX Sol"
DEFAULT_WORKER_EMAIL = "sol@bbx.local"
DEFAULT_ASTRA_NAME = "BBX Astra"
DEFAULT_ASTRA_EMAIL = "astra@bbx.local"
DEFAULT_CARBON_NAME = "BBX Carbon"
DEFAULT_CARBON_EMAIL = "carbon@bbx.local"

HARD_PROTECTED_PREFIXES = (".git/", ".agents/", ".task-tmp/")
HARD_PROTECTED_EXACT = {".git", ".agents", ".task-tmp"}


class SchemaError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = 65) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


# Match the literal markers without embedding them in the audited source.
RESIDUAL_TODO_RE = re.compile(r"TODO\(codex\)")
RESIDUAL_DEBT_RE = re.compile(r"@coupling\-debt")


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
    tmp_p = f"{path}.tmp.{os.getpid()}"
    data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd = os.open(tmp_p, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_p, path)


def _repo_common_git(repo_real: str) -> Optional[str]:
    try:
        out = subprocess.check_output(
            ["git", "-C", repo_real, "rev-parse", "--git-common-dir"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return os.path.realpath(os.path.join(repo_real, out))
    except Exception:
        return None


def has_legacy_strict_footprint(ws_real: str) -> bool:
    """Detect existing V6/strict contract repositories so unmarked legacy repos NEVER silently downgrade."""
    if not ws_real or not os.path.isdir(ws_real):
        return False
    common_git = _repo_common_git(ws_real)
    if common_git:
        gr_root = os.path.join(common_git, "gate-receipts")
        for strict_sub in ("candidates", "policy", "escalations"):
            sub_p = os.path.join(gr_root, strict_sub)
            if os.path.isdir(sub_p) and os.listdir(sub_p):
                return True
        rev_p = os.path.join(gr_root, "reviews")
        if os.path.isdir(rev_p):
            for fn in os.listdir(rev_p):
                if fn.endswith(".json"):
                    try:
                        with open(os.path.join(rev_p, fn), encoding="utf-8") as rf:
                            if json.load(rf).get("mode") != "agile":
                                return True
                    except Exception:
                        return True
    openspec_dir = os.path.join(ws_real, "openspec")
    if os.path.isfile(os.path.join(openspec_dir, "atlas.md")):
        return True
    changes_dir = os.path.join(openspec_dir, "changes")
    if os.path.isdir(changes_dir):
        try:
            for name in os.listdir(changes_dir):
                if name not in ("TEMPLATE", ".DS_Store") and not name.startswith("."):
                    return True
        except OSError:
            return True
    return False


def normalize_workspace_entry(raw_entry: Optional[dict], ws_real: str) -> Dict[str, Any]:
    """Normalize v1/v2 workspace state entry without downgrading legacy active/paused/contract workspaces."""
    entry = dict(raw_entry) if isinstance(raw_entry, dict) else {}
    gov = entry.get("governance_mode")
    paused_val = entry.get("paused")

    if gov in ("agile", "strict") and isinstance(paused_val, bool):
        epoch = int(entry.get("mode_epoch", 1))
        return {
            "schema_version": 2,
            "governance_mode": gov,
            "paused": paused_val,
            "mode_epoch": max(1, epoch),
            "bare_repo": str(entry.get("bare_repo") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
            "migrated": False,
        }

    legacy_mode = entry.get("mode")
    if legacy_mode == "paused":
        return {
            "schema_version": 2,
            "governance_mode": "strict",
            "paused": True,
            "mode_epoch": max(1, int(entry.get("mode_epoch", 1))),
            "bare_repo": str(entry.get("bare_repo") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
            "migrated": True,
        }
    if legacy_mode == "active":
        return {
            "schema_version": 2,
            "governance_mode": "strict",
            "paused": False,
            "mode_epoch": max(1, int(entry.get("mode_epoch", 1))),
            "bare_repo": str(entry.get("bare_repo") or ""),
            "updated_at": str(entry.get("updated_at") or ""),
            "migrated": True,
        }

    # Unregistered workspace: preserve strict if contract footprint exists; otherwise default brand-new repo to agile!
    inferred_gov = "strict" if has_legacy_strict_footprint(ws_real) else "agile"
    return {
        "schema_version": 2,
        "governance_mode": inferred_gov,
        "paused": False,
        "mode_epoch": 1,
        "bare_repo": "",
        "updated_at": "",
        "migrated": False,
    }


def effective_mode_label(norm_entry: Dict[str, Any]) -> str:
    if norm_entry.get("paused"):
        return "paused"
    return str(norm_entry.get("governance_mode") or "agile")


def legacy_compat_mode_label(norm_entry: Dict[str, Any]) -> str:
    """Backward-compatible v6 `workspace_mode` ('paused' vs 'active') alongside v7 `effective_mode`."""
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


def get_workspace_state(workspace: str, persist_migration: bool = True) -> Dict[str, Any]:
    if not workspace:
        return {
            "schema_version": 2,
            "governance_mode": "unscoped",
            "paused": False,
            "mode_epoch": 0,
            "bare_repo": "",
            "effective_mode": "unscoped",
            "workspace_mode": "unscoped",
        }
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    with acquire_shared_locks(ws_real):
        data = _load_state_unlocked()
        raw = (data.get("workspaces") or {}).get(ws_real)
        norm = normalize_workspace_entry(raw, ws_real)
        if persist_migration and raw is not None and norm.get("migrated"):
            now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
            saved = {
                "schema_version": 2,
                "governance_mode": norm["governance_mode"],
                "paused": norm["paused"],
                "mode_epoch": norm["mode_epoch"],
                "bare_repo": norm["bare_repo"],
                "updated_at": norm["updated_at"] or now_iso,
            }
            data["workspaces"][ws_real] = saved
            _save_state_unlocked(data)
        norm["effective_mode"] = effective_mode_label(norm)
        norm["workspace_mode"] = legacy_compat_mode_label(norm)
        return norm


def set_workspace_pause(workspace: str, paused: bool) -> Dict[str, Any]:
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    with acquire_shared_locks(ws_real):
        data = _load_state_unlocked()
        cur = normalize_workspace_entry((data.get("workspaces") or {}).get(ws_real), ws_real)
        next_epoch = int(cur["mode_epoch"]) + (1 if bool(cur["paused"]) != bool(paused) else 0)
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        rec = {
            "schema_version": 2,
            "governance_mode": cur["governance_mode"],
            "paused": bool(paused),
            "mode_epoch": next_epoch,
            "bare_repo": cur.get("bare_repo") or "",
            "updated_at": now_iso,
        }
        data["workspaces"][ws_real] = rec
        _save_state_unlocked(data)
        out = dict(rec)
        out["effective_mode"] = effective_mode_label(out)
        out["workspace_mode"] = legacy_compat_mode_label(out)
        return out


def _git_ref_oid(git_target: str, ref: str, is_bare: bool = False) -> str:
    cmd = ["git", f"--git-dir={git_target}" if is_bare else "-C"]
    if not is_bare:
        cmd.append(git_target)
    cmd.extend(["rev-parse", "--verify", ref])
    try:
        return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True).strip()
    except subprocess.CalledProcessError:
        return ""


def sync_and_switch_governance_mode(
    workspace: str,
    target_mode: str,
    bare_repo: str = "",
) -> Dict[str, Any]:
    """Bidirectional authoritative trunk handoff under shared lock (Astra R2-New-P0-2)."""
    if target_mode not in ("agile", "strict"):
        raise SchemaError("INVALID_MODE", f"governance_mode must be 'agile' or 'strict', got {target_mode!r}", 64)
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    if not os.path.isdir(ws_real):
        raise SchemaError("NO_WORKSPACE", f"Workspace directory does not exist: {ws_real}", 64)

    with acquire_shared_locks(ws_real):
        data = _load_state_unlocked()
        cur = normalize_workspace_entry((data.get("workspaces") or {}).get(ws_real), ws_real)
        eff_bare = os.path.realpath(os.path.expanduser(bare_repo)) if bare_repo else str(cur.get("bare_repo") or "")
        is_git = _repo_common_git(ws_real) is not None

        if is_git:
            ws_main = _git_ref_oid(ws_real, "refs/heads/main", is_bare=False)
            if target_mode == "strict" and eff_bare:
                if not os.path.exists(eff_bare):
                    if not ws_main:
                        raise SchemaError("NO_MAIN_TIP", "Cannot initialize bare repo: workspace has no refs/heads/main", 70)
                    os.makedirs(os.path.dirname(eff_bare), exist_ok=True)
                    subprocess.check_call(["git", "init", "--bare", "--quiet", "-b", "main", eff_bare])
                    subprocess.check_call(
                        ["git", "-C", ws_real, "push", "--quiet", eff_bare, f"{ws_main}:refs/heads/main"]
                    )
                else:
                    bare_main = _git_ref_oid(eff_bare, "refs/heads/main", is_bare=True)
                    if bare_main and ws_main and bare_main != ws_main:
                        raise SchemaError(
                            "TRUNK_DIVERGED",
                            f"Cannot switch agile->strict: workspace main ({ws_main}) != bare main ({bare_main})",
                            70,
                        )
                    if not bare_main and ws_main:
                        subprocess.check_call(
                            ["git", "-C", ws_real, "push", "--quiet", eff_bare, f"{ws_main}:refs/heads/main"]
                        )

            elif target_mode == "agile" and eff_bare and os.path.isdir(eff_bare):
                bare_main = _git_ref_oid(eff_bare, "refs/heads/main", is_bare=True)
                if bare_main and ws_main and bare_main != ws_main:
                    subprocess.check_call(
                        ["git", "-C", ws_real, "fetch", "--quiet", "--no-tags", eff_bare, f"{bare_main}:refs/bbx/sync-bare"]
                    )
                    if subprocess.call(["git", "-C", ws_real, "merge-base", "--is-ancestor", ws_main, bare_main]) != 0:
                        raise SchemaError(
                            "TRUNK_DIVERGED",
                            f"Cannot switch strict->agile: bare main ({bare_main}) is not a fast-forward of workspace main ({ws_main})",
                            70,
                        )
                    sym_head = ""
                    try:
                        sym_head = subprocess.check_output(
                            ["git", "-C", ws_real, "symbolic-ref", "-q", "HEAD"], text=True
                        ).strip()
                    except subprocess.CalledProcessError:
                        sym_head = ""
                    if sym_head == "refs/heads/main":
                        dirty = subprocess.check_output(
                            ["git", "-C", ws_real, "status", "--porcelain", "--untracked-files=no"], text=True
                        ).strip()
                        if dirty:
                            raise SchemaError(
                                "DIRTY_WORKTREE",
                                "Cannot fast-forward checked-out workspace main during strict->agile switch: dirty worktree",
                                71,
                            )
                        subprocess.check_call(["git", "-C", ws_real, "merge", "--ff-only", "--quiet", bare_main])
                    else:
                        subprocess.check_call(
                            ["git", "-C", ws_real, "update-ref", "refs/heads/main", bare_main, ws_main]
                        )

        next_epoch = int(cur["mode_epoch"]) + 1
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        rec = {
            "schema_version": 2,
            "governance_mode": target_mode,
            "paused": False,
            "mode_epoch": next_epoch,
            "bare_repo": eff_bare,
            "updated_at": now_iso,
        }
        data["workspaces"][ws_real] = rec
        _save_state_unlocked(data)
        out = dict(rec)
        out["effective_mode"] = effective_mode_label(out)
        out["workspace_mode"] = legacy_compat_mode_label(out)
        return out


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
    mode = _extract_md_meta(raw, ("Mode", "Governance Mode")) or "strict"
    if mode == "explore":
        mode = "agile"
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
        "mode": mode,
        "baseline_sha": baseline_sha,
        "worker_tier": worker_tier,
        "review_policy": review_policy,
        "required_modules": req_modules,
        "allowed_scope": allowed_scope,
        "protected_contracts": protected_contracts,
        "mod_gate_cmd": mod_gate_cmd,
        "full_gate_cmd": full_gate_cmd,
    }


def normalize_rel_repo_path(raw_path: str) -> str:
    if not raw_path or "\x00" in raw_path or raw_path.startswith("/") or raw_path.startswith("~"):
        raise SchemaError("BAD_PATH", f"Path must be repository-relative without leading '/' or '~': {raw_path!r}", 68)
    parts = raw_path.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts if p != ""):
        if ".." in parts:
            raise SchemaError("PATH_TRAVERSAL", f"Path traversal '..' forbidden: {raw_path!r}", 68)
    norm = posixpath.normpath(raw_path.replace("\\", "/"))
    if norm in ("", ".", "..") or norm.startswith("../") or norm.startswith("/"):
        raise SchemaError("BAD_PATH", f"Invalid normalized relative path: {raw_path!r}", 68)
    return norm


def match_scope_pattern(rel_path: str, pattern: str) -> bool:
    pat = pattern.strip().strip("`").strip()
    if not pat:
        return False
    if pat.endswith("/**"):
        prefix = pat[:-3].rstrip("/")
        return rel_path == prefix or rel_path.startswith(prefix + "/")
    if pat.endswith("/"):
        prefix = pat.rstrip("/")
        return rel_path == prefix or rel_path.startswith(prefix + "/")
    if "**" in pat:
        regex_parts: List[str] = ["^"]
        i = 0
        while i < len(pat):
            if pat[i : i + 3] == "**/":
                regex_parts.append("(?:.+/)?")
                i += 3
            elif pat[i : i + 2] == "**":
                regex_parts.append(".*")
                i += 2
            elif pat[i] == "*":
                regex_parts.append("[^/]*")
                i += 1
            elif pat[i] == "?":
                regex_parts.append("[^/]")
                i += 1
            else:
                regex_parts.append(re.escape(pat[i]))
                i += 1
        regex_parts.append("$")
        return re.match("".join(regex_parts), rel_path) is not None
    if "*" in pat or "?" in pat or "[" in pat:
        if "/" not in pat:
            return fnmatch.fnmatchcase(rel_path, pat) and "/" not in rel_path
        return fnmatch.fnmatchcase(rel_path, pat)
    return rel_path == pat


def check_path_scope(
    rel_path: str,
    allowed_patterns: Sequence[str],
    protected_patterns: Sequence[str],
) -> Tuple[bool, str]:
    """Deny-Overrides scope evaluator: Protected ALWAYS wins over Allowed globs (Astra P0-5)."""
    try:
        norm = normalize_rel_repo_path(rel_path)
    except SchemaError as exc:
        return False, exc.message

    if norm in HARD_PROTECTED_EXACT or any(norm.startswith(pfx) for pfx in HARD_PROTECTED_PREFIXES):
        return False, f"HARD_PROTECTED: '{norm}' is inside protected system metadata directory"

    for prot in protected_patterns:
        if match_scope_pattern(norm, prot):
            return False, f"PROTECTED_OVERRIDE: '{norm}' matched Protected Contract rule '{prot}'"

    # Implicitly protect openspec/** unless explicitly listed in allowed_patterns (and not in protected_patterns)
    if norm == "openspec" or norm.startswith("openspec/"):
        explicitly_allowed_openspec = any(
            p.strip().startswith("openspec") and match_scope_pattern(norm, p) for p in allowed_patterns
        )
        if not explicitly_allowed_openspec:
            return False, f"PROTECTED_OPENSPEC: '{norm}' is protected by default"

    for allow in allowed_patterns:
        if match_scope_pattern(norm, allow):
            return True, "ALLOWED"

    return False, f"OUT_OF_SCOPE: '{norm}' is not covered by any Allowed Scope rule"


# ---------------------------------------------------------------------------
# Per-Commit Single-Parent & Explicit (parent_tree, child_tree) Chain Auditor
# ---------------------------------------------------------------------------

def verify_single_parent_chain(repo_dir: str, base_sha: str, tip_sha: str, allow_empty: bool = False) -> List[str]:
    """Verify tip_sha descends from base_sha via strictly single-parent commits (no merges, no side forks)."""
    if not HEX40_RE.match(base_sha) or not HEX40_RE.match(tip_sha):
        raise SchemaError("BAD_SHA", f"Expected 40-char hex SHAs, got base={base_sha!r} tip={tip_sha!r}", 64)
    if base_sha == tip_sha:
        if allow_empty:
            return []
        raise SchemaError("EMPTY_CHAIN", f"Target tip ({tip_sha}) equals base ({base_sha}); zero commits produced", 66)

    if subprocess.call(["git", "-C", repo_dir, "merge-base", "--is-ancestor", base_sha, tip_sha]) != 0:
        raise SchemaError("NOT_ANCESTOR", f"Base ({base_sha}) is not an ancestor of target ({tip_sha})", 67)

    # Walk backwards strictly along first-parent AND assert len(parents) == 1 at every hop until base_sha
    chain_rev: List[str] = []
    cur = tip_sha
    visited = 0
    while cur != base_sha:
        visited += 1
        if visited > 5000:
            raise SchemaError("CHAIN_TOO_DEEP", "Commit chain exceeded safety bound of 5000 commits", 67)
        raw_line = subprocess.check_output(
            ["git", "-C", repo_dir, "rev-list", "--parents", "-n", "1", cur], text=True
        ).strip()
        parts = raw_line.split()
        if len(parts) != 2:
            raise SchemaError(
                "NON_LINEAR_COMMIT",
                f"Commit {cur} has {len(parts) - 1} parents (strictly single-parent linear commits required!)",
                67,
            )
        chain_rev.append(cur)
        cur = parts[1]

    chain_rev.reverse()
    return chain_rev


def _diff_trees_all_entries(repo_dir: str, parent_sha: str, child_sha: str) -> List[Tuple[str, str, str]]:
    """Return list of (status, new_mode, rel_path) across explicit parent_tree -> child_tree including both rename ends."""
    raw = subprocess.check_output(
        [
            "git",
            "-C",
            repo_dir,
            "-c",
            "core.quotepath=false",
            "diff-tree",
            "-r",
            "-M",
            "-C",
            "--no-commit-id",
            "--raw",
            "-z",
            f"{parent_sha}^{{tree}}",
            f"{child_sha}^{{tree}}",
        ]
    )
    if not raw:
        return []
    tokens = raw.split(b"\x00")
    entries: List[Tuple[str, str, str]] = []
    i = 0
    while i < len(tokens) and tokens[i]:
        meta = tokens[i].decode("utf-8", errors="replace")
        # format: :oldmode newmode oldsha newsha status
        mparts = meta.lstrip(":").split()
        new_mode = mparts[1] if len(mparts) >= 2 else "100644"
        status = mparts[4] if len(mparts) >= 5 else "M"
        st_code = status[0]
        i += 1
        if st_code in ("R", "C"):
            old_p = tokens[i].decode("utf-8", errors="replace")
            new_p = tokens[i + 1].decode("utf-8", errors="replace")
            i += 2
            entries.append((f"{st_code}_OLD", "000000", old_p))
            entries.append((f"{st_code}_NEW", new_mode, new_p))
        else:
            p = tokens[i].decode("utf-8", errors="replace")
            i += 1
            entries.append((st_code, new_mode, p))
    return entries


def _verify_safe_symlink_in_commit(repo_dir: str, commit_sha: str, rel_path: str) -> Optional[str]:
    target = subprocess.check_output(
        ["git", "-C", repo_dir, "show", f"{commit_sha}:{rel_path}"], text=True, errors="replace"
    )
    if not target or target.startswith("/") or target.startswith("~"):
        return f"SYMLINK_ESCAPE: symlink '{rel_path}' points to absolute/home target {target!r}"
    joined = posixpath.normpath(posixpath.join(posixpath.dirname(rel_path), target))
    if joined == ".." or joined.startswith("../") or joined.startswith("/"):
        return f"SYMLINK_ESCAPE: symlink '{rel_path}' -> {target!r} escapes repository root"
    return None


def audit_commit_chain(
    repo_dir: str,
    base_sha: str,
    tip_sha: str,
    allowed_patterns: Sequence[str],
    protected_patterns: Sequence[str],
    *,
    fail_on_smells: bool = False,
) -> Dict[str, Any]:
    if not allowed_patterns:
        raise SchemaError("EMPTY_ALLOWED_SCOPE", "Allowed Scope list cannot be empty", 65)

    commits = verify_single_parent_chain(repo_dir, base_sha, tip_sha, allow_empty=False)
    violations: List[str] = []
    touched_paths: set[str] = set()

    prev = base_sha
    for csha in commits:
        entries = _diff_trees_all_entries(repo_dir, prev, csha)
        if not entries:
            violations.append(f"EMPTY_COMMIT_DIFF: commit {csha[:10]} has zero tree changes relative to parent")
        for st_code, new_mode, rel_p in entries:
            touched_paths.add(rel_p)
            ok, reason = check_path_scope(rel_p, allowed_patterns, protected_patterns)
            if not ok:
                violations.append(f"[{csha[:10]}:{st_code}] {reason}")
                continue
            if new_mode == "120000" and st_code != "D":
                sym_err = _verify_safe_symlink_in_commit(repo_dir, csha, rel_p)
                if sym_err:
                    violations.append(f"[{csha[:10]}] {sym_err}")
            if new_mode == "160000":
                violations.append(f"[{csha[:10]}] SUBMODULE_FORBIDDEN: gitlink mode 160000 not permitted ({rel_p})")
        prev = csha

    # Full snapshot check at tip_sha across all touched + existing files matching allowed_patterns
    tip_files = subprocess.check_output(
        ["git", "-C", repo_dir, "-c", "core.quotepath=false", "ls-tree", "-r", "--name-only", tip_sha],
        text=True,
    ).splitlines()
    for rel_p in tip_files:
        ok, _ = check_path_scope(rel_p, allowed_patterns, protected_patterns)
        if not ok and rel_p not in touched_paths:
            continue
        if rel_p.startswith("openspec/"):
            continue
        txt = subprocess.check_output(
            ["git", "-C", repo_dir, "show", f"{tip_sha}:{rel_p}"], text=True, errors="replace"
        )
        for idx, ln in enumerate(txt.splitlines(), 1):
            if RESIDUAL_TODO_RE.search(ln):
                violations.append(f"RESIDUAL_TODO: {rel_p}:{idx}:{ln.strip()}")
            if RESIDUAL_DEBT_RE.search(ln):
                violations.append(f"RESIDUAL_DEBT: {rel_p}:{idx}:{ln.strip()}")

    added_lines = subprocess.check_output(
        ["git", "-C", repo_dir, "-c", "core.quotepath=false", "diff", "--no-renames", "-U0", base_sha, tip_sha],
        text=True,
        errors="replace",
    ).splitlines()
    smell_hits: List[str] = []
    for idx, ln in enumerate(added_lines, 1):
        if ln.startswith("+") and not ln.startswith("+++") and SMELL_RE.search(ln[1:]):
            smell_hits.append(f"diff+{idx}: {ln[1:].strip()}")

    if fail_on_smells and smell_hits:
        violations.extend(f"SMELL_REJECT: {h}" for h in smell_hits)

    return {
        "ok": len(violations) == 0,
        "commits": commits,
        "touched_paths": sorted(touched_paths),
        "violations": violations,
        "smell_warnings": smell_hits,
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
    expected_mode: str = "",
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

    kv: Dict[str, str] = {}
    for ln in lines[1:]:
        s = ln.strip()
        if not s or ":" not in s:
            continue
        k, v = s.split(":", 1)
        key = k.strip()
        val = v.strip()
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

    for req_k in ("Intent", "Approach", "Verify", "BBX-Mode", "BBX-Module", "BBX-Role"):
        if not kv.get(req_k):
            raise SchemaError(
                "MISSING_COMMIT_FIELD",
                f"Commit message missing required V7 micro-card/trailer field '{req_k}: <value>'",
                69,
            )

    if kv["BBX-Mode"] not in ("agile", "strict"):
        raise SchemaError("BAD_BBX_MODE", f"Invalid BBX-Mode: {kv['BBX-Mode']!r}", 69)
    if expected_mode and kv["BBX-Mode"] != expected_mode:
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
    expected_mode: str = "",
    require_agent_author: bool = True,
) -> List[Dict[str, str]]:
    valid_emails = allowed_agent_emails()
    parsed_list: List[Dict[str, str]] = []
    for csha in commits:
        raw_meta = subprocess.check_output(
            ["git", "-C", repo_dir, "log", "-n", "1", "--format=%an%x00%ae%x00%B", csha],
            text=True,
        )
        aname, aemail, body = raw_meta.split("\x00", 2)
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
        "mode",
        "kind",
        "module_id",
        "base_sha",
        "expected_head_sha",
        "scope",
        "context_refs",
        "acceptance_checks",
        "findings",
    }
    optional_keys = {"objective", "intent", "verify_cmd", "disambiguation", "tradeoff_bias"}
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
    if payload["mode"] not in ("agile", "strict"):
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
    if not isinstance(scope, dict) or set(scope.keys()) != {"allowed", "protected"}:
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope must contain exact keys {'allowed', 'protected'}", 64)
    if not isinstance(scope["allowed"], list) or not scope["allowed"] or not all(isinstance(x, str) and x.strip() for x in scope["allowed"]):
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope.allowed must be a non-empty string array", 64)
    if not isinstance(scope["protected"], list) or not all(isinstance(x, str) and x.strip() for x in scope["protected"]):
        raise SchemaError("BAD_DISPATCH_SCOPE", "scope.protected must be a string array", 64)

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

    return {**payload, "intent": intent, "objective": objective}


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

def _cmd_check_staged(args: argparse.Namespace) -> int:
    git_dir = args.git_dir
    work_tree = args.work_tree
    spec = json.load(open(args.scope_json, encoding="utf-8"))
    allowed = spec.get("allowed") or []
    protected = spec.get("protected") or []

    raw = subprocess.check_output(
        [
            "git",
            f"--git-dir={git_dir}",
            f"--work-tree={work_tree}",
            "-c",
            "core.quotepath=false",
            "diff",
            "--cached",
            "--name-status",
            "-M",
            "-z",
        ]
    )
    if not raw:
        sys.stderr.write("BBX_PRECOMMIT_REJECT: No staged changes to commit.\n")
        return 1
    toks = raw.split(b"\x00")
    i = 0
    paths: List[str] = []
    while i < len(toks) and toks[i]:
        st = toks[i].decode("utf-8", errors="replace")
        i += 1
        if st.startswith(("R", "C")):
            paths.append(toks[i].decode("utf-8", errors="replace"))
            paths.append(toks[i + 1].decode("utf-8", errors="replace"))
            i += 2
        else:
            paths.append(toks[i].decode("utf-8", errors="replace"))
            i += 1

    for p in paths:
        ok, reason = check_path_scope(p, allowed, protected)
        if not ok:
            sys.stderr.write(f"BBX_PRECOMMIT_REJECT: {reason}\n")
            return 1
    return 0


def _cmd_check_commit_msg(args: argparse.Namespace) -> int:
    raw = open(args.msg_file, encoding="utf-8", errors="replace").read()
    validate_commit_message(raw, expected_module=args.module_id, expected_mode=args.mode)
    return 0


def _cmd_audit_chain(args: argparse.Namespace) -> int:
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

    res = audit_commit_chain(
        args.repo,
        args.base_sha,
        args.tip_sha,
        allowed,
        protected,
        fail_on_smells=args.fail_on_smells,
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


def main() -> None:
    ap = argparse.ArgumentParser(description="BBX V7 Unified Schema & Security Validator")
    sub = ap.add_subparsers(dest="subcmd", required=True)

    p_stg = sub.add_parser("check-staged")
    p_stg.add_argument("--git-dir", required=True)
    p_stg.add_argument("--work-tree", required=True)
    p_stg.add_argument("--scope-json", required=True)

    p_msg = sub.add_parser("check-commit-msg")
    p_msg.add_argument("--msg-file", required=True)
    p_msg.add_argument("--module-id", default="")
    p_msg.add_argument("--mode", default="")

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
    p_aud.add_argument("--mode", default="")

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

    args = ap.parse_args()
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
