import { hash } from './repository.mjs';
import { authenticate, isLock, transcriptLines } from './lock.mjs';
import { join, relative, resolve } from 'node:path';
import { HISTORY } from './public/timeline.mjs';
import { decode, inspect, names, QueryError, read, roots, systemPath, withFile } from './source.mjs';

const session = /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/;
const transcript = id => join(roots().brain, id, '.system_generated/logs/transcript.jsonl');
const limit = 1024 * 1024;

const headersByPath = new Map();
const rollouts = new Map();

function remember(cache, key, value) {
  cache.delete(key);
  cache.set(key, value);
  if (cache.size > 256) cache.delete(cache.keys().next().value);
  return value;
}

function* lines(bytes, start = 0) {
  for (let end; (end = bytes.indexOf(10, start)) >= 0; start = end + 1) {
    yield bytes.subarray(start, end);
  }
}

async function headerAt(path, info) {
  const cached = headersByPath.get(path);
  if (cached && cached.dev === info.dev && cached.ino === info.ino &&
      cached.size === info.size && cached.ctimeMs === info.ctimeMs) {
    return remember(headersByPath, path, cached).header;
  }
  return withFile(path, async ({ dev, ino, size, ctimeMs }, range) => {
    // Appended turns cannot change a closed authentication window. Check its
    // exact prefix before reusing a binding across growth or an in-place rewrite.
    if (cached && cached.dev === dev && cached.ino === ino && size >= cached.offset &&
        hash(await range(0, cached.offset)) === cached.digest) {
      return remember(headersByPath, path, { ...cached, size, ctimeMs }).header;
    }
    const chunks = [];
    let length = 0, count = 0, end = 0;
    while (length < size && count < transcriptLines) {
      const chunk = await range(length, Math.min(65536, size - length));
      chunks.push(chunk);
      for (let pos = 0; count < transcriptLines && (pos = chunk.indexOf(10, pos)) >= 0; pos++) {
        end = length + pos + 1;
        count++;
      }
      length += chunk.length;
      if (length >= transcriptLines * limit) break;
    }
    const bytes = Buffer.concat(chunks);
    let last, offset = 0;
    function* records() {
      for (const line of lines(bytes)) {
        if (line.length >= limit) throw new QueryError('OUTPUT_LIMIT');
        offset += line.length + 1;
        last = decode(line);
        yield last;
      }
      if (length - end >= limit) throw new QueryError('OUTPUT_LIMIT');
    }
    const { lock } = authenticate(records());
    const header = lock && { ...lock, at: Date.parse(last.created_at) };
    // A plain user prelude is provisional until the window closes.
    if (lock || count === transcriptLines || last?.type === 'PLANNER_RESPONSE') {
      const digest = hash(bytes.subarray(0, offset));
      remember(headersByPath, path, { dev, ino, size, ctimeMs, offset, digest, header });
    }
    return header;
  });
}

async function recentHeaders(now) {
  const headers = [];
  let corrupt = 0;
  for (const id of await names(roots().brain)) {
    if (!session.test(id) || id.includes('..')) continue;
    try {
      const path = transcript(id);
      const info = await inspect(path);
      if (info.mtimeMs < now - HISTORY) continue;
      const header = await headerAt(path, info);
      if (header) headers.push({ ...header, id, at: header.at || info.mtimeMs });
    } catch (error) {
      if (error.code !== 'ENOENT') corrupt++;
    }
  }
  return { headers: headers.sort((a, b) => b.at - a.at), corrupt };
}

