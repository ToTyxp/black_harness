import { createHash } from 'node:crypto';
import { constants, realpathSync } from 'node:fs';
import { lstat, open, readdir, realpath } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { homedir } from 'node:os';
import { basename, dirname, join, resolve } from 'node:path';
import { MAX_JSONL_LINE_BYTES, POOL_INTERVAL_MS, runtimeDirs } from './config.mjs';
import { projectPoolLive, QueryError } from './projection.mjs';

export const roots = () => runtimeDirs(realpathSync(homedir()));
export const hash = text => createHash('sha256').update(text).digest('hex');
const frameLimit = 1024 * 1024;
const decoder = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true });
const unsafe = () => new QueryError('UNSAFE_PATH');
const invalid = () => new QueryError('INVALID_REPO');

export function decode(bytes) {
  try {
    const source = decoder.decode(bytes);
    const result = JSON.parse(source, (_, value) => {
      if (typeof value === 'number' && !Number.isFinite(value)) throw new QueryError('INVALID_JSON');
      return value;
    });
    // Syntax is already valid. Compare decoded member names, including escaped aliases.
    const stack = [];
    const tokens = /[{}\"]/g;
    for (let token; (token = tokens.exec(source));) {
      if (token[0] === '{') stack.push(new Set());
      else if (token[0] === '}') stack.pop();
      else {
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
        const key = JSON.parse(source.slice(token.index, end + 1));
        const keys = stack.at(-1);
        if (keys.has(key)) throw new QueryError('INVALID_JSON');
        keys.add(key);
      }
    }
    return result;
  } catch {
    throw new QueryError('INVALID_JSON');
  }
}

export function systemPath(path) {
  return process.platform === 'darwin' ? path.replace(/^\/(tmp|var)(?=\/|$)/, '/private/$1') : path;
}
export const pathKey = path => systemPath(path).normalize('NFD').toLowerCase();

export async function inspect(path) {
  if (typeof path !== 'string' || path.includes('\0') || resolve(path) !== path) throw unsafe();
  const expected = systemPath(path);
  // Darwin's /tmp and /var aliases affect the expected real path only.
  const info = await lstat(path);
  if (info.isSymbolicLink() || info.uid !== process.getuid()) throw unsafe();
  const canonical = await realpath(path);
  if (canonical !== expected) {
    if (process.platform !== 'darwin' || pathKey(canonical) !== pathKey(expected)) throw unsafe();
    for (let dir = dirname(expected); dir !== '/'; dir = dirname(dir)) {
      if ((await lstat(dir)).isSymbolicLink()) throw unsafe();
    }
  }
  return Object.assign(info, { canonical });
}

export async function names(path) {
  try {
    const info = await inspect(path);
    if (!info.isDirectory()) throw unsafe();
    return (await readdir(info.canonical)).sort();
  } catch (error) {
    if (error.code === 'ENOENT') return [];
    throw error;
  }
}

function sameFile(a, b) {
  return a.dev === b.dev && a.ino === b.ino && a.mode === b.mode && a.uid === b.uid && a.nlink === b.nlink;
}

async function checkLinks(info, review) {
  if (info.nlink === 1) return;
  if (info.nlink !== 2) throw unsafe();
  const path = info.canonical, name = basename(path), dir = dirname(path);
  let peer;
  if (review && !(info.mode & 0o222) && /^r[1-9]\d*\.json$/.test(name)) {
    peer = join(dir, '.' + name + '.pending');
  } else {
    const match = /^(.*\/\.git\/bbx)\/(archive\/)?delegation_branches\/([^/]+\.json)$/.exec(path);
    if (!match) throw unsafe();
    peer = join(match[1], match[2] ? '' : 'archive', 'delegation_branches', name);
  }
  try {
    const other = await inspect(peer);
    if (other.canonical !== peer || !sameFile(info, other)) throw unsafe();
  } catch (error) {
    if (error.code === 'ENOENT') throw unsafe();
    throw error;
  }
}

export async function withFile(path, consume, { privateMode = false, review = false } = {}) {
  const info = await inspect(path);
  if (!info.isFile() || (privateMode && ((info.mode & 0o7777) !== 0o600 || info.nlink !== 1))) throw unsafe();
  await checkLinks(info, review);
  const file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
  try {
    const stat = await file.stat();
    if (!sameFile(info, stat)) throw unsafe();
    async function range(start, length) {
      if (![start, length].every(n => Number.isSafeInteger(n) && n >= 0) || start + length > stat.size) {
        throw new QueryError('INCOMPLETE_READ');
      }
      const bytes = Buffer.alloc(length);
      let pos = 0;
      while (pos < length) {
        const { bytesRead } = await file.read(bytes, pos, length - pos, start + pos);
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
    if (truncated && !['head', 'tail'].includes(part)) throw new QueryError('OUTPUT_LIMIT');
    const start = part === 'tail' && truncated ? stat.size - limit : 0;
    return { bytes: await range(start, Math.min(stat.size, limit)), truncated, updated: stat.mtime };
  }, options);
}

async function pointer(path, prefix = '') {
  const { bytes } = await read(path, { limit: 4096 });
  let value;
  try {
    value = decoder.decode(bytes).replace(/\r?\n$/, '');
  } catch {
    throw invalid();
  }
  if (!value.startsWith(prefix) || value === prefix || /[\r\n\0]/.test(value)) throw invalid();
  return value.slice(prefix.length);
}

async function directory(path) {
  const info = await inspect(path);
  if (!info.isDirectory()) throw invalid();
  return info.canonical;
}

async function registration(entry) {
  const gitdir = await directory(entry);
  const common = dirname(dirname(gitdir));
  if (basename(dirname(gitdir)) !== 'worktrees' || basename(common) !== '.git' ||
      await directory(resolve(gitdir, await pointer(join(gitdir, 'commondir')))) !== common) throw invalid();
  const marker = resolve(gitdir, await pointer(join(gitdir, 'gitdir')));
  if (basename(marker) !== '.git') throw invalid();
  const repo = await directory(dirname(marker));
  if (await directory(resolve(repo, await pointer(marker, 'gitdir: '))) !== gitdir) throw invalid();
  return { common, repo };
}

// A present but empty heads directory is evidence that no loose branches remain.
export async function publishedHeads(common) {
  const heads = new Set();
  let available = false;
  async function collect(prefix) {
    for (const name of await names(join(common, prefix))) {
      const ref = prefix + '/' + name;
      const info = await inspect(join(common, ref));
      if (info.isDirectory()) await collect(ref);
      else if (info.isFile() && info.nlink === 1) heads.add(ref);
    }
  }
  try {
    await directory(join(common, 'refs/heads'));
    available = true;
    await collect('refs/heads');
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  try {
    const { bytes } = await read(join(common, 'packed-refs'));
    available = true;
    for (const line of decoder.decode(bytes).split(/\r?\n/)) {
      const match = /^(?:[0-9a-f]{40}|[0-9a-f]{64}) (refs\/heads\/\S+)$/.exec(line);
      if (match) heads.add(match[1]);
    }
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  return available ? heads : null;
}

export async function resolveRepository(path) {
  if (typeof path !== 'string' || path.includes('\0') || resolve(path) !== path) throw invalid();
  const repo = await directory(path);
  const marker = join(repo, '.git');
  const info = await inspect(marker);
  let common = info.canonical;
  if (info.isFile()) {
    const linked = await registration(resolve(repo, await pointer(marker, 'gitdir: ')));
    if (linked.repo !== repo) throw invalid();
    common = linked.common;
  } else if (!info.isDirectory()) throw invalid();
  const primary = await directory(dirname(common));
  if (common !== join(primary, '.git')) throw invalid();
  const head = await pointer(join(common, 'HEAD'));
  if (!/^(?:ref: refs\/[^\s\0]+|[a-f0-9]{40}|[a-f0-9]{64})$/.test(head) || head.includes('..')) throw invalid();
  await directory(join(common, 'objects'));
  await directory(join(common, 'refs'));
  let root = null;
  try {
    root = await directory(join(common, 'bbx'));
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  return { primary, common, root };
}

export async function checkoutPaths({ primary, common }, repo, events = []) {
  const paths = new Set([primary]);
  const registry = join(common, 'worktrees');
  for (const name of await names(registry)) {
    try {
      const linked = await registration(join(registry, name));
      if (linked.common === common) paths.add(linked.repo);
    } catch (error) {
      if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM'].includes(error.code)) throw error;
    }
  }
  if (process.platform === 'darwin') {
    const candidates = new Set([...paths].map(pathKey));
    for (const path of new Set([repo, ...events.map(event => event.repo)])) {
      if (typeof path !== 'string' || paths.has(path) || !candidates.has(pathKey(path)) || resolve(path) !== path) continue;
      try {
        if (paths.has(await directory(path))) paths.add(path);
      } catch (error) {
        if (!(error instanceof QueryError) && error.code !== 'ENOENT') throw error;
      }
    }
    for (const path of paths) paths.add(path.replace(/^\/private\/(tmp|var)\//, '/$1/'));
  }
  return paths;
}

export async function workspaceRoots({ primary, common, root }, paths) {
  if (root === null) return [];
  let id;
  try {
    id = await pointer(join(root, 'workspace_id'));
    if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,119}$/.test(id)) throw invalid();
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  const aliases = [primary];
  for (const path of paths) {
    if (path !== primary && pathKey(path) === pathKey(primary) && await directory(path) === primary) aliases.push(path);
  }
  const canonical = '.bbx-worktrees-' + (id ?? hash(common).slice(0, 16));
  const result = new Set();
  for (const path of aliases) {
    result.add(join(dirname(path), canonical));
    if (!id && path !== primary) {
      const legacy = '.bbx-worktrees-' + hash(join(path, '.git')).slice(0, 16);
      result.add(join(dirname(primary), legacy));
      result.add(join(dirname(path), legacy));
    }
  }
  return [...result];
}

export function childPath(root, target) {
  return join(root, 'children', target.toLowerCase().includes('--dep-') ? 'delegations' : '',
    basename(target).slice(0, 48) + '-' + hash(target).slice(0, 16));
}

export class ByteBudgetLru {
  #entries = new Map();
  #bytes = 0;
  #limit;
  constructor(maxBytes) {
    if (!Number.isSafeInteger(maxBytes) || maxBytes < 0) throw new RangeError('INVALID_BUDGET');
    this.#limit = maxBytes;
  }
  get size() { return this.#entries.size; }
  get bytes() { return this.#bytes; }
  has(key) { return this.#entries.has(key); }
  get(key) {
    const entry = this.#entries.get(key);
    if (!entry) return undefined;
    this.#entries.delete(key);
    this.#entries.set(key, entry);
    return entry.value;
  }
  delete(key) {
    const entry = this.#entries.get(key);
    if (!entry) return false;
    this.#bytes -= entry.bytes;
    return this.#entries.delete(key);
  }
  clear() {
    this.#entries.clear();
    this.#bytes = 0;
  }
  // Explicit weights include the key and any non-JSON index storage.
  set(key, value, bytes = Buffer.byteLength(String(key)) + Buffer.byteLength(JSON.stringify(value))) {
    if (!Number.isSafeInteger(bytes) || bytes <= 0) throw new RangeError('INVALID_WEIGHT');
    this.delete(key);
    if (bytes > this.#limit) return this;
    while (this.#bytes > this.#limit - bytes) this.delete(this.#entries.keys().next().value);
    this.#entries.set(key, { value, bytes });
    this.#bytes += bytes;
    return this;
  }
}

async function anchors(range, offset) {
  const length = Math.min(256, offset);
  return {
    head256: (await range(0, length)).toString('base64'),
    tail256: (await range(offset - length, length)).toString('base64'),
  };
}

async function resumable(previous, stat, range) {
  if (!previous || previous.dev !== stat.dev || previous.ino !== stat.ino ||
      stat.size < previous.size || stat.mtimeMs < previous.mtimeMs ||
      (stat.size === previous.size && (stat.mtimeMs !== previous.mtimeMs || stat.ctimeMs !== previous.ctimeMs))) return false;
  const current = await anchors(range, previous.committedOffset);
  return current.head256 === previous.head256 && current.tail256 === previous.tail256;
}

// One cursor per stream. Only LF-terminated physical records advance the checkpoint.
export class JsonlTailCursor {
  #checkpoint = null;
  #busy = false;
  get checkpoint() { return this.#checkpoint; }
  get committedOffset() { return this.#checkpoint?.committedOffset ?? 0; }

  async scan(path, onLine, onReset = () => undefined) {
    if (this.#busy) throw new QueryError('CURSOR_BUSY');
    this.#busy = true;
    try {
      return await withFile(path, async (stat, range) => {
        const previous = this.#checkpoint;
        const reset = !await resumable(previous, stat, range);
        if (reset) await onReset();
        let committedOffset = reset ? 0 : previous.committedOffset;
        let ordinal = reset ? 0 : previous.ordinal;
        let oversized_line = 0, invalid_json = 0, lines = 0;
        let parts = [], length = 0;
        for (let pos = committedOffset; pos < stat.size;) {
          const chunk = await range(pos, Math.min(64 * 1024, stat.size - pos));
          let start = 0;
          while (start < chunk.length) {
            const lf = chunk.indexOf(10, start);
            const end = lf < 0 ? chunk.length : lf;
            length += end - start;
            if (length <= MAX_JSONL_LINE_BYTES) parts.push(chunk.subarray(start, end));
            else parts.length = 0;
            if (lf < 0) break;
            const row = { ordinal: ++ordinal, start: committedOffset, end: pos + lf + 1 };
            if (length > MAX_JSONL_LINE_BYTES) {
              row.error = 'oversized_line';
              oversized_line++;
            } else {
              try {
                row.value = decode(parts.length === 1 ? parts[0] : Buffer.concat(parts, length));
              } catch (error) {
                if (error.code !== 'INVALID_JSON') throw error;
                row.error = 'invalid_json';
                invalid_json++;
              }
            }
            committedOffset = row.end;
            await onLine(row);
            lines++;
            parts = [];
            length = 0;
            start = lf + 1;
          }
          pos += chunk.length;
        }
        const { dev, ino, mtimeMs, ctimeMs, size } = stat;
        this.#checkpoint = Object.freeze({ dev, ino, mtimeMs, ctimeMs, size, committedOffset, ordinal,
          ...await anchors(range, committedOffset) });
        return { reset, lines, oversized_line, invalid_json, committedOffset };
      });
    } catch (error) {
      this.#checkpoint = null;
      throw error;
    } finally {
      this.#busy = false;
    }
  }
}

export function probePid(pid) {
  if (!Number.isSafeInteger(pid) || pid <= 0 || pid > 0x7fffffff) throw new QueryError('INVALID_PID');
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    if (error.code === 'ESRCH') return false;
    if (error.code === 'EPERM') return true;
    throw error;
  }
}

export async function readPool() {
  const config = resolve(roots().config);
  try {
    const base = await directory(config);
    const credential = await read(join(config, 'pool-observer.json'), { privateMode: true, limit: frameLimit });
    const { socket_path: path, token } = decode(credential.bytes);
    if (typeof token !== 'string' || !token || typeof path !== 'string' || path.includes('\0') ||
        Buffer.byteLength(path) > 103 || resolve(path) !== path || basename(path) !== 'pool.sock') {
      throw new QueryError('INVALID_POOL');
    }
    const endpoint = join(config, 'pool.sock');
    if (path !== endpoint && !(process.platform === 'darwin' && pathKey(path) === pathKey(endpoint) &&
        await directory(dirname(path)) === base)) {
      if (!/^\/(?:private\/)?tmp\/bbx-runner-[\w-]+\/pool\.sock$/.test(path) ||
          ((await inspect(dirname(path))).mode & 0o7777) !== 0o700) throw new QueryError('INVALID_POOL');
    }
    const info = await inspect(path);
    if (!info.isSocket() || info.nlink !== 1 || (info.mode & 0o7777) !== 0o600) throw new QueryError('INVALID_POOL');
    return await requestStatus(createConnection({ path }), token);
  } catch (error) {
    if (error.code === 'ENOENT' || error.code === 'ECONNREFUSED') return { running: false, live_turns: [] };
    if (['EACCES', 'EPERM', 'ELOOP', 'UNSAFE_PATH'].includes(error.code)) throw unsafe();
    if (['QUERY_TIMEOUT', 'OUTPUT_LIMIT', 'POOL_UNREACHABLE'].includes(error.code)) throw error;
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
