#!/usr/bin/env python3
"""Codex-Blackbox interactive control plane & Generative UI renderer (/bbx-panel).

Capabilities:
1. Per-workspace soft mode toggle (`active` vs `paused`) persisted atomically in 0600
   `~/.config/codex-blackbox/workspace_state.json` under exclusive flock:
   - `paused` silences PostToolUse/Stop telemetry noise and signals free-form mode for that workspace,
     without touching `~/.gemini/config/config.json` and NEVER weakening `[SUBAGENT_LOCK]` isolation.
2. Live status aggregation (release snapshot SHA, timer status, boolean-only config readiness,
   sanitized OPEN inbox tickets, and parsed `openspec/atlas.md` black-box map).
3. Generates CSP-compliant, XSS-safe HTML widgets for inline chat (`<agent-embed>`) and
   right-hand Auxiliary Side Pane preview.
"""

import argparse
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
from typing import Any, Dict, List

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import resolve_ticket  # noqa: E402
import telemetry_store  # noqa: E402
import triage_mailer  # noqa: E402

SLASH_COMMANDS = [
    {"cmd": "/bbx-panel", "label": "总控看板", "desc": "打开实时状态面板，支持 pause / resume 暂停或恢复当前项目门禁、scan 立即巡检"},
    {"cmd": "/bbx-spec", "label": "立项定契约", "desc": "先画黑盒职责地图，完成高可读问答纠偏并在独立分支提交契约 K"},
    {"cmd": "/bbx-codex", "label": "派发编码", "desc": "创建非 /tmp 隔离工作树，按耦合度调度 Sol ultrafast 或 Astra max 编码"},
    {"cmd": "/bbx-gate", "label": "门禁发布", "desc": "执行净室沙箱 fast-gate 或双席盲审，组装唯一 C_SHA 并原子推进裸发布库"},
    {"cmd": "/bbx-plan-max", "label": "重装审计划", "desc": "在 /plan 模式下唤醒只读 GPT-6.2 Astra Max 审查 P0/P1 阻断项"},
    {"cmd": "/bbx-doctor", "label": "日志主刀", "desc": "读取本地 0600 异常工单原现场，在母仓修复自检并销账发布新快照"},
]


def _state_file_path() -> str:
    cfg_dir = triage_mailer.get_config_dir()
    telemetry_store.ensure_private_dir(cfg_dir)
    return os.path.join(cfg_dir, "workspace_state.json")


def _state_lock_path() -> str:
    cfg_dir = triage_mailer.get_config_dir()
    telemetry_store.ensure_private_dir(cfg_dir)
    return os.path.join(cfg_dir, ".workspace_state.lock")


