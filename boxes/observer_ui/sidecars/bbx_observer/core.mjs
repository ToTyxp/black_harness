import { execFile } from 'node:child_process';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';

const execFileAsync = promisify(execFile);

async function queryStatus(args) {
  const configured = process.env.BBX_RUNTIME_BIN;
  const bin = configured?.startsWith('~/')
    ? join(homedir(), configured.slice(2))
    : configured || join(homedir(), '.gemini', 'config', 'plugins', 'bbx-runtime', 'bin', 'bbx');
  const { stdout } = await execFileAsync(bin, ['status', ...args], {
    encoding: 'utf8',
    timeout: 5000,
    maxBuffer: 1024 * 1024,
  });
  const result = JSON.parse(stdout);
  if (result?.ok === false) throw new Error('Status unavailable');
  return result;
}

export async function handleStatus(data) {
  const uri = data?.workspaceUri;
  if (!uri) return { ok: true, status: null };
  try {
    const repo = fileURLToPath(uri);
    const status = await queryStatus([repo, '--observer']);
    if (![status.runs, status.merges, status.events].every(Array.isArray)) {
      throw new Error('Invalid observer status');
    }
    return { ok: true, status };
  } catch {
    return { ok: false, error: 'STATUS_QUERY_FAILED' };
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
  try {
    const result = await queryStatus(['--pool']);
    const pool = result?.pool ?? result;
    if (pool?.reachable === false) return { ok: false, error: 'POOL_UNREACHABLE' };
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
