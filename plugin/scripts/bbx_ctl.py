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

import bbx_codex_pool  # noqa: E402
import bbx_schema  # noqa: E402
import telemetry_store  # noqa: E402
import triage_mailer  # noqa: E402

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
NET_SPEED_DEFAULT_BYTES = 1000000
NET_SPEED_DEFAULT_RTT_URL = "https://speed.cloudflare.com/__down?bytes=0"
NET_SPEED_DEFAULT_URL = f"https://speed.cloudflare.com/__down?bytes={NET_SPEED_DEFAULT_BYTES}"
NET_SPEED_RTT_SAMPLES = 3
EVENT_TAIL_MAX_BYTES = 1024 * 1024
EVENT_TAIL_CHUNK_BYTES = 65536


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
        turns.append({
            "role": _safe_enum(item.get("role"), LIVE_ROLES, "worker"),
            "effort": _safe_enum(item.get("effort"), efforts),
            "tier": _safe_enum(item.get("tier"), tiers),
            "readonly": bool(item.get("readonly")),
            "in_tool": bool(item.get("in_tool")),
            "elapsed_ms": _safe_int(item.get("elapsed_ms")),
            "gen_ms": _safe_int(item.get("gen_ms")),
            "output_tokens": _safe_int(item.get("output_tokens")),
            "tok_per_sec": round(_safe_float(item.get("tok_per_sec")), 2),
        })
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


def _collect_recent_codex_runs(repo_hash: str, limit: int = 20) -> Tuple[List[Dict[str, Any]], str]:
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
            resolved_tier = safe_m.get("resolved_tier", "")
            requested_tier = safe_m.get("requested_tier", "")
            tier = resolved_tier if resolved_tier and resolved_tier != "unknown" else requested_tier
            spawn_raw = safe_m.get("spawn_ms")
            pool_hit = safe_m.get("pool_hit")
            runs.append({
                "ts": _safe_iso_ts(ev.get("ts")),
                "action": action,
                "tok_per_sec": round(_safe_float(safe_m.get("tok_per_sec")), 2),
                "output_tokens": _safe_int(safe_m.get("output_tokens")),
                "duration_ms": _safe_int(ev.get("duration_ms")),
                "spawn_ms": round(_safe_float(spawn_raw), 1) if spawn_raw is not None else None,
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


def collect_throughput(workspace: str) -> Dict[str, Any]:
    repo_hash = telemetry_store.hash_repo(workspace) if workspace else "unscoped"
    live = collect_live_throughput()
    runs, history_state = _collect_recent_codex_runs(repo_hash, limit=20)
    tps_values = [r["tok_per_sec"] for r in runs if r["tok_per_sec"] > 0]
    dur_values = [r["duration_ms"] for r in runs if r["duration_ms"] > 0]
    hit_values = [r["pool_hit"] for r in runs if type(r["pool_hit"]) is bool]

    summary = {
        "sample_count": len(runs),
        "latest_tok_per_sec": runs[0]["tok_per_sec"] if runs else 0.0,
        "avg_tok_per_sec": round(sum(tps_values) / len(tps_values), 1) if tps_values else 0.0,
        "median_tok_per_sec": round(float(statistics.median(tps_values)), 1) if tps_values else 0.0,
        "avg_duration_ms": round(sum(dur_values) / len(dur_values)) if dur_values else 0,
        "pool_hit_rate": round(100.0 * sum(1 for h in hit_values if h) / len(hit_values), 1) if hit_values else None,
        "total_output_tokens": sum(r["output_tokens"] for r in runs),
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
        "recent_runs": runs[:10],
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


def _safe_legacy_bare_warning(value: object) -> str:
    if isinstance(value, str):
        value = value.strip()
        if "/" not in value and "\\" not in value:
            return value
    return "检测到旧版裸库配置。" if value else ""


def collect_status(
    workspace: str,
    ws_state: Optional[Dict[str, Any]] = None,
    *,
    include_speed: bool = True,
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
    status: Dict[str, Any] = {
        "has_workspace": has_ws,
        "workspace_name": (os.path.basename(ws_real) or "workspace") if has_ws else "未绑定项目文件夹",
        "repo_hash": telemetry_store.hash_repo(ws_real) if has_ws else "unscoped",
        "workspace_mode": mode,
        "paused": paused,
        "effective_mode": mode,
        "legacy_bare_warning": _safe_legacy_bare_warning(ws_state.get("legacy_bare_warning")),
        "paused_workspaces_count": _count_paused_workspaces(),
        "release_sha": detect_release_sha(),
        "timer_installed": check_timer_installed(),
        "api_configured": api_ready,
        "smtp_configured": smtp_ready,
        "open_count": 0,
        "uncertain_count": 0,
        "open_tickets": [],
        "atlas_modules": parse_workspace_atlas(ws_real) if has_ws else [],
        "slash_commands": SLASH_COMMANDS,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    if include_speed:
        status["speed_metrics"] = collect_throughput(ws_real)
    return status


def _safe_script_json(obj: Any, indent: Optional[int] = None) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, indent=indent)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _render_html(filename: str, status: Dict[str, Any]) -> str:
    template = Path(SCRIPT_DIR).parent / "sidecars" / "bbx_panel" / filename
    exported = {k: v for k, v in status.items() if k != "speed_metrics"}
    return template.read_text(encoding="utf-8").replace("__BBX_STATUS_JSON__", _safe_script_json(exported), 1)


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
        if name in ("status", "scan"):
            p.add_argument("--no-workspace", action="store_true")

    p_ui = sub.add_parser("render-ui")
    p_ui.add_argument("--workspace", default=os.getcwd())
    p_ui.add_argument("--inline-out", required=True)
    p_ui.add_argument("--pane-out", required=True)

    sub.add_parser("net-speed")
    sub.add_parser("speed-live")
    return ap


def main() -> None:
    args = build_parser().parse_args()
    no_ws = bool(getattr(args, "no_workspace", False))
    raw_ws = getattr(args, "workspace", "")
    ws = "" if (no_ws or not raw_ws) else os.path.realpath(os.path.expanduser(raw_ws))

    try:
        if args.cmd == "status":
            result = collect_status(ws)
        elif args.cmd in ("pause", "resume"):
            state = set_workspace_mode(ws, "paused" if args.cmd == "pause" else "active")
            result = collect_status(ws, ws_state=state)
        elif args.cmd == "scan":
            scan_res = triage_mailer.run_once()
            result = {"scan_result": scan_res, "status": collect_status(ws)}
        elif args.cmd == "net-speed":
            result = run_net_speed()
        elif args.cmd == "speed-live":
            result = collect_live_throughput()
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