def is_workspace_paused(workspace: str) -> bool:
    if not workspace:
        return False
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    cfg_dir = triage_mailer.get_config_dir()
    st_path = os.path.join(cfg_dir, "workspace_state.json")
    if not os.path.isfile(st_path):
        return False
    try:
        with open(st_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        entry = (data.get("workspaces") or {}).get(ws_real) or {}
        return entry.get("mode") == "paused"
    except Exception:
        return False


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
        return sum(1 for v in workspaces.values() if isinstance(v, dict) and v.get("mode") == "paused")
    except Exception:
        return 0


def set_workspace_mode(workspace: str, mode: str) -> Dict[str, Any]:
    if mode not in ("active", "paused"):
        raise ValueError("mode must be 'active' or 'paused'")
    ws_real = os.path.realpath(os.path.expanduser(workspace))
    st_path = _state_file_path()
    lock_fd = os.open(_state_lock_path(), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        data: Dict[str, Any] = {"workspaces": {}}
        if os.path.isfile(st_path):
            try:
                with open(st_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("workspaces"), dict):
                    data = loaded
            except Exception:
                data = {"workspaces": {}}
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        data["workspaces"][ws_real] = {"mode": mode, "updated_at": now_iso}
        triage_mailer.write_json_atomic(st_path, data)
        return data["workspaces"][ws_real]
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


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
        # Avoid probing host launchd state when running under isolated selftest config override
        return False
    uid = os.getuid()
    res = subprocess.run(["launchctl", "print", "gui/{}/{}".format(uid, label)], capture_output=True)
    return res.returncode == 0


def collect_status(workspace: str) -> Dict[str, Any]:
    has_ws = bool((workspace or "").strip())
    ws_real = os.path.realpath(os.path.expanduser(workspace)) if has_ws else ""
    paused = is_workspace_paused(ws_real) if has_ws else False

    cfg_dir = triage_mailer.get_config_dir()
    env_path = triage_mailer.ensure_triage_env_template(cfg_dir)
    cfg = triage_mailer.load_env_file(env_path)
    api_ready = bool((cfg.get("TRIAGE_API_BASE") or "").strip() and (cfg.get("TRIAGE_API_KEY") or "").strip())
    smtp_ready = bool((cfg.get("SMTP_HOST") or "").strip() and (cfg.get("ALERT_TO_EMAIL") or "").strip())

    inbox_raw = resolve_ticket.list_inbox()
    # Sanitize tickets for UI display: NEVER embed local_events / raw_diag / paths in UI HTML!
    safe_tickets = []
    for t in inbox_raw.get("open_tickets") or []:
        safe_tickets.append(
            {
                "ticket_id": str(t.get("ticket_id") or ""),
                "severity": str(t.get("severity") or "MEDIUM"),
                "summary_code": str(t.get("summary_code") or ""),
                "components": [str(x) for x in (t.get("components") or [])],
                "anomaly_types": [str(x) for x in (t.get("anomaly_types") or [])],
                "event_count": len(t.get("event_ids") or []),
                "created_at": str(t.get("created_at") or "")[:19].replace("T", " "),
            }
        )

    return {
        "has_workspace": has_ws,
        "workspace_name": (os.path.basename(ws_real) or ws_real) if has_ws else "未绑定项目文件夹",
        "repo_hash": telemetry_store.hash_repo(ws_real) if has_ws else "unscoped",
        "workspace_mode": ("paused" if paused else "active") if has_ws else "unscoped",
        "paused_workspaces_count": _count_paused_workspaces(),
        "release_sha": detect_release_sha(),
        "timer_installed": check_timer_installed(),
        "api_configured": api_ready,
        "smtp_configured": smtp_ready,
        "open_count": len(safe_tickets),
        "uncertain_count": len(inbox_raw.get("uncertain_notifications") or []),
        "open_tickets": safe_tickets[:20],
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


def build_inline_html(status: Dict[str, Any]) -> str:
    data_json = _safe_script_json(status)
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>
</head>
<body class="bg-transparent text-[var(--foreground)] antialiased p-0 m-0">
  <div class="py-2 space-y-2.5 text-xs select-none">
    <div class="flex items-center justify-between gap-3 pb-2 border-b border-[var(--card-border)]">
      <div class="flex items-center gap-2 min-w-0">
        <span class="font-semibold truncate" id="wsTitle"></span>
        <span class="font-mono text-[11px] px-1.5 py-0.5 rounded bg-[var(--secondary)] text-[var(--secondary-foreground)]" id="shaTag"></span>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <span id="modeBadge" class="px-2 py-0.5 rounded font-mono text-[11px]"></span>
        <span id="inboxBadge" class="px-2 py-0.5 rounded font-mono text-[11px]"></span>
      </div>
    </div>

    <div class="grid grid-cols-3 gap-2">
      <div class="rounded border border-[var(--card-border)] p-2 space-y-0.5">
        <div class="text-[11px] text-[var(--muted-foreground)]">当前项目门禁状态</div>
        <div id="modeText" class="font-medium"></div>
        <div id="modeHint" class="text-[11px] text-[var(--muted-foreground)]"></div>
      </div>
      <div class="rounded border border-[var(--card-border)] p-2 space-y-0.5">
        <div class="text-[11px] text-[var(--muted-foreground)]">后台零外泄巡检</div>
        <div id="timerText" class="font-medium"></div>
        <div id="cfgHint" class="text-[11px] text-[var(--muted-foreground)]"></div>
      </div>
      <div class="rounded border border-[var(--card-border)] p-2 space-y-0.5">
        <div class="text-[11px] text-[var(--muted-foreground)]">黑盒地图 & 工单</div>
        <div id="atlasText" class="font-medium"></div>
        <div id="ticketHint" class="text-[11px] text-[var(--muted-foreground)]"></div>
      </div>
    </div>

    <div class="pt-1 border-t border-[var(--card-border)] space-y-1.5">
      <div class="flex items-center justify-between text-[11px] text-[var(--muted-foreground)]">
        <span>点击下方高区分度 <code class="px-1 rounded bg-[var(--secondary)]">/bbx-*</code> 指令即刻复制至输入框：</span>
        <span id="copyNotice" class="font-mono text-[var(--success)]"></span>
      </div>
      <div id="cmdGrid" class="grid grid-cols-3 gap-1.5"></div>
    </div>
  </div>
  <script>
    const S = """ + data_json + """;
    document.getElementById('wsTitle').textContent = 'Codex-Blackbox · ' + S.workspace_name;
    document.getElementById('shaTag').textContent = 'B0:' + S.release_sha;

    const isActive = S.workspace_mode === 'active';
    const modeBadge = document.getElementById('modeBadge');
    modeBadge.textContent = isActive ? '● 契约受控中' : '◐ 本项目已暂停';
    modeBadge.className = 'px-2 py-0.5 rounded font-mono text-[11px] bg-[var(--secondary)] ' + (isActive ? 'text-[var(--success)]' : 'text-[var(--warning)]');

    const inboxBadge = document.getElementById('inboxBadge');
    inboxBadge.textContent = 'OPEN 工单: ' + S.open_count;
    inboxBadge.className = 'px-2 py-0.5 rounded font-mono text-[11px] bg-[var(--secondary)] ' + (S.open_count === 0 ? 'text-[var(--success)]' : 'text-[var(--error)]');

    document.getElementById('modeText').textContent = isActive ? '严格契约与采集开启' : '自由对话模式（暂停采集）';
    document.getElementById('modeHint').textContent = isActive ? '发 /bbx-panel pause 可暂停' : '发 /bbx-panel resume 可恢复';

    document.getElementById('timerText').textContent = S.timer_installed ? 'launchd 定时已激活' : '手动按需巡检模式';
    document.getElementById('cfgHint').textContent = 'SMTP: ' + (S.smtp_configured ? '已配' : '待填') + ' · API: ' + (S.api_configured ? '已配' : '本地兜底');

    document.getElementById('atlasText').textContent = '已登记 ' + S.atlas_modules.length + ' 个黑盒模块';
    document.getElementById('ticketHint').textContent = S.open_count === 0 ? '收件箱全绿零待办' : ('待排障 ' + S.open_count + ' 单 (/bbx-doctor)');

    const quickActions = [
      { cmd: isActive ? '/bbx-panel pause' : '/bbx-panel resume', label: isActive ? '暂停本项目门禁' : '恢复本项目门禁' },
      { cmd: '/bbx-panel scan', label: '立即增量巡检' },
      { cmd: '/bbx-spec', label: '新需求画图立项' },
      { cmd: '/bbx-codex', label: '派发工作树编码' },
      { cmd: '/bbx-gate', label: '门禁验收与发布' },
      { cmd: '/bbx-doctor', label: '查看异常收件箱' },
    ];
    const grid = document.getElementById('cmdGrid');
    quickActions.forEach(item => {
      const btn = document.createElement('button');
      btn.className = 'px-2 py-1.5 rounded border border-[var(--card-border)] hover:bg-[var(--secondary)] text-left transition cursor-pointer flex flex-col';
      const top = document.createElement('span');
      top.className = 'font-mono font-medium text-[var(--primary)] truncate';
      top.textContent = item.cmd;
      const sub = document.createElement('span');
      sub.className = 'text-[11px] text-[var(--muted-foreground)] truncate';
      sub.textContent = item.label;
      btn.appendChild(top);
      btn.appendChild(sub);
      btn.onclick = () => {
        if (navigator.clipboard) navigator.clipboard.writeText(item.cmd);
        document.getElementById('copyNotice').textContent = '已复制: ' + item.cmd;
      };
      grid.appendChild(btn);
    });
  </script>
</body>
</html>
"""


def build_side_pane_html(status: Dict[str, Any]) -> str:
    data_json = _safe_script_json(status)
    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <script src="https://www.gstatic.com/antigravity/web/dev/tailwindcss.min.js"></script>
</head>
<body class="bg-[var(--background)] text-[var(--foreground)] antialiased p-4 space-y-4 text-xs">
  <div class="rounded-lg border border-[var(--border)] bg-[var(--card)] p-3.5 space-y-3">
    <div class="flex items-center justify-between">
      <div>
        <div class="text-sm font-semibold" id="hdrTitle"></div>
        <div class="text-[11px] text-[var(--muted-foreground)] font-mono" id="hdrSub"></div>
      </div>
      <span id="hdrMode" class="px-2.5 py-1 rounded font-mono text-xs"></span>
    </div>

    <div class="flex gap-1.5 pt-2 border-t border-[var(--border)]">
      <button onclick="showTab('atlas')" id="tab-atlas" class="px-3 py-1.5 rounded font-medium cursor-pointer"></button>
      <button onclick="showTab('cmds')" id="tab-cmds" class="px-3 py-1.5 rounded font-medium cursor-pointer"></button>
      <button onclick="showTab('inbox')" id="tab-inbox" class="px-3 py-1.5 rounded font-medium cursor-pointer"></button>
    </div>
  </div>

  <div id="view-atlas" class="space-y-2.5"></div>
  <div id="view-cmds" class="hidden space-y-2"></div>
  <div id="view-inbox" class="hidden space-y-2"></div>

  <script>
    const S = """ + data_json + """;
    const isActive = S.workspace_mode === 'active';
    document.getElementById('hdrTitle').textContent = 'Codex-Blackbox 实时控制台 · ' + S.workspace_name;
    document.getElementById('hdrSub').textContent = 'B0=' + S.release_sha + ' · ' + S.repo_hash + ' · ' + S.generated_at;

    const hdrMode = document.getElementById('hdrMode');
    hdrMode.textContent = isActive ? '● 本项目受控中' : '◐ 本项目已暂停';
    hdrMode.className = 'px-2.5 py-1 rounded font-mono text-xs bg-[var(--secondary)] ' + (isActive ? 'text-[var(--success)]' : 'text-[var(--warning)]');

    document.getElementById('tab-atlas').textContent = '黑盒活地图 (' + S.atlas_modules.length + ')';
    document.getElementById('tab-cmds').textContent = '/bbx-* 指令集 (' + S.slash_commands.length + ')';
    document.getElementById('tab-inbox').textContent = '异常收件箱 (' + S.open_count + ')';

    const atlasRoot = document.getElementById('view-atlas');
    if (S.atlas_modules.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'rounded-lg border border-[var(--border)] bg-[var(--card)] p-4 text-[var(--muted-foreground)]';
      empty.textContent = '当前仓库尚未创建 openspec/atlas.md。输入 /bbx-spec 立项即可自动生成黑盒职责地图。';
      atlasRoot.appendChild(empty);
    } else {
      S.atlas_modules.forEach(m => {
        const card = document.createElement('div');
        card.className = 'rounded-lg border border-[var(--border)] bg-[var(--card)] p-3 space-y-1.5';
        const top = document.createElement('div');
        top.className = 'flex items-center justify-between';
        const name = document.createElement('span');
        name.className = 'font-mono font-semibold text-xs';
        name.textContent = m.module_id;
        const st = document.createElement('span');
        st.className = 'px-2 py-0.5 rounded bg-[var(--secondary)] text-[11px]';
        st.textContent = m.status;
        top.appendChild(name);
        top.appendChild(st);

        const r1 = document.createElement('div');
        r1.textContent = '只管：' + m.only_does;
        const r2 = document.createElement('div');
        r2.className = 'text-[var(--muted-foreground)]';
        r2.textContent = '不管：' + m.never_does;
        const r3 = document.createElement('div');
        r3.className = 'font-mono text-[11px] text-[var(--muted-foreground)] pt-1 border-t border-[var(--border)]';
        r3.textContent = '链路：' + m.flow;

        card.appendChild(top);
        card.appendChild(r1);
        card.appendChild(r2);
        card.appendChild(r3);
        atlasRoot.appendChild(card);
      });
    }

    const cmdsRoot = document.getElementById('view-cmds');
    S.slash_commands.forEach(c => {
      const row = document.createElement('div');
      row.className = 'rounded-lg border border-[var(--border)] bg-[var(--card)] p-3 flex items-start justify-between gap-3';
      const left = document.createElement('div');
      left.className = 'space-y-1';
      const title = document.createElement('div');
      title.className = 'font-mono font-semibold text-[var(--primary)]';
      title.textContent = c.cmd + ' · ' + c.label;
      const desc = document.createElement('div');
      desc.className = 'text-[var(--muted-foreground)]';
      desc.textContent = c.desc;
      left.appendChild(title);
      left.appendChild(desc);

      const copyBtn = document.createElement('button');
      copyBtn.className = 'px-2.5 py-1 rounded border border-[var(--border)] bg-[var(--secondary)] shrink-0 cursor-pointer';
      copyBtn.textContent = '复制';
      copyBtn.onclick = () => {
        if (navigator.clipboard) navigator.clipboard.writeText(c.cmd);
        copyBtn.textContent = '已复制';
        setTimeout(() => { copyBtn.textContent = '复制'; }, 1200);
      };
      row.appendChild(left);
      row.appendChild(copyBtn);
      cmdsRoot.appendChild(row);
    });

    const inboxRoot = document.getElementById('view-inbox');
    if (S.open_tickets.length === 0) {
      const ok = document.createElement('div');
      ok.className = 'rounded-lg border border-[var(--border)] bg-[var(--card)] p-4 text-[var(--success)] font-medium';
      ok.textContent = '✓ 当前无未结 OPEN 异常工单（Zero-Diff 静默巡检中）。';
      inboxRoot.appendChild(ok);
    } else {
      S.open_tickets.forEach(t => {
        const card = document.createElement('div');
        card.className = 'rounded-lg border border-[var(--border)] bg-[var(--card)] p-3 space-y-1';
        const h = document.createElement('div');
        h.className = 'flex items-center justify-between font-mono';
        h.textContent = '[' + t.severity + '] ' + t.ticket_id + ' · ' + t.summary_code;
        const m = document.createElement('div');
        m.className = 'text-[var(--muted-foreground)] font-mono text-[11px]';
        m.textContent = 'components=' + t.components.join(',') + ' | types=' + t.anomaly_types.join(',') + ' | events=' + t.event_count;
        card.appendChild(h);
        card.appendChild(m);
        inboxRoot.appendChild(card);
      });
    }

    function showTab(tab) {
      ['atlas', 'cmds', 'inbox'].forEach(k => {
        document.getElementById('view-' + k).className = (k === tab) ? 'space-y-2.5' : 'hidden';
        document.getElementById('tab-' + k).className = (k === tab)
          ? 'px-3 py-1.5 rounded font-medium bg-[var(--primary)] text-[var(--primary-foreground)] cursor-pointer'
          : 'px-3 py-1.5 rounded font-medium bg-[var(--secondary)] text-[var(--secondary-foreground)] cursor-pointer';
      });
    }
    showTab(S.open_count > 0 ? 'inbox' : 'atlas');
  </script>
</body>
</html>
"""


def main() -> None:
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

    args = ap.parse_args()
    no_ws = bool(getattr(args, "no_workspace", False))
    ws = "" if no_ws else os.path.realpath(os.path.expanduser(args.workspace))

    if args.cmd == "status":
        print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
    elif args.cmd == "pause":
        set_workspace_mode(ws, "paused")
        print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
    elif args.cmd == "resume":
        set_workspace_mode(ws, "active")
        print(json.dumps(collect_status(ws), ensure_ascii=False, indent=2))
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


if __name__ == "__main__":
    main()
