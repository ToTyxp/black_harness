/**
 * Backend for the BBX Control side pane.
 *
 * Security invariants:
 * 1. Never modifies ~/.gemini/config/config.json or calls restricted host RPCs.
 * 2. Never writes inside the read-only plugin snapshot directory (__dirname).
 * 3. Resolves workspaces strictly from file:// URIs or host conversation transcripts,
 *    and invokes bbx_ctl.py via execFileSync array arguments (zero shell interpolation).
 * 4. Returns sanitized panel status.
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
  const bundled = join(__dirname, '..', '..', 'scripts', 'bbx_ctl.py');
  if (existsSync(bundled)) return realpathSync(bundled);
  if (process.env.CODEX_BLACKBOX_SELFTEST === '1' && process.env.CODEX_BLACKBOX_PLUGIN_LINK) {
    const custom = join(process.env.CODEX_BLACKBOX_PLUGIN_LINK, 'scripts', 'bbx_ctl.py');
    if (existsSync(custom)) return realpathSync(custom);
  }
  const activeLinkCtl = join(homedir(), '.gemini', 'config', 'plugins', 'codex-blackbox', 'scripts', 'bbx_ctl.py');
  return realpathSync(activeLinkCtl);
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
    stdio: ['ignore', 'pipe', 'pipe'],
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
    if (data?.include_atlas === false) args.push('--no-atlas');
    if (data?.include_speed === false) args.push('--no-speed');
    const status = runBbxCtl(args);
    delete status.atlas_modules;
    return { ok: true, status };
  } catch {
    return { ok: false, error: 'STATUS_QUERY_FAILED' };
  }
}

function runWorkspaceControl(data, fallbackConv, args, failureCode) {
  const ws = resolveWorkspace(data, fallbackConv);
  if (!ws) return { ok: false, error: 'NO_ACTIVE_WORKSPACE' };
  const repoHash = data?.repo_hash;
  if (typeof repoHash !== 'string' || !repoHash) return { ok: false, error: 'REPO_HASH_REQUIRED' };
  try {
    return { ok: true, result: runBbxCtl([...args, '--workspace', ws, `--repo-hash=${repoHash}`]) };
  } catch (err) {
    const error = err?.stderr?.trim() === 'BBX_CTL_ERR: REPO_HASH_MISMATCH' ? 'REPO_HASH_MISMATCH' : failureCode;
    return { ok: false, error };
  }
}

export function handleToggle(data = {}, fallbackConv = '') {
  const mode = String(data?.mode || '').trim();
  if (mode !== 'paused' && mode !== 'active') return { ok: false, error: 'INVALID_MODE' };
  const args = [mode === 'paused' ? 'pause' : 'resume', '--no-atlas', '--no-speed'];
  const reply = runWorkspaceControl(data, fallbackConv, args, 'TOGGLE_FAILED');
  if (!reply.ok) return reply;
  return { ok: true, status: reply.result };
}

export function handleAutopilot(data = {}, fallbackConv = '') {
  const state = data?.state ?? 'toggle';
  if (!['on', 'off', 'toggle', 'status'].includes(state)) {
    return { ok: false, error: 'INVALID_AUTOPILOT_STATE' };
  }
  const reply = runWorkspaceControl(data, fallbackConv, ['autopilot', '--state', state], 'AUTOPILOT_FAILED');
  if (!reply.ok) return reply;
  return { ok: true, autopilot: reply.result.autopilot === true, paused: reply.result.paused === true };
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
