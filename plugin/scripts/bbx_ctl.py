#!/usr/bin/env python3
"""Workspace pause, resume, scan and sanitized panel status."""

import argparse
import datetime as dt
import json
import math
import os
import re
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
RUNTIME_DIR = os.path.realpath(os.path.join(SCRIPT_DIR, "..", "runtime"))
for _dir in (SCRIPT_DIR, RUNTIME_DIR):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

import bbx_atlas  # noqa: E402
import bbx_codex_pool  # noqa: E402
import bbx_schema  # noqa: E402
import telemetry_store  # noqa: E402
import triage_mailer  # noqa: E402
from bbx_hook_events import safe_model_name  # noqa: E402

try:
    from atlas_interfaces import parse_architecture_rows
except ImportError:
    parse_architecture_rows = None

# 注：原 /bbx-doctor 技能已归档至 plugin/skills_archived/bbx-doctor/SKILL.md.disabled（不再随全局插件加载）
SLASH_COMMANDS = [
    {
        "cmd": "/bbx-panel",
        "label": "项目控制台",
        "desc": "打开实时控制台，使用 pause / resume 暂停或恢复当前项目，使用 scan 巡检日志",
    },
    {
        "cmd": "/bbx-plan-max",
        "label": "Astra 计划审查",
        "desc": "按需调用只读 Astra Max 审查实施计划",
    },
]


def _state_is_paused(state: Dict[str, Any]) -> bool:
    paused = state.get("paused")
    if isinstance(paused, bool):
        return paused
    return "paused" in (state.get("workspace_mode"), state.get("effective_mode"), state.get("mode"))


def is_workspace_paused(workspace: str) -> bool:
    if not workspace:
        return False
    return _state_is_paused(bbx_schema.get_workspace_state(workspace, persist_migration=False))


def _count_paused_workspaces() -> int:
    cfg_dir = triage_mailer.get_config_dir()
    st_path = os.path.join(cfg_dir, "workspace_state.json")
    if not os.path.isfile(st_path):
        return 0
    try:
        with open(st_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        workspaces = data.get("workspaces") or {}
        if not isinstance(workspaces, dict):
            return 0
        count = 0
        for v in workspaces.values():
            if isinstance(v, dict) and _state_is_paused(v):
                count += 1
        return count
    except Exception:
        return 0


def set_workspace_mode(workspace: str, mode: str) -> Dict[str, Any]:
    if mode not in ("active", "paused"):
        raise ValueError(f"Unsupported mode: {mode!r}")
    return bbx_schema.set_workspace_pause(workspace, mode == "paused")


ATLAS_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")
ATLAS_SEPARATOR = re.compile(r":?-+:?")
ATLAS_HEADERS = {"module", "模块", "模块 id"}


def parse_workspace_atlas(workspace: str) -> List[Dict[str, str]]:
    if not workspace:
        return []
    if parse_architecture_rows is not None and (rows := parse_architecture_rows(workspace)):
        return rows
    root = Path(workspace).expanduser().resolve()
    atlas_path = root / "ARCHITECTURE.md"
    if not atlas_path.exists():
        atlas_path = root / "openspec" / "atlas.md"

    modules: List[Dict[str, str]] = []
    fence = ""
    last_module_line = None
    try:
        with atlas_path.open(encoding="utf-8", errors="replace") as atlas:
            for line_number, raw_line in enumerate(atlas, start=1):
                line = raw_line.strip()
                marker = ATLAS_FENCE.fullmatch(line)
                if fence:
                    if marker and marker[1].startswith(fence) and not marker[2]:
                        fence = ""
                    continue
                if raw_line.startswith(("    ", "\t")):
                    continue
                if marker:
                    fence = marker[1]
                    continue
                if not line.startswith("|"):
                    continue

                cells = [cell.strip() for cell in line[1:].removesuffix("|").split("|")]
                if len(cells) not in (4, 5):
                    continue
                if all(ATLAS_SEPARATOR.fullmatch(cell) for cell in cells):
                    # A Markdown separator identifies the immediately preceding row as a header.
                    if last_module_line == line_number - 1:
                        modules.pop()
                    continue
                columns = [cell.strip("`_*").strip() for cell in cells]
                module_id = columns[0]
                label = module_id.casefold()
                if not module_id or label in ATLAS_HEADERS or module_id.startswith("示例"):
                    continue
                if "module id" in label or "黑盒模块" in label:
                    continue
                status = columns[1] if len(columns) == 5 else ""
                only_does, never_does, flow = columns[-3:]
                modules.append({
                    "module_id": module_id[:64],
                    "status": status[:32],
                    "only_does": only_does[:160],
                    "never_does": never_does[:160],
                    "flow": flow[:160],
                })
                last_module_line = line_number
    except OSError:
        return []
    return modules


def detect_release_sha() -> str:
    plugin_root = os.path.realpath(os.path.join(SCRIPT_DIR, ".."))
    base = os.path.basename(plugin_root)
    if len(base) == 40 and all(c in "0123456789abcdef" for c in base):
        return base[:8]
    return "source"


def check_timer_installed(label: str = "com.gemini-codex.triage-mailer") -> bool:
    if os.environ.get("CODEX_BLACKBOX_CONFIG_DIR"):
        return False
    uid = os.getuid()
    res = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True)
    return res.returncode == 0


