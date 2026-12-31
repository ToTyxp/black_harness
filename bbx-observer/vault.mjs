import { createHash } from 'node:crypto';
import { inflateSync } from 'node:zlib';
import { constants, realpathSync } from 'node:fs';
import { lstat, open, readdir, readlink, realpath } from 'node:fs/promises';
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

const gitOid = value => typeof value === 'string' && /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(value);
export { gitOid as isOid };

// Locate a packed object through the sorted v2 index without loading the pack or index in memory.
async function packedOffset(path, oid) {
  const target = Buffer.from(oid, 'hex');
  return withFile(path, async (_, range) => {
    const header = await range(0, 1032);
    if (header.readUInt32BE(0) !== 0xff744f63 || header.readUInt32BE(4) !== 2) throw invalid();
    const total = header.readUInt32BE(1028), width = target.length;
    let lo = target[0] ? header.readUInt32BE(4 + 4 * target[0]) : 0;
    let hi = header.readUInt32BE(8 + 4 * target[0]);
    if (hi > total || lo > hi) throw invalid();
    while (lo < hi) {
      const mid = Math.floor((lo + hi) / 2);
      const cmp = target.compare(await range(1032 + width * mid, width));
      if (cmp < 0) hi = mid;
      else if (cmp > 0) lo = mid + 1;
      else {
        const table = 1032 + (width + 4) * total;
        const offset = (await range(table + mid * 4, 4)).readUInt32BE();
        if (offset < 0x80000000) return offset;
        return Number((await range(table + total * 4 + (offset & 0x7fffffff) * 8, 8)).readBigUInt64BE());
      }
    }
    return null;
  });
}

function unpackDelta(base, delta) {
  let pos = 0;
  function byte() {
    if (pos >= delta.length) throw invalid();
    return delta[pos++];
  }
  function size() {
    let n = 0, scale = 1;
    for (;;) {
      const b = byte();
      n += (b & 127) * scale;
      if (n > frameLimit || scale > frameLimit) throw invalid();
      if (!(b & 128)) return n;
      scale *= 128;
    }
  }
  if (size() !== base.length) throw invalid();
  const result = Buffer.alloc(size());
  let written = 0;
  while (pos < delta.length) {
    const op = byte();
    if (!op) throw invalid();
    let start = 0, length = 0;
    if (op & 128) {
      for (let i = 0; i < 4; i++) if (op & (1 << i)) start += byte() * 256 ** i;
      for (let i = 0; i < 3; i++) if (op & (16 << i)) length += byte() * 256 ** i;
      length ||= 65536;
      if (start + length > base.length) throw invalid();
      base.copy(result, written, start, start + length);
    } else {
      length = op;
      delta.copy(result, written, pos, pos + length);
      pos += length;
    }
    written += length;
    if (written > result.length || pos > delta.length) throw invalid();
  }
  if (written !== result.length) throw invalid();
  return result;
}

function inflateCommit(bytes) {
  try {
    return inflateSync(bytes, { maxOutputLength: frameLimit });
  } catch {
    throw invalid();
  }
}

async function packedCommit(path, offset, width, lookup, depth) {
  if (depth > 64 || offset < 12) throw invalid();
  const bytes = await withFile(path, (stat, range) => range(offset, Math.min(frameLimit + 4096, stat.size - offset)));
  const type = (bytes[0] >> 4) & 7;
  let pos = 1;
  while (bytes[pos - 1] & 128) if (++pos > 10) throw invalid();
  if (type === 1) return inflateCommit(bytes.subarray(pos));
  let base;
  if (type === 6) {
    let b = bytes[pos++], distance = b & 127;
    while (b & 128) {
      b = bytes[pos++];
      distance = (distance + 1) * 128 + (b & 127);
      if (distance > offset) throw invalid();
    }
    if (!distance) throw invalid();
    base = await packedCommit(path, offset - distance, width, lookup, depth + 1);
  } else if (type === 7) {
    const id = bytes.subarray(pos, pos + width).toString('hex');
    pos += width;
    base = await lookup(id, depth + 1);
  } else throw invalid();
  return unpackDelta(base, inflateCommit(bytes.subarray(pos)));
}

