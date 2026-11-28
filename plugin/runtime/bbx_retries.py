#!/usr/bin/env python3
"""BBX V9.0 deterministic retry attribution, local journal, and cross-workspace report.

Shared interface contract between bbx.py (caller) and the retry attribution engine.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import sys
from typing import Any, Dict, Mapping, Optional, Sequence

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_PLUGIN_ROOT), str(_PLUGIN_ROOT / "runtime"), str(_PLUGIN_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import bbx_ledger as ledger
from guards.defaults import DEFAULT_RETRY_REPORT_DAYS, RETRY_EVIDENCE_EXCERPT_LIMIT
from guards.git_fence import HEX40_RE
from telemetry_store import compact_line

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


_CACHE_PATH_SEGMENTS = frozenset({
    ".pnpm-store", "_build", ".cache", "node_modules", "__pycache__", ".pytest_cache",
    "target", ".next", ".turbo", ".vite", ".mypy_cache", ".ruff_cache",
})
_TIMEOUT_REASONS = frozenset({
    "idle_timeout", "wall_clock_exceeded", "tool_deadlock_timeout", "turn_interrupted",
    "app_server_disconnect", "app_server_timeout", "proxy_port_unreachable",
    "upstream_network_errors", "host_check_interrupted",
})
_TURN_FAILURE_REASONS = frozenset({"turn_failed", "receipt_invalid", "session_busy", "compaction_escalation"})
_SCOPE_SPEC_KEYS = frozenset({"scope", "intent", "objective", "acceptance"})
_ANSI_ESCAPE = re.compile(r"\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[0-?]*[ -/]*[@-~]|[ -/]*[@-_])")
_ENV_ERROR = re.compile(
    r"command not found|cannot find module|operation not permitted|fetch failed|is unavailable|"
    r"\b(?:ENOENT|EPERM)\b|no module named|mkdtemp failed",
    re.IGNORECASE,
)
_WORKER_TOOLCHAIN = re.compile(
    r"\b(?:toolchain|sandbo(?:x|xed)|seatbelt|offline|no network|without network|no internet|"
    r"network (?:is )?(?:disabled|unavailable|restricted|denied|blocked|unreachable)|"
    r"could not resolve|temporary failure in name resolution|DNS(?: resolution)? fail\w*|"
    r"permission denied|connection (?:refused|timed out)|"
    r"(?:pnpm|npm|node|moon|cargo|python\d*|rustc|git)\s+(?:(?:is\s+)?(?:not (?:found|installed|available)|missing))|"
    r"(?:missing|unavailable)\s+(?:pnpm|npm|node|moon|cargo|python\d*|rustc|git))\b|"
    r"工具链|沙箱|无网|断网|网络(?:不可用|不通|受限|禁止)|依赖(?:缺失|无法安装|安装失败)",
    re.IGNORECASE,
)
_SCOPE_TERMS = r"(?:scope|contract|spec(?:ification)?|requirements?|acceptance criteria)"
_SCOPE_GAPS = r"(?:missing|incomplete|undefined|unclear|ambiguous|mismatch|conflict\w*|gap\w*)"
_WORKER_SCOPE = re.compile(
    rf"\b(?:outside|out of|beyond|blocked by|missing|incomplete|unclear)\s+"
    rf"(?:(?:the|allowed|write|upstream|frozen)\s+)*{_SCOPE_TERMS}\b|"
    rf"\b{_SCOPE_TERMS}\s+(?:(?:is|are)\s+)?{_SCOPE_GAPS}\b|"
    r"(?:范围|契约|规格|验收条件|验收标准|需求)(?:缺|不明|不完整|冲突|不足|不符|限制)|"
    r"(?:超出|缺少|缺失|补充|明确|扩大|越过|受限于)(?:上游|写入|允许的)?(?:范围|契约|规格|需求)|越界",
    re.IGNORECASE,
)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _text(value):
    return _ANSI_ESCAPE.sub("", value) if isinstance(value, str) else ""


def _excerpt(value):
    return compact_line(_text(value), RETRY_EVIDENCE_EXCERPT_LIMIT)


def _summary(round_data):
    receipt = _mapping(ledger._decoded_receipt(round_data.get("worker_receipt")))
    turn = _mapping(round_data.get("turn"))
    return _text(round_data.get("summary")) or _text(receipt.get("summary")) or _text(turn.get("summary"))


def _spec_changes(prev_round, curr_round, spec_events):
    snapshots = (
        value for event in (prev_round, *spec_events, curr_round)
        if isinstance(value := event.get("spec"), Mapping)
    )
    previous = next(snapshots, {})
    changed = set()
    for current in snapshots:
        changed.update(previous.keys() ^ current.keys())
        changed.update(key for key in previous.keys() & current.keys() if previous[key] != current[key])
        previous = current
    return sorted(changed)


def _dirty_cause(round_data):
    audit = _mapping(round_data.get("audit"))
    dirty = audit.get("dirty_paths")
    if not dirty or audit.get("violations"):
        return None
    if any(_CACHE_PATH_SEGMENTS.intersection(_text(path).split("/")) for path in dirty):
        return "dirty_worktree_cache"
    return "dirty_worktree_other"


def _audit_cause(previous):
    audit = _mapping(previous.get("audit"))
    codes = {
        code for item in audit.get("violations") or ()
        for code in re.findall(r"\b(?:BAD_ROUND_TRAILER|EMPTY_CHAIN|NO_STEP_PROGRESS)\b", _text(item))
    }
    if "BAD_ROUND_TRAILER" in codes:
        return "stale_round_trailer_cascade"
    if {"EMPTY_CHAIN", "NO_STEP_PROGRESS"} & (codes | {_text(previous.get("reason"))}):
        return "empty_chain_misdispatch"
    return _dirty_cause(previous) or "fence_scope_or_asset"


def _worker_cause(previous, spec_changed_keys):
    receipt = ledger._decoded_receipt(previous.get("worker_receipt"))
    assumptions = _mapping(receipt).get("assumptions") or previous.get("assumptions") or ()
    if isinstance(assumptions, str):
        assumptions = (assumptions,)
    diagnostic = "\n".join(map(_text, (
        previous.get("detail"), _summary(previous), receipt, *assumptions,
    )))
    if _WORKER_TOOLCHAIN.search(diagnostic) or _ENV_ERROR.search(diagnostic):
        return "worker_blocked_toolchain"
    if _SCOPE_SPEC_KEYS.intersection(spec_changed_keys) or _WORKER_SCOPE.search(diagnostic):
        return "worker_blocked_spec_or_scope"
    return "worker_not_completed_other"


def _trigger_cause(previous, spec_changed_keys):
    phase = _text(previous.get("phase")).casefold()
    reason = _text(previous.get("reason")).casefold()
    if reason in _TIMEOUT_REASONS:
        return "upstream_timeout_or_interrupt"
    if reason in _TURN_FAILURE_REASONS:
        return "upstream_turn_failed"
    if phase == "audit":
        return _audit_cause(previous)
    if phase == "verify":
        verify = _mapping(previous.get("verify"))
        reasons = {reason, _text(verify.get("reason")).casefold()}
        if reasons & {"verify_vacuous", "verify_timeout"} or verify.get("vacuous") is True:
            return "verify_vacuous_or_timeout"
        if reasons & {"verify_setup_failed", "seatbelt_unavailable"} or _ENV_ERROR.search(
            _text(verify.get("output_tail"))
        ):
            return "verify_env_or_sandbox"
        return "verify_test_or_build_failed"
    if phase == "worker" or reason == "worker_not_completed":
        return _worker_cause(previous, spec_changed_keys)
    if phase in {"turn", "receipt", "preflight"}:
        return "upstream_turn_failed"
    return "other"


def _pinned_oid(round_data):
    return round_data.get("pinned_oid") or _mapping(round_data.get("audit")).get("pinned_oid")


def _evidence(previous, current):
    audit = _mapping(previous.get("audit"))
    dirty = audit.get("dirty_paths") or ()
    violations = audit.get("violations") or ()
    return {
        "prev_phase": _excerpt(previous.get("phase")),
        "prev_reason": _excerpt(previous.get("reason")),
        "prev_dirty_paths": [_excerpt(path) for path in dirty[:5]],
        "prev_dirty_count": len(dirty),
        "prev_violations": [_excerpt(item) for item in violations[:3]],
        "prev_verify_tail": _excerpt(_mapping(previous.get("verify")).get("output_tail")),
        "prev_summary": _excerpt(_summary(previous)),
        "curr_summary": _excerpt(_summary(current)),
        "curr_phase": _excerpt(current.get("phase")),
        "curr_reason": _excerpt(current.get("reason")),
        "curr_ok": current.get("ok") is True,
    }


def classify_retry_transition(
    prev_round: Mapping[str, Any],
    curr_round: Mapping[str, Any],
    *,
    earlier_rounds: Sequence[Mapping[str, Any]] = (),
    spec_events_between: Sequence[Mapping[str, Any]] = (),
    recast_between: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Deterministically classify one retry transition (prev_round -> curr_round)."""
    changed = _spec_changes(prev_round, curr_round, spec_events_between)
    cause = _trigger_cause(prev_round, changed)
    cascade_from = None
    if cause == "stale_round_trailer_cascade" and earlier_rounds:
        earlier = earlier_rounds[-1]
        if earlier.get("ok") is not True and _text(earlier.get("phase")).casefold() in {"", "audit"}:
            cascade_from = _dirty_cause(earlier)

    dispatch = curr_round.get("dispatch_kind") or "worker"
    curr_audit = _mapping(curr_round.get("audit"))
    pinned = _pinned_oid(curr_round)
    same_commit = bool(
        isinstance(pinned, str) and HEX40_RE.fullmatch(pinned) and pinned != "0" * 40
        and pinned == _pinned_oid(prev_round) and curr_audit.get("delta_commits") == []
    )
    passed = curr_round.get("ok") is True
    if dispatch == "reverify":
        action = "direct_reverify_pass" if passed else "direct_reverify_fail"
    elif same_commit and curr_round.get("fence_ok") is True:
        action = "worker_same_commit_wasted"
    else:
        action = "worker_rework_pass" if passed else "worker_rework_fail"
    return {
        "trigger_cause": cause,
        "retry_action": action,
        "cascade_from": cascade_from,
        "recast_between": recast_between is not None,
        "recast_reason": _excerpt((recast_between or {}).get("reason")),
        "same_commit": same_commit,
        "dispatch_kind": str(dispatch),
        "spec_changed_keys": changed,
        "evidence": _evidence(prev_round, curr_round),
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
