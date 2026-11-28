#!/usr/bin/env python3
"""BBX V9.0 deterministic retry attribution, local journal, and cross-workspace report.

Shared interface contract between bbx.py (caller) and the retry attribution engine.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
from typing import Any, Dict, Mapping, Optional, Sequence

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_PLUGIN_ROOT), str(_PLUGIN_ROOT / "runtime"), str(_PLUGIN_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from guards.defaults import DEFAULT_RETRY_REPORT_DAYS

RETRY_REPORT_SCHEMA = "bbx.retry_report.v1"
RETRY_RECORD_SCHEMA = "bbx.retry_record.v1"

TRIGGER_CAUSES = frozenset({
    "dirty_worktree_cache",
    "dirty_worktree_other",
    "stale_round_trailer_cascade",
    "fence_scope_or_asset",
    "empty_chain_misdispatch",
    "verify_env_or_sandbox",
    "verify_test_or_build_failed",
    "verify_vacuous_or_timeout",
    "worker_blocked_toolchain",
    "worker_blocked_spec_or_scope",
    "worker_not_completed_other",
    "upstream_timeout_or_interrupt",
    "upstream_turn_failed",
    "other",
})

RETRY_ACTIONS = frozenset({
    "direct_reverify_pass",
    "direct_reverify_fail",
    "worker_same_commit_wasted",
    "worker_rework_pass",
    "worker_rework_fail",
})


def classify_retry_transition(
    prev_round: Mapping[str, Any],
    curr_round: Mapping[str, Any],
    *,
    earlier_rounds: Sequence[Mapping[str, Any]] = (),
    spec_events_between: Sequence[Mapping[str, Any]] = (),
    recast_between: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministically classify one retry transition (prev_round -> curr_round)."""
    return {
        "trigger_cause": "other",
        "retry_action": "worker_rework_pass" if curr_round.get("ok") is True else "worker_rework_fail",
        "cascade_from": None,
        "recast_between": recast_between is not None,
        "recast_reason": str((recast_between or {}).get("reason") or ""),
        "same_commit": False,
        "dispatch_kind": str(curr_round.get("dispatch_kind") or "worker"),
        "spec_changed_keys": [],
        "evidence": {},
    }


def record_round_retry(
    repo_dir: str | Path,
    run_id: str,
    slice_id: str,
    round_id: str,
    *,
    events: Optional[Sequence[Mapping[str, Any]]] = None,
    log_dir: Optional[str | Path] = None,
) -> Optional[Dict[str, Any]]:
    """Record a completed retry round (r2+) into the local-only retries.jsonl index."""
    return None


def build_retry_report(
    *,
    repo: Optional[str | Path] = None,
    days: Optional[int] = DEFAULT_RETRY_REPORT_DAYS,
    since: Optional[str] = None,
    until: Optional[str] = None,
    log_dir: Optional[str | Path] = None,
    config_dir: Optional[str | Path] = None,
    extra_repos: Sequence[str | Path] = (),
    now: Optional[str] = None,
) -> Dict[str, Any]:
    """Aggregate retry attribution across retries.jsonl and discovered repo ledgers."""
    generated = now or datetime.now(timezone.utc).isoformat()
    return {
        "schema": RETRY_REPORT_SCHEMA,
        "generated_at": generated,
        "window": {"days": days, "since": since, "until": until},
        "totals": {
            "repos": 0,
            "batches": 0,
            "slices": 0,
            "rounds": 0,
            "retries": 0,
            "direct_reverify_count": 0,
            "direct_reverify_pass_count": 0,
            "same_commit_wasted_count": 0,
            "same_commit_wasted_output_tokens": 0,
            "total_retry_output_tokens": 0,
            "timed_sample_count": 0,
            "unknown_timestamp_count": 0,
            "duration_sample_count": 0,
            "unknown_duration_count": 0,
            "total_retry_duration_ms": 0,
        },
        "by_trigger_cause": {},
        "by_retry_action": {},
        "by_cause_and_action": [],
        "by_repo": [],
        "cascade_chains": [],
        "items": [],
    }


def render_retry_report_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Chinese Markdown summary from a build_retry_report() dict."""
    totals = report.get("totals") or {}
    return f"# BBX 重跑归因汇总\n\n共记录 {totals.get('retries', 0)} 次重跑。\n"