SPEED_ACTIONS = frozenset({
    "sol_worker_run",
    "astra_worker_run",
    "reviewer_run",
    "plan_audit_run",
    "pool_probe",
})
LIVE_ROLES = frozenset({"sol", "astra", "reviewer", "plan-audit", "worker"})
ACTION_MODEL_LABELS = {
    "sol_worker_run": "Codex Sol",
    "astra_worker_run": "Codex Astra",
    "reviewer_run": "Astra Review",
    "plan_audit_run": "Astra Plan",
    "pool_probe": "Pool Probe",
}
CONV_ID_RE = re.compile(r"^[0-9a-fA-F-]{8,64}$")
NET_SPEED_DEFAULT_BYTES = 1000000
NET_SPEED_DEFAULT_RTT_URL = "https://speed.cloudflare.com/__down?bytes=0"
NET_SPEED_DEFAULT_URL = f"https://speed.cloudflare.com/__down?bytes={NET_SPEED_DEFAULT_BYTES}"
NET_SPEED_RTT_SAMPLES = 3
EVENT_TAIL_MAX_BYTES = 1024 * 1024
EVENT_TAIL_CHUNK_BYTES = 65536
ROLLOUT_TAIL_MAX_BYTES = 32768
SUMMARY_SAMPLES = 20
PER_MODEL_SAMPLES = 20
TOTAL_SAMPLES = 60


def _safe_iso_ts(value: object) -> str:
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw or len(raw) > 40:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return ""
    return parsed.isoformat()


def _safe_enum(value: object, options: frozenset, default: str = "") -> str:
    return value if isinstance(value, str) and value in options else default


def _iter_jsonl_lines_reverse(
    path: Path,
    max_bytes: int = EVENT_TAIL_MAX_BYTES,
    chunk_size: int = EVENT_TAIL_CHUNK_BYTES,
):
    """Yield lines from EOF backwards without loading multi-MB logs into memory."""
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            budget = max_bytes
            carry = b""
            truncated = False
            while pos > 0 and budget > 0:
                step = min(chunk_size, pos, budget)
                pos -= step
                budget -= step
                fh.seek(pos)
                data = fh.read(step)
                buf = data + carry
                parts = buf.split(b"\n")
                carry = parts[0]
                for raw in reversed(parts[1:]):
                    if raw.strip():
                        yield raw.decode("utf-8", errors="replace")
            if pos > 0:
                truncated = True
            if carry.strip() and not truncated:
                yield carry.decode("utf-8", errors="replace")
    except OSError:
        return


def _safe_float(value: object, default: float = 0.0) -> float:
    if type(value) in (int, float) and math.isfinite(value) and value >= 0:
        return float(value)
    return default


def _safe_int(value: object, default: int = 0) -> int:
    if type(value) is int and value >= 0:
        return value
    return default


def _safe_cache_pct(value: object) -> Optional[float]:
    if type(value) in (int, float) and math.isfinite(value) and 0.0 <= value <= 100.0:
        return round(float(value), 1)
    return None


def _extract_rollout_cache_hit(rollout_path: object) -> Optional[float]:
    if not isinstance(rollout_path, str) or not rollout_path or "\0" in rollout_path:
        return None
    path = Path(rollout_path)
    try:
        if not path.is_file():
            return None
    except OSError:
        return None
    for raw_line in _iter_jsonl_lines_reverse(path, max_bytes=ROLLOUT_TAIL_MAX_BYTES, chunk_size=16384):
        if "token_count" not in raw_line:
            continue
        try:
            obj = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "event_msg":
            continue
        payload = obj.get("payload")
        if not isinstance(payload, dict) or payload.get("type") != "token_count":
            continue
        info = payload.get("info")
        if not isinstance(info, dict):
            continue
        usage = info.get("total_token_usage")
        if not isinstance(usage, dict):
            continue
        inp = _safe_int(usage.get("input_tokens"))
        cached = _safe_int(usage.get("cached_input_tokens"))
        if inp > 0:
            return round(100.0 * min(cached, inp) / inp, 1)
    return None


