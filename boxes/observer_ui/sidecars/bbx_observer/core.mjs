import { execFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);
const queryScript = fileURLToPath(new URL('ro_query.py', import.meta.url));
const PYTHON_CANDIDATES = [
  process.env.BBX_PYTHON,
  '/opt/homebrew/bin/python3',
  '/usr/local/bin/python3',
  join(homedir(), '.local', 'bin', 'python3'),
];

function resolvePython() {
  for (const candidate of PYTHON_CANDIDATES) {
    if (candidate && existsSync(candidate)) return candidate;
  }
  return 'python3';
}

async function queryJSON(bin, args) {
  const { stdout } = await execFileAsync(bin, args, {
    encoding: 'utf8',
    timeout: 5000,
    maxBuffer: 1024 * 1024,
  });
  return JSON.parse(stdout);
}

async function queryText(bin, args, { maxBuffer, timeout }) {
  const { stdout } = await execFileAsync(bin, args, { encoding: 'utf8', maxBuffer, timeout });
  return stdout;
}

export async function handleStatus(data) {
  const uri = data?.workspaceUri;
  if (!uri) return { ok: true, status: null };
  try {
    const repo = fileURLToPath(uri);
    const status = await queryJSON(resolvePython(), ['-B', queryScript, '--repo', repo]);
    return { ok: true, status };
  } catch {
    return { ok: false, error: 'STATUS_QUERY_FAILED' };
  }
}

export async function handleAtlasHtml(data) {
  const { workspaceUri, variant, versionId } = data ?? {};
  const unavailable = { ok: false, error: 'ATLAS_HTML_UNAVAILABLE' };
  if (typeof workspaceUri !== 'string' || !workspaceUri || !['latest', 'delta'].includes(variant)) {
    return unavailable;
  }
  if (versionId !== undefined && (typeof versionId !== 'string'
      || !/^[A-Za-z0-9._-]{1,120}$/.test(versionId) || versionId === '.' || versionId === '..')) {
    return unavailable;
  }
  try {
    const repo = fileURLToPath(workspaceUri);
    const args = ['-B', queryScript, '--repo', repo, '--atlas-html', variant];
    if (versionId !== undefined) args.push(`--version=${versionId}`);
    const html = await queryText(resolvePython(), args, { maxBuffer: 16 * 1024 * 1024, timeout: 8000 });
    return { ok: true, html, variant, versionId: versionId ?? null };
  } catch {
    return unavailable;
  }
}

const isIdentifier = (value) => typeof value === 'string' && value.length <= 120
  && /^[A-Za-z0-9]/.test(value) && !/[^A-Za-z0-9._-]/.test(value);
const isCount = (value) => Number.isSafeInteger(value) && value >= 0;
const isRate = (value) => Number.isFinite(value) && value >= 0;
const TURN_FIELDS = {
  session_id: isIdentifier,
  turn_id: isIdentifier,
  step_count: isCount,
  elapsed_sec: isRate,
  last_tool_kind: isIdentifier,
  effort: isIdentifier,
  subagent_spawns: isCount,
  tok_per_sec: isRate,
};

function sanitizeLiveTurn(turn) {
  if (!turn || typeof turn !== 'object' || Array.isArray(turn)) return null;
  const sanitized = {};
  for (const [field, isValid] of Object.entries(TURN_FIELDS)) {
    const value = turn[field];
    if (value === null || isValid(value)) sanitized[field] = value;
  }
  return Object.values(sanitized).some((value) => value !== null) ? sanitized : null;
}

export async function handlePoolLive() {
  const configured = process.env.BBX_RUNTIME_BIN;
  const bin = configured?.startsWith('~/')
    ? join(homedir(), configured.slice(2))
    : configured || join(homedir(), '.gemini', 'config', 'plugins', 'bbx-runtime', 'bin', 'bbx');
  try {
    const result = await queryJSON(bin, ['status', '--pool']);
    if (result?.ok === false) throw new Error('Pool status unavailable');
    const pool = result?.pool ?? result;
    if (typeof pool?.running !== 'boolean') throw new Error('Invalid pool status');
    const { running, stopping, active_turns, recent_tok_per_sec, cache_hit_rate } = pool;
    return {
      ok: true,
      pool: {
        running,
        stopping: typeof stopping === 'boolean' ? stopping : undefined,
        active_turns: isCount(active_turns) ? active_turns : undefined,
        recent_tok_per_sec: recent_tok_per_sec === null || isRate(recent_tok_per_sec) ? recent_tok_per_sec : undefined,
        cache_hit_rate: cache_hit_rate === null || isRate(cache_hit_rate) ? cache_hit_rate : undefined,
        live_turns: Array.isArray(pool.live_turns) ? pool.live_turns.map(sanitizeLiveTurn).filter(Boolean) : [],
      },
    };
  } catch {
    return { ok: false, error: 'POOL_QUERY_FAILED' };
  }
}