export async function bindLeads(paths, status, versions, now, journal) {
  if (!status.branches.length) return;
  journal.headers ??= recentHeaders(now);
  const { headers, corrupt } = await journal.headers;
  status.corrupt_events += corrupt;
  for (const branch of status.branches) {
    for (const path of paths) {
      const key = hash(path + '\0' + branch.instance_ref);
      try {
        const binding = decode((await read(resolve(roots().config, 'leads', key), { limit })).bytes);
        if (Number.isSafeInteger(binding.contract_version) && binding.contract_version === versions.get(branch.instance_ref) &&
            typeof binding.recipient === 'string' && session.test(binding.recipient) && !binding.recipient.includes('..')) {
          branch.agy_lead_session_id = binding.recipient;
          break;
        }
      } catch (error) {
        if (error.code !== 'ENOENT') status.corrupt_branches++;
      }
    }
    if (branch.agy_lead_session_id) continue;
    const delegation = status.delegations.find(d => d.child_instance_ref === branch.instance_ref &&
      d.delegation_id === branch.delegation_id && d.child_branch === branch.branch);
    const parent = (branch.parent_branch ?? branch.base_ref).replace(/^refs\/heads\//, '');
    const header = headers.find(h => paths.has(h.repo) && h.branch === branch.branch &&
      (h.delegation_id || null) === branch.delegation_id &&
      (!h.parent_branch || (h.generation === delegation?.generation && h.parent_branch === parent)) &&
      (!branch.created_at || h.at >= Date.parse(branch.created_at)) &&
      (!branch.merged_at || h.at <= Date.parse(branch.merged_at)));
    if (header) branch.agy_lead_session_id = header.id;
  }
}

export async function reviewDetail(instance_id, review) {
  const { round, out_path } = review;
  if (!session.test(instance_id) || instance_id.includes('..') || !Number.isSafeInteger(round) || round < 1 ||
      typeof out_path !== 'string' || resolve(out_path) !== out_path) throw new QueryError('INVALID_DETAIL');
  const { cache, brain } = roots();
  const path = systemPath(out_path);
  const suffix = join('bbx-reviews', instance_id, 'r' + round + '.json');
  const id = relative(brain, path).split('/')[0];
  if (path !== systemPath(resolve(cache, suffix)) && !(session.test(id) && !id.includes('..') &&
      path === join(brain, id, 'scratch', suffix))) throw new QueryError('INVALID_DETAIL');
  const report = decode((await read(path, { limit, review: true })).bytes);
  if (report?.verdict !== review.verdict || report.intent_aligned !== review.intent_aligned) {
    throw new QueryError('INVALID_REPORT');
  }
  return { instance_id, round, report: JSON.stringify(report, null, 2) };
}

async function rollout(id) {
  const root = resolve(roots().config, 'codex-home/sessions');
  const key = join(root, id);
  const cached = rollouts.get(key);
  if (cached) {
    try {
      await inspect(cached);
      return remember(rollouts, key, cached);
    } catch (error) {
      rollouts.delete(key);
      if (error.code !== 'ENOENT') throw error;
    }
  }
  async function find(dir, depth) {
    for (const name of (await names(dir)).sort().reverse()) {
      if (depth === 3) {
        const match = name.match(/^rollout-\d{4}-\d{2}-\d{2}T\d{2}-\d{2}-\d{2}-(.+)\.jsonl$/);
        if (match?.[1] === id) return join(dir, name);
      } else if ((depth ? /^\d{2}$/ : /^\d{4}$/).test(name)) {
        const match = await find(join(dir, name), depth + 1);
        if (match) return match;
      }
    }
  }
  const path = await find(root, 0);
  if (!path) throw new QueryError('TRACE_UNAVAILABLE');
  return remember(rollouts, key, path);
}

export async function traceDetail(kind, session_id) {
  if (!session.test(session_id) || session_id.includes('..')) throw new QueryError('INVALID_DETAIL');
  const path = kind === 'agy' ? transcript(session_id) : await rollout(session_id);
  const steps = [];
  function consume(line) {
    const row = decode(line);
    const data = kind === 'agy' ? row : row.payload;
    if (!data || ['session_meta', 'turn_context'].includes(row.type) || data.type === 'reasoning') return;
    if (kind === 'agy' && isLock(row)) {
      steps.push({ ts: row.created_at, kind: row.type, summary: '队长会话绑定' });
      return;
    }
    const ts = row.created_at ?? row.timestamp;
    const { message } = data;
    const summary = Array.isArray(data.content) ? data.content.map(item => item.text).join('\n') :
      data.content ?? message ?? data.name ?? data.tool_name ?? data.type;
    if (typeof summary === 'string' && typeof data.type === 'string') {
      steps.push({ ts, kind: data.type, summary, status: data.status });
    }
  }
  return withFile(path, async ({ size }, range) => {
    const truncated = size > limit;
    const head = truncated ? 128 * 1024 : size;
    for (const line of lines(await range(0, head))) consume(line);
    if (truncated) {
      steps.push({ kind: 'elided', summary: '中间记录已省略' });
      // Include the preceding byte to distinguish a line boundary from a split record.
      const length = limit - head + 1;
      const tail = await range(size - length, length);
      const first = tail.indexOf(10);
      if (first >= 0) for (const line of lines(tail, first + 1)) consume(line);
    }
    return { kind, session_id, steps, truncated };
  });
}
