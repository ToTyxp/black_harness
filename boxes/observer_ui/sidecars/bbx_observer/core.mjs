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
    return { ok: true, pool: { running, stopping, active_turns, recent_tok_per_sec, cache_hit_rate } };
  } catch {
    return { ok: false, error: 'POOL_QUERY_FAILED' };
  }
}
