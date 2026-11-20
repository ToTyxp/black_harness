#!/usr/bin/env python3
"""Codex-Blackbox V7.0 interactive control plane & Generative UI renderer (/bbx-panel).

Capabilities:
1. Orthogonal per-workspace state (`governance_mode`: agile|strict, `paused`: bool, `mode_epoch`: int)
   persisted atomically in 0600 `~/.config/codex-blackbox/workspace_state.json` under shared flock:
   - Brand-new unmarked workspaces default to `agile`; legacy contract workspaces preserve `strict`.
   - Bidirectional `set-mode` (`agile <-> strict`) verifies & aligns authoritative trunk tips.
   - `approve-candidate` issues explicit human sign-off receipts bound to `(B0_SHA, C_SHA)` for `strict` mode.
2. Strictly sanitized status aggregation (boolean flags, integer counts, enum ticket summaries,
   40-hex candidate SHAs — zero secrets, zero raw error text, zero full local paths).
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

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
        "label": "总控看板与档位切换",
        "desc": "打开实时控制台，支持 agile / strict 双模切换、pause / resume 启停、scan 巡检与严格档候选放行",
    },
    {
        "cmd": "/bbx-plan-max",
        "label": "Astra 重装审计划",
        "desc": "仅在显式需要时唤醒只读 GPT-6.2 Astra Max 审查实施计划 P0/P1 阻断项（最多 2 轮收敛）",
    },
]


def is_workspace_paused(workspace: str) -> bool:
    if not workspace:
        return False
    st = bbx_schema.get_workspace_state(workspace, persist_migration=False)
    return bool(st.get("paused"))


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
            if isinstance(v, dict) and (v.get("paused") is True or v.get("mode") == "paused"):
                count += 1
        return count
    except Exception:
        return 0


def set_workspace_mode(workspace: str, mode: str, bare_repo: str = "") -> Dict[str, Any]:
    if mode == "paused":
        return bbx_schema.set_workspace_pause(workspace, True)
    if mode == "active":
        return bbx_schema.set_workspace_pause(workspace, False)
    if mode in ("agile", "strict"):
        return bbx_schema.sync_and_switch_governance_mode(workspace, mode, bare_repo=bare_repo)
    raise ValueError(f"Unsupported mode: {mode!r}")


def approve_strict_candidate(workspace: str, candidate_sha: str, b0_sha: str, note: str = "") -> Dict[str, Any]:
    if not bbx_schema.HEX40_RE.match(candidate_sha) or not bbx_schema.HEX40_RE.match(b0_sha):
        raise ValueError("candidate_sha and b0_sha must be 40-char hex commit SHAs")
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    common_git = bbx_schema._repo_common_git(ws_real)
    if not common_git:
        raise ValueError("Workspace is not a valid git repository")
    cand_dir = os.path.join(common_git, "gate-receipts", "candidates")
    manifest_p = os.path.join(cand_dir, f"{candidate_sha}.manifest.json")
    test_p = os.path.join(cand_dir, f"{candidate_sha}.test.json")
    if not os.path.isfile(manifest_p) or not os.path.isfile(test_p):
        raise ValueError("Candidate must have verified manifest and test receipt before approval")
    manifest = json.load(open(manifest_p, encoding="utf-8"))
    test_rec = json.load(open(test_p, encoding="utf-8"))
    if manifest.get("b0_sha") != b0_sha or test_rec.get("status") != "PASS":
        raise ValueError("Candidate baseline mismatch or tests not PASS")
    payload = {
        "schema_version": 2,
        "candidate_sha": candidate_sha,
        "b0_sha": b0_sha,
        "approved": True,
        "note": (note or "")[:240],
        "recorded_at": dt.datetime.now(dt.timezone.utc).isoformat(),
    }
    bbx_schema._atomic_write_json(os.path.join(cand_dir, f"{candidate_sha}.human.json"), payload)
    return {"approved_candidate": candidate_sha, "b0_sha": b0_sha}


def list_pending_candidates(workspace: str) -> List[Dict[str, Any]]:
    if not workspace:
        return []
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    common_git = bbx_schema._repo_common_git(ws_real)
    if not common_git:
        return []
    cand_dir = os.path.join(common_git, "gate-receipts", "candidates")
    if not os.path.isdir(cand_dir):
        return []
    items: List[Dict[str, Any]] = []
    try:
        for fn in sorted(os.listdir(cand_dir), reverse=True):
            if not fn.endswith(".manifest.json"):
                continue
            m = json.load(open(os.path.join(cand_dir, fn), encoding="utf-8"))
            csha = str(m.get("candidate_sha") or "")
            b0 = str(m.get("b0_sha") or "")
            if not bbx_schema.HEX40_RE.match(csha) or not bbx_schema.HEX40_RE.match(b0):
                continue
            test_p = os.path.join(cand_dir, f"{csha}.test.json")
            hum_p = os.path.join(cand_dir, f"{csha}.human.json")
            test_ok = os.path.isfile(test_p) and json.load(open(test_p, encoding="utf-8")).get("status") == "PASS"
            hum_ok = os.path.isfile(hum_p) and json.load(open(hum_p, encoding="utf-8")).get("approved") is True
            items.append({
                "candidate_sha": csha,
                "b0_sha": b0,
                "module_count": len(m.get("modules") or []),
                "commit_count": len(m.get("linear_chain") or []),
                "test_passed": bool(test_ok),
                "human_approved": bool(hum_ok),
            })
            if len(items) >= 5:
                break
    except Exception:
        return []
    return items


def parse_workspace_atlas(workspace: str) -> List[Dict[str, str]]:
    if not workspace:
        return []
    atlas_path = os.path.join(os.path.realpath(os.path.expanduser(workspace)), "openspec", "atlas.md")
    if not os.path.isfile(atlas_path):
        return []
    modules: List[Dict[str, str]] = []
    try:
        with open(atlas_path, "r", encoding="utf-8", errors="replace") as f:
            for raw_ln in f:
                ln = raw_ln.strip()
                if not ln.startswith("|") or ln.startswith("| :---") or "Module ID" in ln:
                    continue
                cols = [c.strip().strip("`").strip("_").strip() for c in ln.split("|")[1:-1]]
                if len(cols) >= 5 and cols[0] and not cols[0].startswith("示例"):
                    modules.append(
                        {
                            "module_id": cols[0][:64],
                            "status": cols[1][:32],
                            "only_does": cols[2][:160],
                            "never_does": cols[3][:160],
                            "flow": cols[4][:160],
                        }
                    )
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


def collect_status(workspace: str) -> Dict[str, Any]:
    has_ws = bool((workspace or "").strip())
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if has_ws else ""
    ws_state = bbx_schema.get_workspace_state(ws_real, persist_migration=True) if has_ws else {
        "governance_mode": "unscoped",
        "paused": False,
        "mode_epoch": 0,
        "effective_mode": "unscoped",
        "workspace_mode": "unscoped",
    }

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
        "workspace_mode": ws_state["workspace_mode"],
        "governance_mode": ws_state["governance_mode"],
        "paused": bool(ws_state["paused"]),
        "effective_mode": ws_state["effective_mode"],
        "mode_epoch": int(ws_state.get("mode_epoch") or 0),
        "paused_workspaces_count": _count_paused_workspaces(),
        "release_sha": detect_release_sha(),
        "timer_installed": check_timer_installed(),
        "api_configured": api_ready,
        "smtp_configured": smtp_ready,
        "open_count": 0,
        "uncertain_count": 0,
        "open_tickets": [],
        "pending_candidates": list_pending_candidates(ws_real) if has_ws else [],
        "atlas_modules": parse_workspace_atlas(ws_real) if has_ws else [],
        "slash_commands": SLASH_COMMANDS,
        "generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


def _safe_script_json(obj: Any) -> str:
    return (
        json.dumps(obj, ensure_ascii=False)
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

    p_mode = sub.add_parser("set-mode")
    p_mode.add_argument("--workspace", default=os.getcwd())
    p_mode.add_argument("--mode", choices=["agile", "strict"], required=True)
    p_mode.add_argument("--bare-repo", default="")

    p_app = sub.add_parser("approve-candidate")
    p_app.add_argument("--workspace", default=os.getcwd())
    p_app.add_argument("--candidate-sha", required=True)
    p_app.add_argument("--b0-sha", required=True)
    p_app.add_argument("--note", default="")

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
            print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
        elif args.cmd == "pause":
            set_workspace_mode(ws, "paused")
            print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
        elif args.cmd == "resume":
            set_workspace_mode(ws, "active")
            print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
        elif args.cmd == "set-mode":
            set_workspace_mode(ws, args.mode, bare_repo=args.bare_repo)
            print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
        elif args.cmd == "approve-candidate":
            res = approve_strict_candidate(ws, args.candidate_sha, args.b0_sha, note=args.note)
            print(json.dumps({"approval": res, "status": collect_status(ws)}, ensure_ascii=False, indent=2))
        elif args.cmd == "scan":
            scan_res = triage_mailer.run_once()
            print(json.dumps({"scan_result": scan_res, "status": collect_status(ws)}, ensure_ascii=False, indent=2))
        elif args.cmd == "render-ui":
            st = collect_status(ws)
            for out_p, content in ((args.inline_out, build_inline_html(st)), (args.pane_out, build_side_pane_html(st))):
                abs_out = os.path.abspath(os.path.expanduser(out_p))
                os.makedirs(os.path.dirname(abs_out), exist_ok=True)
                with open(abs_out, "w", encoding="utf-8") as f:
                    f.write(content)
            print(json.dumps({"status": st, "inline_out": args.inline_out, "pane_out": args.pane_out}, ensure_ascii=False, indent=2))
    except (bbx_schema.SchemaError, ValueError) as exc:
        code = getattr(exc, "exit_code", 64)
        sys.stderr.write(f"BBX_CTL_ERR: {exc}\n")
        sys.exit(code)


if __name__ == "__main__":
    main()
