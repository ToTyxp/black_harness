/**
 * Backend for the BBX Control side pane.
 *
 * Security invariants:
 * 1. Never modifies ~/.gemini/config/config.json or calls restricted host RPCs.
 * 2. Never writes inside the read-only plugin snapshot directory (__dirname).
 * 3. Resolves workspaces strictly from file:// URIs or host conversation transcripts,
 *    and invokes bbx_ctl.py via execFileSync array arguments (zero shell interpolation).
 * 4. Returns panel status and scan counts without raw tool errors or workspace paths.
 */
import { execFile, execFileSync } from 'node:child_process';
import { closeSync, existsSync, openSync, readSync, realpathSync, statSync } from 'node:fs';
import { homedir } from 'node:os';
import { basename, dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

const __dirname = dirname(fileURLToPath(import.meta.url));
const CONV_ID_RE = /^[0-9a-f-]{8,64}$/i;
const TRANSCRIPT_HEAD_BYTES = 32 * 1024;

function resolvePythonBin() {
  const candidates = [
    join(homedir(), '.local', 'bin', 'python3'),
    '/opt/homebrew/bin/python3',
    '/usr/local/bin/python3',
    '/usr/bin/python3',
  ];
  for (const bin of candidates) {
    if (existsSync(bin)) return bin;
  }
  return 'python3';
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

function resolveConvId(data, fallbackConv = '') {
  const convId = String(data?.conversationId || fallbackConv || process.env.ANTIGRAVITY_CONVERSATION_ID || '').trim();
  return CONV_ID_RE.test(convId) ? convId : '';
}

export function handleStatus(data = {}, fallbackConv = '') {
  try {
    const ws = resolveWorkspace(data, fallbackConv);
    const convId = resolveConvId(data, fallbackConv);
    const args = ws ? ['status', '--workspace', ws] : ['status', '--no-workspace'];
    if (convId) args.push('--conversation-id', convId);
    const status = runBbxCtl(args);
    delete status.atlas_modules;
    return { ok: true, status };
  } catch {
    return { ok: false, error: 'STATUS_QUERY_FAILED' };
  }
}

export function handleToggle(data = {}, fallbackConv = '') {
  const mode = String(data?.mode || '').trim();
  if (mode !== 'paused' && mode !== 'active') {
    return { ok: false, error: 'INVALID_MODE' };
  }

  const ws = resolveWorkspace(data, fallbackConv);
  if (!ws) {
    return { ok: false, error: 'NO_ACTIVE_WORKSPACE' };
  }
  try {
    const action = mode === 'paused' ? 'pause' : 'resume';
    const convId = resolveConvId(data, fallbackConv);
    const args = [action, '--workspace', ws];
    if (convId) args.push('--conversation-id', convId);
    const status = runBbxCtl(args);
    return { ok: true, status };
  } catch {
    return { ok: false, error: 'TOGGLE_FAILED' };
  }
}

export function handleAutopilot(data = {}, fallbackConv = '') {
  const state = data?.state ?? 'toggle';
  if (!['on', 'off', 'toggle', 'status'].includes(state)) {
    return { ok: false, error: 'INVALID_AUTOPILOT_STATE' };
  }
  const ws = resolveWorkspace(data, fallbackConv);
  if (!ws) return { ok: false, error: 'NO_ACTIVE_WORKSPACE' };

  try {
    const result = runBbxCtl(['autopilot', '--workspace', ws, '--state', state]);
    return { ok: true, autopilot: result.autopilot === true, paused: result.paused === true };
  } catch {
    return { ok: false, error: 'AUTOPILOT_FAILED' };
  }
}

export function handleScan(data = {}, fallbackConv = '') {
  try {
    const ws = resolveWorkspace(data, fallbackConv);
    const convId = resolveConvId(data, fallbackConv);
    const args = ws ? ['scan', '--workspace', ws] : ['scan', '--no-workspace'];
    if (convId) args.push('--conversation-id', convId);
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

async function runBbxCtlAsync(args, timeout = 12000) {
  const py = resolvePythonBin();
  const ctl = resolveBbxCtlPath();
  const { stdout } = await execFileAsync(py, ['-B', ctl, ...args], {
    encoding: 'utf-8',
    timeout,
    maxBuffer: 256 * 1024,
    env: {
      ...process.env,
      PATH: '/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin',
    },
  });
  return JSON.parse(stdout);
}

export function handlePrefs(data = {}) {
  try {
    const args = ['prefs'];
    if (data && typeof data.prefs === 'object' && data.prefs !== null) {
      const p = data.prefs;
      args.push('--set-json', JSON.stringify({
        font: typeof p.font === 'string' ? p.font.slice(0, 16) : undefined,
        font_custom: typeof p.font_custom === 'string' ? p.font_custom.slice(0, 80) : undefined,
        font_size: Number(p.font_size),
      }));
    }
    const raw = runBbxCtl(args);
    return { ok: true, prefs: raw?.prefs || null };
  } catch {
    return { ok: false, error: 'PREFS_FAILED' };
  }
}

export async function handleSpeedLive() {
  try {
    const raw = await runBbxCtlAsync(['speed-live'], 3000);
    return {
      ok: true,
      live: {
        pool_state: String(raw?.pool_state || 'unavailable').slice(0, 16),
        pool_running: Boolean(raw?.pool_running),
        live_count: Number(raw?.live_count) || 0,
        live_tok_per_sec: Number(raw?.live_tok_per_sec) || 0,
        live_turns: Array.isArray(raw?.live_turns) ? raw.live_turns.slice(0, 8) : [],
      },
    };
  } catch {
    return { ok: false, error: 'SPEED_LIVE_FAILED' };
  }
}

export async function handleNetSpeed() {
  try {
    const raw = await runBbxCtlAsync(['net-speed'], 14000);
    if (!raw?.ok) {
      return { ok: false, error: String(raw?.error || 'NET_SPEED_FAILED').slice(0, 48) };
    }
    return {
      ok: true,
      net_speed: {
        rtt_ms: Number(raw.rtt_ms) || 0,
        rtt_jitter_ms: Number(raw.rtt_jitter_ms) || 0,
        ttfb_ms: Number(raw.ttfb_ms) || 0,
        connect_ms: Number(raw.connect_ms) || 0,
        down_mbps: Number(raw.down_mbps) || 0,
        bytes: Number(raw.bytes) || 0,
        target: String(raw.target || '').slice(0, 64),
        tested_at: String(raw.tested_at || '').slice(0, 32),
      },
    };
  } catch (err) {
    if (err?.killed || err?.code === 'ETIMEDOUT') {
      return { ok: false, error: 'NET_SPEED_TIMEOUT' };
    }
    return { ok: false, error: 'NET_SPEED_FAILED' };
  }
}
