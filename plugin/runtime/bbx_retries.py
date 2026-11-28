#!/usr/bin/env python3
"""BBX V9.0 deterministic retry attribution, local journal, and cross-workspace report.

Shared interface contract between bbx.py (caller) and the retry attribution engine.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing, nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Dict, Mapping, Optional, Sequence

_PLUGIN_ROOT = Path(__file__).resolve().parents[1]
for _entry in (str(_PLUGIN_ROOT), str(_PLUGIN_ROOT / "runtime"), str(_PLUGIN_ROOT / "scripts")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import bbx_ledger as ledger
from guards.defaults import DEFAULT_RETRY_REPORT_DAYS, RETRY_EVIDENCE_EXCERPT_LIMIT, RETRY_JOURNAL_FILENAME
from guards.git_fence import HEX40_RE
from guards.policy import read_workspace_state, workspace_config_dir, workspace_root
import telemetry_store as telemetry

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
_TOKEN_METRICS = ("output_tokens", "input_tokens", "cached_input_tokens")
_KEY_FIELDS = ("repo_hash", "run_id", "slice_id", "round_id")
_CAUSE_LABELS = {
    "dirty_worktree_cache": "缓存或构建产物污染",
    "dirty_worktree_other": "其他工作区脏文件",
    "stale_round_trailer_cascade": "旧轮次提交标记级联",
    "fence_scope_or_asset": "写入围栏、范围或资产限制",
    "empty_chain_misdispatch": "空提交链或无提交进展",
    "verify_env_or_sandbox": "验测环境或沙箱失败",
    "verify_test_or_build_failed": "测试或构建失败",
    "verify_vacuous_or_timeout": "验测空跑或超时",
    "worker_blocked_toolchain": "工作模型受工具链阻塞",
    "worker_blocked_spec_or_scope": "工作模型受规格或范围阻塞",
    "worker_not_completed_other": "工作模型因其他原因未完成",
    "upstream_timeout_or_interrupt": "上游超时或中断",
    "upstream_turn_failed": "上游会话、回执或预检失败",
    "other": "其他",
}
_ACTION_LABELS = {
    "direct_reverify_pass": "直接复验通过",
    "direct_reverify_fail": "直接复验失败",
    "worker_same_commit_wasted": "同提交白派",
    "worker_rework_pass": "重新派工通过",
    "worker_rework_fail": "重新派工失败",
}
_ANSI_ESCAPE = re.compile(
    r"(?:\x1b\]|\x9d)[^\x07\x1b\x9c]*(?:\x07|\x1b\\|\x9c)|"
    r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]"
)
_ENV_ERROR = re.compile(
    r"command not found|cannot find module|operation not permitted|fetch failed|is unavailable|"
    r"\b(?:ENOENT|EPERM)\b|no module named|mkdtemp failed",
    re.IGNORECASE,
)
_WORKER_TOOLCHAIN = re.compile(
    r"\b(?:toolchain|sandbo(?:x|xed)|seatbelt|offline|no network|without network|no internet|"
    r"network(?: access)? (?:is )?(?:disabled|unavailable|restricted|denied|blocked|unreachable)|"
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
    rf"\bmissing [^.!?\n]{{0,60}}\bin (?:the )?(?:frozen |upstream )?{_SCOPE_TERMS}\b|"
    r"(?:范围|契约|规格|验收条件|验收标准|需求)(?:缺|不明|不完整|冲突|不足|不符|限制)|"
    r"(?:超出|缺少|缺失|补充|明确|扩大|越过|受限于)(?:上游|写入|允许的)?(?:范围|契约|规格|需求)|越界",
    re.IGNORECASE,
)


def _mapping(value):
    return value if isinstance(value, Mapping) else {}


def _array(value):
    return value if isinstance(value, (list, tuple)) else ()


def _text(value):
    return _ANSI_ESCAPE.sub("", value) if isinstance(value, str) else ""


def _excerpt(value):
    return telemetry.compact_line(_text(value), RETRY_EVIDENCE_EXCERPT_LIMIT)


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
    dirty = _array(audit.get("dirty_paths"))
    if not dirty or _array(audit.get("violations")):
        return None
    if any(isinstance(path, str) and _CACHE_PATH_SEGMENTS.intersection(path.split("/")) for path in dirty):
        return "dirty_worktree_cache"
    return "dirty_worktree_other"


_VIOLATION_CODE = re.compile(r"^\s*(?:\[[0-9a-fA-F]{7,40}\]\s+)?([A-Z][A-Z0-9_]*)\s*:")


def _audit_cause(previous):
    audit = _mapping(previous.get("audit"))
    codes = {
        match.group(1) for item in _array(audit.get("violations"))
        if (match := _VIOLATION_CODE.match(_text(item)))
    }
    if "BAD_ROUND_TRAILER" in codes:
        return "stale_round_trailer_cascade"
    if {"EMPTY_CHAIN", "NO_STEP_PROGRESS"} & (codes | {_text(previous.get("reason")).upper()}):
        return "empty_chain_misdispatch"
    return _dirty_cause(previous) or "fence_scope_or_asset"


def _worker_cause(previous, spec_changed_keys):
    receipt = ledger._decoded_receipt(previous.get("worker_receipt"))
    assumptions = _mapping(receipt).get("assumptions") or previous.get("assumptions") or ()
    assumptions = (assumptions,) if isinstance(assumptions, str) else _array(assumptions)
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
    if phase == "worker" or reason == "worker_not_completed":
        return _worker_cause(previous, spec_changed_keys)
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
    if phase in {"turn", "receipt", "preflight"}:
        return "upstream_turn_failed"
    return "other"


def _pinned_oid(round_data):
    return round_data.get("pinned_oid") or _mapping(round_data.get("audit")).get("pinned_oid")


def _evidence(previous, current):
    audit = _mapping(previous.get("audit"))
    dirty = _array(audit.get("dirty_paths"))
    violations = _array(audit.get("violations"))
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
        if earlier.get("ok") is not True:
            earlier_cause = _trigger_cause({**earlier, "phase": earlier.get("phase") or "audit"}, ())
            if earlier_cause in {"dirty_worktree_cache", "dirty_worktree_other"}:
                cascade_from = earlier_cause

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


def _nonnegative_int(value):
    return value if type(value) is int and value >= 0 else None


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _metrics(row):
    metrics = _mapping(row.get("metrics"))
    turn_metrics = _mapping(_mapping(row.get("turn")).get("metrics"))
    result = {}
    for name in _TOKEN_METRICS:
        for source in (metrics, turn_metrics, row):
            if (value := _nonnegative_int(source.get(name))) is not None:
                result[name] = value
                break
    return result


def _canonical_repo(value):
    if not isinstance(value, (str, Path)) or not value:
        return None
    try:
        path = Path(value).expanduser()
        if path.is_dir():
            root = workspace_root(str(path))
            ledger.bbx_dir(root)
            return root
    except (OSError, RuntimeError, ValueError, ledger.LedgerError):
        pass
    return None


def _jsonl_rows(stream):
    for line_number, line in enumerate(stream, start=1):
        if not line.endswith(b"\n"):
            break
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict):
            yield line_number, row


def _ledger_rows(path):
    try:
        with ledger._open_log(path) as stream:
            yield from _jsonl_rows(stream)
    except FileNotFoundError:
        return


def _record_key(row):
    return tuple(row.get(name) for name in _KEY_FIELDS)


def _journal_records(dir_fd, *, repair_mode=False):
    try:
        with telemetry.open_regular(RETRY_JOURNAL_FILENAME, dir_fd=dir_fd) as fd:
            if repair_mode:
                telemetry._set_mode(fd, 0o600)
            with os.fdopen(fd, "rb", closefd=False) as stream:
                for _, row in _jsonl_rows(stream):
                    if row.get("schema") == RETRY_RECORD_SCHEMA and all(
                        isinstance(value, str) and value for value in _record_key(row)
                    ):
                        yield row
    except FileNotFoundError:
        return


def _retry_record(run_fields, current, previous, *, earlier, spec_updates, recast):
    curr_line, curr_round = current
    prev_line, prev_round = previous
    timestamp = curr_round.get("ts")
    return {
        **run_fields,
        "slice_id": curr_round["slice_id"],
        "prev_round_id": prev_round["round_id"],
        "round_id": curr_round["round_id"],
        "ts": timestamp if _timestamp(timestamp) is not None else None,
        "duration_ms": _nonnegative_int(curr_round.get("duration_ms")),
        "metrics": _metrics(curr_round),
        **classify_retry_transition(
            prev_round, curr_round, earlier_rounds=(earlier,) if earlier is not None else (),
            spec_events_between=spec_updates, recast_between=recast,
        ),
        "local_only": {**run_fields["local_only"], "prev_line": prev_line, "curr_line": curr_line},
    }


def _run_history(repo_root, run_id, path, rows, *, retry_key=None):
    """Fold completed rounds while retaining physical line numbers and transition context."""
    created = {}
    slices, rounds, records = {}, {}, []
    specs, started, previous, earlier, recasts = {}, {}, {}, {}, {}
    updates = defaultdict(list)
    run_fields = {
        "schema": RETRY_RECORD_SCHEMA,
        "repo_hash": telemetry.hash_repo(repo_root),
        "run_id": run_id,
        "local_only": {
            "repo_root": repo_root, "repo_name": Path(repo_root).name,
            "target_ref": "", "ledger_path": str(path),
        },
    }
    for line, event in rows:
        if event.get("run_id", run_id) != run_id:
            continue
        kind = event.get("type")
        if kind == "run_created":
            created = event
            run_fields["local_only"]["target_ref"] = event.get("target_ref") or ""
        slice_id = event.get("slice_id")
        if not isinstance(slice_id, str) or not slice_id:
            continue
        if kind == "slice_created":
            slices[slice_id] = event
            specs[slice_id] = event.get("spec")
        elif kind == "spec_updated":
            specs[slice_id] = event.get("spec")
            updates[slice_id].append(event)
        elif kind == "slice_recast":
            recasts[slice_id] = event
            started.pop(slice_id, None)
        elif kind in ("round_started", "round_finished"):
            round_id = event.get("round_id")
            if not isinstance(round_id, str) or not round_id:
                continue
            key = (slice_id, round_id)
            if kind == "round_started":
                started[slice_id] = {
                    "spec": specs.get(slice_id), **event,
                    "_pending_spec_updates": updates.pop(slice_id, []),
                    "_pending_recast": recasts.pop(slice_id, None),
                }
                continue
            if key in rounds:
                continue
            start = started.pop(slice_id, {})
            if start.get("round_id") == round_id:
                span = start.pop("_pending_spec_updates", ())
                recast = start.pop("_pending_recast", None)
            else:
                start = {"spec": specs.get(slice_id)}
                span = updates.pop(slice_id, ())
                recast = recasts.pop(slice_id, None)
            # Timestamps and durations describe the completion event.
            finished = {**start, **event, "ts": event.get("ts"), "duration_ms": event.get("duration_ms")}
            rounds[key] = finished["ts"]
            current = (line, finished)
            if prior := previous.get(slice_id):
                if round_id != "r1" and (retry_key is None or key == retry_key):
                    records.append(_retry_record(
                        run_fields, current, prior, earlier=earlier.get(slice_id), spec_updates=span, recast=recast,
                    ))
                earlier[slice_id] = prior[1]
            if key == retry_key:
                break
            previous[slice_id] = current
    return created, slices, rounds, records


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
    if round_id == "r1" or (repo_root := _canonical_repo(repo_dir)) is None:
        return None
    path = ledger.run_log_path(repo_root, run_id)
    source = closing(_ledger_rows(path)) if events is None else nullcontext(enumerate(events, start=1))
    with source as rows:
        _, _, _, records = _run_history(repo_root, run_id, path, rows, retry_key=(slice_id, round_id))
    if not records:
        return None

    record = records[0]
    directory = Path(log_dir or telemetry.get_log_dir()).expanduser()
    key = _record_key(record)
    with telemetry._open_directory(directory, create=True) as dir_fd, telemetry._exclusive_lock(dir_fd, ".retries.lock"):
        existing = next((row for row in _journal_records(dir_fd, repair_mode=True) if _record_key(row) == key), None)
        if existing is not None:
            return existing
        telemetry.append_jsonl_records(RETRY_JOURNAL_FILENAME, [record], dir_fd=dir_fd)
    return record


def _read_journal(log_dir):
    try:
        with telemetry._open_directory(log_dir) as dir_fd:
            return list(_journal_records(dir_fd))
    except OSError:
        return []


def _discovery_paths(journal, log_dir, config_dir, extra_repos):
    yield from extra_repos
    for row in journal:
        yield _mapping(row.get("local_only")).get("repo_root")
    try:
        yield from read_workspace_state(str(config_dir / "workspace_state.json"))["workspaces"]
    except (OSError, ValueError, RecursionError):
        pass
    for _, stream in telemetry._event_files(log_dir):
        for row in telemetry._read_events(stream):
            yield _mapping(row.get("local_only")).get("workspace")


def _discover_repos(repo, journal, log_dir, config_dir, extra_repos):
    if repo is not None:
        candidates = (repo,)
    else:
        config = Path(config_dir or workspace_config_dir()).expanduser()
        candidates = _discovery_paths(journal, log_dir, config, extra_repos)
    roots = set()
    for candidate in set(os.fspath(value) for value in candidates if isinstance(value, (str, Path))):
        if root := _canonical_repo(candidate):
            roots.add(root)
    return {telemetry.hash_repo(root): root for root in sorted(roots)}


def _repo_histories(root):
    try:
        run_ids = ledger.list_run_ids(root)
    except (OSError, ValueError, ledger.LedgerError):
        return
    for run_id in run_ids:
        try:
            path = ledger.run_log_path(root, run_id)
            created, slices, rounds, records = _run_history(root, run_id, path, _ledger_rows(path))
        except (OSError, ValueError, ledger.LedgerError):
            continue
        if created:
            yield run_id, created, slices, rounds, records


def _report_item(repo_root, record, journal, run_created_ts):
    preferred = record or journal
    local = _mapping(preferred.get("local_only"))
    journal_local = _mapping(journal.get("local_only"))
    timestamp, source = None, "unknown"
    for candidate, label in (
        (record.get("ts"), "round_ts"), (journal.get("ts"), "journal_ts"),
        (run_created_ts, "run_created_fallback"),
    ):
        if _timestamp(candidate) is not None:
            timestamp, source = candidate, label
            break
    duration = _nonnegative_int(record.get("duration_ms"))
    if duration is None:
        duration = _nonnegative_int(journal.get("duration_ms"))
    return {
        **{name: preferred[name] for name in _KEY_FIELDS},
        "repo_name": Path(repo_root).name,
        "prev_round_id": preferred.get("prev_round_id"),
        "ledger_path": local.get("ledger_path") or journal_local.get("ledger_path"),
        "prev_line": local.get("prev_line") or journal_local.get("prev_line"),
        "curr_line": local.get("curr_line") or journal_local.get("curr_line"),
        "trigger_cause": preferred.get("trigger_cause"),
        "retry_action": preferred.get("retry_action"),
        "cascade_from": preferred.get("cascade_from"),
        "recast_between": preferred.get("recast_between") is True,
        "recast_reason": preferred.get("recast_reason") or "",
        "spec_changed_keys": preferred.get("spec_changed_keys") or [],
        "dispatch_kind": preferred.get("dispatch_kind") or "worker",
        "same_commit": preferred.get("same_commit") is True,
        **dict.fromkeys(_TOKEN_METRICS),
        **_metrics(journal), **_metrics(record),
        "duration_ms": duration,
        "ts": timestamp,
        "ts_source": source,
        "evidence": dict(_mapping(preferred.get("evidence"))),
    }


def _merge_histories(repos, journal):
    indexed = {_record_key(row): row for row in journal if row["repo_hash"] in repos}
    run_timestamps, slice_times, round_times, items = {}, {}, {}, {}
    for repo_hash, root in repos.items():
        for run_id, created, slices, rounds, records in _repo_histories(root):
            run_key = (repo_hash, run_id)
            created_ts = run_timestamps[run_key] = created.get("ts")
            created_time = _timestamp(created_ts)
            for slice_id, event in slices.items():
                slice_times[(*run_key, slice_id)] = _timestamp(event.get("ts")) or created_time
            for key, timestamp in rounds.items():
                round_times[(*run_key, *key)] = _timestamp(timestamp) or created_time
            for record in records:
                key = _record_key(record)
                items[key] = _report_item(root, record, indexed.pop(key, {}), created_ts)
    for key, row in indexed.items():
        cause = row.get("trigger_cause")
        action = row.get("retry_action")
        if not isinstance(cause, str) or cause not in TRIGGER_CAUSES:
            continue
        if not isinstance(action, str) or action not in RETRY_ACTIONS:
            continue
        items[key] = _report_item(repos[key[0]], {}, row, run_timestamps.get(key[:2]))
    for key, item in items.items():
        round_times[key] = _timestamp(item["ts"])
    return {key: _timestamp(ts) for key, ts in run_timestamps.items()}, slice_times, round_times, items


_MIN_UTC = datetime.min.replace(tzinfo=timezone.utc)


def _window_date(value, name):
    if (moment := _timestamp(value)) is None:
        raise ValueError(f"{name} must be an ISO timestamp")
    return moment


def _time_window(days, since, until, generated_time):
    unbounded = days is None and since is None and until is None
    end = _window_date(until, "until") if until is not None else generated_time
    if since is not None:
        start = _window_date(since, "since")
    elif days is not None:
        if _nonnegative_int(days) is None:
            raise ValueError("days must be a nonnegative integer")
        start = end - timedelta(days=days)
    else:
        start = None
    if start is not None and start > end:
        raise ValueError("since must precede or equal until")

    def includes(time):
        return unbounded if time is None else (start is None or start <= time) and time <= end

    return includes


def _retry_totals(items):
    actions = Counter(item["retry_action"] for item in items)
    wasted = [item for item in items if item["retry_action"] == "worker_same_commit_wasted"]
    durations = [item["duration_ms"] for item in items if item["duration_ms"] is not None]
    return {
        "retries": len(items),
        "direct_reverify_count": actions["direct_reverify_pass"] + actions["direct_reverify_fail"],
        "direct_reverify_pass_count": actions["direct_reverify_pass"],
        "same_commit_wasted_count": len(wasted),
        "same_commit_wasted_output_tokens": sum(item["output_tokens"] or 0 for item in wasted),
        "total_retry_output_tokens": sum(item["output_tokens"] or 0 for item in items),
        "timed_sample_count": sum(item["ts"] is not None for item in items),
        "duration_sample_count": len(durations),
        "unknown_duration_count": len(items) - len(durations),
        "total_retry_duration_ms": sum(durations),
    }


def _activity_counts(repos, runs, slices, rounds, items, includes):
    selected_rounds = {key for key, time in rounds.items() if includes(time)}
    selected_slices = {key for key, time in slices.items() if includes(time)} | {key[:3] for key in selected_rounds}
    selected_runs = {key for key, time in runs.items() if includes(time)} | {key[:2] for key in selected_slices}
    by_repo = []
    repo_items = defaultdict(list)
    for item in items:
        repo_items[item["repo_hash"]].append(item)
    counts = [Counter(key[0] for key in keys) for keys in (selected_runs, selected_slices, selected_rounds)]
    batches, slice_counts, round_counts = counts
    for repo_hash in sorted(batches, key=lambda key: (Path(repos[key]).name, key)):
        by_repo.append({
            "repo_hash": repo_hash, "repo_name": Path(repos[repo_hash]).name,
            "batches": batches[repo_hash], "slices": slice_counts[repo_hash], "rounds": round_counts[repo_hash],
            **_retry_totals(repo_items[repo_hash]),
        })
    return {
        "repos": len(by_repo), "batches": len(selected_runs), "slices": len(selected_slices),
        "rounds": len(selected_rounds),
    }, by_repo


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
    generated = datetime.now(timezone.utc).isoformat() if now is None else now
    includes = _time_window(days, since, until, _window_date(generated, "now"))
    directory = Path(log_dir or telemetry.get_log_dir()).expanduser()
    journal = _read_journal(directory)
    repos = _discover_repos(repo, journal, directory, config_dir, extra_repos)
    runs, slices, rounds, all_items = _merge_histories(repos, journal)
    items = [all_items[key] for key in sorted(all_items) if includes(rounds[key])]
    items.sort(key=lambda item: (item["ts"] is not None, _timestamp(item["ts"]) or _MIN_UTC), reverse=True)
    activity, by_repo = _activity_counts(repos, runs, slices, rounds, items, includes)
    all_runs = set(runs) | {key[:2] for key in rounds}
    dated_runs = {key for key, time in runs.items() if time is not None}
    dated_runs.update(key[:2] for timeline in (slices, rounds) for key, time in timeline.items() if time is not None)
    causes = Counter(item["trigger_cause"] for item in items)
    actions = Counter(item["retry_action"] for item in items)
    pairs = Counter((item["trigger_cause"], item["retry_action"]) for item in items)
    cascades = Counter(item["cascade_from"] for item in items if item["cascade_from"] in (
        "dirty_worktree_cache", "dirty_worktree_other",
    ) and item["trigger_cause"] == "stale_round_trailer_cascade")
    return {
        "schema": RETRY_REPORT_SCHEMA,
        "generated_at": generated,
        "window": {"days": days, "since": since, "until": until},
        "totals": {
            **activity, **_retry_totals(items),
            "unknown_timestamp_count": sum(item["ts"] is None for item in all_items.values()),
            "unknown_timestamp_runs": len(all_runs - dated_runs),
        },
        "by_trigger_cause": dict(sorted(causes.items())),
        "by_retry_action": dict(sorted(actions.items())),
        "by_cause_and_action": [
            {"trigger_cause": cause, "retry_action": action, "count": count}
            for (cause, action), count in sorted(pairs.items())
        ],
        "by_repo": by_repo,
        "cascade_chains": [
            {"cascade_from": cause, "trigger_cause": "stale_round_trailer_cascade", "count": count}
            for cause, count in sorted(cascades.items())
        ],
        "items": items,
    }


def render_retry_report_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Chinese Markdown summary from a build_retry_report() dict."""
    totals = _mapping(report.get("totals"))
    window = _mapping(report.get("window"))
    until = window.get("until") or report.get("generated_at")
    since = window.get("since")
    days = window.get("days")
    if since:
        window_text = f"统计窗口为 {since} 至 {until}。"
    elif days is not None:
        window_text = f"统计窗口为截至 {until} 的最近 {days} 天。"
    else:
        window_text = f"统计窗口截至 {until}，无起始日期。"
    samples = totals.get("duration_sample_count", 0)
    total_ms = totals.get("total_retry_duration_ms", 0)
    fallback_count = sum(row["ts_source"] == "run_created_fallback" for row in report.get("items", ()))
    lines = [
        "# BBX 重跑归因汇总", "", window_text, "",
        f"共记录 {totals.get('retries', 0)} 次重跑，覆盖 {totals.get('repos', 0)} 个仓库、"
        f"{totals.get('batches', 0)} 个批次、{totals.get('slices', 0)} 个切片和 {totals.get('rounds', 0)} 个已结束轮次。", "",
        f"直接复验 {totals.get('direct_reverify_count', 0)} 次，"
        f"其中 {totals.get('direct_reverify_pass_count', 0)} 次通过。每次直接复验省去一次模型派工。", "",
        f"同提交白派 {totals.get('same_commit_wasted_count', 0)} 次，"
        f"消耗 {totals.get('same_commit_wasted_output_tokens', 0)} 个已记录的输出 token。"
        f"重跑共记录 {totals.get('total_retry_output_tokens', 0)} 个输出 token。", "",
        "## 时间和时长样本", "",
        f"窗口内有时间戳的重跑 {totals.get('timed_sample_count', 0)} 次，"
        f"其中 {fallback_count} 次使用批次创建时间。"
        f"发现 {totals.get('unknown_timestamp_count', 0)} 次无时间戳的重跑，"
        f"有 {totals.get('unknown_timestamp_runs', 0)} 个批次缺少时间戳。", "",
        f"有效时长样本 {samples} 个，缺少时长 {totals.get('unknown_duration_count', 0)} 个。",
    ]
    if samples:
        lines[-1] += f"累计 {total_ms} 毫秒，平均 {total_ms / samples:.1f} 毫秒。"
    if totals.get("unknown_timestamp_count", 0) and (days is not None or since or window.get("until")):
        lines.extend(("", "无时间戳的重跑在窗口统计之外单列。"))
    pairs = report.get("by_cause_and_action") or ()
    lines.extend(("", "## 重跑原因与结果", ""))
    if pairs:
        lines.extend(("| 重跑原因 | 重跑动作与结果 | 次数 |", "| --- | --- | ---: |"))
        for row in pairs:
            cause = _CAUSE_LABELS[row["trigger_cause"]]
            action = _ACTION_LABELS[row["retry_action"]]
            lines.append(f"| {cause} | {action} | {row['count']} |")
    else:
        lines.append("窗口内无重跑样本。")
    chains = report.get("cascade_chains") or ()
    if chains:
        lines.extend(("", "## 级联提醒", ""))
        for chain in chains:
            cause = _CAUSE_LABELS[chain["cascade_from"]]
            lines.append(f"- {cause} → 旧轮次提交标记级联，记录 {chain['count']} 次。")
    repos = report.get("by_repo") or ()
    if repos:
        lines.extend(("", "## 按仓明细", "",
                      "| 仓库 | 批次 | 切片 | 轮次 | 重跑 | 直接复验通过／总数 | 同提交白派 | 白派输出 token |",
                      "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"))
        for row in repos:
            name = _excerpt(row["repo_name"]).replace("|", r"\|")
            lines.append(
                f"| {name} | {row['batches']} | {row['slices']} | {row['rounds']} | {row['retries']} | "
                f"{row['direct_reverify_pass_count']}／{row['direct_reverify_count']} | "
                f"{row['same_commit_wasted_count']} | {row['same_commit_wasted_output_tokens']} |"
            )
    return "\n".join(lines) + "\n"
