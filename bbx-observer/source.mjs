import { constants, realpathSync } from 'node:fs';
import { lstat, open, readdir, realpath } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { homedir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import { POOL_INTERVAL_MS, runtimeDirs } from './config.mjs';
import { projectPoolLive } from './projection.mjs';

export const roots = () => runtimeDirs(realpathSync(homedir()));
const frameLimit = 1024 * 1024;
const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });

export class QueryError extends Error {
  constructor(code) {
    super(code);
    this.code = code;
  }
}

export function publicError(error) {
  if (error instanceof QueryError) return error.code;
  return 'INVALID_STATUS';
}

export function decode(bytes) {
  const source = decoder.decode(bytes);
  const result = JSON.parse(source, (_, value) => {
    if (typeof value === 'number' && !Number.isFinite(value)) throw new Error('INVALID_JSON');
    return value;
  });
  // JSON.parse validates syntax but silently replaces duplicate object members.
  const stack = [];
  for (const [token, key] of source.matchAll(/("(?:[^"\\]|\\.)*")\s*:?|[{}]/g)) {
    if (token === '{') stack.push(new Set());
    else if (token === '}') stack.pop();
    else if (token.endsWith(':')) {
      const name = JSON.parse(key);
      if (stack.at(-1).has(name)) throw new Error('INVALID_JSON');
      stack.at(-1).add(name);
    }
  }
  return result;
}

export async function inspect(path) {
  const info = await lstat(path);
  if (info.isSymbolicLink()) throw new QueryError('UNSAFE_PATH');
  const canonical = await realpath(path);
  // Darwin exposes /tmp and /var through system links.
  const expected = process.platform === 'darwin' ? path.replace(/^\/(tmp|var)\//, '/private/$1/') : path;
  if (canonical !== expected || info.uid !== process.getuid()) {
    throw new QueryError('UNSAFE_PATH');
  }
  return info;
}

export async function names(path) {
  try {
    if (!(await inspect(path)).isDirectory()) throw new QueryError('UNSAFE_PATH');
    return await readdir(path);
  } catch (error) {
    if (error.code === 'ENOENT') return [];
    throw error;
  }
}

export async function read(path, { limit = 16 * frameLimit, part, privateMode = false } = {}) {
  const info = await inspect(path);
  if (!info.isFile() || info.nlink !== 1 || (privateMode && (info.mode & 0o7777) !== 0o600)) {
    throw new QueryError('UNSAFE_PATH');
  }
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await file.stat();
    if (stat.dev !== info.dev || stat.ino !== info.ino || stat.mode !== info.mode ||
        stat.uid !== info.uid || stat.nlink !== 1) throw new QueryError('UNSAFE_PATH');
    const truncated = stat.size > limit;
    if (truncated && !part) throw new QueryError('OUTPUT_LIMIT');
    const bytes = Buffer.alloc(Math.min(stat.size, limit));
    const start = part === 'tail' && truncated ? stat.size - limit : 0;
    let pos = 0;
    while (pos < bytes.length) {
      const { bytesRead } = await file.read(bytes, pos, bytes.length - pos, start + pos);
      if (!bytesRead) throw new QueryError('INCOMPLETE_READ');
      pos += bytesRead;
    }
    return { bytes, truncated, updated: stat.mtime };
  } finally {
    await file.close();
  }
}

export async function readPool() {
  const config = resolve(roots().config);
  try {
    if (!(await inspect(config)).isDirectory()) throw new QueryError('UNSAFE_PATH');
    const credential = await read(join(config, 'pool-observer.json'), { privateMode: true, limit: frameLimit });
    const state = decode(credential.bytes);
    if (!state) throw new QueryError('INVALID_POOL');
    const { socket_path: path, token } = state;
    if (typeof token !== 'string' || !token || typeof path !== 'string' ||
        Buffer.byteLength(path) > 103 || path.includes('\0')) throw new QueryError('INVALID_POOL');
    if (path !== join(config, 'pool.sock')) {
      if (!/^\/tmp\/bbx-runner-[\w-]+\/pool\.sock$/.test(path) ||
          ((await inspect(dirname(path))).mode & 0o7777) !== 0o700) throw new QueryError('INVALID_POOL');
    }
    const info = await inspect(path);
    if (!info.isSocket() || (info.mode & 0o7777) !== 0o600) throw new QueryError('INVALID_POOL');
    return await requestStatus(createConnection({ path }), token);
  } catch (error) {
    if (error.code === 'ENOENT' || error.code === 'ECONNREFUSED') return { running: false, live_turns: [] };
    if (error instanceof QueryError) throw error;
    if (['EACCES', 'EPERM', 'ELOOP'].includes(error.code)) throw new QueryError('UNSAFE_PATH');
    throw new QueryError('INVALID_POOL');
  }
}

export async function requestStatus(socket, token) {
  const timer = setTimeout(() => socket.destroy(new QueryError('QUERY_TIMEOUT')), POOL_INTERVAL_MS);
  try {
    socket.write(JSON.stringify({ action: 'status', token }) + '\n');
    const chunks = [];
    let size = 0;
    for await (const chunk of socket) {
      size += chunk.length;
      if (size > frameLimit) throw new QueryError('OUTPUT_LIMIT');
      chunks.push(chunk);
      if (!chunk.includes(10)) continue;
      if (chunk.indexOf(10) !== chunk.length - 1) throw new QueryError('INVALID_POOL');
      return projectPoolLive(decode(Buffer.concat(chunks)));
    }
    throw new QueryError('POOL_UNREACHABLE');
  } finally {
    clearTimeout(timer);
    socket.destroy();
  }
}