def _find_agy_data_dirs() -> List[Path]:
    if os.environ.get("CODEX_BLACKBOX_SELFTEST") == "1":
        override = os.environ.get("BBX_AGY_DATA_DIR", "").strip()
        return [Path(override)] if override else []
    candidates: List[Path] = []
    data_dir = os.environ.get("ANTIGRAVITY_EXECUTABLE_DATA_DIR", "").strip()
    if data_dir:
        cur = Path(data_dir)
        while cur != cur.parent:
            if cur.name == "sidecar_data":
                candidates.append(cur.parent)
                break
            cur = cur.parent
    default_dir = Path.home() / ".gemini" / "antigravity"
    if default_dir not in candidates:
        candidates.append(default_dir)
    return candidates


def _find_agy_transcript(conv_id: str) -> Optional[Path]:
    if not conv_id or not CONV_ID_RE.fullmatch(conv_id):
        return None
    for app_data in _find_agy_data_dirs():
        t_path = app_data / "brain" / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            if t_path.is_file():
                return t_path
        except OSError:
            continue
    return None


def _find_recent_agy_transcripts(limit: int = 5) -> List[Path]:
    found: List[Tuple[float, Path]] = []
    seen: set = set()
    for app_data in _find_agy_data_dirs():
        brain_dir = app_data / "brain"
        try:
            if not brain_dir.is_dir():
                continue
            for entry in brain_dir.iterdir():
                if not CONV_ID_RE.fullmatch(entry.name):
                    continue
                t_path = entry / ".system_generated" / "logs" / "transcript.jsonl"
                try:
                    st = t_path.stat()
                except OSError:
                    continue
                if st.st_size <= 0:
                    continue
                real = str(t_path.resolve())
                if real in seen:
                    continue
                seen.add(real)
                found.append((st.st_mtime, t_path))
        except OSError:
            continue
    found.sort(key=lambda item: item[0], reverse=True)
    return [p for _, p in found[:limit]]


def _read_tail_lines_forward(path: Path, max_bytes: int = EVENT_TAIL_MAX_BYTES) -> List[str]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            data = fh.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    return lines


