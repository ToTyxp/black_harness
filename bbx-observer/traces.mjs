import { createHash } from 'node:crypto';
import { join, resolve } from 'node:path';
import { HISTORY } from './public/timeline.mjs';
import { decode, inspect, names, QueryError, read, roots } from './source.mjs';

const session = /^[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/;
const transcript = id => join(roots().brain, id, '.system_generated/logs/transcript.jsonl');
const limit = 1024 * 1024;

function lock(row) {
  if (!['USER_INPUT', 'SYSTEM_MESSAGE'].includes(row.type) || typeof row.content !== 'string') return;
  const body = row.content.trimStart().replace(/^(?:The following is a <SYSTEM_MESSAGE>[^\n]*\s*)?<SYSTEM_MESSAGE>\s*\[Message\][^\n]*?\bsender=\S+[^\n]*?\bcontent=\s*/, '');
  const match = body.match(/^\[SUBAGENT_LOCK role=(squad_lead|deputy) branch=([^\s\]]+)(?: parent=([^\s\]]+) delegation=([^\s\]]+) gen=[1-9]\d*)? repo=("[^"]+"|'[^']+'|[^\s\]]+)(?: protect=[^\r\n]*)?\](?=\s|<|$)/);
  if (!match || (match[1] === 'deputy') !== !!match[4]) return;
  return { branch: match[2], parent: match[3], delegation: match[4], repo: match[5].replace(/^["']|["']$/g, '') };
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
      const { bytes, truncated } = await read(path, { limit: 65536, part: 'head' });
      const end = bytes.indexOf(10);
      if (end === -1 && truncated) continue;
      const first = decode(end < 0 ? bytes : bytes.subarray(0, end));
      const header = lock(first);
      if (header) headers.push({ ...header, id, at: Date.parse(first.created_at) || info.mtimeMs });
    } catch (error) {
      if (error.code !== 'ENOENT') corrupt++;
    }
  }
  return { headers: headers.sort((a, b) => b.at - a.at), corrupt };
}

export async function bindLeads(repo, status, versions, now, journal) {
  if (!status.branches.length) return;
  journal.headers ??= recentHeaders(now);
  const { headers, corrupt } = await journal.headers;
  status.corrupt_events += corrupt;
  for (const branch of status.branches) {
    const key = createHash('sha256').update(repo + '\0' + branch.instance_ref).digest('hex');
    try {
      const binding = decode((await read(resolve(roots().config, 'leads', key), { limit })).bytes);
      if (Number.isSafeInteger(binding.contract_version) && binding.contract_version === versions.get(branch.instance_ref) &&
          typeof binding.recipient === 'string' && session.test(binding.recipient) && !binding.recipient.includes('..')) {
        branch.agy_lead_session_id = binding.recipient;
        continue;
      }
    } catch (error) {
      if (error.code !== 'ENOENT') status.corrupt_branches++;
    }
    const header = headers.find(h => h.repo === repo && h.branch === branch.branch &&
      (h.delegation ?? null) === branch.delegation_id &&
      (!h.parent || h.parent === (branch.parent_branch ?? branch.base_ref).replace(/^refs\/heads\//, '')) &&
      (!branch.created_at || h.at >= Date.parse(branch.created_at)) &&
      (!branch.merged_at || h.at <= Date.parse(branch.merged_at)));
    if (header) branch.agy_lead_session_id = header.id;
  }
}

export async function reviewDetail(instance_id, review) {
  const { round, out_path } = review;
  if (typeof out_path !== 'string' || resolve(out_path) !== out_path ||
      !out_path.endsWith('/bbx-reviews/' + instance_id + '/r' + round + '.json')) throw new QueryError('INVALID_DETAIL');
  const report = decode((await read(out_path, { limit })).bytes);
  if (report?.verdict !== review.verdict || report.intent_aligned !== review.intent_aligned) {
    throw new QueryError('INVALID_REPORT');
  }
  return { instance_id, round, report: JSON.stringify(report, null, 2) };
}

async function rollout(id) {
  const root = resolve(roots().config, 'codex-home/sessions');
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
  return path;
}

export async function traceDetail(kind, session_id) {
  const path = kind === 'agy' ? transcript(session_id) : await rollout(session_id);
  const { bytes, truncated } = await read(path, { limit, part: 'tail' });
  const steps = [];
  let offset = truncated ? bytes.indexOf(10) + 1 : 0;
  if (truncated && !offset) throw new QueryError('OUTPUT_LIMIT');
  while (offset < bytes.length) {
    const end = bytes.indexOf(10, offset);
    const row = decode(bytes.subarray(offset, end < 0 ? bytes.length : end));
    offset = end < 0 ? bytes.length : end + 1;
    const data = kind === 'agy' ? row : row.payload;
    if (!data || ['session_meta', 'turn_context'].includes(row.type) || data.type === 'reasoning') continue;
    if (kind === 'agy' && lock(row)) {
      steps.push({ ts: row.created_at, kind: row.type, summary: '队长会话绑定' });
      continue;
    }
    const ts = row.created_at ?? row.timestamp;
    const { message } = data;
    const summary = Array.isArray(data.content) ? data.content.map(item => item.text).join('\n') :
      data.content ?? message ?? data.name ?? data.tool_name ?? data.type;
    if (typeof summary === 'string' && typeof data.type === 'string') {
      steps.push({ ts, kind: data.type, summary, status: data.status });
    }
  }
  return { kind, session_id, steps, truncated };
}
