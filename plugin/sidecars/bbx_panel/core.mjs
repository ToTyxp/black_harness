/**
 * Core backend logic for Codex-Blackbox V7.0 UI Extension (bbx_panel).
 *
 * Security invariants:
 * 1. Never modifies ~/.gemini/config/config.json or calls restricted host RPCs.
 * 2. Never writes inside the read-only plugin snapshot directory (__dirname).
 * 3. Resolves workspaces strictly from file:// URIs or host conversation transcripts,
 *    and invokes bbx_ctl.py via execFileSync array arguments (zero shell interpolation).
 * 4. Returns strictly sanitized metadata (boolean config flags, integer counts,
 *    enum ticket summaries, 40-hex SHAs) — zero secrets, zero raw error text, zero full local paths.
 */
import { execFileSync } from 'node:child_process';
import { closeSync, existsSync, openSync, readSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const __dirname = dirname(fileURLToPath(import.meta.url));
const CONV_ID_RE = /^[0-9a-f-]{8,64}$/i;
const HEX40_RE = /^[0-9a-f]{40}$/;
const TRANSCRIPT_HEAD_BYTES = 32 * 1024;

function resolvePythonBin() {
  return existsSync('/usr/bin/python3') ? '/usr/bin/python3' : 'python3';
}

export function resolveBbxCtlPath() {
  if (process.env.CODEX_BLACKBOX_SELFTEST === '1' && process.env.CODEX_BLACKBOX_PLUGIN_LINK) {
    const custom = join(process.env.CODEX_BLACKBOX_PLUGIN_LINK, 'scripts', 'bbx_ctl.py');
    if (existsSync(custom)) return realpathSync(custom);
  }
  const activeLinkCtl = join(homedir(), '.gemini', 'config', 'plugins', 'codex-blackbox', 'scripts', 'bbx_ctl.py');
  if (existsSync(activeLinkCtl)) {
    try {
      return realpathSync(activeLinkCtl);
    } catch {
      // fall through to bundled sibling script
    }
  }
  return realpathSync(join(__dirname, '..', '..', 'scripts', 'bbx_ctl.py'));
}

function findAppDataDirs() {
  const dataDir = process.env.ANTIGRAVITY_EXECUTABLE_DATA_DIR || '';
  if (dataDir) {
    for (let d = dataDir; d !== dirname(d); d = dirname(d)) {
      if (basename(d) !== 'sidecar_data') continue;
      const appData = dirname(d);
      return existsSync(join(appData, 'brain')) ? [appData] : [];
    }
  }
  const def = join(homedir(), '.gemini', 'antigravity');
  return existsSync(join(def, 'brain')) ? [def] : [];
}

function readTranscriptWorkspace(convId) {
  if (!convId || !CONV_ID_RE.test(convId)) return '';
  for (const appData of findAppDataDirs()) {
    const tPath = join(appData, 'brain', convId, '.system_generated', 'logs', 'transcript.jsonl');
    if (!existsSync(tPath)) continue;
    let fd = -1;
    try {
      fd = openSync(tPath, 'r');
      const buf = Buffer.alloc(TRANSCRIPT_HEAD_BYTES);
      const n = readSync(fd, buf, 0, TRANSCRIPT_HEAD_BYTES, 0);
      const head = buf.subarray(0, n).toString('utf-8');
      const m = /Active Workspaces:\s*(?:\\n|\r?\n)-\s*(\/[^\r\n"\\<]+)/.exec(head);
      if (m && m[1] && !m[1].includes('\0')) {
        const real = realpathSync(m[1].trim());
        if (statSync(real).isDirectory()) return real;
      }
    } catch {
      // ignore unreadable or missing transcript
    } finally {
      if (fd >= 0) {
        try { closeSync(fd); } catch {}
      }
    }
  }
  return '';
}

export function resolveWorkspace(data, fallbackConv = '') {
  const rawUri = typeof data?.workspaceUri === 'string' ? data.workspaceUri.trim() : '';
  if (rawUri.startsWith('file://') && !rawUri.includes('\0')) {
    try {
      const fsPath = fileURLToPath(rawUri);
      const real = realpathSync(fsPath);
      if (statSync(real).isDirectory()) return real;
    } catch {
      // fall through to transcript lookup
    }
  }
  const convId = String(data?.conversationId || fallbackConv || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
  return readTranscriptWorkspace(convId);
}

function runBbxCtl(args) {
  const py = resolvePythonBin();
  const ctl = resolveBbxCtlPath();
  const out = execFileSync(py, ['-B', ctl, ...args], {
    encoding: 'utf-8',
    timeout: 15000,
    env: {
      ...process.env,
      PATH: '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin',
    },
  });
  return JSON.parse(out);
}

export function handleStatus(data = {}, fallbackConv = '') {
  try {
    const ws = resolveWorkspace(data, fallbackConv);
    const args = ws ? ['status', '--workspace', ws] : ['status', '--no-workspace'];
    return { ok: true, status: runBbxCtl(args) };
  } catch {
    return { ok: false, error: 'STATUS_QUERY_FAILED' };
  }
}

export function handleToggle(data = {}, fallbackConv = '') {
  const mode = String(data?.mode || '').trim();
  let ctlArgs = null;
  if (mode === 'paused') {
    ctlArgs = ['pause'];
  } else if (mode === 'active') {
    ctlArgs = ['resume'];
  } else if (mode === 'agile' || mode === 'strict') {
    ctlArgs = ['set-mode', '--mode', mode];
  } else {
    return { ok: false, error: 'INVALID_MODE' };
  }

  const ws = resolveWorkspace(data, fallbackConv);
  if (!ws) {
    return { ok: false, error: 'NO_ACTIVE_WORKSPACE' };
  }
  try {
    const status = runBbxCtl([...ctlArgs, '--workspace', ws]);
    return { ok: true, status };
  } catch {
    return { ok: false, error: 'TOGGLE_FAILED' };
  }
}

export function handleApproveCandidate(data = {}, fallbackConv = '') {
  const candSha = String(data?.candidateSha || '').trim();
  const b0Sha = String(data?.b0Sha || '').trim();
  if (!HEX40_RE.test(candSha) || !HEX40_RE.test(b0Sha)) {
    return { ok: false, error: 'INVALID_CANDIDATE_SHA' };
  }
  const ws = resolveWorkspace(data, fallbackConv);
  if (!ws) {
    return { ok: false, error: 'NO_ACTIVE_WORKSPACE' };
  }
  try {
    const res = runBbxCtl(['approve-candidate', '--workspace', ws, '--candidate-sha', candSha, '--b0-sha', b0Sha]);
    return { ok: true, approval: res?.approval || null, status: res?.status || null };
  } catch {
    return { ok: false, error: 'APPROVE_FAILED' };
  }
}

export function handleScan(data = {}, fallbackConv = '') {
  try {
    const ws = resolveWorkspace(data, fallbackConv);
    const args = ws ? ['scan', '--workspace', ws] : ['scan', '--no-workspace'];
    const raw = runBbxCtl(args);
    const sr = raw?.scan_result || {};
    return {
      ok: true,
      scan_result: {
        new_events: Number(sr.new_events) || 0,
        anomalies: Number(sr.anomalies) || 0,
        new_tickets: Number(sr.new_tickets) || 0,
        retried_notifications: Number(sr.retried_notifications) || 0,
        api_called: Boolean(sr.api_called),
        email_state: String(sr.email_state || 'NONE').slice(0, 48),
      },
      status: raw?.status || null,
    };
  } catch {
    return { ok: false, error: 'SCAN_FAILED' };
  }
}