def _parse_iso_dt(value: object) -> Optional[dt.datetime]:
    if not isinstance(value, str) or not value or len(value) > 40:
        return None
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_agy_transcript(t_path: Path, max_bytes: int = EVENT_TAIL_MAX_BYTES) -> List[Tuple[str, Dict[str, Any]]]:
    steps: List[Dict[str, Any]] = []
    for raw_line in _read_tail_lines_forward(t_path, max_bytes=max_bytes):
        if not raw_line.strip():
            continue
        try:
            obj = json.loads(raw_line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            steps.append(obj)

    parsed: List[Tuple[str, Dict[str, Any]]] = []
    for idx, step in enumerate(steps):
        if step.get("type") != "PLANNER_RESPONSE":
            continue
        model = safe_model_name(step.get("model"))
        if not model:
            continue
        out_tok = _safe_int(step.get("output_tokens"))
        in_tok = _safe_int(step.get("input_tokens"))
        cache_tok = _safe_int(step.get("cache_read_tokens"))
        if out_tok <= 0 and (in_tok + cache_tok) <= 0:
            continue
        total_in = in_tok + cache_tok
        cache_hit = round(100.0 * cache_tok / total_in, 1) if total_in > 0 else None

        tps = 0.0
        tool_calls = step.get("tool_calls")
        has_tools = isinstance(tool_calls, list) and len(tool_calls) > 0
        t0 = _parse_iso_dt(step.get("created_at"))
        if out_tok > 0 and has_tools and idx + 1 < len(steps):
            nxt = steps[idx + 1]
            if nxt.get("type") != "USER_INPUT":
                t1 = _parse_iso_dt(nxt.get("created_at"))
                if t0 is not None and t1 is not None:
                    dur = (t1 - t0).total_seconds()
                    if 0.5 <= dur <= 300.0:
                        tps = round(out_tok / dur, 2)

        sort_key = t0.isoformat() if t0 is not None else ""
        parsed.append((sort_key, {
            "source": "antigravity",
            "model": model,
            "tok_per_sec": tps,
            "output_tokens": out_tok,
            "cache_hit_rate": cache_hit,
            "ok": step.get("status") == "DONE",
        }))
    return parsed


def collect_antigravity_session(conv_id: str) -> Dict[str, Any]:
    empty = {
        "available": False,
        "scope": "none",
        "active_model": "",
        "runs": [],
        "summary": {"sample_count": 0, "avg_tok_per_sec": 0.0, "avg_cache_hit_rate": None, "total_output_tokens": 0},
    }
    raw_conv = (conv_id or "").strip()
    if raw_conv:
        t_path = _find_agy_transcript(raw_conv)
        if t_path is None:
            return empty
        pairs = _parse_agy_transcript(t_path, max_bytes=EVENT_TAIL_MAX_BYTES)
        runs = [run for _, run in reversed(pairs)]
        scope = "session"
    else:
        paths = _find_recent_agy_transcripts(limit=5)
        if not paths:
            return empty
        all_pairs: List[Tuple[str, int, Dict[str, Any]]] = []
        seq = 0
        for t_path in paths:
            for sort_key, run in _parse_agy_transcript(t_path, max_bytes=512 * 1024):
                seq += 1
                all_pairs.append((sort_key, seq, run))
        all_pairs.sort(key=lambda item: (item[0], item[1]), reverse=True)
        runs = [run for _, _, run in all_pairs]
        scope = "recent_local"

    recent = runs[:SUMMARY_SAMPLES]
    per_model: Dict[str, int] = {}
    sampled: List[Dict[str, Any]] = []
    for run in runs:
        if per_model.get(run["model"], 0) >= PER_MODEL_SAMPLES:
            continue
        per_model[run["model"]] = per_model.get(run["model"], 0) + 1
        sampled.append(run)
        if len(sampled) >= TOTAL_SAMPLES:
            break
    tps_vals = [r["tok_per_sec"] for r in recent if r["tok_per_sec"] > 0]
    hit_vals = [r["cache_hit_rate"] for r in recent if r["cache_hit_rate"] is not None]
    return {
        "available": bool(runs),
        "scope": scope,
        "active_model": recent[0]["model"] if recent else "",
        "runs": sampled,
        "summary": {
            "sample_count": len(recent),
            "avg_tok_per_sec": round(sum(tps_vals) / len(tps_vals), 1) if tps_vals else 0.0,
            "avg_cache_hit_rate": round(sum(hit_vals) / len(hit_vals), 1) if hit_vals else None,
            "total_output_tokens": sum(r["output_tokens"] for r in recent),
        },
    }


def _query_pool_live_turns(timeout: float = 0.3) -> Tuple[str, int, float, List[Dict[str, Any]]]:
    cfg_dir = Path(triage_mailer.get_config_dir())
    state_path = cfg_dir / bbx_codex_pool.STATE
    try:
        has_state_file = state_path.is_file()
    except OSError:
        return "unavailable", 0, 0.0, []
    if not has_state_file:
        return "idle", 0, 0.0, []
    try:
        payload = bbx_codex_pool.control(cfg_dir, "status", timeout=timeout)
    except Exception:
        return "unavailable", 0, 0.0, []
    if not isinstance(payload, dict) or not payload.get("running"):
        return "unavailable", 0, 0.0, []
    raw_turns = payload.get("live_turns")
    if not isinstance(raw_turns, list):
        return "ready", 0, 0.0, []
    efforts = frozenset(telemetry_store.PROBE_ENUMS["effort"])
    tiers = frozenset(telemetry_store.PROBE_ENUMS["resolved_tier"])
    turns: List[Dict[str, Any]] = []
    for item in raw_turns:
        if not isinstance(item, dict):
            continue
        turn = {
            "role": _safe_enum(item.get("role"), LIVE_ROLES, "worker"),
            "effort": _safe_enum(item.get("effort"), efforts),
            "tier": _safe_enum(item.get("tier"), tiers),
            "readonly": bool(item.get("readonly")),
            "in_tool": bool(item.get("in_tool")),
            "elapsed_ms": _safe_int(item.get("elapsed_ms")),
            "gen_ms": _safe_int(item.get("gen_ms")),
            "output_tokens": _safe_int(item.get("output_tokens")),
            "tok_per_sec": round(_safe_float(item.get("tok_per_sec")), 2),
            "cache_hit_rate": _safe_cache_pct(item.get("cache_hit_rate")),
        }
        if turn["role"] == "reviewer":
            probe = item.get("metrics")
            model = safe_model_name(item.get("model"))
            if not model and isinstance(probe, dict):
                model = safe_model_name(probe.get("model"))
            if model:
                turn["model"] = model
        turns.append(turn)
    live_count = len(turns)
    live_tok_per_sec = round(sum(t["tok_per_sec"] for t in turns), 2)
    return "ready", live_count, live_tok_per_sec, turns[:8]


def collect_live_throughput() -> Dict[str, Any]:
    pool_state, live_count, live_tok_per_sec, live_turns = _query_pool_live_turns()
    return {
        "pool_state": pool_state,
        "pool_running": pool_state == "ready",
        "live_count": live_count,
        "live_tok_per_sec": live_tok_per_sec,
        "live_turns": live_turns,
    }


def _collect_recent_codex_runs(
    repo_hash: str,
    limit: int = 60,
    per_model_cap: int = 20,
    rollout_reads: int = 12,
) -> Tuple[List[Dict[str, Any]], str]:
    events_dir = Path(telemetry_store.get_log_dir()) / "events"
    try:
        if not events_dir.exists():
            return [], "ok"
        if not events_dir.is_dir():
            return [], "unreadable"
        files = sorted(
            (p for p in events_dir.iterdir() if p.is_file() and p.suffix == ".jsonl"),
            key=lambda p: p.name,
            reverse=True,
        )[:3]
    except OSError:
        return [], "unreadable"
    runs: List[Dict[str, Any]] = []
    per_model: Dict[str, int] = {}
    rollout_budget = rollout_reads
    saw_truncated = False
    for path in files:
        try:
            if path.stat().st_size > EVENT_TAIL_MAX_BYTES:
                saw_truncated = True
        except OSError:
            continue
        for raw_line in _iter_jsonl_lines_reverse(path):
            if not any(act in raw_line for act in SPEED_ACTIONS):
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            action = ev.get("action")
            metrics = ev.get("metrics")
            if not isinstance(action, str) or action not in SPEED_ACTIONS or not isinstance(metrics, dict):
                continue
            safe_m = telemetry_store.project_probe_metrics(metrics)
            model = safe_m.get("model") if action == "reviewer_run" else None
            label = f"{model} Review" if model else ACTION_MODEL_LABELS[action]
            if per_model.get(label, 0) >= per_model_cap:
                continue
            per_model[label] = per_model.get(label, 0) + 1
            resolved_tier = safe_m.get("resolved_tier", "")
            requested_tier = safe_m.get("requested_tier", "")
            tier = resolved_tier if resolved_tier and resolved_tier != "unknown" else requested_tier
            spawn_raw = safe_m.get("spawn_ms")
            pool_hit = safe_m.get("pool_hit")
            cache_hit = _safe_cache_pct(safe_m.get("cache_hit_rate"))
            if cache_hit is None:
                in_tok = _safe_int(safe_m.get("input_tokens"))
                cached_tok = _safe_int(safe_m.get("cached_input_tokens"))
                if in_tok > 0:
                    cache_hit = round(100.0 * min(cached_tok, in_tok) / in_tok, 1)
                elif rollout_budget > 0:
                    local_only = ev.get("local_only")
                    if isinstance(local_only, dict) and local_only.get("codex_rollout"):
                        rollout_budget -= 1
                        cache_hit = _extract_rollout_cache_hit(local_only.get("codex_rollout"))
            runs.append({
                "source": "codex",
                "model": label,
                "ts": _safe_iso_ts(ev.get("ts")),
                "action": action,
                "tok_per_sec": round(_safe_float(safe_m.get("tok_per_sec")), 2),
                "output_tokens": _safe_int(safe_m.get("output_tokens")),
                "duration_ms": _safe_int(ev.get("duration_ms")),
                "spawn_ms": round(_safe_float(spawn_raw), 1) if spawn_raw is not None else None,
                "cache_hit_rate": cache_hit,
                "effort": safe_m.get("effort", ""),
                "tier": tier,
                "pool_hit": pool_hit if type(pool_hit) is bool else None,
                "ok": ev.get("exit_code") == 0,
                "current_repo": bool(repo_hash and repo_hash != "unscoped" and ev.get("repo_hash") == repo_hash),
            })
            if len(runs) >= limit:
                return runs, "ok"
    history_state = "truncated_empty" if (not runs and saw_truncated) else "ok"
    return runs, history_state


def collect_throughput(workspace: str, conversation_id: str = "") -> Dict[str, Any]:
    repo_hash = telemetry_store.hash_repo(workspace) if workspace else "unscoped"
    live = collect_live_throughput()
    runs, history_state = _collect_recent_codex_runs(repo_hash)
    recent = runs[:SUMMARY_SAMPLES]
    tps_values = [r["tok_per_sec"] for r in recent if r["tok_per_sec"] > 0]
    dur_values = [r["duration_ms"] for r in recent if r["duration_ms"] > 0]
    hit_values = [r["pool_hit"] for r in recent if type(r["pool_hit"]) is bool]
    cache_values = [r["cache_hit_rate"] for r in recent if r["cache_hit_rate"] is not None]

    summary = {
        "sample_count": len(recent),
        "latest_tok_per_sec": recent[0]["tok_per_sec"] if recent else 0.0,
        "avg_tok_per_sec": round(sum(tps_values) / len(tps_values), 1) if tps_values else 0.0,
        "median_tok_per_sec": round(float(statistics.median(tps_values)), 1) if tps_values else 0.0,
        "avg_duration_ms": round(sum(dur_values) / len(dur_values)) if dur_values else 0,
        "avg_cache_hit_rate": round(sum(cache_values) / len(cache_values), 1) if cache_values else None,
        "pool_hit_rate": round(100.0 * sum(1 for h in hit_values if h) / len(hit_values), 1) if hit_values else None,
        "total_output_tokens": sum(r["output_tokens"] for r in recent),
    }
    return {
        "scope": "all_local",
        "pool_state": live["pool_state"],
        "pool_running": live["pool_running"],
        "live_count": live["live_count"],
        "live_tok_per_sec": live["live_tok_per_sec"],
        "live_turns": live["live_turns"],
        "history_state": history_state,
        "summary": summary,
        "recent_runs": runs,
        "agy_session": collect_antigravity_session(conversation_id),
    }


def _parse_curl_probe_line(line: str) -> Optional[Tuple[int, float, float, float, int]]:
    parts = line.strip().split()
    if len(parts) != 5:
        return None
    try:
        http_code = int(parts[0])
        connect_sec = float(parts[1])
        ttfb_sec = float(parts[2])
        speed_bps = float(parts[3])
        size_bytes = int(float(parts[4]))
    except ValueError:
        return None
    if not all(math.isfinite(v) and v >= 0 for v in (connect_sec, ttfb_sec, speed_bps)) or size_bytes < 0:
        return None
    return http_code, connect_sec, ttfb_sec, speed_bps, size_bytes


def run_net_speed(url: Optional[str] = None, timeout_sec: float = 10.0) -> Dict[str, Any]:
    selftest = os.environ.get("CODEX_BLACKBOX_SELFTEST") == "1"
    env_url = os.environ.get("BBX_NET_SPEED_URL", "").strip() if selftest else ""
    target = (url or env_url or NET_SPEED_DEFAULT_URL).strip()
    if not target.startswith("https://") and not (selftest and target.startswith("http://")):
        return {"ok": False, "error": "NET_SPEED_INVALID_URL"}
    rtt_url = NET_SPEED_DEFAULT_RTT_URL if target == NET_SPEED_DEFAULT_URL else target
    curl_bin = "/usr/bin/curl" if os.path.isfile("/usr/bin/curl") else "curl"
    proto = "=http,https" if selftest else "=https"
    probe_urls = [rtt_url] * (1 + NET_SPEED_RTT_SAMPLES) + [target]
    cmd = [
        curl_bin,
        "-q",
        "-sS",
        "--proto",
        proto,
        "--max-time",
        str(max(1, int(timeout_sec))),
        "-w",
        "%{http_code} %{time_connect} %{time_starttransfer} %{speed_download} %{size_download}\n",
    ]
    for probe_url in probe_urls:
        cmd.extend(["-o", os.devnull, probe_url])
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_sec + 2.0,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "NET_SPEED_TIMEOUT"}
    except OSError:
        return {"ok": False, "error": "NET_SPEED_UNAVAILABLE"}

    if proc.returncode != 0:
        return {"ok": False, "error": "NET_SPEED_TIMEOUT" if proc.returncode == 28 else "NET_SPEED_FAILED"}

    raw_lines = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()]
    expected_lines = len(probe_urls)
    if len(raw_lines) != expected_lines:
        return {"ok": False, "error": "NET_SPEED_PARSE_FAILED"}
    parsed = [_parse_curl_probe_line(ln) for ln in raw_lines]
    if any(item is None for item in parsed):
        return {"ok": False, "error": "NET_SPEED_PARSE_FAILED"}

    min_bytes = NET_SPEED_DEFAULT_BYTES if target == NET_SPEED_DEFAULT_URL else 1
    for code, _, _, _, _ in parsed:
        if code < 200 or code >= 300:
            return {"ok": False, "error": "NET_SPEED_HTTP_ERROR"}

    _, cold_connect, cold_ttfb, _, _ = parsed[0]
    warm_rtts_ms = [item[2] * 1000.0 for item in parsed[1:-1]]
    _, _, _, down_bps, down_bytes = parsed[-1]
    if down_bytes < min_bytes:
        return {"ok": False, "error": "NET_SPEED_HTTP_ERROR"}

    rtt_median = round(float(statistics.median(warm_rtts_ms)), 1)
    rtt_jitter = round(max(warm_rtts_ms) - min(warm_rtts_ms), 1)
    target_host = (urlsplit(target).hostname or "cloudflare")[:64]

    return {
        "ok": True,
        "rtt_ms": rtt_median,
        "rtt_jitter_ms": rtt_jitter,
        "ttfb_ms": round(cold_ttfb * 1000.0, 1),
        "connect_ms": round(cold_connect * 1000.0, 1),
        "down_mbps": round(down_bps * 8.0 / 1_000_000.0, 2),
        "bytes": down_bytes,
        "target": target_host,
        "tested_at": dt.datetime.now().astimezone().strftime("%H:%M:%S"),
    }


