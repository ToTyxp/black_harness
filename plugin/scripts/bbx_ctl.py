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
from typing import Any, Dict, List

SCRIPT_DIR = os.path.dirname(os.path.realpath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import bbx_schema  # noqa: E402
import resolve_ticket  # noqa: E402
import telemetry_store  # noqa: E402
import triage_mailer  # noqa: E402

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
    {
        "cmd": "/bbx-doctor",
        "label": "异常日志主刀",
        "desc": "读取本地 0600 异常工单原现场，在母仓定位修复自检并销账发布新只读快照",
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

    inbox_raw = resolve_ticket.list_inbox()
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
        "open_count": len(safe_tickets),
        "uncertain_count": len(inbox_raw.get("uncertain_notifications") or []),
        "open_tickets": safe_tickets[:20],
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
        <div class="text-[11px] text-[var(--muted-foreground)]">当前项目运行档位</div>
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
        <span>精简人工入口（编码与门禁由编队自动闭环）：</span>
        <span id="copyNotice" class="font-mono text-[var(--success)]"></span>
      </div>
      <div id="cmdGrid" class="grid grid-cols-3 gap-1.5"></div>
    </div>
  </div>
  <script>
    const S = """ + data_json + """;
    document.getElementById('wsTitle').textContent = 'BBX V7 · ' + S.workspace_name;
    document.getElementById('shaTag').textContent = 'B0:' + S.release_sha;

    const eff = S.effective_mode;
    const modeBadge = document.getElementById('modeBadge');
    const labelMap = { agile: '⚡ 敏捷 MVP 档', strict: '🛡 严谨契约档', paused: '◐ 本项目已暂停' };
    modeBadge.textContent = labelMap[eff] || eff;
    modeBadge.className = 'px-2 py-0.5 rounded font-mono text-[11px] bg-[var(--secondary)] ' + (eff === 'paused' ? 'text-[var(--warning)]' : 'text-[var(--success)]');

    const inboxBadge = document.getElementById('inboxBadge');
    inboxBadge.textContent = 'OPEN 工单: ' + S.open_count;
    inboxBadge.className = 'px-2 py-0.5 rounded font-mono text-[11px] bg-[var(--secondary)] ' + (S.open_count === 0 ? 'text-[var(--success)]' : 'text-[var(--error)]');

    document.getElementById('modeText').textContent = eff === 'paused' ? ('已暂停 (原档: ' + S.governance_mode + ')') : (eff === 'agile' ? '敏捷编队直合 (默认)' : '严格契约与裸库 CAS');
    document.getElementById('modeHint').textContent = eff === 'paused' ? '发 /bbx-panel resume 恢复' : ('发 /bbx-panel ' + (S.governance_mode === 'agile' ? 'strict' : 'agile') + ' 切档');

    document.getElementById('timerText').textContent = S.timer_installed ? 'launchd 定时已激活' : '手动按需巡检模式';
    document.getElementById('cfgHint').textContent = 'SMTP: ' + (S.smtp_configured ? '已配' : '待填') + ' · API: ' + (S.api_configured ? '已配' : '本地兜底');

    document.getElementById('atlasText').textContent = '已登记 ' + S.atlas_modules.length + ' 个黑盒模块';
    document.getElementById('ticketHint').textContent = S.open_count === 0 ? '收件箱全绿零待办' : ('待排障 ' + S.open_count + ' 单 (/bbx-doctor)');

    const quickActions = [
      { cmd: '/bbx-panel', label: '控制台 / 切档开关' },
      { cmd: '/bbx-plan-max', label: 'Astra 重装审计划' },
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
    const eff = S.effective_mode;
    document.getElementById('hdrTitle').textContent = 'BBX V7 实时控制台 · ' + S.workspace_name;
    document.getElementById('hdrSub').textContent = 'B0=' + S.release_sha + ' · epoch=' + S.mode_epoch + ' · ' + S.generated_at;

    const hdrMode = document.getElementById('hdrMode');
    const modeNames = { agile: '⚡ 敏捷 MVP 档', strict: '🛡 严谨契约档', paused: '◐ 已暂停' };
    hdrMode.textContent = modeNames[eff] || eff;
    hdrMode.className = 'px-2.5 py-1 rounded font-mono text-xs bg-[var(--secondary)] ' + (eff === 'paused' ? 'text-[var(--warning)]' : 'text-[var(--success)]');

    document.getElementById('tab-atlas').textContent = '黑盒活地图 (' + S.atlas_modules.length + ')';
    document.getElementById('tab-cmds').textContent = '人工指令 (' + S.slash_commands.length + ')';
    document.getElementById('tab-inbox').textContent = '异常收件箱 (' + S.open_count + ')';

    const atlasRoot = document.getElementById('view-atlas');
    if (S.atlas_modules.length === 0) {
      const empty = document.createElement('div');
      empty.className = 'rounded-lg border border-[var(--border)] bg-[var(--card)] p-4 text-[var(--muted-foreground)]';
      empty.textContent = '当前项目处于轻量敏捷模式，尚未创建多模块 openspec/atlas.md。提出需求后主控将自动调度 Carbon+Sol 编队。';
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

    args = ap.parse_args()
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
