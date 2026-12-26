import { createHash } from 'node:crypto';
import { basename, dirname, join, resolve } from 'node:path';
import { inspect, names, pathKey, QueryError, read } from './source.mjs';

export const hash = text => createHash('sha256').update(text).digest('hex');
const invalid = () => new QueryError('INVALID_REPO');
const text = new TextDecoder('utf-8', { fatal: true });

async function pointer(path, prefix = '') {
  const { bytes } = await read(path, { limit: 4096 });
  let value;
  try {
    value = text.decode(bytes).replace(/\r?\n$/, '');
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
  const target = await pointer(marker, 'gitdir: ');
  if (await directory(resolve(repo, target)) !== gitdir) throw invalid();
  return { common, repo };
}

export async function repository(path) {
  if (typeof path !== 'string' || !path.startsWith('/') || path !== resolve(path) || path.includes('\0')) throw invalid();
  const repo = await directory(path);
  const marker = join(repo, '.git');
  const info = await inspect(marker);
  let common = info.canonical;
  if (info.isFile()) {
    const entry = resolve(repo, await pointer(marker, 'gitdir: '));
    const linked = await registration(entry);
    if (linked.repo !== repo) throw invalid();
    common = linked.common;
  } else if (!info.isDirectory()) throw invalid();
  const primary = await directory(dirname(common));
  const root = await directory(join(common, 'bbx'));
  return { primary, common, root };
}

export async function checkoutPaths({ primary, common }, repo, events) {
  const paths = new Set([primary, repo]);
  const registry = join(common, 'worktrees');
  for (const name of await names(registry)) {
    try {
      const linked = await registration(join(registry, name));
      if (linked.common === common) paths.add(linked.repo);
    } catch (error) {
      // A pruned checkout or invalid entry never grants a journal or relay binding.
      if (!(error instanceof QueryError) &&
          !['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM'].includes(error.code)) throw error;
    }
  }
  if (process.platform === 'darwin') {
    const candidates = new Set([...paths].map(pathKey));
    for (const path of new Set(events.map(e => e.repo))) {
      if (paths.has(path) || !candidates.has(pathKey(path)) || resolve(path) !== path) continue;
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
  let id;
  try {
    id = await pointer(join(root, 'workspace_id'));
    if (!/^[A-Za-z0-9][A-Za-z0-9_-]{0,119}$/.test(id)) throw invalid();
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  const aliases = [primary];
  for (const path of paths) {
    if (path === primary || pathKey(path) !== pathKey(primary)) continue;
    if (await directory(path) === primary) aliases.push(path);
  }
  const canonical = '.bbx-worktrees-' + (id ?? hash(common).slice(0, 16));
  const roots = new Set();
  for (const path of aliases) {
    roots.add(join(dirname(path), canonical));
    if (!id && path !== primary) {
      const legacy = '.bbx-worktrees-' + hash(join(path, '.git')).slice(0, 16);
      roots.add(join(dirname(primary), legacy));
      roots.add(join(dirname(path), legacy));
    }
  }
  return [...roots];
}

export function childPath(root, target) {
  return join(root, 'children', target.toLowerCase().includes('--dep-') ? 'delegations' : '',
    basename(target).slice(0, 48) + '-' + hash(target).slice(0, 16));
}
