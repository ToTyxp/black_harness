#!/usr/bin/env python3
"""Workspace pause, resume, scan and sanitized panel status."""

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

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


def _safe_legacy_bare_warning(value: object) -> str:
    if isinstance(value, str):
        value = value.strip()
        if "/" not in value and "\\" not in value:
            return value
    return "检测到旧版裸库配置。" if value else ""


def collect_status(workspace: str, ws_state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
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
    return {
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


def _safe_script_json(obj: Any, indent: Optional[int] = None) -> str:
    return (
        json.dumps(obj, ensure_ascii=False, indent=indent)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


def _render_html(filename: str, status: Dict[str, Any]) -> str:
    template = Path(SCRIPT_DIR).parent / "sidecars" / "bbx_panel" / filename
    return template.read_text(encoding="utf-8").replace("__BBX_STATUS_JSON__", _safe_script_json(status), 1)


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
    return ap


def main() -> None:
    args = build_parser().parse_args()
    no_ws = bool(getattr(args, "no_workspace", False))
    ws = "" if no_ws else os.path.realpath(os.path.expanduser(args.workspace))

    try:
        if args.cmd == "status":
            result = collect_status(ws)
        elif args.cmd in ("pause", "resume"):
            state = set_workspace_mode(ws, "paused" if args.cmd == "pause" else "active")
            result = collect_status(ws, ws_state=state)
        elif args.cmd == "scan":
            scan_res = triage_mailer.run_once()
            result = {"scan_result": scan_res, "status": collect_status(ws)}
        elif args.cmd == "render-ui":
            st = collect_status(ws)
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