// Only authenticated commit headers establish parent links. No refs, grafts, alternates or lazy fetches.
// Accept (common, tips, artifacts[, cache]) or (common, queries[, cache]), where
// each query has { tip, wanted, stops }. The reader owns any cross-scan cache.
export async function readAncestors(common, tips, artifacts, cache) {
  if (typeof artifacts?.get === 'function' && typeof artifacts?.set === 'function') {
    cache = artifacts;
    artifacts = undefined;
  }
  const shared = new Set([...(artifacts ?? [])].filter(gitOid)), result = new Map();
  const queries = tips && Object.hasOwn(tips, 'tip') ? [tips] : tips;
  const objects = join(common, 'objects'), packs = join(objects, 'pack');
  let indexes;
  async function lookup(oid, depth = 0) {
    if (!gitOid(oid) || depth > 64) throw invalid();
    let body;
    try {
      const file = await read(join(objects, oid.slice(0, 2), oid.slice(2)), { limit: frameLimit + 4096 });
      const raw = inflateCommit(file.bytes);
      const sep = raw.indexOf(0);
      body = raw.subarray(sep + 1);
      if (sep < 0 || raw.toString('ascii', 0, sep) !== `commit ${body.length}`) throw invalid();
    } catch (error) {
      if (error.code !== 'ENOENT') throw error;
      indexes ??= (await names(packs)).filter(name => /^pack-(?:[a-f0-9]{40}|[a-f0-9]{64})\.idx$/.test(name));
      for (const name of indexes) {
        if (name.length !== oid.length + 9) continue;
        const offset = await packedOffset(join(packs, name), oid);
        if (offset == null) continue;
        body = await packedCommit(join(packs, name.slice(0, -4) + '.pack'), offset, oid.length / 2, lookup, depth);
        break;
      }
      if (!body) throw invalid();
    }
    const digest = createHash(oid.length === 40 ? 'sha1' : 'sha256').update(`commit ${body.length}\0`).update(body);
    if (digest.digest('hex') !== oid) throw invalid();
    return body;
  }
  const parents = cache ?? new Map();
  async function parentIds(oid) {
    const key = common + '\0' + oid;
    const cached = parents.get(key);
    if (cached) return cached;
    const body = await lookup(oid);
    const end = body.indexOf('\n\n');
    if (end < 0) throw invalid();
    const [tree, ...lines] = body.toString('latin1', 0, end).split('\n');
    if (!tree.startsWith('tree ') || !gitOid(tree.slice(5)) || tree.length !== oid.length + 5) throw invalid();
    const ids = [];
    for (const line of lines) {
      if (!line.startsWith('parent ')) break;
      const parent = line.slice(7);
      if (!gitOid(parent) || parent.length !== oid.length) throw invalid();
      ids.push(parent);
    }
    parents.set(key, Object.freeze(ids));
    return ids;
  }
  for (const query of new Set(queries)) {
    const tip = typeof query === 'string' ? query : query?.tip;
    if (!gitOid(tip)) continue;
    const wanted = typeof query === 'string' ? shared : new Set([...(query.wanted ?? [])].filter(gitOid));
    if (!wanted.size) continue;
    const found = result.get(tip) ?? new Set();
    result.set(tip, found);
    // A boundary may itself be a wanted parent. Never open it or walk past it.
    // Interleave stop ancestry expansion so diverged main_base_sha stops overtake at the fork base.
    const stopVisited = new Set([...(query.stops ?? [])].filter(gitOid));
    const stopQueue = [...stopVisited];
    const tipVisited = new Set(), tipQueue = [tip];
    const remaining = new Set(wanted);
    remaining.delete(tip);
    let tipIdx = 0, stopIdx = 0;
    const expandStopStep = async () => {
      if (stopIdx >= stopQueue.length) return;
      const stopOid = stopQueue[stopIdx++];
      let stopParents;
      try {
        stopParents = await parentIds(stopOid);
      } catch (error) {
        if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM'].includes(error.code)) throw error;
        return;
      }
      for (const sp of stopParents) {
        if (!stopVisited.has(sp)) {
          stopVisited.add(sp);
          stopQueue.push(sp);
        }
      }
    };
    while (tipIdx < tipQueue.length && remaining.size > 0) {
      const oid = tipQueue[tipIdx++];
      if (tipVisited.has(oid) || stopVisited.has(oid)) continue;
      tipVisited.add(oid);
      let ids;
      try {
        ids = await parentIds(oid);
      } catch (error) {
        if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM'].includes(error.code)) throw error;
        // A missing or unreadable object can become available on a later scan.
        continue;
      }
      for (const parent of ids) {
        if (remaining.delete(parent)) found.add(parent);
        if (!tipVisited.has(parent) && !stopVisited.has(parent)) tipQueue.push(parent);
      }
      if (tipIdx < tipQueue.length && remaining.size > 0) {
        await expandStopStep();
        await expandStopStep();
      }
    }
  }
  return result;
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

async function verifyLegacyRenamedWorkspace(common, wsRoot, wsKey) {
  let wsCanon;
  try {
    wsCanon = await directory(wsRoot);
  } catch (error) {
    if (error.code === 'ENOENT') return { ok: false, oldPrimary: null };
    throw error;
  }
  const registry = join(common, 'worktrees');
  for (const adminName of await names(registry)) {
    try {
      const adminDir = await directory(join(registry, adminName));
      const backlink = resolve(adminDir, await pointer(join(adminDir, 'gitdir')));
      if (basename(backlink) !== '.git') continue;
      const child = await directory(dirname(backlink));
      if (!child.startsWith(wsCanon + '/')) continue;
      const markerInfo = await inspect(backlink);
      if (!markerInfo.isFile()) continue;
      const targetAdmin = resolve(child, await pointer(backlink, 'gitdir: '));
      const oldCommon = dirname(dirname(targetAdmin));
      if (basename(dirname(targetAdmin)) !== 'worktrees' || basename(oldCommon) !== '.git' ||
          dirname(dirname(oldCommon)) !== dirname(wsCanon) ||
          hash(oldCommon).slice(0, 16) !== wsKey) continue;
      const oldGone = await lstat(oldCommon).then(() => false, err => err.code === 'ENOENT');
      if (!oldGone) continue;
      const oldPrimary = dirname(oldCommon);
      const primaryGone = await lstat(oldPrimary).then(() => false, err => err.code === 'ENOENT');
      return { ok: true, oldPrimary: primaryGone ? oldPrimary : null };
    } catch (error) {
      if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM'].includes(error.code)) throw error;
    }
  }
  return { ok: false, oldPrimary: null };
}

export async function workspaceRoots({ primary, common, root }, paths) {
  if (root === null) return { authenticated: [], display: [], relocatedFrom: [], conflict: false };
  const commonInfo = await inspect(common);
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
  const ownKey = hash(common).slice(0, 16);
  const key = id ?? ownKey;
  const canonical = '.bbx-worktrees-' + key;
  const candidates = [];
  const seenRoots = new Set();
  const addCandidate = (wsRoot, wsKey) => {
    if (seenRoots.has(wsRoot)) return;
    seenRoots.add(wsRoot);
    candidates.push([wsRoot, wsKey]);
  };
  for (const path of aliases) {
    addCandidate(join(dirname(path), canonical), key);
    if (!id && path !== primary) {
      const legacyKey = hash(join(path, '.git')).slice(0, 16);
      const legacy = '.bbx-worktrees-' + legacyKey;
      addCandidate(join(dirname(primary), legacy), legacyKey);
      addCandidate(join(dirname(path), legacy), legacyKey);
    }
  }
  const display = candidates.map(([wsRoot]) => wsRoot);
  const authenticated = [], relocatedFrom = [];
  let conflict = false;
  for (const [wsRoot, wsKey] of candidates) {
    const matchesOwnPath = wsKey === ownKey ||
      aliases.some(alias => wsKey === hash(join(alias, '.git')).slice(0, 16));
    const bindingPath = join(wsRoot, '.bbx-workspace.json');
    try {
      const { bytes } = await read(bindingPath, { limit: 65536 });
      const record = decode(bytes);
      const old = record?.common_git;
      const validShape = Boolean(record && typeof record === 'object' && !Array.isArray(record) &&
        Object.keys(record).length === 5 && record.version === 1 && record.workspace_id === wsKey &&
        record.common_dev === commonInfo.dev && record.common_ino === commonInfo.ino &&
        typeof old === 'string' && resolve(old) === old);
      if (!validShape) {
        conflict = true;
        continue;
      }
      if (old !== common) {
        let sameOld = false;
        try {
          const oldInfo = await inspect(old);
          sameOld = oldInfo.dev === commonInfo.dev && oldInfo.ino === commonInfo.ino;
        } catch (error) {
          if (error.code === 'ENOENT') {
            sameOld = true;
            const oldPrimary = dirname(old);
            if (basename(old) === '.git' && await lstat(oldPrimary).then(() => false, err => err.code === 'ENOENT')) {
              relocatedFrom.push(oldPrimary);
            }
          } else sameOld = false;
        }
        if (!sameOld) {
          conflict = true;
          continue;
        }
      }
      await directory(wsRoot);
      authenticated.push(wsRoot);
    } catch (error) {
      if (error.code !== 'ENOENT') {
        conflict = true;
        continue;
      }
      try {
        await directory(wsRoot);
      } catch (dirError) {
        if (dirError.code !== 'ENOENT') {
          conflict = true;
          continue;
        }
      }
      if (matchesOwnPath) {
        authenticated.push(wsRoot);
        continue;
      }
      let renamed = { ok: false, oldPrimary: null };
      try {
        renamed = await verifyLegacyRenamedWorkspace(common, wsRoot, wsKey);
      } catch {
        conflict = true;
        continue;
      }
      if (renamed.ok) {
        authenticated.push(wsRoot);
        if (renamed.oldPrimary) relocatedFrom.push(renamed.oldPrimary);
        continue;
      }
      const occupied = (await names(wsRoot)).length > 0;
      let liveOriginal = false;
      for (const sib of await names(dirname(wsRoot))) {
        const sibCommon = join(dirname(wsRoot), sib, '.git');
        if (hash(sibCommon).slice(0, 16) === wsKey &&
            await lstat(sibCommon).then(() => true, () => false)) {
          liveOriginal = true;
          break;
        }
      }
      if (occupied || liveOriginal) conflict = true;
    }
  }
  return { authenticated: conflict ? [] : authenticated, display, relocatedFrom: conflict ? [] : relocatedFrom, conflict };
}

export function childPath(root, target) {
  return join(root, 'children', target.toLowerCase().includes('--dep-') ? 'delegations' : '',
    basename(target).slice(0, 48) + '-' + hash(target).slice(0, 16));
}

export function realpathWithMemo(target, memo) {
  const key = 'r:' + target;
  let pending = memo.get(key);
  if (!pending) {
    pending = realpath(target).then(
      resolved => ({ ok: true, path: resolved }),
      error => {
        if (['ENOENT', 'ENOTDIR', 'ENAMETOOLONG'].includes(error?.code)) return { ok: false, missing: true };
        if (['EACCES', 'EPERM', 'ELOOP', 'EINVAL'].includes(error?.code)) return { ok: false, denied: true };
        throw error;
      },
    );
    memo.set(key, pending);
  }
  return pending;
}

function lstatInfoWithMemo(target, memo) {
  const key = 's:' + target;
  let pending = memo.get(key);
  if (!pending) {
    pending = lstat(target).then(
      info => ({ ok: true, info }),
      error => ({ ok: false, missing: ['ENOENT', 'ENOTDIR', 'ENAMETOOLONG'].includes(error?.code) }),
    );
    memo.set(key, pending);
  }
  return pending;
}

function readlinkWithMemo(target, memo) {
  const key = 'l:' + target;
  let pending = memo.get(key);
  if (!pending) {
    pending = readlink(target).then(
      link => ({ ok: true, target: link }),
      () => ({ ok: false }),
    );
    memo.set(key, pending);
  }
  return pending;
}

export function resolvePhysicalPath(rawTarget, memo = new Map(), maxLinks = 40) {
  if (typeof rawTarget !== 'string' || !rawTarget.startsWith('/') || /[\x00-\x1f\x7f]/.test(rawTarget)) {
    return Promise.resolve({ ok: false, unverified: true });
  }
  const key = 'p:' + rawTarget;
  let pending = memo.get(key);
  if (!pending) {
    pending = (async () => {
      const trailingSlash = rawTarget.length > 1 && rawTarget.endsWith('/');
      const queue = rawTarget.split('/').filter(part => part.length > 0 && part !== '.')
        .map(part => ({ part, fromLink: false }));
      let current = '/', existingAnc = '/', links = 0, missingDepth = 0, isDirectory = true, traversedMissing = false;
      const callerDotDotHops = [];
      const allDotDotAncs = [];
      while (queue.length > 0) {
        const { part, fromLink } = queue.shift();
        if (part === '..') {
          const prev = current;
          const prevAnc = existingAnc;
          current = dirname(current);
          if (missingDepth > 0) { traversedMissing = true; missingDepth--; }
          else { existingAnc = current; isDirectory = true; }
          allDotDotAncs.push(prevAnc, existingAnc);
          if (!fromLink) {
            callerDotDotHops.push({ path: prev, anc: prevAnc }, { path: current, anc: existingAnc });
          }
          continue;
        }
        const candidate = current === '/' ? '/' + part : current + '/' + part;
        if (missingDepth > 0) {
          missingDepth++;
          current = candidate;
          continue;
        }
        const st = await lstatInfoWithMemo(candidate, memo);
        if (!st.ok) {
          if (st.missing) {
            missingDepth = 1;
            current = candidate;
            continue;
          }
          return { ok: false, unverified: true };
        }
        if (st.info.isSymbolicLink()) {
          links++;
          if (links > maxLinks) return { ok: false, unverified: true };
          const linkRes = await readlinkWithMemo(candidate, memo);
          if (!linkRes.ok || typeof linkRes.target !== 'string' || !linkRes.target ||
              /[\x00-\x1f\x7f]/.test(linkRes.target)) {
            return { ok: false, unverified: true };
          }
          const linkParts = linkRes.target.split('/').filter(p => p.length > 0 && p !== '.')
            .map(p => ({ part: p, fromLink: true }));
          if (linkRes.target.startsWith('/')) {
            current = '/';
            existingAnc = '/';
            missingDepth = 0;
          }
          queue.unshift(...linkParts);
          continue;
        }
        if (queue.length > 0 && !st.info.isDirectory()) {
          return { ok: false, unverified: true };
        }
        isDirectory = st.info.isDirectory();
        current = candidate;
        existingAnc = candidate;
      }
      return {
        ok: true,
        physicalPath: current,
        existingAnc,
        lexicalPath: resolve(rawTarget),
        missing: missingDepth > 0,
        isDirectory: missingDepth === 0 && isDirectory,
        traversedMissing,
        invalidTrailingSlash: missingDepth === 0 && trailingSlash && !isDirectory,
        callerDotDotHops,
        allDotDotAncs,
        hadSymlink: links > 0,
      };
    })();
    memo.set(key, pending);
  }
  return pending;
}

async function lstatExistsWithMemo(target, memo) {
  const res = await lstatInfoWithMemo(target, memo);
  return res.ok || !res.missing;
}

function repoCommonWithMemo(dir, memo) {
  const key = 'c:' + dir;
  let pending = memo.get(key);
  if (!pending) {
    pending = resolveRepository(dir).then(
      ({ common }) => ({ ok: true, common }),
      error => {
        if (error instanceof QueryError || ['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM', 'ELOOP', 'ENAMETOOLONG'].includes(error?.code)) {
          return { ok: false };
        }
        throw error;
      },
    );
    memo.set(key, pending);
  }
  return pending;
}

function nearestGitCommonForDir(dir, memo) {
  const key = 'g:' + dir;
  let pending = memo.get(key);
  if (!pending) {
    pending = (async () => {
      if (await lstatExistsWithMemo(join(dir, '.git'), memo)) {
        const repoInfo = await repoCommonWithMemo(dir, memo);
        return repoInfo.ok ? repoInfo.common : '__UNVERIFIED_GIT__';
      }
      const parent = dirname(dir);
      if (parent === dir) return null;
      return nearestGitCommonForDir(parent, memo);
    })();
    memo.set(key, pending);
  }
  return pending;
}

export async function resolveTrustedGuidanceRoots(runtimeRoots = roots(), memo = new Map()) {
  const agyRoot = dirname(runtimeRoots.brain);
  const homeRoot = dirname(dirname(agyRoot));
  const pluginRoots = [...new Set([join(homeRoot, '.gemini/config/plugins'), runtimeRoots.plugins])]
    .filter(p => typeof p === 'string' && p.startsWith('/'));
  const result = [
    join(homeRoot, '.gemini/config'),
    ...pluginRoots,
    join(agyRoot, 'builtin'),
    join(agyRoot, 'mcp'),
    join(homeRoot, '.agents/skills'),
  ].filter(p => typeof p === 'string' && p.startsWith('/'));
  const uid = process.getuid();
  const verifyReleaseTree = async relDir => {
    if (typeof relDir !== 'string' || !relDir.startsWith('/')) return;
    const relStat = await lstatInfoWithMemo(relDir, memo);
    const relReal = await realpathWithMemo(relDir, memo);
    if (!relStat.ok || relStat.info.isSymbolicLink() || relStat.info.uid !== uid || !relReal.ok) return;
    const currentLink = join(relReal.path, 'current');
    const curStat = await lstatInfoWithMemo(currentLink, memo);
    const curReal = await realpathWithMemo(currentLink, memo);
    if (!curStat.ok || !curStat.info.isSymbolicLink() || curStat.info.uid !== uid || !curReal.ok) return;
    const snapName = basename(curReal.path);
    if (dirname(curReal.path) !== relReal.path || snapName === 'current' || snapName.startsWith('.')) return;
    const snapStat = await lstatInfoWithMemo(curReal.path, memo);
    if (!snapStat.ok || snapStat.info.isSymbolicLink() || !snapStat.info.isDirectory() || snapStat.info.uid !== uid) {
      return;
    }
    if (await lstatExistsWithMemo(join(curReal.path, '.git'), memo)) return;
    for (const bundle of ['bbx-conductor', 'bbx-runtime']) {
      const bundleDir = join(curReal.path, bundle);
      const bundleStat = await lstatInfoWithMemo(bundleDir, memo);
      if (bundleStat.ok && !bundleStat.info.isSymbolicLink() && bundleStat.info.isDirectory() &&
          bundleStat.info.uid === uid && !(await lstatExistsWithMemo(join(bundleDir, '.git'), memo))) {
        result.push(join(currentLink, bundle), bundleDir);
      }
    }
  };
  await verifyReleaseTree(runtimeRoots.releases);
  for (const pRoot of pluginRoots) {
    for (const bundle of ['bbx-conductor', 'bbx-runtime']) {
      const linkPath = join(pRoot, bundle);
      const linkStat = await lstatInfoWithMemo(linkPath, memo);
      if (!linkStat.ok || !linkStat.info.isSymbolicLink() || linkStat.info.uid !== uid) continue;
      let rawTarget;
      try {
        rawTarget = await readlink(linkPath);
      } catch {
        continue;
      }
      const hop = resolve(dirname(linkPath), rawTarget);
      if (basename(hop) !== bundle || basename(dirname(hop)) !== 'current') continue;
      await verifyReleaseTree(dirname(dirname(hop)));
    }
  }
  return [...new Set(result)];
}

async function canonicalizePathWithMemo(rawPath, memo) {
  const sys = systemPath(resolve(rawPath));
  const direct = await realpathWithMemo(sys, memo);
  if (direct.ok) return direct.path;
  const suffixParts = [];
  let cur = sys;
  while (cur !== '/') {
    suffixParts.unshift(basename(cur));
    cur = dirname(cur);
    const anc = await realpathWithMemo(cur, memo);
    if (anc.ok) {
      return anc.path === '/' ? '/' + suffixParts.join('/') : anc.path + '/' + suffixParts.join('/');
    }
  }
  return sys;
}

async function canonicalizeWalkedPath(walked, memo) {
  if (!walked.missing) {
    const direct = await realpathWithMemo(walked.physicalPath, memo);
    if (direct.ok) return direct.path;
  }
  const ancReal = await realpathWithMemo(walked.existingAnc, memo);
  if (!ancReal.ok) return systemPath(walked.physicalPath);
  if (walked.physicalPath === walked.existingAnc) return ancReal.path;
  const relTail = walked.existingAnc === '/'
    ? walked.physicalPath.slice(1)
    : walked.physicalPath.slice(walked.existingAnc.length + 1);
  return ancReal.path === '/' ? '/' + relTail : ancReal.path + '/' + relTail;
}

async function canonicalizeLexicalPath(rawPath, memo) {
  const sys = systemPath(resolve(rawPath));
  const parts = sys.split('/').filter(Boolean);
  let prefix = '/';
  let lastRealPrefix = '/';
  let splitIdx = 0;
  for (let i = 0; i < parts.length; i++) {
    const next = prefix === '/' ? '/' + parts[i] : prefix + '/' + parts[i];
    const st = await lstatInfoWithMemo(next, memo);
    if (!st.ok || st.info.isSymbolicLink()) break;
    prefix = next;
    splitIdx = i + 1;
  }
  if (splitIdx > 0) {
    const real = await realpathWithMemo(prefix, memo);
    lastRealPrefix = real.ok ? real.path : prefix;
  }
  if (splitIdx >= parts.length) return lastRealPrefix;
  const tail = parts.slice(splitIdx).join('/');
  return lastRealPrefix === '/' ? '/' + tail : lastRealPrefix + '/' + tail;
}

export async function verifyRepoAliases(basePaths, candidates = [], memo = new Map()) {
  const verified = new Set();
  const canonicalRoots = new Set();
  const rootInodes = new Set();
  for (const base of basePaths) {
    if (typeof base !== 'string' || !base.startsWith('/') || base.includes('\0')) continue;
    const sys = systemPath(base);
    verified.add(base);
    verified.add(sys);
    if (process.platform === 'darwin') {
      verified.add(sys.replace(/^\/private\/(tmp|var)(?=\/|$)/, '/$1'));
    }
    const real = await realpathWithMemo(sys, memo);
    if (real.ok) {
      canonicalRoots.add(real.path);
      verified.add(real.path);
      const st = await lstatInfoWithMemo(real.path, memo);
      if (st.ok) rootInodes.add(`${st.info.dev}:${st.info.ino}`);
    } else {
      canonicalRoots.add(await canonicalizePathWithMemo(sys, memo));
    }
  }
  if (process.platform === 'darwin') {
    const candidateKeys = new Set([...verified].map(pathKey));
    for (const cand of candidates) {
      if (typeof cand !== 'string' || !cand.startsWith('/') || cand.includes('\0') ||
          verified.has(cand) || resolve(cand) !== cand || !candidateKeys.has(pathKey(cand))) {
        continue;
      }
      const sysCand = systemPath(cand);
      const walked = await resolvePhysicalPath(sysCand, memo);
      if (!walked.ok || walked.hadSymlink) continue;
      if (!walked.missing) {
        const st = await lstatInfoWithMemo(sysCand, memo);
        const real = await realpathWithMemo(sysCand, memo);
        if (st.ok && !st.info.isSymbolicLink() && real.ok &&
            canonicalRoots.has(real.path) && rootInodes.has(`${st.info.dev}:${st.info.ino}`)) {
          verified.add(cand);
          verified.add(sysCand);
        }
      } else {
        const canon = await canonicalizeWalkedPath(walked, memo);
        if (canonicalRoots.has(canon)) {
          verified.add(cand);
          verified.add(sysCand);
        }
      }
    }
  }
  return verified;
}

export async function compileHostPathChecker({
  roots: legacyRoots = [],
  repoRoots = null,
  otherRoots = [],
  brainRoots = [],
  exactFiles = [],
  expectedCommon = undefined,
  primaryRepo = null,
} = {}, memo = new Map()) {
  const within = (candidate, rootKey) => candidate === rootKey || candidate.startsWith(rootKey + '/');
  const effectiveRepoRoots = repoRoots ?? legacyRoots;
  const addRoots = async list => {
    const keys = new Set();
    for (const root of list) {
      if (typeof root !== 'string' || root.includes('\0') || !root.startsWith('/')) continue;
      keys.add(await canonicalizeLexicalPath(root, memo));
      const walked = await resolvePhysicalPath(root, memo);
      if (walked.ok) keys.add(await canonicalizeWalkedPath(walked, memo));
    }
    return keys;
  };
  const repoRootKeys = await addRoots(effectiveRepoRoots);
  const brainRootKeys = await addRoots(brainRoots);
  const otherRootKeys = await addRoots(otherRoots);
  const exactKeys = await addRoots(exactFiles);
  let resolvedExpectedCommon = expectedCommon;
  if (resolvedExpectedCommon === undefined && typeof primaryRepo === 'string' && primaryRepo.startsWith('/')) {
    const detected = await repoCommonWithMemo(primaryRepo, memo);
    resolvedExpectedCommon = detected.ok ? detected.common : null;
  }
  let expectedCommonKeys = null;
  const expectedCommonInodes = new Set();
  if (typeof resolvedExpectedCommon === 'string' && resolvedExpectedCommon.startsWith('/')) {
    expectedCommonKeys = await addRoots([resolvedExpectedCommon]);
    const canonCommon = await canonicalizePathWithMemo(resolvedExpectedCommon, memo);
    const commonStat = await lstatInfoWithMemo(canonCommon, memo);
    if (commonStat.ok) expectedCommonInodes.add(`${commonStat.info.dev}:${commonStat.info.ino}`);
  } else if (resolvedExpectedCommon === null) {
    expectedCommonKeys = new Set();
  }
  const matchesSet = (canonCandidate, keySet) => {
    for (const rk of keySet) {
      if (within(canonCandidate, rk)) return true;
    }
    return false;
  };
  const matchesExact = canonCandidate => exactKeys.has(canonCandidate);
  const matchesAnyLexical = canonCandidate =>
    matchesExact(canonCandidate) ||
    matchesSet(canonCandidate, repoRootKeys) ||
    matchesSet(canonCandidate, brainRootKeys) ||
    matchesSet(canonCandidate, otherRootKeys);
  const hasAnyKeys = Boolean(repoRootKeys.size || brainRootKeys.size || otherRootKeys.size || exactKeys.size);
  const validEnclosingGit = async existingAncPath => {
    if (expectedCommonKeys === null) return true;
    const enclosing = await nearestGitCommonForDir(existingAncPath, memo);
    if (enclosing === null) return true;
    if (enclosing === '__UNVERIFIED_GIT__') return false;
    const canonEnclosing = await canonicalizePathWithMemo(enclosing, memo);
    if (!expectedCommonKeys.has(canonEnclosing)) return false;
    if (expectedCommonInodes.size > 0) {
      const st = await lstatInfoWithMemo(canonEnclosing, memo);
      if (!st.ok || !expectedCommonInodes.has(`${st.info.dev}:${st.info.ino}`)) return false;
    }
    return true;
  };
  const checkResolvedPath = async (canonTarget, existingAnc) => {
    if (matchesExact(canonTarget) ||
        matchesSet(canonTarget, otherRootKeys) ||
        matchesSet(canonTarget, brainRootKeys) ||
        matchesSet(canonTarget, repoRootKeys)) {
      return validEnclosingGit(existingAnc);
    }
    return false;
  };
  return async target => {
    if (!hasAnyKeys || typeof target !== 'string' ||
        /[\x00-\x1f\x7f]/.test(target) || !target.startsWith('/')) {
      return false;
    }
    const walked = await resolvePhysicalPath(target, memo);
    if (!walked.ok) return false;
    const canonPhysical = await canonicalizeWalkedPath(walked, memo);
    if (!(await checkResolvedPath(canonPhysical, walked.existingAnc))) return false;
    const canonLexWalked = await canonicalizeLexicalPath(walked.lexicalPath, memo);
    const canonLexTarget = walked.lexicalPath === target
      ? canonLexWalked
      : await canonicalizeLexicalPath(target, memo);
    if (!matchesAnyLexical(canonLexWalked) && !matchesAnyLexical(canonLexTarget)) return false;
    for (const hop of walked.callerDotDotHops) {
      const canonHop = await canonicalizeWalkedPath(
        { physicalPath: hop.path, existingAnc: hop.anc, missing: hop.path !== hop.anc },
        memo,
      );
      if (!(await checkResolvedPath(canonHop, hop.anc))) return false;
    }
    for (const anc of walked.allDotDotAncs) {
      if (!(await validEnclosingGit(anc))) return false;
    }
    return true;
  };
}

export async function directoryHasEscapingSymlink(dirPath, ownsTarget, memo = new Map()) {
  const walked = await resolvePhysicalPath(dirPath, memo);
  if (!walked.ok) return true;
  if (walked.missing) return false;
  const resolvedPath = walked.physicalPath;
  const info = await lstatInfoWithMemo(resolvedPath, memo);
  if (!info.ok || !info.info.isDirectory()) return false;
  let entries;
  try {
    entries = await readdir(resolvedPath);
  } catch (error) {
    return !['ENOENT', 'ENOTDIR'].includes(error?.code);
  }
  for (const name of entries) {
    if (name === '.git') continue;
    const entryPath = join(resolvedPath, name);
    const entryStat = await lstatInfoWithMemo(entryPath, memo);
    if (!entryStat.ok) return true;
    if (entryStat.info.isSymbolicLink() || entryStat.info.isDirectory()) {
      if (!(await ownsTarget(entryPath))) return true;
    }
  }
  return false;
}

export async function verifyRecursiveDirectoryScope(targetPath, ownsRead, ownsWrite, memo = new Map(), {
  maxEntries = 256,
  cachePrefix = '',
} = {}) {
  const walked = await resolvePhysicalPath(targetPath, memo);
  if (!walked.ok) return { ok: false, unverified: true };
  if (!(await ownsRead(targetPath))) return { ok: false, conflict: true };
  if (walked.missing) return { ok: true };
  const info = await lstatInfoWithMemo(walked.physicalPath, memo);
  if (!info.ok) return { ok: false, unverified: true };
  if (!info.info.isDirectory()) return { ok: true };
  const rootDir = walked.physicalPath;
  const memoKey = cachePrefix ? `recScope:${cachePrefix}:${rootDir}` : null;
  if (memoKey && memo.has(memoKey)) return memo.get(memoKey);
  const remember = outcome => {
    if (memoKey) memo.set(memoKey, outcome);
    return outcome;
  };
  const visitedDirs = new Set([rootDir]);
  const queue = [{ realDir: rootDir, logicalDir: rootDir }];
  let scanned = 0;
  while (queue.length) {
    const { realDir, logicalDir } = queue.shift();
    let entries;
    try {
      entries = await readdir(realDir, { withFileTypes: true });
    } catch (error) {
      if (['ENOENT', 'ENOTDIR'].includes(error?.code)) continue;
      return remember({ ok: false, unverified: true });
    }
    if (realDir !== rootDir && entries.some(e => e.name === '.git')) {
      if (!(await ownsWrite(logicalDir))) return remember({ ok: false, conflict: true });
    }
    for (const dirent of entries) {
      if (dirent.name === '.git') continue;
      if (dirent.isSymbolicLink()) {
        const childLogical = join(logicalDir, dirent.name);
        if (!(await ownsRead(childLogical))) return remember({ ok: false, conflict: true });
        const symReal = await realpathWithMemo(join(realDir, dirent.name), memo);
        if (!symReal.ok) return remember({ ok: false, conflict: true });
        const symInfo = await lstatInfoWithMemo(symReal.path, memo);
        if (!symInfo.ok) return remember({ ok: false, unverified: true });
        if (symInfo.info.isDirectory() && !visitedDirs.has(symReal.path)) {
          visitedDirs.add(symReal.path);
          queue.push({ realDir: symReal.path, logicalDir: childLogical });
        }
      }
    }
    scanned += entries.length;
    if (scanned > maxEntries) return remember({ ok: false, unverified: true });
    for (const dirent of entries) {
      if (dirent.name === '.git' || !dirent.isDirectory()) continue;
      const subReal = join(realDir, dirent.name);
      if (!visitedDirs.has(subReal)) {
        visitedDirs.add(subReal);
        queue.push({ realDir: subReal, logicalDir: join(logicalDir, dirent.name) });
      }
    }
  }
  return remember({ ok: true });
}

export async function verifyHostPathOwnership(target, allowedRoots, memo = new Map()) {
  const check = await compileHostPathChecker({ roots: allowedRoots }, memo);
  return check(target);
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