UI_PREFS_FILE = "panel_prefs.json"
UI_FONT_PRESETS = ("system", "sf", "pingfang", "helvetica", "mono", "custom")
UI_FONT_SIZE_MIN = 11
UI_FONT_SIZE_MAX = 16
UI_FONT_SIZE_DEFAULT = 13
UI_FONT_CUSTOM_RE = re.compile(r"^[A-Za-z0-9 _\-,.'\"\u4e00-\u9fff]{0,80}$")
UI_PREFS_DEFAULT: Dict[str, Any] = {"font": "system", "font_custom": "", "font_size": UI_FONT_SIZE_DEFAULT}


def normalize_ui_prefs(raw: object) -> Dict[str, Any]:
    prefs = dict(UI_PREFS_DEFAULT)
    if not isinstance(raw, dict):
        return prefs
    font = raw.get("font")
    if isinstance(font, str) and font in UI_FONT_PRESETS:
        prefs["font"] = font
    custom = raw.get("font_custom")
    if isinstance(custom, str):
        custom = custom.strip()
        if UI_FONT_CUSTOM_RE.fullmatch(custom):
            prefs["font_custom"] = custom
    if prefs["font"] == "custom" and not prefs["font_custom"]:
        prefs["font"] = "system"
    size = raw.get("font_size")
    if type(size) in (int, float) and math.isfinite(size):
        prefs["font_size"] = int(min(UI_FONT_SIZE_MAX, max(UI_FONT_SIZE_MIN, round(size))))
    return prefs


