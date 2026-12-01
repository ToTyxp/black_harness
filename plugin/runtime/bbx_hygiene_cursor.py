"""Shared main-branch commit watermark for simplification reminders and nightly patrol."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Dict, Optional, Tuple

PLUGIN_DIR = Path(__file__).resolve().parents[1]
for _source_dir in (PLUGIN_DIR, PLUGIN_DIR / "scripts", PLUGIN_DIR / "runtime"):
    if str(_source_dir) not in sys.path:
        sys.path.insert(0, str(_source_dir))

import bbx_ledger as ledger
from bbx_schema import _atomic_write_json
from guards.defaults import DEFAULT_SIMPLIFICATION_COMMIT_INTERVAL

HYGIENE_STATE_SCHEMA = "bbx.hygiene_state.v1"
HEX40_RE = re.compile(r"^[0-9a-f]{40}$")


def state_path(repo_dir: str | Path) -> Path:
    return ledger.bbx_dir(repo_dir) / "hygiene_state.json"


def report_path(repo_dir: str | Path) -> Path:
    return ledger.bbx_dir(repo_dir) / "simplification-report.md"


def main_tip(repo_dir: str | Path) -> str:
    result = subprocess.run(
        ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo_dir),
         "rev-parse", "--verify", "refs/heads/main^{commit}"],
        env={**os.environ, "GIT_GRAFT_FILE": ""},
        capture_output=True,
        text=True,
    )
    sha = result.stdout.strip() if result.returncode == 0 else ""
    return sha if HEX40_RE.fullmatch(sha) else ""


def _first_parent_relation(repo_dir: str | Path, base_sha: str, head_sha: str) -> Tuple[str, int]:
    if not (HEX40_RE.fullmatch(base_sha) and HEX40_RE.fullmatch(head_sha)):
        return "error", 0
    if base_sha == head_sha:
        return "ok", 0
    env = {**os.environ, "GIT_GRAFT_FILE": ""}
    git = ["git", "--no-optional-locks", "--no-replace-objects", "-C", str(repo_dir)]
    anc = subprocess.run(
        [*git, "merge-base", "--is-ancestor", base_sha, head_sha],
        env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if anc.returncode == 1:
        rev = subprocess.run(
            [*git, "merge-base", "--is-ancestor", head_sha, base_sha],
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        if rev.returncode == 0:
            return "behind", 0
        if rev.returncode == 1:
            return "diverged", 0
        return "error", 0
    if anc.returncode != 0:
        return "error", 0
    cnt = subprocess.run(
        [*git, "rev-list", "--first-parent", "--count", f"{base_sha}..{head_sha}"],
        env=env, capture_output=True, text=True,
    )
    if cnt.returncode != 0:
        return "error", 0
    try:
        return "ok", int(cnt.stdout.strip())
    except ValueError:
        return "error", 0


def first_parent_distance(repo_dir: str | Path, base_sha: str, head_sha: str) -> Optional[int]:
    kind, distance = _first_parent_relation(repo_dir, base_sha, head_sha)
    return distance if kind == "ok" else None


def read_hygiene_state(repo_dir: str | Path) -> Dict[str, Any]:
    path = state_path(repo_dir)
    if not ledger._metadata_directory(path.parent):
        return {}
    ledger._require_regular_or_missing(path)
    record = ledger._read_json_record(path)
    return record if isinstance(record, dict) else {}


def _mutate_state(repo_dir: str | Path, mutator, *, blocking: bool = True) -> Dict[str, Any]:
    path = state_path(repo_dir)
    ledger._metadata_directory(path.parent, create=True)
    with ledger._file_lock(path.parent / ".hygiene-state.lock", blocking=blocking):
        ledger._require_regular_or_missing(path)
        current = ledger._read_json_record(path)
        state: Dict[str, Any] = dict(current) if isinstance(current, dict) else {}
        updated = mutator(state)
        payload = {
            "schema": HYGIENE_STATE_SCHEMA,
            "last_scanned_main_sha": str(updated.get("last_scanned_main_sha") or ""),
            "last_reminded_main_sha": str(updated.get("last_reminded_main_sha") or ""),
            "last_report_sha": str(updated.get("last_report_sha") or ""),
            "updated_at": ledger._utc_now(),
        }
        _atomic_write_json(str(path), payload)
        return payload


def ensure_cursor_initialized(
    repo_dir: str | Path,
    *,
    seed_sha: Optional[str] = None,
    blocking: bool = True,
) -> Dict[str, Any]:
    def _init(state: Dict[str, Any]) -> Dict[str, Any]:
        existing = str(state.get("last_scanned_main_sha") or "")
        if HEX40_RE.fullmatch(existing):
            return state
        chosen = seed_sha if (seed_sha and HEX40_RE.fullmatch(seed_sha)) else main_tip(repo_dir)
        return {**state, "last_scanned_main_sha": chosen}

    return _mutate_state(repo_dir, _init, blocking=blocking)


def record_reminded(repo_dir: str | Path, main_sha: str, *, blocking: bool = True) -> Dict[str, Any]:
    if not HEX40_RE.fullmatch(main_sha):
        raise ValueError(f"Expected 40-char commit SHA, got {main_sha!r}")
    return _mutate_state(repo_dir, lambda state: {**state, "last_reminded_main_sha": main_sha}, blocking=blocking)


def record_scanned(repo_dir: str | Path, main_sha: str, *, report_sha: Optional[str] = None) -> Dict[str, Any]:
    if not HEX40_RE.fullmatch(main_sha):
        raise ValueError(f"Expected 40-char commit SHA, got {main_sha!r}")

    def _update(state: Dict[str, Any]) -> Dict[str, Any]:
        merged = {**state, "last_scanned_main_sha": main_sha}
        if report_sha is not None:
            if report_sha and not HEX40_RE.fullmatch(report_sha):
                raise ValueError(f"Expected 40-char report SHA, got {report_sha!r}")
            merged["last_report_sha"] = report_sha
        return merged

    return _mutate_state(repo_dir, _update)


def check_simplification_due(
    repo_dir: str | Path,
    *,
    threshold: int = DEFAULT_SIMPLIFICATION_COMMIT_INTERVAL,
    seed_sha: Optional[str] = None,
    head_sha: Optional[str] = None,
    blocking: bool = True,
) -> Dict[str, Any]:
    head = head_sha if (head_sha and HEX40_RE.fullmatch(head_sha)) else main_tip(repo_dir)
    if not head:
        return {
            "due": False, "commits_since_last": 0, "threshold": threshold,
            "main_sha": "", "last_scanned_main_sha": "", "last_reminded_main_sha": "",
            "report_ready": False, "report_path": "", "reminder": "",
        }
    state = read_hygiene_state(repo_dir)
    base = str(state.get("last_scanned_main_sha") or "")
    if not HEX40_RE.fullmatch(base):
        state = ensure_cursor_initialized(repo_dir, seed_sha=seed_sha or head, blocking=blocking)
        base = str(state.get("last_scanned_main_sha") or head)
    kind, distance = _first_parent_relation(repo_dir, base, head)
    if kind == "diverged":
        def _reset_if_still_diverged(current: Dict[str, Any]) -> Dict[str, Any]:
            live_head = main_tip(repo_dir) or head
            live_base = str(current.get("last_scanned_main_sha") or "")
            if not HEX40_RE.fullmatch(live_base):
                return {**current, "last_scanned_main_sha": live_head}
            live_kind, _ = _first_parent_relation(repo_dir, live_base, live_head)
            if live_kind == "diverged":
                return {**current, "last_scanned_main_sha": live_head}
            return current

        state = _mutate_state(repo_dir, _reset_if_still_diverged, blocking=blocking)
        head = main_tip(repo_dir) or head
        base = str(state.get("last_scanned_main_sha") or head)
        kind, distance = _first_parent_relation(repo_dir, base, head)
    if kind != "ok":
        distance = 0
    rpt = report_path(repo_dir)
    report_ready = bool(state.get("last_report_sha") == head and rpt.is_file())
    due = kind == "ok" and distance >= max(1, int(threshold))
    reminder = ""
    if due:
        suffix = f"（离线报告：{rpt}）。" if report_ready else "。"
        reminder = f"[BBX Simplification Due] main 已累计合入 {distance} 个提交（阈值 {threshold}），可安排一次只删不加的减法清理{suffix}"
    return {
        "due": due,
        "commits_since_last": distance,
        "threshold": threshold,
        "main_sha": head,
        "last_scanned_main_sha": base,
        "last_reminded_main_sha": str(state.get("last_reminded_main_sha") or ""),
        "report_ready": report_ready,
        "report_path": str(rpt),
        "reminder": reminder,
    }
