import { constants, realpathSync } from 'node:fs';
import { lstat, open, readdir, realpath } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { homedir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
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
  const tokens = /[{}"]/g;
  for (let token; (token = tokens.exec(source));) {
    if (token[0] === '{') stack.push(new Set());
    else if (token[0] === '}') stack.pop();
    else {
      // Scan valid JSON strings iteratively, including multi-megabyte run output.
      let end = token.index;
      for (;;) {
        end = source.indexOf('"', end + 1);
        let escapes = 0;
        while (source[end - escapes - 1] === '\\') escapes++;
        if (escapes % 2 === 0) break;
      }
      tokens.lastIndex = end + 1;
      let next = end + 1;
      while (/\s/.test(source[next])) next++;
      if (source[next] !== ':') continue;
      const name = JSON.parse(source.slice(token.index, end + 1));
      if (stack.at(-1).has(name)) throw new Error('INVALID_JSON');
      stack.at(-1).add(name);
    }
  }
  return result;
}

export function systemPath(path) {
  return process.platform === 'darwin' ? path.replace(/^\/(tmp|var)(?=\/|$)/, '/private/$1') : path;
}

// Only a candidate match. The filesystem must confirm the canonical spelling.
export const pathKey = path => systemPath(path).normalize('NFD').toLowerCase();

export async function inspect(path) {
  const info = await lstat(path);
  if (info.isSymbolicLink() || info.uid !== process.getuid()) throw new QueryError('UNSAFE_PATH');
  const canonical = await realpath(path);
  const expected = systemPath(path);
  if (canonical !== expected) {
    if (process.platform !== 'darwin' || pathKey(canonical) !== pathKey(expected)) throw new QueryError('UNSAFE_PATH');
    // A case-only redirect through an ancestor symlink is not a filesystem alias.
    for (let dir = dirname(expected); dir !== '/'; dir = dirname(dir)) {
      if ((await lstat(dir)).isSymbolicLink()) throw new QueryError('UNSAFE_PATH');
    }
  }
  return Object.assign(info, { canonical });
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

export async function withFile(path, consume, { privateMode = false, review = false } = {}) {
  const info = await inspect(path);
  if (!info.isFile() || (privateMode && (info.mode & 0o7777) !== 0o600)) throw new QueryError('UNSAFE_PATH');
  if (info.nlink !== 1) {
    if (!review || info.nlink !== 2 || (info.mode & 0o222) || !/^r[1-9]\d*\.json$/.test(basename(path))) {
      throw new QueryError('UNSAFE_PATH');
    }
    const pending = await inspect(join(dirname(path), '.' + basename(path) + '.pending'));
    if (!pending.isFile() || pending.dev !== info.dev || pending.ino !== info.ino ||
        pending.mode !== info.mode || pending.nlink !== 2) throw new QueryError('UNSAFE_PATH');
  }
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await file.stat();
    if (stat.dev !== info.dev || stat.ino !== info.ino || stat.mode !== info.mode ||
        stat.uid !== info.uid || stat.nlink !== info.nlink) throw new QueryError('UNSAFE_PATH');
    async function range(start, length) {
      const bytes = Buffer.alloc(length);
      let pos = 0;
      while (pos < bytes.length) {
        const { bytesRead } = await file.read(bytes, pos, bytes.length - pos, start + pos);
        if (!bytesRead) throw new QueryError('INCOMPLETE_READ');
        pos += bytesRead;
      }
      return bytes;
    }
    return await consume(stat, range);
  } finally {
    await file.close();
  }
}

export function read(path, { limit = 16 * frameLimit, part, ...options } = {}) {
  return withFile(path, async (stat, range) => {
    const truncated = stat.size > limit;
    if (truncated && !part) throw new QueryError('OUTPUT_LIMIT');
    const start = part === 'tail' && truncated ? stat.size - limit : 0;
    const bytes = await range(start, Math.min(stat.size, limit));
    return { bytes, truncated, updated: stat.mtime };
  }, options);
}

export async function readPool() {
  const config = resolve(roots().config);
  try {
    const directory = await inspect(config);
    if (!directory.isDirectory()) throw new QueryError('UNSAFE_PATH');
    const credential = await read(join(config, 'pool-observer.json'), { privateMode: true, limit: frameLimit });
    const state = decode(credential.bytes);
    if (!state) throw new QueryError('INVALID_POOL');
    const { socket_path: path, token } = state;
    if (typeof token !== 'string' || !token || typeof path !== 'string' ||
        Buffer.byteLength(path) > 103 || path.includes('\0')) throw new QueryError('INVALID_POOL');
    const endpoint = join(config, 'pool.sock');
    const alias = process.platform === 'darwin' && path !== endpoint && pathKey(path) === pathKey(endpoint) &&
      path === resolve(path) && basename(path) === 'pool.sock' && (await inspect(dirname(path))).canonical === directory.canonical;
    if (path !== endpoint && !alias) {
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