def load_ui_prefs() -> Dict[str, Any]:
    path = Path(bbx_schema.get_config_dir()) / UI_PREFS_FILE
    try:
        return normalize_ui_prefs(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return dict(UI_PREFS_DEFAULT)


def save_ui_prefs(raw: object) -> Dict[str, Any]:
    prefs = normalize_ui_prefs(raw)
    path = os.path.join(bbx_schema.get_config_dir(), UI_PREFS_FILE)
    bbx_schema._atomic_write_json(path, prefs)
    return prefs


def collect_status(
    workspace: str,
    ws_state: Optional[Dict[str, Any]] = None,
    *,
    include_speed: bool = True,
    conversation_id: str = "",
) -> Dict[str, Any]:
    has_ws = bool((workspace or "").strip())
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if has_ws else ""
    if not has_ws:
        ws_state = {}
    elif ws_state is None:
        ws_state = bbx_schema.get_workspace_state(ws_real, persist_migration=True)
    paused = _state_is_paused(ws_state)
    mode = ("paused" if paused else "active") if has_ws else "unscoped"

    cfg_dir = triage_mailer.get_config_dir()
    env_path = triage_mailer.ensure_triage_env_template(cfg_dir)
    cfg = triage_mailer.load_env_file(env_path)
    api_ready = bool((cfg.get("TRIAGE_API_BASE") or "").strip() and (cfg.get("TRIAGE_API_KEY") or "").strip())
    smtp_ready = bool((cfg.get("SMTP_HOST") or "").strip() and (cfg.get("ALERT_TO_EMAIL") or "").strip())

    # UI 全面静默：异常工单不再暴露到日常面板，由后台邮件通知 + 专用排障会话/自动化集中处理
    atlas_modules = parse_workspace_atlas(ws_real) if has_ws else []
    status: Dict[str, Any] = {
        "has_workspace": has_ws,
        "workspace_name": (os.path.basename(ws_real) or "workspace") if has_ws else "未绑定项目文件夹",
        "repo_hash": telemetry_store.hash_repo(ws_real) if has_ws else "unscoped",
        "workspace_mode": mode,
        "paused": paused,
        "autopilot": ws_state.get("autopilot") is True,
        "effective_mode": mode,
        "paused_workspaces_count": _count_paused_workspaces(),
        "release_sha": detect_release_sha(),
        "timer_installed": check_timer_installed(),
        "api_configured": api_ready,
        "smtp_configured": smtp_ready,
        "open_count": 0,
        "uncertain_count": 0,
        "open_tickets": [],
        "atlas_modules": atlas_modules,
        "atlas_graph": bbx_atlas.build_atlas_graph(ws_real, atlas_modules) if has_ws else bbx_atlas.empty_graph(),
        "slash_commands": SLASH_COMMANDS,
        "ui_prefs": load_ui_prefs(),
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    if include_speed:
        status["speed_metrics"] = collect_throughput(ws_real, conversation_id=conversation_id)
    return status


def _safe_script_json(obj: Any, indent: Optional[int] = None) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, indent=indent)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _render_html(filename: str, status: Dict[str, Any]) -> str:
    panel_dir = Path(SCRIPT_DIR).parent / "sidecars" / "bbx_panel"
    common_fields = ("workspace_name", "has_workspace", "release_sha", "paused", "autopilot", "slash_commands")
    fields = ("timer_installed", "smtp_configured", "api_configured") if filename == "inline.html" else (
        "generated_at", "atlas_graph",
    )
    exported = {key: status[key] for key in (*common_fields, *fields) if key in status}
    if filename == "inline.html":
        atlas = status.get("atlas_graph") or {}
        exported["atlas_summary"] = {
            "layer_count": len(atlas.get("layers", ())),
            "node_count": len(atlas.get("nodes", ())),
            "pruned_count": atlas.get("pruned_count", 0),
        }
    html = (panel_dir / filename).read_text(encoding="utf-8")
    if "__BBX_ATLAS_VIEW_JS__" in html:
        view_js = (panel_dir / "atlas_view.js").read_text(encoding="utf-8").replace("</", "<\\/")
        html = html.replace("__BBX_ATLAS_VIEW_JS__", view_js, 1)
    return html.replace("__BBX_STATUS_JSON__", _safe_script_json(exported), 1)


def build_inline_html(status: Dict[str, Any]) -> str:
    return _render_html("inline.html", status)


def build_side_pane_html(status: Dict[str, Any]) -> str:
    return _render_html("pane.html", status)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name in ("status", "pause", "resume", "scan"):
        p = sub.add_parser(name)
        p.add_argument("--workspace", default=os.getcwd())
        p.add_argument("--conversation-id", default="")
        if name in ("status", "scan"):
            p.add_argument("--no-workspace", action="store_true")

    p_auto = sub.add_parser("autopilot")
    p_auto.add_argument("--workspace", default=os.getcwd())
    p_auto.add_argument("--state", choices=("on", "off", "toggle", "status"), default="toggle")

    p_ui = sub.add_parser("render-ui")
    p_ui.add_argument("--workspace", default=os.getcwd())
    p_ui.add_argument("--inline-out", required=True)
    p_ui.add_argument("--pane-out", required=True)

    sub.add_parser("net-speed")
    sub.add_parser("speed-live")
    p_prefs = sub.add_parser("prefs")
    p_prefs.add_argument("--set-json", default=None)
    return ap


def main() -> None:
    args = build_parser().parse_args()
    no_ws = bool(getattr(args, "no_workspace", False))
    raw_ws = getattr(args, "workspace", "")
    ws = "" if (no_ws or not raw_ws) else os.path.realpath(os.path.expanduser(raw_ws))
    conv_id = str(getattr(args, "conversation_id", "") or "").strip()

    try:
        if args.cmd == "status":
            result = collect_status(ws, conversation_id=conv_id)
        elif args.cmd in ("pause", "resume"):
            state = set_workspace_mode(ws, "paused" if args.cmd == "pause" else "active")
            result = collect_status(ws, ws_state=state, conversation_id=conv_id)
        elif args.cmd == "autopilot":
            if args.state == "status":
                result = bbx_schema.get_workspace_state(ws, persist_migration=False)
            else:
                result = bbx_schema.set_workspace_autopilot(ws, {"on": True, "off": False, "toggle": None}[args.state])
        elif args.cmd == "scan":
            scan_res = triage_mailer.run_once()
            result = {"scan_result": scan_res, "status": collect_status(ws, conversation_id=conv_id)}
        elif args.cmd == "net-speed":
            result = run_net_speed()
        elif args.cmd == "speed-live":
            result = collect_live_throughput()
        elif args.cmd == "prefs":
            if args.set_json is None:
                result = {"prefs": load_ui_prefs()}
            else:
                try:
                    raw = json.loads(args.set_json)
                except ValueError:
                    raise ValueError("Invalid prefs JSON")
                result = {"prefs": save_ui_prefs(raw)}
        elif args.cmd == "render-ui":
            st = collect_status(ws, include_speed=False)
            for out_p, content in ((args.inline_out, build_inline_html(st)), (args.pane_out, build_side_pane_html(st))):
                abs_out = os.path.abspath(os.path.expanduser(out_p))
                os.makedirs(os.path.dirname(abs_out), exist_ok=True)
                with open(abs_out, "w", encoding="utf-8") as f:
                    f.write(content)
            result = {
                "status": st,
                "inline_out": os.path.basename(args.inline_out),
                "pane_out": os.path.basename(args.pane_out),
            }
        print(_safe_script_json(result, indent=2))
    except (bbx_schema.SchemaError, ValueError) as exc:
        code = getattr(exc, "exit_code", 64)
        sys.stderr.write(f"BBX_CTL_ERR: {exc}\n")
        sys.exit(code)


if __name__ == "__main__":
    main()
