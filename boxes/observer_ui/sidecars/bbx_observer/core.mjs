import { execFile } from 'node:child_process';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { projectObserverStatus, projectPoolLive } from './observer_projection.generated.mjs';

const execFileAsync = promisify(execFile);

async function queryStatus(args, project) {
  const configured = process.env.BBX_RUNTIME_BIN?.trim();
  const bin = configured?.startsWith('~/')
    ? join(homedir(), configured.slice(2))
    : configured || join(homedir(), '.gemini', 'config', 'plugins', 'bbx-runtime', 'bin', 'bbx');
  let stdout;
  try {
    ({ stdout } = await execFileAsync(bin, ['status', ...args], {
      encoding: 'utf8',
      timeout: 5000,
      maxBuffer: 1024 * 1024,
    }));
  } catch (error) {
    if (['ENOENT', 'EACCES', 'ENOTDIR', 'EPERM'].includes(error.code)) {
      return { ok: false, error: 'RUNTIME_UNAVAILABLE' };
    }
    if (error.killed || error.code === 'ETIMEDOUT') return { ok: false, error: 'QUERY_TIMEOUT' };
    return { ok: false, error: 'QUERY_FAILED' };
  }
  let result;
  try {
    result = JSON.parse(stdout);
  } catch {
    return { ok: false, error: 'INVALID_JSON' };
  }
  if (result?.ok === false) return { ok: false, error: 'QUERY_FAILED' };
  try {
    return project(result);
  } catch {
    return { ok: false, error: 'INVALID_STATUS' };
  }
}

export async function handleStatus(data) {
  const uri = data?.workspaceUri;
  if (!uri) return { ok: true, status: null };
  let repo;
  try {
    repo = fileURLToPath(uri);
  } catch {
    return { ok: false, error: 'QUERY_FAILED' };
  }
  return queryStatus([repo, '--observer'], result => ({
    ok: true, status: projectObserverStatus(result),
  }));
}

export async function handlePoolLive() {
  return queryStatus(['--pool'], result => {
    const pool = result?.pool ?? result;
    if (pool?.reachable === false) return { ok: false, error: 'POOL_UNREACHABLE' };
    return { ok: true, pool: projectPoolLive(pool) };
  });
}
