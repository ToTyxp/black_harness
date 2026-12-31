import { dirname, join, relative, resolve } from 'node:path';
import { AGY_HEADER_CACHE_MAX_BYTES, DETAIL_TEXT_BUDGET_BYTES as limit,
  MAX_JSONL_LINE_BYTES, ROLLOUT_INDEX_MAX_BYTES } from './config.mjs';
import { authenticate, isLock, parseSubagentLock, transcriptLines } from './lock.mjs';
import { CanonicalFact, QueryError, agyDetailId, branch, commitOid, count, detailId, goalSummary, identifier, localPath,
  positiveCount, shortText, timestamp } from './projection.mjs';
import { ByteBudgetLru, JsonlTailCursor, compileHostPathChecker, decode, directoryHasEscapingSymlink,
  hash, inspect, names, read, resolvePhysicalPath, resolveTrustedGuidanceRoots, roots, systemPath,
  verifyRecursiveDirectoryScope, verifyRepoAliases, withFile } from './vault.mjs';

const invalid = () => new QueryError('INVALID_DETAIL');
const unavailable = () => new QueryError('TRACE_UNAVAILABLE');
const transcript = id => join(roots().brain, id, '.system_generated/logs/transcript.jsonl');
const stamp = value => timestamp(value) ?? null;
const list = value => Array.isArray(value) ? value : [];
const object = value => value && typeof value === 'object' && !Array.isArray(value);

// The reader owns these caches. A standalone query has no process-wide state.
export function createTraceCaches() {
  return { rollouts: new ByteBudgetLru(ROLLOUT_INDEX_MAX_BYTES),
    headers: new ByteBudgetLru(AGY_HEADER_CACHE_MAX_BYTES),
    transcripts: new ByteBudgetLru(ROLLOUT_INDEX_MAX_BYTES) };
}

function fact(kind, id, payload, ts, repo = null) {
  return CanonicalFact({ kind, fact_id: kind + ':' + id, source: kind.startsWith('agy_') ? 'agy' : 'rollout',
    repo, ts: stamp(ts), payload });
}

function embedded(value) {
  if (typeof value !== 'string') return value;
  try {
    return decode(Buffer.from(value));
  } catch (error) {
    if (error.code !== 'INVALID_JSON') throw error;
    return null;
  }
}

const headLimit = 128 * 1024;
const elidedStep = Object.freeze({ kind: 'elided', summary: '中间记录已省略' });
const elidedBytes = Buffer.byteLength(JSON.stringify(elidedStep)) + 1;

function detailBuffer() {
  const head = [], tail = [];
  let headBytes = 0, tailBytes = 0, inTail = false, elided = false, clipped = false;
  function add(step, { rawBytes = 0, wasClipped = false } = {}) {
    const bytes = Buffer.byteLength(JSON.stringify(step)) + 1;
    const effective = Math.max(bytes, rawBytes);
    if (!inTail && !elided && headBytes + bytes <= headLimit && headBytes + effective <= limit) {
      head.push({ step, bytes });
      headBytes += bytes;
      if (wasClipped) clipped = true;
      return true;
    }
    inTail = true;
    if (!elided && headBytes + tailBytes + effective <= limit) {
      tail.push({ step, bytes });
      tailBytes += bytes;
      if (wasClipped) clipped = true;
      return true;
    }
    elided = true;
    const maxTail = limit - headBytes - elidedBytes;
    if (effective > maxTail || bytes > maxTail) return false;
    while (tail.length && tailBytes + bytes > maxTail) {
      tailBytes -= tail.shift().bytes;
    }
    if (tailBytes + bytes > maxTail) return false;
    tail.push({ step, bytes });
    tailBytes += bytes;
    if (wasClipped) clipped = true;
    return true;
  }
  function finish() {
    const steps = elided ? [...head.map(e => e.step), elidedStep, ...tail.map(e => e.step)]
      : [...head.map(e => e.step), ...tail.map(e => e.step)];
    return { steps, truncated: elided || clipped };
  }
  return { add, finish };
}

async function directoryNames(path, cache) {
  let stat;
  try {
    stat = await inspect(path);
  } catch (error) {
    if (error.code === 'ENOENT') return [];
    throw error;
  }
  if (!stat.isDirectory()) throw new QueryError('UNSAFE_PATH');
  const { dev, ino, mtimeMs } = stat;
  const previous = cache.get(path);
  if (previous && previous.dev === dev && previous.ino === ino && previous.mtimeMs === mtimeMs) return previous.names;
  const entries = await names(path);
  cache.set(path, { dev, ino, mtimeMs, names: entries });
  return entries;
}

async function* rolloutPaths(cache, dir = resolve(roots().config, 'codex-home/sessions'), depth = 0) {
  for (const name of await directoryNames(dir, cache)) {
    if (depth === 3) {
      if (/^rollout-.+\.jsonl$/.test(name)) yield join(dir, name);
    } else if ((depth ? /^\d{2}$/ : /^\d{4}$/).test(name)) {
      yield* rolloutPaths(cache, join(dir, name), depth + 1);
    }
  }
}

function sessionMeta(row) {
  const p = row?.payload;
  if (row?.type !== 'session_meta' || !detailId(p?.id)) return null;
  const spawn = p.source?.subagent?.thread_spawn;
  return { session_id: p.id, cwd: localPath(p.cwd) ?? null, created_at: stamp(p.timestamp ?? row.timestamp),
    parent_thread_id: detailId(spawn?.parent_thread_id ?? (spawn ? p.parent_thread_id : null)) ?? null,
    history_start_ordinal: count(p.subagent_history_start_ordinal) ?? null,
    depth: count(spawn?.depth) ?? null,
    agent_nickname: shortText(spawn?.agent_nickname ?? p.agent_nickname) ?? null,
    agent_role: shortText(spawn?.agent_role ?? p.agent_role) ?? null,
    root_turn_id: detailId(spawn?.root_turn_id ?? p.root_turn_id) ?? null };
}

const preForkLine = (meta, row, ordinal) => ordinal > 1 && meta?.history_start_ordinal != null &&
  count(row?.ordinal) != null && row.ordinal < meta.history_start_ordinal;

function event(row) {
  if (!object(row?.payload)) return null;
  if (row.type === 'event_msg') return row.payload;
  if (['inter_agent_communication_metadata', 'token_usage_record'].includes(row.type)) {
    return { ...row.payload, type: row.type };
  }
  return null;
}

function callEvidence(p) {
  const item = p.type === 'item_completed' ? p.item : p;
  if (!object(item)) return [];
  if (item.type === 'SubAgentActivity') {
    if (item.kind != null && !['started', 'interacted'].includes(item.kind)) return [];
    const session_id = detailId(item.agent_thread_id);
    return session_id ? [{ session_id, turn_id: detailId(item.receiver_turn_id ?? item.child_turn_id) ?? null,
      call_id: detailId(item.call_id ?? item.id) ?? null, tool: item.type }] : [];
  }
  const tool = item.tool ?? item.tool_name ?? item.type;
  if (!['spawnAgent', 'sendInput', 'followupTask', 'spawn_agent', 'send_input', 'followup_task'].includes(tool)) return [];
  const receivers = item.receiver_thread_ids ?? item.receiverThreadIds ??
    [item.receiver_thread_id ?? item.child_thread_id ?? item.agent_thread_id];
  return list(receivers).filter(detailId).map(session_id => ({ session_id,
    turn_id: detailId(item.receiver_turn_id ?? item.child_turn_id) ?? null,
    call_id: detailId(item.call_id ?? item.id) ?? null, tool }));
}

function newIndex() {
  return { meta: null, spans: [], calls: [], open: null, oversized_line: 0, invalid_json: 0,
    usage: Object.create(null), pendingUsage: {}, startedMs: null, childResponses: Object.create(null),
    roots: Object.create(null), responses: Object.create(null), baseline: null };
}

function usageTokens(p) {
  const data = p.usage ?? p.token_usage ?? p;
  const result = tokens(data);
  if (result.reasoning_tokens == null && count(data?.reasoning_output_tokens) != null) {
    result.reasoning_tokens = data.reasoning_output_tokens;
  }
  return result;
}

function addUsage(target, usage) {
  for (const [key, value] of Object.entries(usage)) {
    if (key === 'total_tokens') continue;
    const total = (target[key] ?? 0) + value;
    if (count(total) != null) target[key] = total;
  }
}

// Explicit records can arrive after completion. Untagged records stay provisional
// until the enclosing turn closes without conflicting turn identities.
function childUsage(index, p, id) {
  const response = p.response_id ?? p.usage?.response_id ?? p.token_usage?.response_id;
  if (typeof response === 'string' && response) {
    if (Object.hasOwn(index.childResponses, response)) return;
    index.childResponses[response] = 1;
  }
  if (id) addUsage(index.usage[id] ??= {}, usageTokens(p));
  else if (p.turn_id == null && index.open) addUsage(index.pendingUsage, usageTokens(p));
}

function closeChild(index, span, p) {
  const usage = index.usage[span.turn_id] ??= {};
  if (!span.ambiguous) addUsage(usage, index.pendingUsage);
  const end = count(p.completed_at_ms);
  const elapsed = index.startedMs != null && end != null
    ? end - index.startedMs : Date.parse(span.ended_at) - Date.parse(span.started_at);
  const duration = count(p.duration_ms) ?? count(elapsed);
  if (duration != null) usage.duration_ms = duration;
}

// Response records are per request. Token-count events describe a cumulative
// thread counter and are used only when no response records exist for a turn.
function rootUsage(index, p, id) {
  const active = index.open;
  const turn = id ?? (p.turn_id == null ? active?.turn_id : null);
  const usage = turn ? (index.roots[turn] ??= {}) : null;
  if (p.type === 'token_usage_record') {
    if (!usage) return;
    const value = count(usageTokens(p).reasoning_tokens);
    const response = p.response_id ?? p.usage?.response_id ?? p.token_usage?.response_id;
    if (typeof response === 'string' && response) {
      const previous = index.responses[response];
      if (previous) {
        if (previous.turn !== turn || previous.value !== value) {
          usage.invalid = true;
          index.roots[previous.turn].invalid = true;
        }
        return;
      }
      index.responses[response] = { turn, value };
    }
    if (value == null) return;
    const sum = (usage.explicit ?? 0) + value;
    if (count(sum) == null) usage.invalid = true;
    else usage.explicit = sum;
    if (!id) usage.provisional = true;
    return;
  }
  const info = p.info ?? p;
  const total = info.total_token_usage ?? info.total_usage ?? (p.type === 'token_usage' ? info.token_usage : null);
  if (!object(total)) return;
  const current = count(usageTokens(total).reasoning_tokens);
  const size = count(total.total_tokens);
  const previous = index.baseline;
  if (current == null) { index.baseline = null; return; }
  index.baseline = { current, size };
  if (!usage || !active || active.turn_id !== turn) return;
  usage.hasTotal = true;
  let delta;
  if (previous) {
    if (current === previous.current && size === previous.size) return;
    if (current < previous.current || (size != null && previous.size != null && size < previous.size)) {
      usage.discontinuous = true;
      return;
    }
    delta = current - previous.current;
  } else {
    const last = info.last_token_usage;
    // A resumed thread may start with an arbitrary cumulative total.
    if (!object(last) || size == null || size !== count(last.total_tokens) ||
        current !== count(usageTokens(last).reasoning_tokens)) {
      usage.discontinuous = true;
      return;
    }
    delta = current;
  }
  usage.delta = (usage.delta ?? 0) + delta;
}

function rootReasoning(index, span) {
  const usage = index.roots[span.turn_id];
  if (!usage || usage.invalid || span.ambiguous || index.meta.parent_thread_id) return null;
  if (usage.explicit != null) return usage.provisional && span.end_ordinal == null ? null : usage.explicit;
  return !usage.discontinuous && span.end_ordinal != null ? count(usage.delta) ?? null : null;
}

function indexLine(index, { value: row, ordinal, error }) {
  if (error) index[error]++;
  if (ordinal === 1) index.meta = sessionMeta(row);
  if (!index.meta || preForkLine(index.meta, row, ordinal)) return;
  if (ordinal > 1 && row?.type === 'session_meta') {
    index.meta = null;
    return;
  }
  const p = event(row) ?? (['token_usage_record', 'token_usage'].includes(row?.type) && object(row.payload)
    ? { ...row.payload, type: row.type } : null);
  if (!p) return;
  const id = detailId(p.turn_id);
  if (p.type === 'task_started') {
    if (index.open) index.open.ambiguous = true;
    index.open = null;
    index.pendingUsage = {};
    index.startedMs = count(p.started_at_ms) ?? null;
    if (!id) return;
    const span = { session_id: index.meta.session_id, turn_id: id, start_ordinal: ordinal,
      end_ordinal: null, started_at: stamp(row.timestamp), ended_at: null,
      parent_turn_id: detailId(p.turn_attribution?.parent_turn_id ?? p.parent_turn_id) ?? null,
      root_turn_id: detailId(p.root_turn_id) ?? index.meta.root_turn_id,
      call_id: detailId(p.call_id ?? p.parent_call_id) ?? null, ambiguous: false };
    index.spans.push(span);
    index.open = span;
    return;
  }
  const active = index.open;
  if (!index.meta.parent_thread_id && ['token_usage_record', 'token_count', 'token_usage'].includes(p.type)) {
    rootUsage(index, p, id);
    return;
  }
  if (active && id && active.turn_id !== id) active.ambiguous = true;
  if (p.type === 'token_usage_record' && index.meta.parent_thread_id) {
    childUsage(index, p, id);
    return;
  }
  if (p.type === 'task_complete' || p.type === 'turn_aborted') {
    if (active && id === active.turn_id) {
      active.end_ordinal = ordinal;
      active.ended_at = stamp(row.timestamp);
      if (index.meta.parent_thread_id) closeChild(index, active, p);
      else if (!index.roots[active.turn_id]?.hasTotal) index.baseline = null;
    }
    index.open = null;
    return;
  }
  if (p.type === 'inter_agent_communication_metadata' && active && id === active.turn_id) {
    active.root_turn_id ??= detailId(p.root_turn_id) ?? null;
    active.call_id ??= detailId(p.call_id) ?? null;
  }
  if (!['item_completed', 'inter_agent_communication_metadata'].includes(p.type)) return;
  for (const call of callEvidence(p)) {
    if (id || active) index.calls.push({ ...call, parent: id ?? active.turn_id, ordinal, implicit: !id });
  }
}

async function indexFile(path, cache) {
  // Remove the mutable cursor while scanning. Concurrent readers can build independent snapshots.
  const previous = cache.get(path);
  cache.delete(path);
  const cursor = previous?.cursor ?? new JsonlTailCursor();
  let index = previous?.index;
  await cursor.scan(path, line => indexLine(index, line), () => { index = newIndex(); });
  const checkpoint = cursor.checkpoint;
  cache.set(path, { cursor, index, checkpoint });
  return { path, checkpoint, index };
}

function contains(span, ordinal) {
  return !span.ambiguous && span.start_ordinal < ordinal && ordinal < span.end_ordinal;
}

function uniqueSpans(index) {
  const spans = new Map();
  for (const span of index.spans) spans.set(span.turn_id, spans.has(span.turn_id) ? null : span);
  return spans;
}

async function sessions(cache) {
  const files = new Map();
  for await (const path of rolloutPaths(cache)) {
    const file = await indexFile(path, cache);
    const id = file.index.meta?.session_id;
    if (id) files.set(id, files.has(id) ? null : file);
  }
  return files;
}

// Require both the child's thread ancestry and a unique parent turn with sufficient call evidence.
// Thread ancestry alone never grants a turn; cross-parent ambiguity and explicit ID conflicts are rejected.
function childLinks(files) {
  const links = new Map();
  for (const file of files.values()) {
    if (!file) continue;
    const { index } = file;
    const parent = files.get(index.meta.parent_thread_id)?.index;
    if (!parent || parent === index) continue;
    const parents = uniqueSpans(parent);
    const children = [...uniqueSpans(index).values()].filter(Boolean);
    const callsBySpan = new Map();
    for (const call of parent.calls) {
      const span = parents.get(call.parent);
      if (!span || call.session_id !== index.meta.session_id || (call.implicit && !contains(span, call.ordinal))) continue;
      if (!callsBySpan.has(span)) callsBySpan.set(span, []);
      callsBySpan.get(span).push(call);
    }
    const candidates = new Map();
    const addCandidate = (child, span) => {
      if (!candidates.has(child)) candidates.set(child, new Set());
      candidates.get(child).add(span);
    };
    for (const [span, spanCalls] of callsBySpan) {
      const usedCalls = new Set(), boundChildren = new Set();
      for (const call of spanCalls) {
        if (!call.turn_id) continue;
        usedCalls.add(call);
        const matches = children.filter(child =>
          (!child.parent_turn_id || child.parent_turn_id === span.turn_id) &&
          child.turn_id === call.turn_id &&
          (!child.call_id || !call.call_id || child.call_id === call.call_id));
        if (matches.length === 1) {
          boundChildren.add(matches[0]);
          addCandidate(matches[0], span);
        }
      }
      for (const call of spanCalls) {
        if (usedCalls.has(call) || !call.call_id) continue;
        const matches = children.filter(child => !boundChildren.has(child) &&
          (!child.parent_turn_id || child.parent_turn_id === span.turn_id) &&
          child.call_id === call.call_id);
        if (matches.length > 0) {
          usedCalls.add(call);
          if (matches.length === 1) {
            boundChildren.add(matches[0]);
            addCandidate(matches[0], span);
          } else {
            for (const m of matches) boundChildren.add(m);
          }
        }
      }
      const remCalls = spanCalls.filter(call => !usedCalls.has(call));
      if (!remCalls.length) continue;
      const spanClaimants = children.filter(child => !boundChildren.has(child) &&
        (child.parent_turn_id ?? child.root_turn_id) === span.turn_id);
      const noConflict = spanClaimants.every(child =>
        remCalls.some(call => !child.call_id || !call.call_id || child.call_id === call.call_id));
      if (noConflict && spanClaimants.length > 0 && spanClaimants.length <= remCalls.length) {
        for (const child of spanClaimants) addCandidate(child, span);
      }
    }
    for (const child of children) {
      const matches = candidates.get(child);
      if (matches?.size !== 1) continue;
      const [span] = matches;
      if (!links.has(span)) links.set(span, []);
      links.get(span).push({ session_id: child.session_id, turn_id: child.turn_id,
        ...index.usage[child.turn_id] });
    }
  }
  return links;
}

export async function indexCodexRolloutFiles(caches = createTraceCaches()) {
  const files = await sessions(caches.rollouts);
  const links = childLinks(files), facts = [];
  for (const [id, file] of files) {
    if (!file) continue;
    const { meta: { history_start_ordinal, ...meta }, oversized_line, invalid_json } = file.index;
    facts.push(fact('codex_session_meta', id, { ...meta, oversized_line, invalid_json }, meta.created_at));
    for (const span of uniqueSpans(file.index).values()) {
      if (span) facts.push(fact('codex_turn_span', id + ':' + span.turn_id,
        { ...span, reasoning_tokens: rootReasoning(file.index, span), child_turns: links.get(span) ?? [] }, span.started_at));
    }
  }
  return { facts, files };
}

export async function indexCodexRollouts(caches = createTraceCaches()) {
  return (await indexCodexRolloutFiles(caches)).facts;
}

function readRanges(value) {
  const response = embedded(value);
  if (response?.state !== 'need_context' || !list(response.reads).length) return [];
  const result = [];
  for (const entry of response.reads) {
    const { path, start_line, end_line } = entry ?? {};
    if (!shortText(path) || path.includes('\\') || path.split('/').some(part => !part || part === '.' || part === '..') ||
        !positiveCount(start_line) || !positiveCount(end_line) || end_line < start_line) return [];
    result.push({ path, start_line, end_line });
  }
  return result;
}

function codexStep(p, row, turn_id, ordinal) {
  const step = { kind: p.type, turn_id, ordinal, ts: stamp(row.timestamp) };
  switch (p.type) {
    case 'task_started':
    case 'turn_aborted': return step;
    case 'item_completed': {
      const item = p.item;
      if (!object(item)) return null;
      const start = count(item.started_at_ms ?? p.started_at_ms), end = count(item.completed_at_ms ?? p.completed_at_ms);
      return { ...step, item_type: identifier(item.type) ?? null, tool: identifier(item.tool ?? item.name) ?? null,
        command_type: identifier(item.command_type ?? item.command_actions?.[0]?.type) ?? null,
        duration_ms: start != null && end >= start ? end - start : null };
    }
    case 'inter_agent_communication_metadata':
      return { ...step, root_turn_id: detailId(p.root_turn_id) ?? null, call_id: detailId(p.call_id) ?? null };
    case 'token_usage_record': return { ...step, ...usageTokens(p) };
    case 'task_complete': {
      const { last_agent_message } = p;
      const reads = readRanges(last_agent_message);
      return { ...step, time_to_first_token_ms: count(p.time_to_first_token_ms) ?? null,
        summary: goalSummary(last_agent_message) ?? null, reads, ranges_unavailable: !reads.length };
    }
    default: return null;
  }
}

export async function sliceCodexTrajectory(session_id, turn_id, authGrant, caches = createTraceCaches(), rolloutFiles = null) {
  const allowed = authGrant?.allowedTurnIds;
  if (!detailId(session_id) || !(allowed instanceof Set) || !allowed.size ||
      (turn_id != null && (!detailId(turn_id) || !allowed.has(turn_id)))) throw invalid();
  const file = rolloutFiles instanceof Map ? rolloutFiles.get(session_id) : (await sessions(caches.rollouts)).get(session_id);
  if (!file) throw unavailable();
  const { index, checkpoint } = file, spans = uniqueSpans(index);
  const accepts = id => allowed.has(id) && (turn_id == null || turn_id === id) && spans.get(id);
  if (![...allowed].some(accepts)) throw unavailable();
  const { add, finish } = detailBuffer();
  const cursor = new JsonlTailCursor();
  let current = null, next = 0, unattributed_steps = 0;
  await cursor.scan(file.path, ({ value: row, ordinal }) => {
    if (ordinal === 1 && sessionMeta(row)?.session_id !== session_id) throw unavailable();
    if (preForkLine(index.meta, row, ordinal)) return;
    if (index.spans[next]?.start_ordinal === ordinal) current = index.spans[next++];
    const p = event(row);
    if (!p) return;
    let id = detailId(p.turn_id);
    if (!id) {
      if (p.turn_id != null || !current || !contains(current, ordinal)) {
        unattributed_steps++;
        return;
      }
      id = current.turn_id;
    }
    if (!accepts(id)) return;
    const step = codexStep(p, row, id, ordinal);
    if (!step) return;
    const rawMsg = p.type === 'task_complete' && typeof p.last_agent_message === 'string' ? p.last_agent_message : null;
    const wasClipped = rawMsg != null && step.summary !== rawMsg;
    const rawBytes = wasClipped ? Buffer.byteLength(JSON.stringify({ ...step, summary: rawMsg })) + 1 : 0;
    add(step, { rawBytes, wasClipped });
  });
  if (Object.keys(checkpoint).some(key => checkpoint[key] !== cursor.checkpoint[key])) throw unavailable();
  const result = finish();
  const reads = result.steps.flatMap(s => Array.isArray(s.reads) ? s.reads : []);
  return { kind: 'codex', session_id, turn_id: turn_id ?? null, ...result, reads,
    ranges_unavailable: !reads.length, unattributed_steps, oversized_line: index.oversized_line, invalid_json: index.invalid_json };
}

export async function reviewDetail(instance_id, review) {
  const { round, out_path } = review;
  if (!detailId(instance_id) || !positiveCount(round) ||
      typeof out_path !== 'string' || resolve(out_path) !== out_path) throw invalid();
  const { cache, brain } = roots();
  const path = systemPath(out_path);
  const suffix = join('bbx-reviews', instance_id, 'r' + round + '.json');
  const id = relative(systemPath(brain), path).split('/')[0];
  if (path !== systemPath(resolve(cache, suffix)) && !(agyDetailId(id) &&
      path === join(systemPath(brain), id, 'scratch', suffix))) throw invalid();
  const report = decode((await read(path, { limit, review: true })).bytes);
  if (!['PASS', 'ISSUES_FOUND'].includes(report?.verdict) || typeof report.intent_aligned !== 'boolean' ||
      report.verdict !== review.verdict || report.intent_aligned !== review.intent_aligned) {
    throw new QueryError('INVALID_REPORT');
  }
  return { instance_id, round, report: JSON.stringify(report, null, 2) };
}

// A provisional coordinator prelude cannot authorize a body until its authentication window closes.
export async function headerAt(conv_id, caches = createTraceCaches()) {
  if (!agyDetailId(conv_id)) throw invalid();
  const path = transcript(conv_id);
  return withFile(path, async ({ dev, ino, size }, range) => {
    const cached = caches.headers.get(path);
    if (cached && cached.dev === dev && cached.ino === ino && size >= cached.offset &&
        hash(await range(0, cached.offset)) === cached.digest) return cached.header;
    const rows = [];
    let offset = 0, position = 0, length = 0, parts = [];
    while (position < size && rows.length < transcriptLines) {
      const chunk = await range(position, Math.min(65536, size - position));
      let start = 0;
      while (start < chunk.length && rows.length < transcriptLines) {
        const lf = chunk.indexOf(10, start), end = lf === -1 ? chunk.length : lf;
        length += end - start;
        if (length > MAX_JSONL_LINE_BYTES) throw new QueryError('OUTPUT_LIMIT');
        parts.push(chunk.subarray(start, end));
        if (lf === -1) break;
        const row = decode(Buffer.concat(parts, length));
        rows.push(row);
        offset = position + lf + 1;
        const { kind, lock } = authenticate(rows);
        if (lock || row?.type === 'PLANNER_RESPONSE' || rows.length === transcriptLines) {
          const headerAt = stamp(lock ? row.created_at : rows[0]?.created_at);
          const header = fact('agy_header', conv_id, { conv_id, kind, lock, headerAt }, headerAt, localPath(lock?.repo) ?? null);
          caches.headers.set(path, { dev, ino, offset, digest: hash(await range(0, offset)), header });
          return header;
        }
        start = lf + 1;
        parts = [];
        length = 0;
      }
      position += chunk.length;
    }
    return null;
  });
}

function tokens(data) {
  const result = {};
  for (const key of ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens', 'total_tokens']) {
    if (count(data?.[key]) != null) result[key] = data[key];
  }
  if (data && !Object.hasOwn(data, 'cached_input_tokens') && count(data.cache_read_tokens) != null) {
    result.cached_input_tokens = data.cache_read_tokens;
  }
  return result;
}

function unquote(value) {
  for (let i = 0; i < 2 && typeof value === 'string' && value.trimStart().startsWith('"'); i++) value = embedded(value);
  return value;
}

function argumentObject(value) {
  for (let i = 0; i < 2 && typeof value === 'string'; i++) value = embedded(value);
  return object(value) ? value : null;
}

// Multiple spellings in one envelope leave the effective operand ambiguous.
function operand(input, keys, absent) {
  const present = keys.filter(key => Object.hasOwn(input, key));
  if (present.length > 1) return null;
  return present.length ? input[present[0]] : absent;
}

const bbxServer = name => typeof name === 'string' && (name === 'bbx' || name.endsWith('_bbx'));
const rawBbx = line => /(?:^|[^A-Za-z0-9_.-])(?:bbx|bbx\.py|bbx_cli(?:\.py)?)(?:$|[^A-Za-z0-9_.-])|assembly[/.]bbx_cli|bbx[-_]runtime/i.test(line);
const isPythonBin = token => /(?:^|\/)python(?:\d+(?:\.\d+)*)?$/i.test(token ?? '');
const bbxSubagents = new Set(['bbx-squad-lead', 'bbx-deputy-lead', 'bbx-codex-relay']);
const shellWrappers = new Set(['env', 'command', 'exec', 'time', 'nohup']);
const hostFileReads = new Set([
  'find_by_name', 'grep_search', 'list_dir', 'read_file', 'view_code_item', 'view_file', 'view_file_outline',
]);
const hostRecursiveReadTools = new Set(['find_by_name', 'grep_search']);
const hostFileEdits = new Set([
  'move_file', 'rename_file', 'move_directory', 'rename_directory', 'delete_directory', 'delete_file',
  'remove_directory', 'remove_file', 'apply_patch', 'applypatch', 'copy_file', 'create_directory', 'create_file',
  'edit_file', 'multi_replace_file_content', 'replace_file_content', 'write_file', 'write_to_file',
]);
const hostPathKeys = new Set([
  'absolutepath', 'directorypath', 'file', 'filepath', 'filepaths', 'path', 'paths', 'searchdirectory',
  'searchpath', 'searchpaths', 'targetfile', 'sourcepath', 'destinationpath', 'targetpath', 'oldpath', 'newpath',
  'source', 'destination',
]);

function joinRawPosix(base, rel) {
  if (typeof rel !== 'string' || !rel || /[\x00-\x1f\x7f]/.test(rel)) return null;
  if (rel.startsWith('/')) return rel.replace(/\/+/g, '/');
  if (typeof base !== 'string' || !base.startsWith('/') || /[\x00-\x1f\x7f]/.test(base)) return null;
  const cleanBase = base === '/' ? '' : base.replace(/\/+$/g, '');
  return `${cleanBase}/${rel}`.replace(/\/+/g, '/');
}

function extractExplicitCwd(args) {
  const raw = operand(args, ['Cwd', 'cwd', 'WorkingDirectory', 'working_directory'], undefined);
  if (raw === null) return { malformed: true };
  if (raw === undefined) return {};
  const path = unquote(raw);
  if (typeof path !== 'string') return { malformed: true };
  if (!path.trim()) return {};
  if (!path.startsWith('/') || /[\x00-\x1f\x7f]/.test(path) || !localPath(resolve(path))) {
    return { unverified: true };
  }
  const normalized = path.replace(/\/+/g, '/');
  return resolve(path) === path ? { cwd: normalized } : { cwd: normalized, unverified: true };
}

function hostFileEvidence(toolLower, args) {
  const cwdInfo = extractExplicitCwd(args);
  if (cwdInfo.malformed) return null;
  const cwds = cwdInfo.cwd ? [cwdInfo.cwd] : [];
  const readTargets = [], recursiveReadTargets = [], writeTargets = [];
  let unverified = Boolean(cwdInfo.unverified);
  const isRead = hostFileReads.has(toolLower);
  const isRecursiveRead = hostRecursiveReadTools.has(toolLower) ||
    (toolLower === 'list_dir' && Boolean(args.Recursive ?? args.recursive));
  const bucket = isRead ? (isRecursiveRead ? recursiveReadTargets : readTargets) : writeTargets;
  let sawPathField = false;
  for (const [k, rawVal] of Object.entries(args)) {
    const normKey = k.toLowerCase().replaceAll('_', '');
    if (!hostPathKeys.has(normKey)) continue;
    sawPathField = true;
    const values = Array.isArray(rawVal) ? rawVal : [rawVal];
    if (!values.length) {
      unverified = true;
      continue;
    }
    for (const item of values) {
      const p = unquote(item);
      if (typeof p !== 'string' || !p.trim() || /[\x00-\x1f\x7f]/.test(p)) return null;
      if (p.startsWith('~')) {
        unverified = true;
        continue;
      }
      if (p.startsWith('/')) {
        const rawAbs = joinRawPosix(null, p);
        if (rawAbs && localPath(resolve(rawAbs))) bucket.push(rawAbs);
        if (!localPath(p) || resolve(p) !== p) unverified = true;
      } else if (cwdInfo.cwd) {
        const rawAbs = joinRawPosix(cwdInfo.cwd, p);
        if (rawAbs && localPath(resolve(rawAbs))) bucket.push(rawAbs);
        else unverified = true;
      } else {
        unverified = true;
      }
    }
  }
  if (!sawPathField && isRecursiveRead && cwdInfo.cwd) recursiveReadTargets.push(cwdInfo.cwd);
  if (!sawPathField && !cwds.length) unverified = true;
  return { cwds, readTargets, recursiveReadTargets, writeTargets, unverified };
}

const shellTokenRe = /(?<![^\s;&|()\n])#[^\n]*|(&>>?|\d*(?:<<<|<<-?|<>|>>|>\||[<>]&|[<>]))|(&&|\|\||[;&|()\n])|((?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|`[^`]*`|\\[\s\S]|[^\s;|&<>()'"`\\])+)|([^\t ]|\r)/y;
const shellWordPartRe = /'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|[^'"\\]/g;
const activeDoubleQuoteRe = /(?:^|[^\\])(?:\\\\)*[$`!]/;
const embeddedPathRe = /(?:^|[\s'"`(,=])((?:file:\/\/\/|~\/|\/|\.\.?\/)[^'"`\s(),;]+)/g;
const systemBinPrefixRe = /^\/(?:usr\/(?:local\/)?s?bin|s?bin|opt\/homebrew\/bin)\//;
const safePseudoDevices = new Set(['/dev/null', '/dev/stdout', '/dev/stderr', '/dev/stdin']);
const pureNoFileCommands = new Set([
  'true', 'false', 'pwd', 'uptime', 'uname', 'whoami', 'id', 'date', 'echo', 'printf', 'sleep', 'tr',
]);
const searchFileCommands = new Set(['grep', 'egrep', 'fgrep', 'rg', 'ag', 'ack']);
const vListSearchesCwd = (noPatternPositional, args) =>
  !args.some(a => a.literal && a.value === '--type-list') || noPatternPositional === false;
const colorValues = new Set(['never', 'auto', 'always', 'ansi']);
const nlStyleRe = /^(?:[atn]|p.+)$/;
const nlFormatRe = /^(?:ln|rn|rz)$/;
const numericCountRe = /^[+-]?\d+[bkmGTPEZY0-9]*$/i;
const hexOrIntCountRe = /^[+-]?(?:0x[0-9a-f]+|\d+)[bkm]*$/i;

const readCommandSpecs = {
  cat: {
    boolShort: 'AbeEnstTuv',
    boolLong: new Set([
      '--number', '--number-nonblank', '--show-all', '--show-ends',
      '--show-nonprinting', '--show-tabs', '--squeeze-blank',
    ]),
  },
  nl: {
    boolShort: 'p',
    boolLong: new Set(['--no-renumber']),
    valueOpts: new Map([
      ['-b', nlStyleRe], ['--body-numbering', nlStyleRe],
      ['-f', nlStyleRe], ['--footer-numbering', nlStyleRe],
      ['-h', nlStyleRe], ['--header-numbering', nlStyleRe],
      ['-n', nlFormatRe], ['--number-format', nlFormatRe],
      ['-i', /^-?\d+$/], ['--line-increment', /^-?\d+$/],
      ['-l', /^\d+$/], ['--join-blank-lines', /^\d+$/],
      ['-v', /^-?\d+$/], ['--starting-line-number', /^-?\d+$/],
      ['-w', /^\d+$/], ['--number-width', /^\d+$/],
      ['-d', /^.{1,2}$/], ['--section-delimiter', /^.{1,2}$/],
      ['-s', val => !isPathLikeArg(val)], ['--number-separator', val => !isPathLikeArg(val)],
    ]),
  },
  head: {
    boolShort: 'qvz',
    boolLong: new Set(['--quiet', '--silent', '--verbose', '--zero-terminated']),
    legacyCount: true,
    valueOpts: new Map([
      ['-n', numericCountRe], ['--lines', numericCountRe],
      ['-c', numericCountRe], ['--bytes', numericCountRe],
    ]),
  },
  tail: {
    boolShort: 'fFqrvz',
    boolLong: new Set(['--follow', '--quiet', '--retry', '--silent', '--verbose', '--zero-terminated']),
    legacyCount: true,
    valueOpts: new Map([
      ['-n', numericCountRe], ['--lines', numericCountRe],
      ['-c', numericCountRe], ['--bytes', numericCountRe],
      ['-s', /^\d+(?:\.\d+)?$/], ['--sleep-interval', /^\d+(?:\.\d+)?$/],
    ]),
  },
  wc: {
    boolShort: 'bclLmw',
    boolLong: new Set(['--bytes', '--chars', '--lines', '--max-line-length', '--words']),
  },
  ls: {
    boolShort: '1AaBbCcdFfGgHhikLlmnOoPpQqRrSsTtUuVvWwXxZ@e',
    boolLong: new Set([
      '--all', '--almost-all', '--author', '--classify', '--directory', '--dired',
      '--escape', '--file-type', '--full-time', '--group-directories-first',
      '--human-readable', '--inode', '--kibibytes', '--literal', '--no-group',
      '--numeric-uid-gid', '--quote-name', '--recursive', '--reverse', '--si', '--size',
    ]),
    optionalColor: true,
    valueOpts: new Map([
      ['-w', /^\d+$/], ['--width', /^\d+$/],
      ['-I', val => !isPathLikeArg(val)], ['--ignore', val => !isPathLikeArg(val)],
      ['--format', /^[a-z-]+$/], ['--quoting-style', /^[a-z-]+$/],
      ['--sort', /^[a-z]+$/], ['--time', /^[a-z]+$/], ['--time-style', val => !isPathLikeArg(val)],
    ]),
  },
  less: {
    boolShort: 'ceEFgiIJKLmMnNqQrRsSuUvVwWX~',
    boolLong: new Set([
      '--chop-long-lines', '--IGNORE-CASE', '--ignore-case', '--LINE-NUMBERS',
      '--line-numbers', '--no-init', '--quit-if-one-screen', '--RAW-CONTROL-CHARS', '--raw-control-chars',
    ]),
    valueOpts: new Map([['-x', /^\d+(?:,\d+)*$/], ['-j', /^-?\d+$/], ['-z', /^-?\d+$/]]),
    writeFileOpts: new Set(['-o', '-O', '--log-file', '--LOG-FILE']),
    readFileOpts: new Set(['-k', '--lesskey-file']),
  },
  more: {
    boolShort: 'cdflpSu',
    legacyCount: true,
    valueOpts: new Map([['-n', /^\d+$/], ['--lines', /^\d+$/]]),
  },
  readlink: {
    boolShort: 'femnqsvz',
    boolLong: new Set([
      '--canonicalize', '--canonicalize-existing', '--canonicalize-missing',
      '--no-newline', '--quiet', '--silent', '--verbose', '--zero',
    ]),
  },
  realpath: {
    boolShort: 'emnqPszL',
    boolLong: new Set([
      '--canonicalize-existing', '--canonicalize-missing', '--logical',
      '--no-symlinks', '--physical', '--quiet', '--strip', '--zero',
    ]),
  },
  dirname: { boolShort: 'z', boolLong: new Set(['--zero']) },
  basename: {
    boolShort: 'az',
    boolLong: new Set(['--multiple', '--zero']),
    valueOpts: new Map([['-s', val => !isPathLikeArg(val)], ['--suffix', val => !isPathLikeArg(val)]]),
  },
  file: {
    boolShort: 'bhiIkLnNpPrsvz0',
    boolLong: new Set([
      '--brief', '--dereference', '--keep-going', '--mime', '--mime-encoding',
      '--mime-type', '--no-dereference', '--no-pad', '--preserve-date', '--raw', '--uncompress',
    ]),
    readFileOpts: new Set(['-m', '--magic-file']),
    valueOpts: new Map([['-F', val => !isPathLikeArg(val)], ['--separator', val => !isPathLikeArg(val)]]),
  },
  stat: {
    boolShort: 'Llt',
    boolLong: new Set(['--dereference', '--file-system', '--terse']),
    valueOpts: new Map([
      ['-c', val => !isPathLikeArg(val)], ['--format', val => !isPathLikeArg(val)],
      ['--printf', val => !isPathLikeArg(val)],
    ]),
  },
  shasum: {
    boolShort: 'bcpqstUw0',
    boolLong: new Set(['--binary', '--check', '--portable', '--quiet', '--status', '--text', '--universal', '--warn', '--01']),
    valueOpts: new Map([['-a', /^(?:1|224|256|384|512|512224|512256)$/], ['--algorithm', /^(?:1|224|256|384|512|512224|512256)$/]]),
  },
  sha256sum: {
    boolShort: 'bcqtwz',
    boolLong: new Set(['--binary', '--check', '--quiet', '--status', '--tag', '--text', '--warn', '--zero']),
  },
  md5: { boolShort: 'qprtx' },
  strings: {
    boolShort: 'afovw',
    boolLong: new Set(['--all', '--print-file-name']),
    valueOpts: new Map([
      ['-n', /^\d+$/], ['--bytes', /^\d+$/],
      ['-t', /^[dox]$/], ['--radix', /^[dox]$/],
      ['-e', /^[sSblBL]$/], ['--encoding', /^[sSblBL]$/],
    ]),
  },
  base64: {
    boolShort: 'dDi',
    boolLong: new Set(['--decode', '--ignore-garbage']),
    valueOpts: new Map([['-b', /^\d+$/], ['-w', /^\d+$/], ['--wrap', /^\d+$/]]),
    readFileOpts: new Set(['--input']),
    writeFileOpts: new Set(['-o', '--output']),
  },
  od: {
    boolShort: 'bcdfhilovx',
    valueOpts: new Map([
      ['-A', /^[doxn]$/], ['--address-radix', /^[doxn]$/],
      ['-j', hexOrIntCountRe], ['--skip-bytes', hexOrIntCountRe],
      ['-N', hexOrIntCountRe], ['--read-bytes', hexOrIntCountRe],
      ['-t', /^[acdfouxzL0-9]+$/], ['--format', /^[acdfouxzL0-9]+$/],
      ['-w', /^\d+$/], ['--width', /^\d+$/],
    ]),
  },
  xxd: {
    boolShort: 'abceEhilpruR',
    valueOpts: new Map([
      ['-c', /^\d+$/], ['-g', /^\d+$/], ['-l', hexOrIntCountRe],
      ['-o', hexOrIntCountRe], ['-s', hexOrIntCountRe],
    ]),
  },
  hexdump: {
    boolShort: 'bcCdovx',
    valueOpts: new Map([
      ['-n', hexOrIntCountRe], ['--length', hexOrIntCountRe],
      ['-s', hexOrIntCountRe], ['--skip', hexOrIntCountRe],
      ['-e', val => val.includes('%') && !isPathLikeArg(val)],
    ]),
    readFileOpts: new Set(['-f']),
  },
  cut: {
    boolShort: 'nsz',
    boolLong: new Set(['--complement', '--only-delimited', '--zero-terminated']),
    valueOpts: new Map([
      ['-b', /^[\d,-]+$/], ['--bytes', /^[\d,-]+$/],
      ['-c', /^[\d,-]+$/], ['--characters', /^[\d,-]+$/],
      ['-f', /^[\d,-]+$/], ['--fields', /^[\d,-]+$/],
      ['-d', val => val.length <= 2 && !isPathLikeArg(val)], ['--delimiter', val => val.length <= 2 && !isPathLikeArg(val)],
    ]),
  },
  paste: {
    boolShort: 'sz',
    boolLong: new Set(['--serial', '--zero-terminated']),
    valueOpts: new Map([
      ['-d', val => !isPathLikeArg(val)], ['--delimiters', val => !isPathLikeArg(val)],
    ]),
  },
  sort: {
    boolShort: 'bcCdfghiMmnRrsuVz',
    boolLong: new Set([
      '--check', '--dictionary-order', '--fold-case', '--general-numeric-sort',
      '--human-numeric-sort', '--ignore-leading-blanks', '--ignore-nonprinting',
      '--merge', '--month-sort', '--numeric-sort', '--random-sort', '--reverse',
      '--stable', '--unique', '--version-sort', '--zero-terminated',
    ]),
    valueOpts: new Map([
      ['-k', /^\d/], ['--key', /^\d/],
      ['-t', val => val.length <= 2 && !isPathLikeArg(val)], ['--field-separator', val => val.length <= 2 && !isPathLikeArg(val)],
      ['-S', /^\d+[bKMGTP%]?$/i], ['--buffer-size', /^\d+[bKMGTP%]?$/i],
    ]),
    writeFileOpts: new Set(['-o', '--output', '-T', '--temporary-directory']),
  },
  uniq: {
    boolShort: 'cdDiuwz',
    boolLong: new Set(['--count', '--ignore-case', '--repeated', '--unique', '--zero-terminated']),
    secondPositionalIsWrite: true,
    valueOpts: new Map([
      ['-f', /^\d+$/], ['--skip-fields', /^\d+$/],
      ['-s', /^\d+$/], ['--skip-chars', /^\d+$/],
      ['-w', /^\d+$/], ['--check-chars', /^\d+$/],
    ]),
  },
  diff: {
    boolShort: 'abBcdHiIlNnpqrsStTuvwWy',
    boolLong: new Set([
      '--brief', '--context', '--ignore-all-space', '--ignore-blank-lines', '--ignore-case',
      '--ignore-space-change', '--minimal', '--new-file', '--no-dereference', '--recursive',
      '--report-identical-files', '--show-c-function', '--side-by-side', '--text', '--unified',
    ]),
    optionalColor: true,
    valueOpts: new Map([
      ['-U', /^\d+$/], ['--unified', /^\d+$/],
      ['-C', /^\d+$/], ['--context', /^\d+$/],
      ['-W', /^\d+$/], ['--width', /^\d+$/],
      ['-L', val => !isPathLikeArg(val)], ['--label', val => !isPathLikeArg(val)],
      ['-I', val => !isPathLikeArg(val)], ['--ignore-matching-lines', val => !isPathLikeArg(val)],
      ['-x', val => !isPathLikeArg(val)], ['--exclude', val => !isPathLikeArg(val)],
      ['-F', val => !isPathLikeArg(val)], ['--show-function-line', val => !isPathLikeArg(val)],
    ]),
    readFileOpts: new Set(['-X', '--exclude-from', '--from-file', '--to-file']),
  },
  cmp: {
    boolShort: 'blsv',
    boolLong: new Set(['--bytes', '--print-bytes', '--quiet', '--silent', '--verbose']),
    valueOpts: new Map([
      ['-i', /^\d+(?::\d+)?$/], ['--ignore-initial', /^\d+(?::\d+)?$/],
      ['-n', numericCountRe], ['--bytes', numericCountRe],
    ]),
  },
  comm: {
    boolShort: '123z',
    boolLong: new Set(['--check-order', '--nocheck-order', '--total', '--zero-terminated']),
    valueOpts: new Map([['--output-delimiter', val => !isPathLikeArg(val)]]),
  },
};
const fileTestFlags = new Set(['-e', '-f', '-d', '-r', '-w', '-x', '-s', '-L', '-h', '-O', '-G', '-S', '-p', '-b', '-c']);
const fileCompareFlags = new Set(['-nt', '-ot', '-ef']);
const writeOnlyCommands = new Set(['rm', 'mkdir', 'rmdir', 'touch', 'chmod', 'tee']);
const copyMoveCommands = new Set(['cp', 'mv', 'ln', 'install']);
const buildRunnerCommands = new Set(['make', 'gmake', 'npm', 'npx', 'pnpm', 'yarn', 'cargo']);
const validDelegateActions = new Set(['open', 'shrink', 'escalate', 'takeover', 'abort']);

function decodeShellWord(raw, { delimiter = false } = {}) {
  let value = '', literal = true, hasGlob = false, firstGlobIndex = -1;
  for (const match of raw.matchAll(shellWordPartRe)) {
    const piece = match[0];
    if (piece.startsWith("'")) {
      value += piece.slice(1, -1);
    } else if (piece.startsWith('"')) {
      const inner = piece.slice(1, -1);
      if (activeDoubleQuoteRe.test(inner)) literal = false;
      value += inner.replace(/\\(["\\$`\n])/g, (_, ch) => (ch === '\n' ? '' : ch));
    } else if (piece.startsWith('\\')) {
      if (piece !== '\\\n') value += piece.slice(1);
    } else {
      if (!delimiter && /[$`!]/.test(piece)) literal = false;
      if (!delimiter && /[*?[\]{}]/.test(piece)) {
        if (!hasGlob) firstGlobIndex = value.length;
        hasGlob = true;
      }
      value += piece;
    }
  }
  if (delimiter) return { value, literal: true, hasGlob: false, globDir: null, multiLevelGlob: false };
  if (raw.startsWith('~') && raw !== '~' && !raw.startsWith('~/')) literal = false;
  if (raw.startsWith('=')) literal = false;
  let globDir = null, multiLevelGlob = false;
  if (hasGlob) {
    const suffix = value.slice(firstGlobIndex);
    multiLevelGlob = suffix.includes('/');
    if (/(?:^|\/)\.\.(?:\/|$)/.test(suffix) || value.includes('{')) literal = false;
    else {
      const prefix = value.slice(0, firstGlobIndex);
      const slash = prefix.lastIndexOf('/');
      globDir = slash < 0 ? '.' : (slash === 0 ? '/' : prefix.slice(0, slash));
    }
  }
  return { value, literal, hasGlob, globDir, multiLevelGlob };
}

function splitShellCommands(source) {
  const commands = [];
  let tokens = [], heredocs = [], pendingRedirect = '', valid = true;
  let openParens = 0, cursor = 0;
  const flush = sep => {
    const closeParens = sep === ')' ? 1 : 0;
    const cmd = {
      tokens,
      separator: sep,
      openParens,
      closeParens,
      syntaxOk: valid && !pendingRedirect,
      heredocBodies: [],
    };
    if (tokens.length || openParens || closeParens || !cmd.syntaxOk) commands.push(cmd);
    tokens = [];
    pendingRedirect = '';
    valid = true;
    openParens = 0;
  };
  while (cursor < source.length) {
    while (cursor < source.length && (source[cursor] === ' ' || source[cursor] === '\t')) cursor++;
    if (cursor >= source.length) break;
    shellTokenRe.lastIndex = cursor;
    const match = shellTokenRe.exec(source);
    if (!match) {
      valid = false;
      break;
    }
    cursor = shellTokenRe.lastIndex;
    const [full, redirect, separator, word, other] = match;
    if (other !== undefined) {
      valid = false;
      continue;
    }
    if (redirect !== undefined) {
      if (pendingRedirect) valid = false;
      pendingRedirect = redirect;
      continue;
    }
    if (word !== undefined) {
      if (word !== '\\\n') {
        const isHeredoc = /^(?:\d*)<<-?$/.test(pendingRedirect);
        tokens.push({ raw: word, redirect: pendingRedirect, isHeredoc });
        if (isHeredoc) heredocs.push({ cmdIndex: commands.length, raw: word, stripTabs: pendingRedirect.endsWith('-') });
        pendingRedirect = '';
      }
      continue;
    }
    if (separator !== undefined) {
      if (separator === '(' && !tokens.length && !pendingRedirect) {
        openParens++;
        continue;
      }
      flush(separator);
      if (separator === '\n' && heredocs.length) {
        for (const doc of heredocs) {
          const delim = decodeShellWord(doc.raw, { delimiter: true }).value;
          const quoted = /['"\\]/.test(doc.raw.replace(/\\\n/g, ''));
          let closed = false;
          const bodyLines = [];
          while (cursor < source.length) {
            const nl = source.indexOf('\n', cursor);
            const line = nl < 0 ? source.slice(cursor) : source.slice(cursor, nl);
            cursor = nl < 0 ? source.length : nl + 1;
            const checkLine = doc.stripTabs ? line.replace(/^\t+/, '') : line;
            if (checkLine === delim) {
              closed = true;
              break;
            }
            bodyLines.push(line);
          }
          const owner = commands[doc.cmdIndex];
          if (owner) {
            if (!closed) owner.syntaxOk = false;
            owner.heredocBodies.push({ text: bodyLines.join('\n'), quoted });
          }
        }
        heredocs = [];
      }
      continue;
    }
    if (full.startsWith('#')) continue;
  }
  flush('');
  if (heredocs.length) for (const cmd of commands) cmd.syntaxOk = false;
  return commands;
}

function collectEmbeddedPaths(text, bucket) {
  for (const m of text.matchAll(embeddedPathRe)) {
    const candidate = m[1];
    if (candidate && !safePseudoDevices.has(candidate)) bucket.push(candidate);
  }
}

const isPathLikeArg = val => typeof val === 'string' && (
  val === '..' || val.startsWith('/') || val.startsWith('~/') || val === '~' ||
  val.startsWith('./') || val.startsWith('../') || val.startsWith('file://')
);

function makeShellOpScope() {
  return {
    readOps: [],
    recursiveReadOps: [],
    writeOps: [],
    recursiveWriteOps: [],
    globDirs: [],
    writeGlobDirs: [],
  };
}

function shellOpScopeHasEntries(scope) {
  return Boolean(
    scope.readOps.length || scope.recursiveReadOps.length ||
    scope.writeOps.length || scope.recursiveWriteOps.length ||
    scope.globDirs.length || scope.writeGlobDirs.length,
  );
}

const gitSafeGlobalBoolFlags = new Set([
  '-p', '--paginate', '-P', '--no-pager', '--no-replace-objects', '--bare',
  '--literal-pathspecs', '--glob-pathspecs', '--noglob-pathspecs', '--icase-pathspecs',
  '--no-optional-locks', '--no-lazy-fetch', '--no-advice',
]);
const gitDangerousConfigKeyRe = /^(?:core\.(?:worktree|gitproxy|sshcommand|hookspath|excludesfile|attributesfile|fsmonitor)|include\.|includeif\.|alias\.|credential\.|protocol\.|safe\.)/i;
const makeBoolShort = 'bBdeiknpqrRsStvw';
const makeBoolLong = new Set([
  '--always-make', '--check-symlink-times', '--debug', '--dry-run', '--just-print', '--recon',
  '--environment-overrides', '--ignore-errors', '--keep-going', '--no-keep-going', '--stop',
  '--no-builtin-rules', '--no-builtin-variables', '--no-print-directory', '--print-data-base',
  '--print-directory', '--question', '--quiet', '--silent', '--touch', '--trace', '--version',
  '--warn-undefined-variables',
]);
const cargoBoolLong = new Set([
  '--quiet', '--verbose', '--frozen', '--locked', '--offline', '--release', '--all-targets',
  '--all-features', '--no-default-features', '--lib', '--bins', '--tests', '--benches',
  '--examples', '--workspace', '--all', '--nocapture', '--no-fail-fast', '--no-run', '--doc', '--version',
]);
const pkgBoolLong = new Set([
  '--silent', '--quiet', '--verbose', '--json', '--yes', '--force', '--if-present',
  '--workspaces', '--no-workspaces', '--frozen-lockfile', '--immutable', '--offline',
  '--prefer-offline', '--prod', '--production', '--dev', '--no-optional', '--ignore-scripts', '--version',
]);
const makeBuildSpec = {
  boolShort: makeBoolShort,
  boolLong: makeBoolLong,
  dirShort: 'C',
  dirLong: new Set(['--directory']),
  readShort: 'fIoW',
  readLong: new Set([
    '--file', '--makefile', '--include-dir', '--old-file',
    '--assume-old', '--what-if', '--new-file', '--assume-new',
  ]),
  writeShort: '',
  writeLong: new Set(),
  scalarShort: '',
  scalarLong: new Set(),
  optNumericShort: 'jl',
  optNumericLong: new Set(['--jobs', '--load-average', '--max-load']),
  optSyncShort: 'O',
  optSyncLong: '--output-sync',
  optDebugLong: '--debug',
  allowsEnvOverrides: true,
};
const cargoBuildSpec = {
  boolShort: 'qvfr',
  boolLong: cargoBoolLong,
  dirShort: 'C',
  dirLong: new Set(['--directory']),
  readShort: '',
  readLong: new Set(),
  writeShort: '',
  writeLong: new Set(['--manifest-path', '--target-dir', '--out-dir']),
  scalarShort: 'pjF',
  scalarLong: new Set([
    '--color', '--package', '--bin', '--test', '--example',
    '--bench', '--features', '--jobs', '--profile', '--message-format',
  ]),
};
const pkgBuildSpec = {
  boolShort: 'sSqdvyf',
  boolLong: pkgBoolLong,
  dirShort: 'C',
  dirLong: new Set(['--prefix', '--cwd', '--dir']),
  readShort: '',
  readLong: new Set(),
  writeShort: 'wF',
  writeLong: new Set(['--cache', '--store-dir', '--modules-folder', '--workspace', '--filter']),
  scalarShort: '',
  scalarLong: new Set(['--loglevel', '--color', '--reporter']),
};
const buildToolSpecs = {
  make: makeBuildSpec,
  gmake: makeBuildSpec,
  cargo: cargoBuildSpec,
  npm: pkgBuildSpec,
  pnpm: pkgBuildSpec,
  yarn: pkgBuildSpec,
  npx: { ...pkgBuildSpec, forceUnverified: true },
};

function inspectShellSegments(line) {
  let hasBbx = false, unverified = false;
  const segments = [];
  const rawCommands = splitShellCommands(line);
  let prevPiped = false;
  for (const cmd of rawCommands) {
    if (!cmd.syntaxOk) unverified = true;
    const pipeStageIn = prevPiped;
    const pipedIn = prevPiped || cmd.heredocBodies.length > 0;
    const piped = prevPiped || cmd.separator === '|';
    prevPiped = cmd.separator === '|';
    let hasStdinRedirect = false;
    const shellOps = makeShellOpScope();
    const cmdOps = makeShellOpScope();
    const seg = {
      openParens: cmd.openParens,
      closeParens: cmd.closeParens,
      separator: cmd.separator ?? '',
      piped,
      pipeStageIn,
      isCd: false,
      cdTarget: null,
      cdUnknown: false,
      shellOps,
      wrapperSteps: [],
      gitDirs: [],
      ...cmdOps,
      needsCwd: false,
    };
    for (const body of cmd.heredocBodies) {
      if (!body.quoted && /[$`]/.test(body.text)) unverified = true;
      collectEmbeddedPaths(body.text, shellOps.readOps);
    }
    const addOperandToScope = (scope, wordInfo, write = false, recursive = false) => {
      const val = wordInfo.value;
      if (!val || val === '-' || safePseudoDevices.has(val)) return;
      if (!wordInfo.literal) {
        unverified = true;
        collectEmbeddedPaths(val, write ? scope.writeOps : scope.readOps);
        return;
      }
      if (wordInfo.hasGlob) {
        if (wordInfo.globDir) {
          const isDeepGlob = Boolean(recursive || wordInfo.multiLevelGlob || val.includes('**'));
          if (write) {
            scope.writeOps.push(wordInfo.globDir);
            if (isDeepGlob) scope.recursiveWriteOps.push(wordInfo.globDir);
            else scope.writeGlobDirs.push(wordInfo.globDir);
          } else if (isDeepGlob) {
            scope.recursiveReadOps.push(wordInfo.globDir);
          } else {
            scope.globDirs.push(wordInfo.globDir);
          }
        } else unverified = true;
        return;
      }
      if (/^https?:\/\//i.test(val)) return;
      (write ? scope.writeOps : (recursive ? scope.recursiveReadOps : scope.readOps)).push(val);
    };
    const addShellOperand = (wordInfo, write = false, recursive = false) =>
      addOperandToScope(shellOps, wordInfo, write, recursive);
    const addOperand = (wordInfo, write = false, recursive = false) =>
      addOperandToScope(seg, wordInfo, write, recursive);
    const words = [];
    for (const tok of cmd.tokens) {
      const decoded = decodeShellWord(tok.raw, { delimiter: tok.isHeredoc });
      if (tok.redirect) {
        if (tok.isHeredoc) continue;
        const op = tok.redirect.replace(/^\d+/, '');
        if (op === '<<<') {
          hasStdinRedirect = true;
          if (!decoded.literal) unverified = true;
          collectEmbeddedPaths(decoded.value, shellOps.readOps);
        } else if (op === '<&' || op === '>&') {
          if (op === '<&') hasStdinRedirect = true;
          if (!/^(?:\d+|-)$/.test(decoded.value) || !decoded.literal) unverified = true;
        } else if (op === '<') {
          hasStdinRedirect = true;
          addShellOperand(decoded, false);
        } else {
          addShellOperand(decoded, true);
        }
      } else {
        words.push({ ...decoded, raw: tok.raw });
      }
    }
    if (!words.length) {
      if (seg.openParens || seg.closeParens || shellOpScopeHasEntries(shellOps) || shellOpScopeHasEntries(seg)) {
        segments.push(seg);
      }
      continue;
    }
    const recordEnvAssignment = (varName, rhs, isLiteral, scope, fromWrapper = false) => {
      const upper = varName.toUpperCase();
      if (upper === 'BBX_RUNTIME_BIN') hasBbx = true;
      if (!isLiteral) unverified = true;
      if (['GIT_DIR', 'GIT_WORK_TREE', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE',
          'GIT_OBJECT_DIRECTORY', 'GIT_CONFIG_GLOBAL', 'GIT_CONFIG_SYSTEM'].includes(upper)) {
        if (!isLiteral || !rhs) unverified = true;
        else {
          scope.writeOps.push(rhs);
          if (upper === 'GIT_DIR' || upper === 'GIT_WORK_TREE') {
            (seg.gitEnvDirs ??= []).push({
              flag: upper === 'GIT_DIR' ? '--git-dir' : '--work-tree',
              path: rhs,
              atWrapperEnd: fromWrapper,
            });
          }
        }
        return;
      }
      if (upper === 'GIT_ALTERNATE_OBJECT_DIRECTORIES') {
        if (!isLiteral || !rhs) unverified = true;
        else for (const part of rhs.split(':')) if (part) scope.readOps.push(part);
        return;
      }
      if (upper !== 'PATH' && isPathLikeArg(rhs)) scope.readOps.push(rhs);
    };
    let k = 0;
    while (k < words.length) {
      const cleanRaw = words[k].raw.replace(/\\\n/g, '');
      const eq = words[k].value.indexOf('=');
      if (eq <= 0 || !/^[A-Za-z_][A-Za-z0-9_]*=/.test(cleanRaw)) break;
      const varName = words[k].value.slice(0, eq);
      const rhs = words[k].value.slice(eq + 1);
      recordEnvAssignment(varName, rhs, words[k].literal, shellOps, false);
      k++;
    }
    let commandLookupOnly = false;
    while (k < words.length) {
      const progBase = words[k].value.split('/').at(-1).toLowerCase();
      if (!words[k].literal || !shellWrappers.has(progBase)) break;
      const isEnv = progBase === 'env', isCommand = progBase === 'command';
      k++;
      while (k < words.length) {
        const flagTok = words[k];
        const flag = flagTok.value;
        if (flag === '--') { k++; break; }
        if (!flag.startsWith('-') || flag === '-') break;
        k++;
        if (!flagTok.literal) {
          unverified = true;
          if (isEnv) seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
          continue;
        }
        if (isEnv) {
          if (flag === '-u' || flag === '--unset') {
            if (!words[k++]?.literal) unverified = true;
          } else if (flag.startsWith('--unset=')) {
            if (!flag.slice('--unset='.length)) unverified = true;
          } else if (flag === '-C' || flag === '--chdir') {
            const dirWord = words[k++];
            if (!dirWord || !dirWord.literal || dirWord.hasGlob || !dirWord.value) {
              unverified = true;
              seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
            } else {
              seg.wrapperSteps.push({ kind: 'chdir', path: dirWord.value });
            }
          } else if (flag.startsWith('--chdir=')) {
            const dirVal = flag.slice('--chdir='.length);
            if (flagTok.hasGlob || !dirVal) {
              unverified = true;
              seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
            } else {
              seg.wrapperSteps.push({ kind: 'chdir', path: dirVal });
            }
          } else if (flag === '--ignore-environment' || flag === '--null') {
            // known boolean env long flags
          } else if (!flag.startsWith('--') && flag.length > 1) {
            for (let idx = 1; idx < flag.length; idx++) {
              const ch = flag[idx];
              if (ch === 'i' || ch === '0') continue;
              const tail = flag.slice(idx + 1);
              if (ch === 'u') {
                if (!tail && !words[k++]?.literal) unverified = true;
                break;
              }
              if (ch === 'C') {
                if (tail) {
                  if (flagTok.hasGlob) {
                    unverified = true;
                    seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
                  } else {
                    seg.wrapperSteps.push({ kind: 'chdir', path: tail });
                  }
                } else {
                  const dirWord = words[k++];
                  if (!dirWord || !dirWord.literal || dirWord.hasGlob || !dirWord.value) {
                    unverified = true;
                    seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
                  } else {
                    seg.wrapperSteps.push({ kind: 'chdir', path: dirWord.value });
                  }
                }
                break;
              }
              unverified = true;
              seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
              break;
            }
          } else {
            unverified = true;
            seg.wrapperSteps.push({ kind: 'chdir', unverified: true });
          }
        } else if (isCommand) {
          if (flag === '-v' || flag === '-V' || /^-[pVv]+$/.test(flag)) {
            if (flag.includes('v') || flag.includes('V')) commandLookupOnly = true;
          } else {
            unverified = true;
          }
        } else {
          unverified = true;
        }
      }
      if (isEnv) {
        const wrapperOps = makeShellOpScope();
        while (k < words.length && /^[A-Za-z_][A-Za-z0-9_]*=/.test(words[k].value)) {
          const eq = words[k].value.indexOf('=');
          const varName = words[k].value.slice(0, eq);
          const rhs = words[k].value.slice(eq + 1);
          recordEnvAssignment(varName, rhs, words[k].literal, wrapperOps, true);
          k++;
        }
        if (shellOpScopeHasEntries(wrapperOps)) seg.wrapperSteps.push({ kind: 'ops', ops: wrapperOps });
      }
      if (commandLookupOnly) break;
    }
    if (commandLookupOnly || k >= words.length) {
      segments.push(seg);
      continue;
    }
    const execWord = words[k];
    if (!execWord.literal || execWord.hasGlob) {
      hasBbx = true;
      unverified = true;
      segments.push(seg);
      continue;
    }
    const cleanExec = execWord.value;
    const execBase = cleanExec.split('/').at(-1).toLowerCase();
    const args = words.slice(k + 1);
    if (['bbx', 'bbx.py', 'bbx_cli.py'].includes(execBase) || /(?:^|\/)bbx[-_]runtime\/bin\//i.test(cleanExec)) {
      hasBbx = true;
      segments.push(seg);
      continue;
    }
    if (cleanExec.includes('/') && !systemBinPrefixRe.test(cleanExec)) {
      addOperand(execWord, false);
    }
    if (execBase === 'cd') {
      seg.isCd = true;
      const pos = [];
      let endOpts = false;
      for (const arg of args) {
        if (!arg.literal || arg.hasGlob) { seg.cdUnknown = true; break; }
        if (!endOpts && arg.value === '--') { endOpts = true; continue; }
        if (!endOpts && /^-[LP]+$/.test(arg.value)) {
          seg.cdPhysical = arg.value.at(-1) === 'P';
          continue;
        }
        if (!endOpts && arg.value.startsWith('-') && arg.value !== '-') { seg.cdUnknown = true; break; }
        pos.push(arg.value);
      }
      if (seg.cdUnknown || pos.length !== 1 || !pos[0] || pos[0] === '-') {
        seg.cdUnknown = true;
      } else {
        seg.cdTarget = pos[0];
      }
      segments.push(seg);
      continue;
    }
    if (execBase === 'pushd' || execBase === 'popd') {
      seg.cdUnknown = true;
      segments.push(seg);
      continue;
    }
    if (execBase === 'git') {
      seg.isGit = true;
      let m = 0, sawSubcmd = false, subcmd = '';
      while (m < args.length && !sawSubcmd) {
        const arg = args[m++];
        if (!arg.literal) {
          unverified = true;
          collectEmbeddedPaths(arg.value, seg.readOps);
          seg.gitDirs.push({ flag: '-C', unverified: true });
          continue;
        }
        const val = arg.value;
        if (val === '--') {
          unverified = true;
          break;
        }
        if (val === '-C' || val === '--git-dir' || val === '--work-tree') {
          const next = args[m++];
          if (!next || !next.literal || next.hasGlob || !next.value) {
            unverified = true;
            if (next && !next.literal) collectEmbeddedPaths(next.value, seg.readOps);
            seg.gitDirs.push({ flag: val, unverified: true });
          } else {
            seg.gitDirs.push({ flag: val, path: next.value });
          }
          continue;
        }
        if (val.startsWith('-C') && val.length > 2) {
          if (arg.hasGlob) {
            unverified = true;
            seg.gitDirs.push({ flag: '-C', unverified: true });
          } else {
            seg.gitDirs.push({ flag: '-C', path: val.slice(2) });
          }
          continue;
        }
        if (val.startsWith('--git-dir=') || val.startsWith('--work-tree=')) {
          const eqIdx = val.indexOf('=');
          const flagName = val.slice(0, eqIdx);
          const pVal = val.slice(eqIdx + 1);
          if (arg.hasGlob || !pVal) {
            unverified = true;
            seg.gitDirs.push({ flag: flagName, unverified: true });
          } else {
            seg.gitDirs.push({ flag: flagName, path: pVal });
          }
          continue;
        }
        if (val === '-c' || (val.startsWith('-c') && val.length > 2 && !val.startsWith('--'))) {
          const cfgVal = val === '-c' ? args[m++] : { literal: true, value: val.slice(2) };
          if (!cfgVal || !cfgVal.literal || !cfgVal.value) {
            unverified = true;
          } else {
            const eq = cfgVal.value.indexOf('=');
            const cfgKey = (eq >= 0 ? cfgVal.value.slice(0, eq) : cfgVal.value).trim();
            const cfgRhs = eq >= 0 ? cfgVal.value.slice(eq + 1) : '';
            if (gitDangerousConfigKeyRe.test(cfgKey)) unverified = true;
            if (cfgRhs && isPathLikeArg(cfgRhs)) seg.readOps.push(cfgRhs);
          }
          continue;
        }
        if (val === '--namespace' || val === '--super-prefix') {
          const next = args[m++];
          if (!next || !next.literal) unverified = true;
          continue;
        }
        if (val === '--config-env' || val.startsWith('--config-env=') ||
            val.startsWith('--exec-path') || val.startsWith('--attr-source')) {
          unverified = true;
          continue;
        }
        if (val.startsWith('-')) {
          if (!gitSafeGlobalBoolFlags.has(val)) {
            unverified = true;
            const eq = val.indexOf('=');
            if (eq > 0 && isPathLikeArg(val.slice(eq + 1))) seg.readOps.push(val.slice(eq + 1));
          }
          continue;
        }
        sawSubcmd = true;
        subcmd = val.toLowerCase();
      }
      if (sawSubcmd) {
        const subArgs = args.slice(m);
        const dashDashIdx = subArgs.findIndex(a => a.literal && a.value === '--');
        const optPart = dashDashIdx >= 0 ? subArgs.slice(0, dashDashIdx) : subArgs;
        const pathPart = dashDashIdx >= 0 ? subArgs.slice(dashDashIdx + 1) : [];
        let fsRecursive = ['clean', 'check-ignore', 'apply', 'am', 'hash-object', 'mailinfo', 'stripspace'].includes(subcmd);
        if (subcmd === 'submodule') unverified = true;
        for (const a of optPart) {
          if (!a.literal) continue;
          const v = a.value;
          if (v === '--no-index' || v.startsWith('--submodule') || v.startsWith('--recurse-submodules')) fsRecursive = true;
          else if (subcmd === 'grep' && (v === '--untracked' || v === '--exclude-standard')) fsRecursive = true;
          else if (subcmd === 'ls-files' && (v === '--others' || v === '--ignored' || (/^-[A-Za-z]+$/.test(v) && v.includes('o')))) fsRecursive = true;
          else if (subcmd === 'status' && (v === '--ignored' || v.startsWith('--ignored=') || v === '-uall' || v === '--untracked-files=all')) fsRecursive = true;
        }
        const positionals = [];
        let grepExplicitPattern = false;
        for (let idx = 0; idx < optPart.length; idx++) {
          const arg = optPart[idx];
          if (!arg.literal) {
            unverified = true;
            collectEmbeddedPaths(arg.value, seg.readOps);
            continue;
          }
          const val = arg.value;
          if (subcmd === 'config') {
            if (val === '--global' || val === '--system' || val === '--blob') { unverified = true; continue; }
            if (val === '-f' || val === '--file') {
              if (optPart[idx + 1]) addOperand(optPart[++idx], false);
              else unverified = true;
              continue;
            }
            if (val.startsWith('--file=') || (val.startsWith('-f') && val.length > 2)) {
              addOperand({ ...arg, value: val.startsWith('--file=') ? val.slice(7) : val.slice(2) }, false);
              continue;
            }
          }
          if (val.startsWith('-') && val !== '-') {
            if (subcmd === 'grep' && (val === '-e' || val.startsWith('-e'))) {
              grepExplicitPattern = true;
              if (val === '-e' && !optPart[++idx]?.literal) unverified = true;
              continue;
            }
            if (subcmd === 'grep' && (val === '-f' || val.startsWith('-f'))) {
              grepExplicitPattern = true;
              if (val === '-f') {
                if (optPart[idx + 1]) addOperand(optPart[++idx], false);
                else unverified = true;
              } else {
                addOperand({ ...arg, value: val.slice(2) }, false);
              }
              continue;
            }
            if (['--output', '-o'].includes(val) && ['diff', 'format-patch', 'archive', 'log', 'show'].includes(subcmd)) {
              if (optPart[idx + 1]) addOperand(optPart[++idx], true);
              else unverified = true;
              continue;
            }
            if ((val === '-F' || val === '--file') && ['commit', 'tag', 'notes', 'merge'].includes(subcmd)) {
              if (optPart[idx + 1]) addOperand(optPart[++idx], false);
              else unverified = true;
              continue;
            }
            if (['-O', '--exclude-from', '-X'].includes(val)) {
              if (optPart[idx + 1]) addOperand(optPart[++idx], false);
              else unverified = true;
              continue;
            }
            if (val === '--directory' || val === '--relative') {
              if (optPart[idx + 1] && !optPart[idx + 1].value.startsWith('-')) addOperand(optPart[++idx], false, true);
              continue;
            }
            if (['-m', '--message', '--grep', '--author', '-S', '-G', '-k'].includes(val)) {
              if (!optPart[++idx]?.literal) unverified = true;
              continue;
            }
            if (['-U', '--unified', '-A', '-B', '-C', '--max-depth', '-n', '--max-count'].includes(val)) {
              if (optPart[idx + 1]?.literal && /^\d+$/.test(optPart[idx + 1].value)) idx++;
              continue;
            }
            const eq = val.indexOf('=');
            if (eq > 0) {
              const flagKey = val.slice(0, eq), rhs = val.slice(eq + 1);
              if (flagKey === '--output') addOperand({ ...arg, value: rhs }, true);
              else if (flagKey === '--directory' || flagKey === '--relative') addOperand({ ...arg, value: rhs }, false, true);
              else if (flagKey === '--exclude-from') addOperand({ ...arg, value: rhs }, false);
              else if (isPathLikeArg(rhs)) addOperand({ ...arg, value: rhs }, false, fsRecursive);
            }
            continue;
          }
          positionals.push(arg);
        }
        const effectivePos = subcmd === 'grep' && !grepExplicitPattern ? positionals.slice(1) : positionals;
        for (const arg of effectivePos) {
          const val = arg.value;
          if (val.startsWith(':')) { unverified = true; continue; }
          if (fsRecursive) {
            addOperand(arg, false, true);
          } else if (isPathLikeArg(val) || (!arg.hasGlob && val.length <= 255 && !/[\s:@~^{}]/.test(val))) {
            addOperand(arg, false, false);
          }
        }
        for (const arg of pathPart) {
          if (!arg.literal) {
            unverified = true;
            collectEmbeddedPaths(arg.value, seg.readOps);
            continue;
          }
          if (arg.value.startsWith(':')) { unverified = true; continue; }
          addOperand(arg, false, fsRecursive);
        }
        if (fsRecursive && effectivePos.length === 0 && pathPart.length === 0 &&
            ['grep', 'ls-files', 'status', 'clean'].includes(subcmd)) {
          seg.recursiveReadOps.push('.');
        }
      }
      segments.push(seg);
      continue;
    }
    if (['sh', 'bash', 'zsh', 'dash', 'ksh', 'eval', 'source', '.'].includes(execBase)) {
      unverified = true;
      const rawJoined = [execWord, ...args].map(w => w.raw).join(' ');
      if (['sh', 'bash', 'zsh', 'dash', 'ksh'].includes(execBase)) {
        const hasDashC = args.some(a => /^-[A-Za-z]*c$/.test(a.value));
        if (hasDashC && (rawBbx(rawJoined) || rawBbx(rawJoined.replace(/\\\n|['"\\]/g, '')))) hasBbx = true;
      }
      for (const arg of args) {
        collectEmbeddedPaths(arg.value, seg.readOps);
        if (!arg.value.startsWith('-') && isPathLikeArg(arg.value)) addOperand(arg, false);
      }
      segments.push(seg);
      continue;
    }
    if (isPythonBin(cleanExec)) {
      let m = 0;
      while (m < args.length) {
        const v = args[m].value;
        if (/^-[BEIOqsSuvVx]+$/.test(v)) { m++; continue; }
        if (v === '-W' || v === '-X') { m += 2; continue; }
        break;
      }
      if (args[m]?.value === '--') m++;
      const target = args[m];
      if (!target) {
        unverified = true;
        segments.push(seg);
        continue;
      }
      if (!target.literal) {
        hasBbx = true;
        unverified = true;
        collectEmbeddedPaths(target.value, seg.readOps);
        segments.push(seg);
        continue;
      }
      if (target.value === '-c') {
        unverified = true;
        for (const arg of args.slice(m + 1)) collectEmbeddedPaths(arg.value, seg.readOps);
        segments.push(seg);
        continue;
      }
      if (target.value === '-m') {
        const mod = args[m + 1];
        if (!mod || !mod.literal) {
          hasBbx = true;
          unverified = true;
          segments.push(seg);
          continue;
        }
        if (/bbx/i.test(mod.value)) {
          hasBbx = true;
          segments.push(seg);
          continue;
        }
        seg.needsCwd = true;
        if (!['unittest', 'pytest'].includes(mod.value)) unverified = true;
        for (const arg of args.slice(m + 2)) {
          if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
          if (arg.value.startsWith('-')) {
            const eq = arg.value.indexOf('=');
            if (eq > 0 && isPathLikeArg(arg.value.slice(eq + 1))) seg.readOps.push(arg.value.slice(eq + 1));
            continue;
          }
          addOperand(arg, false);
        }
        segments.push(seg);
        continue;
      }
      if (/(?:^|\/)(?:bbx|bbx\.py|bbx_cli\.py)$/i.test(target.value) ||
          /assembly\/bbx_cli|bbx[-_]runtime\/(?:bin|assembly)\//i.test(target.value)) {
        hasBbx = true;
        segments.push(seg);
        continue;
      }
      seg.needsCwd = true;
      unverified = true;
      addOperand(target, false);
      for (const arg of args.slice(m + 1)) {
        if (isPathLikeArg(arg.value)) addOperand(arg, false);
      }
      segments.push(seg);
      continue;
    }
    if (execBase === 'node') {
      seg.needsCwd = true;
      const isEval = args.some(a => ['-e', '--eval', '-p', '--print'].includes(a.value));
      const isTest = args.some(a => a.value === '--test' || a.value.startsWith('--test-'));
      if (isEval || !args.length) {
        unverified = true;
        for (const arg of args) collectEmbeddedPaths(arg.value, seg.readOps);
        segments.push(seg);
        continue;
      }
      if (!isTest) unverified = true;
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        if (['--import', '--require', '-r', '-C', '--conditions'].includes(arg.value)) {
          const next = args[++m];
          if (next && isPathLikeArg(next.value)) addOperand(next, false);
          continue;
        }
        if (arg.value.startsWith('-')) {
          const eq = arg.value.indexOf('=');
          if (eq > 0 && isPathLikeArg(arg.value.slice(eq + 1))) seg.readOps.push(arg.value.slice(eq + 1));
          continue;
        }
        addOperand(arg, false);
      }
      segments.push(seg);
      continue;
    }
    if (pureNoFileCommands.has(execBase)) {
      for (const arg of args) if (!arg.literal) unverified = true;
      segments.push(seg);
      continue;
    }
    if (execBase === 'test' || execBase === '[' || execBase === '[[') {
      seg.needsCwd = true;
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        if ((execBase === '[' && arg.value === ']') || (execBase === '[[' && arg.value === ']]')) continue;
        if (fileTestFlags.has(arg.value) && args[m + 1]) {
          addOperand(args[++m], false);
          continue;
        }
        if (fileCompareFlags.has(arg.value)) {
          if (args[m - 1]) addOperand(args[m - 1], false);
          if (args[m + 1]) addOperand(args[++m], false);
          continue;
        }
        if (isPathLikeArg(arg.value)) addOperand(arg, false);
      }
      segments.push(seg);
      continue;
    }
    if (searchFileCommands.has(execBase)) {
      seg.needsCwd = true;
      const isRg = execBase === 'rg', isAgAck = execBase === 'ag' || execBase === 'ack';
      const boolShort = isRg ? '0abcFHhIilNnoPpqSsuVvwx' : isAgAck ? '0aciFGHhlLnoQsSuvVw' : 'abcEFGHhIiLlnoPqrsTUuVvwxZz';
      const symlinkFollowShort = isRg ? 'L' : isAgAck ? 'f' : 'R';
      const boolLong = new Set([
        '--line-number', '--no-line-number', '--column', '--no-column', '--byte-offset',
        '--count', '--count-matches', '--files-with-matches', '--files-without-match',
        '--fixed-strings', '--extended-regexp', '--basic-regexp', '--perl-regexp',
        '--ignore-case', '--no-ignore-case', '--case-sensitive', '--smart-case',
        '--invert-match', '--word-regexp', '--line-regexp', '--with-filename', '--no-filename',
        '--only-matching', '--passthru', '--pretty', '--quiet', '--silent', '--no-messages',
        '--text', '--binary', '--unix-byte-offsets', '--null', '--null-data', '--initial-tab',
        '--recursive', '--line-buffered', '--hidden', '--no-ignore', '--no-ignore-vcs',
        '--no-ignore-dot', '--no-ignore-global', '--no-ignore-parent', '--no-heading',
        '--heading', '--json', '--vimgrep', '--multiline', '--multiline-dotall', '--pcre2',
        '--no-config', '--one-file-system', '--stats', '--trim', '--no-unicode',
      ]);
      const numericOpts = new Set([
        '-A', '-B', '-C', '-m', '--after-context', '--before-context', '--context', '--max-count',
        ...(isRg ? ['-d', '-j', '-M', '--max-depth', '--maxdepth', '--threads', '--max-columns'] : []),
      ]);
      const nonFileOpts = new Set(isRg
        ? ['-g', '--glob', '--iglob', '-t', '--type', '-T', '--type-not', '--type-add', '--type-clear',
           '-E', '--encoding', '--engine', '-r', '--replace', '--colors', '--path-separator',
           '--field-context-separator', '--field-match-separator', '--context-separator', '--sort', '--sortr']
        : isAgAck
          ? ['-G', '--ignore', '--ignore-dir']
          : ['--include', '--exclude', '--exclude-dir', '--label', '--binary-files', '-d', '--directories', '-D', '--devices']);
      const fileOpts = new Set(isRg
        ? ['-f', '--file', '--ignore-file']
        : isAgAck
          ? []
          : ['-f', '--file', '--exclude-from']);
      let explicitPattern = false, noPatternPositional = false, afterDashDash = false;
      let isRecursive = isRg || isAgAck;
      const positionals = [];
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        const v = arg.value;
        if (afterDashDash) { positionals.push(arg); continue; }
        if (v === '--') { afterDashDash = true; continue; }
        if (v === '--recursive') { isRecursive = true; continue; }
        if (v === '--files' || v === '--type-list') { noPatternPositional = true; continue; }
        if (v === '--follow' || v === '--dereference-recursive' || v === '--pre' || v.startsWith('--pre=')) {
          if (v === '--dereference-recursive') isRecursive = true;
          unverified = true;
          if (v === '--pre' && args[m + 1] && !args[m + 1].value.startsWith('-')) m++;
          continue;
        }
        if (v === '--color' || v === '--colour') {
          if (args[m + 1]?.literal && colorValues.has(args[m + 1].value)) m++;
          continue;
        }
        if (v.startsWith('--color=') || v.startsWith('--colour=')) {
          if (!colorValues.has(v.slice(v.indexOf('=') + 1))) unverified = true;
          continue;
        }
        if (v === '-e' || v === '--regexp') {
          explicitPattern = true;
          if (args[m + 1]) m++;
          else unverified = true;
          continue;
        }
        if (v.startsWith('--regexp=') || (v.startsWith('-e') && v.length > 2)) { explicitPattern = true; continue; }
        if (fileOpts.has(v)) {
          if (v === '-f' || v === '--file') explicitPattern = true;
          if (args[m + 1]) addOperand(args[++m], false);
          else unverified = true;
          continue;
        }
        if (numericOpts.has(v)) {
          if (args[m + 1]?.literal && /^\d+$/.test(args[m + 1].value)) m++;
          else unverified = true;
          continue;
        }
        if (nonFileOpts.has(v)) {
          const next = args[m + 1];
          if (next) {
            if (!isRg && !isAgAck && (v === '-d' || v === '--directories') && next.value === 'recurse') isRecursive = true;
            m++;
          } else unverified = true;
          continue;
        }
        if (v.startsWith('--')) {
          const eq = v.indexOf('=');
          if (eq > 0) {
            const flagKey = v.slice(0, eq), rhs = v.slice(eq + 1);
            if (fileOpts.has(flagKey)) {
              if (flagKey === '--file') explicitPattern = true;
              addOperand({ ...arg, value: rhs }, false);
            } else if (numericOpts.has(flagKey)) {
              if (!/^\d+$/.test(rhs)) unverified = true;
            } else if (nonFileOpts.has(flagKey)) {
              if (!isRg && !isAgAck && flagKey === '--directories' && rhs === 'recurse') isRecursive = true;
            } else {
              unverified = true;
              if (isPathLikeArg(rhs)) seg.readOps.push(rhs);
            }
          } else if (!boolLong.has(v)) {
            unverified = true;
          }
          continue;
        }
        if (v.startsWith('-') && v.length > 1) {
          if (numericOpts.has(v.slice(0, 2)) && /^\d+$/.test(v.slice(2))) continue;
          if (isRg && (v.startsWith('-g') || v.startsWith('-t') || v.startsWith('-T') || v.startsWith('-E') || v.startsWith('-r')) && v.length > 2) {
            continue;
          }
          if (!isAgAck && v.startsWith('-f') && v.length > 2) {
            explicitPattern = true;
            addOperand({ ...arg, value: v.slice(2) }, false);
            continue;
          }
          for (const ch of v.slice(1)) {
            if (!isRg && !isAgAck && (ch === 'r' || ch === 'R')) isRecursive = true;
            if (ch === symlinkFollowShort) unverified = true;
            else if (!boolShort.includes(ch)) unverified = true;
          }
          continue;
        }
        positionals.push(arg);
      }
      const fileArgs = (explicitPattern || noPatternPositional) ? positionals : positionals.slice(1);
      if (isRecursive && !fileArgs.length && !pipedIn && !hasStdinRedirect && vListSearchesCwd(noPatternPositional, args)) {
        seg.recursiveReadOps.push('.');
      }
      for (const fArg of fileArgs) addOperand(fArg, false, isRecursive);
      segments.push(seg);
      continue;
    }
    if (execBase === 'sed' || execBase === 'awk') {
      seg.needsCwd = true;
      const isSed = execBase === 'sed';
      const boolShort = isSed ? 'EnruzsHb' : 'bcCdgNPpS';
      const boolLong = isSed
        ? new Set(['--quiet', '--silent', '--regexp-extended', '--posix', '--null-data', '--separate', '--unbuffered', '--sandbox'])
        : new Set(['--posix', '--traditional', '--lint', '--bignum', '--characters-as-bytes', '--sandbox']);
      const inspectScriptText = src => {
        if (typeof src !== 'string') return;
        collectEmbeddedPaths(src, seg.readOps);
        if (isSed && /(?:^|[;\n\s}])(?:[rRwWe](?:[\s\t]|$))/.test(src)) unverified = true;
        if (!isSed && /system\s*\(|getline\b|[|><]/.test(src)) unverified = true;
      };
      let explicitScript = false, inPlace = false, afterDashDash = false;
      const positionals = [];
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        const v = arg.value;
        if (afterDashDash || !v.startsWith('-') || v === '-') { positionals.push(arg); continue; }
        if (v === '--') { afterDashDash = true; continue; }
        if (isSed && (v === '-i' || v === '--in-place' || v.startsWith('--in-place='))) {
          inPlace = true;
          if (v === '-i') {
            if (args[m + 1]?.literal && args[m + 1].value === '') m++;
            else unverified = true;
          }
          continue;
        }
        if (v === '-e' || v === '--expression' || (!isSed && v === '--source')) {
          explicitScript = true;
          if (args[m + 1]) inspectScriptText(args[++m].value);
          else unverified = true;
          continue;
        }
        if (v === '-f' || v === '--file' || (!isSed && (v === '-i' || v === '--include'))) {
          if (v === '-f' || v === '--file') explicitScript = true;
          unverified = true;
          if (args[m + 1]) addOperand(args[++m], false);
          continue;
        }
        if (!isSed && (v === '-F' || v === '--field-separator')) {
          if (args[m + 1]) m++;
          else unverified = true;
          continue;
        }
        if (!isSed && (v === '-v' || v === '--assign')) {
          const next = args[++m];
          if (!next) { unverified = true; continue; }
          const eq = next.value.indexOf('=');
          if (eq > 0 && isPathLikeArg(next.value.slice(eq + 1))) seg.readOps.push(next.value.slice(eq + 1));
          continue;
        }
        if (v.startsWith('--')) {
          const eq = v.indexOf('=');
          if (eq > 0) {
            const flagKey = v.slice(0, eq), rhs = v.slice(eq + 1);
            if (flagKey === '--expression' || (!isSed && flagKey === '--source')) {
              explicitScript = true;
              inspectScriptText(rhs);
            } else if (flagKey === '--file' || (!isSed && flagKey === '--include')) {
              if (flagKey === '--file') explicitScript = true;
              unverified = true;
              addOperand({ ...arg, value: rhs }, false);
            } else if (!isSed && flagKey === '--field-separator') {
              // non-file delimiter
            } else if (!isSed && flagKey === '--assign') {
              const innerEq = rhs.indexOf('=');
              if (innerEq > 0 && isPathLikeArg(rhs.slice(innerEq + 1))) seg.readOps.push(rhs.slice(innerEq + 1));
            } else {
              unverified = true;
              if (isPathLikeArg(rhs)) seg.readOps.push(rhs);
            }
          } else if (!boolLong.has(v)) {
            unverified = true;
          }
          continue;
        }
        if (isSed && v.startsWith('-i') && v.length > 2) { inPlace = true; continue; }
        if (!isSed && (v.startsWith('-F') || v.startsWith('-v')) && v.length > 2) {
          if (v.startsWith('-v')) {
            const eq = v.indexOf('=');
            if (eq > 0 && isPathLikeArg(v.slice(eq + 1))) seg.readOps.push(v.slice(eq + 1));
          }
          continue;
        }
        let handledCombined = false;
        for (let idx = 1; idx < v.length; idx++) {
          const ch = v[idx];
          if (boolShort.includes(ch)) continue;
          const tail = v.slice(idx + 1);
          if (ch === 'e') {
            explicitScript = true;
            if (tail) inspectScriptText(tail);
            else if (args[m + 1]) inspectScriptText(args[++m].value);
            else unverified = true;
            handledCombined = true;
            break;
          }
          if (ch === 'f') {
            explicitScript = true;
            unverified = true;
            if (tail) addOperand({ ...arg, value: tail }, false);
            else if (args[m + 1]) addOperand(args[++m], false);
            handledCombined = true;
            break;
          }
          unverified = true;
        }
        if (handledCombined) continue;
      }
      if (!explicitScript && positionals[0]) inspectScriptText(positionals[0].value);
      const fileArgs = explicitScript ? positionals : positionals.slice(1);
      for (const fArg of fileArgs) {
        if (!isSed && /^[A-Za-z_][A-Za-z0-9_]*=/.test(fArg.value)) {
          const rhs = fArg.value.slice(fArg.value.indexOf('=') + 1);
          if (isPathLikeArg(rhs)) seg.readOps.push(rhs);
          continue;
        }
        addOperand(fArg, inPlace);
      }
      segments.push(seg);
      continue;
    }
    if (execBase === 'find') {
      seg.needsCwd = true;
      let inExpr = false, sawStartRoot = false;
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        const v = arg.value;
        if (!inExpr && (v === '-H' || v === '-L' || v === '-P')) {
          if (v === '-L') unverified = true;
          continue;
        }
        if (!inExpr && !v.startsWith('-') && v !== '!' && v !== '(') {
          sawStartRoot = true;
          addOperand(arg, false, true);
          continue;
        }
        inExpr = true;
        if (['-exec', '-execdir', '-ok', '-okdir', '-delete', '-fprint', '-fprintf', '-fls'].includes(v)) {
          unverified = true;
        }
        if (isPathLikeArg(v)) addOperand(arg, false);
      }
      if (!sawStartRoot) seg.recursiveReadOps.push('.');
      segments.push(seg);
      continue;
    }
    if (Object.hasOwn(readCommandSpecs, execBase)) {
      seg.needsCwd = true;
      const spec = readCommandSpecs[execBase];
      const boolShort = spec.boolShort ?? '';
      const boolLong = spec.boolLong ?? new Set();
      const valueOpts = spec.valueOpts ?? new Map();
      const readFileOpts = spec.readFileOpts ?? new Set();
      const writeFileOpts = spec.writeFileOpts ?? new Set();
      const matchesVal = (rule, val) => (typeof rule === 'function' ? rule(val) : rule.test(val));
      let afterDashDash = false, recursiveRead = false;
      const positionals = [];
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        const v = arg.value;
        if (afterDashDash || !v.startsWith('-') || v === '-') {
          positionals.push(arg);
          continue;
        }
        if (v === '--') { afterDashDash = true; continue; }
        if ((execBase === 'ls' || execBase === 'diff') && v === '--recursive') recursiveRead = true;
        if (spec.legacyCount && /^-[+-]?\d+[bkmGTPEZY0-9]*$/i.test(v)) continue;
        if (spec.optionalColor && (v === '--color' || v === '--colour')) {
          if (args[m + 1]?.literal && colorValues.has(args[m + 1].value)) m++;
          continue;
        }
        if (spec.optionalColor && (v.startsWith('--color=') || v.startsWith('--colour='))) {
          if (!colorValues.has(v.slice(v.indexOf('=') + 1))) unverified = true;
          continue;
        }
        if (readFileOpts.has(v) || writeFileOpts.has(v)) {
          const isW = writeFileOpts.has(v);
          if (args[m + 1]) addOperand(args[++m], isW);
          else unverified = true;
          continue;
        }
        if (valueOpts.has(v)) {
          const rule = valueOpts.get(v);
          const next = args[m + 1];
          if (next?.literal && !next.hasGlob && matchesVal(rule, next.value)) m++;
          else unverified = true;
          continue;
        }
        if (v.startsWith('--')) {
          const eq = v.indexOf('=');
          if (eq > 0) {
            const flagKey = v.slice(0, eq), rhs = v.slice(eq + 1);
            if (readFileOpts.has(flagKey)) addOperand({ ...arg, value: rhs }, false);
            else if (writeFileOpts.has(flagKey)) addOperand({ ...arg, value: rhs }, true);
            else if (valueOpts.has(flagKey)) {
              if (!matchesVal(valueOpts.get(flagKey), rhs)) unverified = true;
            } else {
              unverified = true;
              if (isPathLikeArg(rhs)) seg.readOps.push(rhs);
            }
          } else if (!boolLong.has(v)) {
            unverified = true;
          }
          continue;
        }
        const shortHead = v.slice(0, 2), shortTail = v.slice(2);
        if (shortTail && (readFileOpts.has(shortHead) || writeFileOpts.has(shortHead))) {
          addOperand({ ...arg, value: shortTail }, writeFileOpts.has(shortHead));
          continue;
        }
        if (shortTail && valueOpts.has(shortHead) && matchesVal(valueOpts.get(shortHead), shortTail)) {
          continue;
        }
        for (const ch of v.slice(1)) {
          if (execBase === 'ls' && ch === 'R') recursiveRead = true;
          if (execBase === 'diff' && ch === 'r') recursiveRead = true;
          if (!boolShort.includes(ch)) unverified = true;
        }
      }
      if (recursiveRead && execBase === 'ls' && !positionals.length) seg.recursiveReadOps.push('.');
      positionals.forEach((pArg, idx) => {
        const isWrite = Boolean(spec.secondPositionalIsWrite && idx === 1);
        addOperand(pArg, isWrite, !isWrite && recursiveRead);
      });
      segments.push(seg);
      continue;
    }
    if (writeOnlyCommands.has(execBase) || copyMoveCommands.has(execBase)) {
      seg.needsCwd = true;
      const isCopyMove = copyMoveCommands.has(execBase);
      let afterDashDash = false, recursiveCopy = false;
      const pos = [];
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.writeOps); continue; }
        const v = arg.value;
        if (afterDashDash || !v.startsWith('-') || v === '-') { pos.push(arg); continue; }
        if (v === '--') { afterDashDash = true; continue; }
        if (execBase === 'cp' && (v === '--recursive' || v === '--archive' || /^-[A-Za-z]*[rRa]/.test(v))) {
          recursiveCopy = true;
        }
        if (isCopyMove && (v === '-t' || v === '--target-directory')) {
          if (args[m + 1]) addOperand(args[++m], true);
          else unverified = true;
          continue;
        }
        if (isCopyMove && v.startsWith('--target-directory=')) {
          addOperand({ ...arg, value: v.slice('--target-directory='.length) }, true);
          continue;
        }
        if ((execBase === 'touch' || execBase === 'chmod') && (v === '-r' || v === '--reference')) {
          if (args[m + 1]) addOperand(args[++m], false);
          else unverified = true;
          continue;
        }
        if ((execBase === 'touch' || execBase === 'chmod') && v.startsWith('--reference=')) {
          addOperand({ ...arg, value: v.slice('--reference='.length) }, false);
          continue;
        }
        if ((isCopyMove && (v === '-S' || v === '--suffix')) ||
            ((execBase === 'mkdir' || execBase === 'install') && (v === '-m' || v === '--mode')) ||
            (execBase === 'touch' && (v === '-d' || v === '--date' || v === '-t'))) {
          if (args[m + 1]) m++;
          else unverified = true;
          continue;
        }
        if (v.startsWith('-')) {
          const eq = v.indexOf('=');
          if (eq > 0 && isPathLikeArg(v.slice(eq + 1))) addOperand({ ...arg, value: v.slice(eq + 1) }, true);
          continue;
        }
      }
      if (isCopyMove) {
        for (const pArg of pos) addOperand(pArg, false, recursiveCopy);
        if (pos.length) addOperand(pos.at(-1), true);
      } else {
        for (const pArg of pos) addOperand(pArg, true);
      }
      segments.push(seg);
      continue;
    }
    if (buildRunnerCommands.has(execBase)) {
      const spec = buildToolSpecs[execBase];
      seg.isBuild = true;
      seg.buildTool = execBase;
      seg.buildDirs = [];
      seg.buildVarPaths = [];
      if (!spec || spec.forceUnverified) unverified = true;
      let afterDashDash = false;
      const consumeDirWord = word => {
        if (!word || !word.literal || word.hasGlob || !word.value) {
          unverified = true;
          if (word && !word.literal) collectEmbeddedPaths(word.value, seg.readOps);
          seg.buildDirs.push({ unverified: true });
        } else {
          seg.buildDirs.push({ path: word.value });
        }
      };
      const consumePathWord = (word, isWrite) => {
        if (!word || !word.literal || word.hasGlob || !word.value) unverified = true;
        else addOperand(word, isWrite);
      };
      const consumeScalarWord = word => {
        if (!word || !word.literal || !word.value || isPathLikeArg(word.value)) {
          unverified = true;
          if (word) addOperand(word, false);
        }
      };
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) {
          unverified = true;
          collectEmbeddedPaths(arg.value, seg.readOps);
          if (!afterDashDash) seg.buildDirs.push({ unverified: true });
          continue;
        }
        const v = arg.value;
        if (!afterDashDash && v === '--') { afterDashDash = true; continue; }
        if (!afterDashDash && spec && v.startsWith('--')) {
          const eq = v.indexOf('=');
          if (eq > 0) {
            const flagKey = v.slice(0, eq), rhs = v.slice(eq + 1);
            const rhsWord = { ...arg, value: rhs };
            if (spec.dirLong.has(flagKey)) {
              if (arg.hasGlob || !rhs) {
                unverified = true;
                seg.buildDirs.push({ unverified: true });
              } else {
                seg.buildDirs.push({ path: rhs });
              }
            } else if (spec.writeLong.has(flagKey) || spec.readLong.has(flagKey)) {
              consumePathWord(rhsWord, spec.writeLong.has(flagKey));
            } else if (spec.optNumericLong?.has(flagKey)) {
              if (rhs && !/^\d+(?:\.\d+)?$/.test(rhs)) unverified = true;
            } else if (spec.optSyncLong === flagKey) {
              if (rhs && !/^(?:none|line|target|recurse)$/.test(rhs)) unverified = true;
            } else if (spec.optDebugLong === flagKey) {
              if (!/^[a-z,]*$/i.test(rhs)) unverified = true;
            } else if (spec.scalarLong.has(flagKey)) {
              consumeScalarWord(rhsWord);
            } else {
              unverified = true;
              if (rhs && (isPathLikeArg(rhs) || (!arg.hasGlob && rhs.length <= 255 && !/[\s:@^{}]/.test(rhs)))) {
                addOperand(rhsWord, false);
              }
            }
          } else if (spec.dirLong.has(v)) {
            consumeDirWord(args[++m]);
          } else if (spec.writeLong.has(v) || spec.readLong.has(v)) {
            consumePathWord(args[++m], spec.writeLong.has(v));
          } else if (spec.scalarLong.has(v)) {
            consumeScalarWord(args[++m]);
          } else if (spec.optNumericLong?.has(v)) {
            if (args[m + 1]?.literal && /^\d+(?:\.\d+)?$/.test(args[m + 1].value)) m++;
          } else if (spec.optSyncLong === v) {
            if (args[m + 1]?.literal && /^(?:none|line|target|recurse)$/.test(args[m + 1].value)) m++;
          } else if (!spec.boolLong.has(v)) {
            unverified = true;
          }
          continue;
        }
        if (!afterDashDash && spec && v.startsWith('-') && v !== '-') {
          for (let idx = 1; idx < v.length; idx++) {
            const ch = v[idx];
            if (spec.boolShort.includes(ch)) continue;
            const tail = v.slice(idx + 1);
            const tailWord = tail ? { ...arg, value: tail } : null;
            if (spec.dirShort.includes(ch)) {
              consumeDirWord(tailWord ?? args[++m]);
              break;
            }
            if (spec.readShort.includes(ch) || spec.writeShort.includes(ch)) {
              consumePathWord(tailWord ?? args[++m], spec.writeShort.includes(ch));
              break;
            }
            if (spec.scalarShort.includes(ch)) {
              consumeScalarWord(tailWord ?? args[++m]);
              break;
            }
            if (spec.optNumericShort?.includes(ch)) {
              if (tail) {
                if (!/^\d+(?:\.\d+)?$/.test(tail)) unverified = true;
              } else if (args[m + 1]?.literal && /^\d+(?:\.\d+)?$/.test(args[m + 1].value)) {
                m++;
              }
              break;
            }
            if (spec.optSyncShort === ch) {
              if (tail) {
                if (!/^(?:none|line|target|recurse)$/.test(tail)) unverified = true;
              } else if (args[m + 1]?.literal && /^(?:none|line|target|recurse)$/.test(args[m + 1].value)) {
                m++;
              }
              break;
            }
            unverified = true;
            break;
          }
          continue;
        }
        if (spec?.allowsEnvOverrides && /^[A-Za-z_][A-Za-z0-9_]*=/.test(v)) {
          const rhs = v.slice(v.indexOf('=') + 1);
          if (rhs && (isPathLikeArg(rhs) || (!arg.hasGlob && rhs.length <= 255 && !/[\s:@^{}]/.test(rhs)))) {
            seg.buildVarPaths.push(rhs);
          }
          continue;
        }
        if (arg.hasGlob || isPathLikeArg(v) || (!v.startsWith('-') && v.length <= 255 && !/[\s:@^{}]/.test(v))) {
          addOperand(arg, false);
        }
      }
      segments.push(seg);
      continue;
    }
    if (execBase === 'jq') {
      seg.needsCwd = true;
      const jqBoolShort = 'cnrRsSeMSCabj0';
      const jqBoolLong = new Set([
        '--compact-output', '--null-input', '--raw-output', '--raw-output0', '--raw-input',
        '--slurp', '--sort-keys', '--exit-status', '--monochrome-output', '--color-output',
        '--ascii-output', '--unbuffered', '--join-output', '--tab', '--seq', '--stream', '--stream-errors',
      ]);
      let afterDashDash = false, fromFile = false;
      const pos = [];
      for (let m = 0; m < args.length; m++) {
        const arg = args[m];
        if (!arg.literal) { unverified = true; collectEmbeddedPaths(arg.value, seg.readOps); continue; }
        const v = arg.value;
        if (afterDashDash || !v.startsWith('-') || v === '-') { pos.push(arg); continue; }
        if (v === '--') { afterDashDash = true; continue; }
        if (v === '--args' || v === '--jsonargs') { unverified = true; break; }
        if (v === '--indent') {
          if (args[m + 1]?.literal && /^\d+$/.test(args[m + 1].value)) m++;
          else unverified = true;
          continue;
        }
        if (['--arg', '--argjson', '--slurpfile', '--rawfile'].includes(v)) {
          const isFileArg = v === '--slurpfile' || v === '--rawfile';
          const nameArg = args[++m], valArg = args[++m];
          if (!nameArg || !valArg) { unverified = true; continue; }
          if (isFileArg) addOperand(valArg, false);
          continue;
        }
        if (v === '-f' || v === '--from-file') {
          fromFile = true;
          if (args[m + 1]) addOperand(args[++m], false);
          else unverified = true;
          continue;
        }
        if (v === '-L' || v === '--library-path') {
          if (args[m + 1]) addOperand(args[++m], false);
          else unverified = true;
          continue;
        }
        if (v.startsWith('--')) {
          const eq = v.indexOf('=');
          if (eq > 0) {
            const flagKey = v.slice(0, eq), rhs = v.slice(eq + 1);
            if (flagKey === '--from-file') {
              fromFile = true;
              addOperand({ ...arg, value: rhs }, false);
            } else if (flagKey === '--library-path') {
              addOperand({ ...arg, value: rhs }, false);
            } else if (flagKey === '--indent') {
              if (!/^\d+$/.test(rhs)) unverified = true;
            } else {
              unverified = true;
              if (isPathLikeArg(rhs)) seg.readOps.push(rhs);
            }
          } else if (!jqBoolLong.has(v)) {
            unverified = true;
          }
          continue;
        }
        for (let idx = 1; idx < v.length; idx++) {
          const ch = v[idx];
          if (jqBoolShort.includes(ch)) continue;
          const tail = v.slice(idx + 1);
          if (ch === 'f' || ch === 'L') {
            if (ch === 'f') fromFile = true;
            if (tail) addOperand({ ...arg, value: tail }, false);
            else if (args[m + 1]) addOperand(args[++m], false);
            else unverified = true;
            break;
          }
          unverified = true;
        }
      }
      const fileArgs = fromFile ? pos : pos.slice(1);
      for (const fArg of fileArgs) addOperand(fArg, false);
      segments.push(seg);
      continue;
    }
    seg.needsCwd = true;
    unverified = true;
    for (const arg of args) {
      collectEmbeddedPaths(arg.value, seg.readOps);
      if (!arg.value.startsWith('-') && arg.literal && !arg.hasGlob &&
          (isPathLikeArg(arg.value) || (arg.value.length <= 255 && !/[\s{}]/.test(arg.value)))) {
        addOperand(arg, false);
      }
    }
    segments.push(seg);
  }
  return { hasBbx, unverified, segments };
}

function invokeSubagentEvidence(args) {
  const rawSubagents = operand(args, ['Subagents', 'subagents'], undefined);
  if (rawSubagents === null) return null;
  let specs = [args];
  if (rawSubagents !== undefined) {
    if (!Array.isArray(rawSubagents) || !rawSubagents.length) return null;
    if (['TypeName', 'typeName', 'type_name', 'Prompt', 'prompt'].some(k => Object.hasOwn(args, k))) return null;
    specs = rawSubagents;
  }
  const repos = [], cwds = [];
  let unverified = false;
  for (const entry of specs) {
    const spec = argumentObject(entry);
    if (!spec) return null;
    const rawType = operand(spec, ['TypeName', 'typeName', 'type_name'], undefined);
    const rawPrompt = operand(spec, ['Prompt', 'prompt'], undefined);
    const rawWs = operand(spec, ['Workspace', 'workspace'], undefined);
    if (rawType === null || rawPrompt === null || rawWs === null) return null;
    const agent = rawType === undefined ? '' : unquote(rawType);
    const prompt = rawPrompt === undefined ? undefined : unquote(rawPrompt);
    const ws = rawWs === undefined ? undefined : unquote(rawWs);
    if (typeof agent !== 'string' || (prompt !== undefined && typeof prompt !== 'string') ||
        (ws !== undefined && typeof ws !== 'string')) return null;
    if (ws && ws.trim() && !['inherit', 'branch', 'share'].includes(ws.trim())) {
      if (localPath(ws) && resolve(ws) === ws) cwds.push(ws);
      else unverified = true;
    }
    const role = agent.trim().toLowerCase();
    const trimmed = typeof prompt === 'string' ? prompt.trimStart() : '';
    const firstLine = trimmed ? (trimmed.split(/\r?\n/, 1)[0] ?? '') : '';
    const hasLockToken = typeof prompt === 'string' &&
      (firstLine.startsWith('[SUBAGENT_LOCK') || prompt.includes('[SUBAGENT_LOCK') || prompt.includes('"bbx_relay"'));
    if (bbxSubagents.has(role) || hasLockToken) {
      let lock = parseSubagentLock(firstLine);
      if (!lock && trimmed.startsWith('{')) {
        const relay = argumentObject(trimmed);
        const relayLine = typeof relay?.prompt === 'string' ? (relay.prompt.trimStart().split(/\r?\n/, 1)[0] ?? '') : '';
        lock = parseSubagentLock(relayLine);
      }
      if (!lock || !localPath(lock.repo) || resolve(lock.repo) !== lock.repo) unverified = true;
      else repos.push(lock.repo);
    }
  }
  return { repos, cwds, unverified };
}

const bbxCliSpecs = {
  branch: { pos: [], boolFlags: new Set(['--reset']) },
  delegate: { pos: [], boolFlags: new Set() },
  lead: { pos: [], boolFlags: new Set() },
  submit: { pos: [], boolFlags: new Set() },
  wait: { pos: [], boolFlags: new Set() },
  abort: { pos: [], boolFlags: new Set() },
  review: { pos: [], boolFlags: new Set(['--multi-agent', '--no-multi-agent']) },
  exec: { pos: [], boolFlags: new Set(['--multi-agent']) },
  consult: { pos: [], boolFlags: new Set(['--multi-agent']) },
  'merge-main': { pos: ['branch', 'verified_sha'], boolFlags: new Set(['--cleanup']), closedFlags: new Set(['--cleanup']) },
  'merge-branch': { pos: ['branch', 'verified_sha'], boolFlags: new Set(['--cleanup']), closedFlags: new Set(['--cleanup']) },
  run: { pos: ['run_id', 'slice_id'], boolFlags: new Set(['--auto-stage', '--continue', '--fresh-session', '--rebase-target']) },
  reverify: { pos: ['run_id', 'slice_id'], boolFlags: new Set(['--auto-stage']) },
  'update-spec': { pos: ['run_id', 'slice_id'], boolFlags: new Set() },
  recast: { pos: ['run_id', 'slice_id'], boolFlags: new Set() },
  'land-batch': { pos: ['run_id'], boolFlags: new Set(['--handoff']), closedFlags: new Set(['--handoff']) },
  gc: { pos: [], boolFlags: new Set(['--apply']), closedFlags: new Set(['--apply']) },
};

// Only a single literal argv can establish a CLI target. Ordinary host commands
// without a BBX token stay neutral; unparseable BBX shell lines withhold body auth.
function cliTool(args) {
  const cwdInfo = extractExplicitCwd(args);
  if (cwdInfo.malformed) return null;
  const cwds = cwdInfo.cwd ? [cwdInfo.cwd] : [];
  let cwdUnverified = Boolean(cwdInfo.unverified);
  const line = unquote(operand(args, ['CommandLine', 'commandLine', 'command_line', 'command']));
  if (typeof line !== 'string' || !line.trim() || /[\x00-\x08\x0b-\x1f\x7f]/.test(line)) return null;
  const shellInfo = inspectShellSegments(line);
  if (shellInfo.unverified) cwdUnverified = true;
  const shell = {
    explicitCwd: cwdInfo.cwd ?? null,
    explicitCwdUnverified: Boolean(cwdInfo.unverified),
    segments: shellInfo.segments,
    unverified: Boolean(shellInfo.unverified || cwdInfo.unverified),
  };
  const attachMeta = obj => ({
    ...obj,
    ...(cwds.length ? { cwds } : {}),
    ...(!shellInfo.hasBbx || shellInfo.segments.length ? { shell } : {}),
  });
  if (!shellInfo.hasBbx) {
    if (Object.hasOwn(args, 'repo')) return null;
    return cwdUnverified ? attachMeta({ unverified: true }) : attachMeta({});
  }
  if (Object.hasOwn(args, 'repo')) return attachMeta({ unverified: true });
  const cmds = splitShellCommands(line.trim());
  if (cmds.length !== 1) return attachMeta({ unverified: true });
  const [singleCmd] = cmds;
  if (!singleCmd.syntaxOk || singleCmd.separator !== '' || singleCmd.openParens > 0 ||
      singleCmd.closeParens > 0 || singleCmd.heredocBodies.length > 0 || !singleCmd.tokens.length) {
    return attachMeta({ unverified: true });
  }
  const rawArgv = [];
  for (const [tokIdx, tok] of singleCmd.tokens.entries()) {
    if (tok.redirect || tok.isHeredoc) return attachMeta({ unverified: true });
    if (tokIdx > 0 && (tok.raw === '~' || tok.raw.startsWith('~/'))) {
      return attachMeta({ unverified: true });
    }
    const decoded = decodeShellWord(tok.raw);
    if (!decoded.literal || decoded.hasGlob) return attachMeta({ unverified: true });
    rawArgv.push(decoded.value);
  }
  let argv = rawArgv;
  const viaPython = isPythonBin(argv[0]);
  if (viaPython) {
    let idx = 1;
    while (idx < argv.length && /^-[BEISs]+$/.test(argv[idx])) idx++;
    if (argv[idx] === '--') idx++;
    argv = argv.slice(idx);
  }
  const [program, verb] = argv;
  const validEntry = viaPython
    ? /(?:^|\/)(?:assembly\/bbx_cli\.py|bin\/bbx|bbx(?:\.py|_cli\.py)?)$/.test(program ?? '')
    : /(?:^|\/)(?:bbx|bbx\.py|bbx_cli\.py)$/.test(program ?? '');
  if (!validEntry || !/^[a-z][a-z0-9_-]*$/.test(verb ?? '')) return attachMeta({ unverified: true });
  if (verb === 'status') {
    const pos = [];
    let selectedBranch, probeOrStats = false;
    for (let i = 2; i < argv.length; i++) {
      const arg = argv[i];
      if (arg === '--pool' || arg === '--history') continue;
      if (arg === '--probe' || arg === '--stats') {
        probeOrStats = true;
        continue;
      }
      if (arg === '--branch' || arg.startsWith('--branch=')) {
        const value = arg === '--branch' ? argv[++i] : arg.slice('--branch='.length);
        if (selectedBranch || !branch(value)) return attachMeta({ unverified: true });
        selectedBranch = value;
        continue;
      }
      if (arg.startsWith('-')) return attachMeta({ unverified: true });
      pos.push(arg);
    }
    const [repo, runId, sliceId, ...extra] = pos;
    if (!repo || !localPath(repo) || resolve(repo) !== repo) return attachMeta({ unverified: true });
    if ((selectedBranch && (probeOrStats || runId !== undefined)) ||
        extra.length || (runId !== undefined && !identifier(runId)) ||
        (sliceId !== undefined && !identifier(sliceId))) {
      return attachMeta({ unverified: true, repo });
    }
    if (Boolean(cwdInfo.unverified)) return attachMeta({ unverified: true, repo });
    return { ...(cwds.length ? { cwds } : {}), tool: 'bbx_status', params: { repo } };
  }
  const cliSpec = bbxCliSpecs[verb] ?? { pos: [], boolFlags: new Set() };
  const rawPos = [], parsedOpts = [], repoOptVals = [];
  const tryKnownRepo = () => {
    const cand = repoOptVals[0] ?? rawPos[0];
    return cand && localPath(cand) && resolve(cand) === cand ? cand : undefined;
  };
  let endFlags = false;
  for (let idx = 2; idx < argv.length; idx++) {
    const token = argv[idx];
    if (!endFlags && token === '--') {
      endFlags = true;
      continue;
    }
    if (!endFlags && token.startsWith('-')) {
      if (!/^--[a-z][a-z0-9_-]*(?:=.*)?$/.test(token)) {
        const knownRepo = tryKnownRepo();
        return attachMeta(knownRepo ? { unverified: true, repo: knownRepo } : { unverified: true });
      }
      const eq = token.indexOf('=');
      const optName = eq >= 0 ? token.slice(0, eq) : token;
      if (optName === '--repo') {
        const rVal = eq >= 0 ? token.slice(eq + 1) : (idx + 1 < argv.length && !argv[idx + 1].startsWith('-') ? argv[++idx] : null);
        if (!rVal) return attachMeta({ unverified: true });
        repoOptVals.push(rVal);
        continue;
      }
      if (cliSpec.closedFlags && !cliSpec.closedFlags.has(optName)) {
        const knownRepo = tryKnownRepo();
        return attachMeta(knownRepo ? { unverified: true, repo: knownRepo } : { unverified: true });
      }
      if (cliSpec.boolFlags.has(optName)) {
        if (eq >= 0) {
          const knownRepo = tryKnownRepo();
          return attachMeta(knownRepo ? { unverified: true, repo: knownRepo } : { unverified: true });
        }
        parsedOpts.push([optName, true]);
        continue;
      }
      const val = eq >= 0 ? token.slice(eq + 1)
        : (idx + 1 < argv.length && !argv[idx + 1].startsWith('-') ? argv[++idx] : null);
      parsedOpts.push([optName, val]);
      continue;
    }
    rawPos.push(token);
  }
  if (repoOptVals.length > 1) return attachMeta({ unverified: true });
  const repo = repoOptVals.length === 1 ? repoOptVals[0] : rawPos[0];
  const restPos = repoOptVals.length === 1 ? rawPos : rawPos.slice(1);
  if (!repo || !localPath(repo) || resolve(repo) !== repo) return attachMeta({ unverified: true });
  if (restPos.length !== cliSpec.pos.length) return attachMeta({ unverified: true, repo });
  const params = { repo };
  for (const [posIdx, posKind] of cliSpec.pos.entries()) {
    const val = restPos[posIdx];
    if (posKind === 'branch') {
      if (!branch(val)) return attachMeta({ unverified: true, repo });
      params.call_branch = val;
    } else if (posKind === 'verified_sha') {
      const oid = commitOid(val);
      if (!oid) return attachMeta({ unverified: true, repo });
      params.verified_sha = oid;
    } else if (posKind === 'run_id') {
      if (!identifier(val)) return attachMeta({ unverified: true, repo });
      params.run_id = val;
    } else if (posKind === 'slice_id') {
      if (!identifier(val)) return attachMeta({ unverified: true, repo });
      params.slice_id = val;
    }
  }
  for (const [optName, value] of parsedOpts) {
    if (optName === '--plan') {
      if (Object.hasOwn(params, 'plan') || !localPath(value) || resolve(value) !== value) {
        return attachMeta({ unverified: true, repo });
      }
      params.plan = value;
    } else if (verb === 'delegate' && optName === '--action') {
      if (Object.hasOwn(params, 'delegate_action') || !validDelegateActions.has(value)) {
        return attachMeta({ unverified: true, repo });
      }
      params.delegate_action = value;
    } else if ((verb === 'delegate' || verb === 'review') && optName === '--branch') {
      if (Object.hasOwn(params, 'call_branch') || !shortText(value)) {
        return attachMeta({ unverified: true, repo });
      }
      params.call_branch = value;
    }
  }
  if (Boolean(cwdInfo.unverified)) return attachMeta({ unverified: true, repo });
  return { ...(cwds.length ? { cwds } : {}), tool: 'bbx_' + verb.replaceAll('-', '_'), params };
}

// CLI and MCP calls share target validation. A null result invalidates the
// whole step, including any otherwise local sibling call.
function tools(row) {
  if (row.tool_calls != null && !Array.isArray(row.tool_calls)) return null;
  const items = [], bbx = [], hostRepos = [], hostCwds = [], hostReads = [], hostRecursiveReads = [], hostWrites = [], hostShells = [];
  let unverified = false;
  for (const call of list(row.tool_calls)) {
    const raw = unquote(call?.name);
    if (typeof raw !== 'string' || !raw.trim()) return null;
    const name = raw.trim(), lower = name.toLowerCase();
    const lazy = name === 'call_mcp_tool', cli = name === 'run_command';
    if (lower === 'invoke_subagent') {
      const args = argumentObject(operand(call, ['arguments', 'args'], {}));
      if (!args) return null;
      const sub = invokeSubagentEvidence(args);
      if (!sub) return null;
      hostRepos.push(...sub.repos);
      hostCwds.push(...sub.cwds);
      if (sub.unverified) unverified = true;
      continue;
    }
    if (lower === 'run_workflow') {
      const args = argumentObject(operand(call, ['arguments', 'args'], {}));
      if (!args) return null;
      const wfCwd = extractExplicitCwd(args);
      if (wfCwd.malformed) return null;
      if (wfCwd.cwd) hostCwds.push(wfCwd.cwd);
      if (wfCwd.unverified) unverified = true;
      continue;
    }
    if (hostFileReads.has(lower) || hostFileEdits.has(lower)) {
      const args = argumentObject(operand(call, ['arguments', 'args'], {}));
      if (!args) return null;
      const fileEv = hostFileEvidence(lower, args);
      if (!fileEv) return null;
      hostCwds.push(...fileEv.cwds);
      hostReads.push(...fileEv.readTargets);
      hostRecursiveReads.push(...fileEv.recursiveReadTargets);
      hostWrites.push(...fileEv.writeTargets);
      if (fileEv.unverified) unverified = true;
      continue;
    }
    let server = 'bbx', tool = name;
    if (!lazy && !cli) {
      const split = name.lastIndexOf('_bbx_');
      if (split >= 0 && bbxServer(name.slice(0, split))) tool = name.slice(split + 1);
      else if (!name.startsWith('bbx_')) continue;
    }
    let args = argumentObject(operand(call, ['arguments', 'args'], {}));
    if (!args) return null;
    if (cli) {
      const parsed = cliTool(args);
      if (!parsed) return null;
      if (parsed.cwds?.length) hostCwds.push(...parsed.cwds);
      if (parsed.shell) hostShells.push(parsed.shell);
      if (parsed.unverified) {
        unverified = true;
        if (parsed.repo) bbx.push({ server_name: 'bbx', repo: parsed.repo });
        continue;
      }
      if (!parsed.tool) continue;
      tool = parsed.tool;
      args = parsed.params;
    } else if (lazy) {
      server = unquote(operand(args, ['ServerName', 'serverName']));
      tool = unquote(operand(args, ['ToolName', 'toolName']));
    }
    if (typeof server !== 'string' || !server || !identifier(tool)) return null;
    const isBbx = bbxServer(server);
    const item = { server_name: isBbx ? 'bbx' : identifier(server), tool_name: tool, call_id: detailId(call.id) ?? null };
    if (!item.server_name) continue;
    if (isBbx) {
      if (!tool.startsWith('bbx_')) return null;
      const params = lazy ? argumentObject(operand(args, ['Arguments', 'arguments', 'ToolArguments'], args)) : args;
      if (!params || (params !== args && Object.hasOwn(args, 'repo'))) return null;
      for (const key of ['plan', 'repo']) {
        if (!Object.hasOwn(params, key)) continue;
        const path = unquote(params[key]);
        if (localPath(path) && resolve(path) === path) item[key] = path;
        else if (key === 'repo') return null;
      }
      if (tool === 'bbx_delegate') {
        const rawAction = Object.hasOwn(params, 'delegate_action') ? params.delegate_action
          : (Object.hasOwn(params, 'action') ? unquote(params.action) : undefined);
        if (rawAction !== undefined) {
          if (!validDelegateActions.has(rawAction)) return null;
          item.delegate_action = rawAction;
        }
        const rawBranch = Object.hasOwn(params, 'call_branch') ? params.call_branch
          : (Object.hasOwn(params, 'branch') ? unquote(params.branch) : undefined);
        if (rawBranch !== undefined) {
          if (!shortText(rawBranch)) return null;
          item.call_branch = rawBranch;
        }
      }
      if (tool === 'bbx_review') {
        const rawBranch = Object.hasOwn(params, 'call_branch') ? params.call_branch
          : (Object.hasOwn(params, 'branch') ? unquote(params.branch) : undefined);
        if (rawBranch !== undefined) {
          if (!shortText(rawBranch)) return null;
          item.call_branch = rawBranch;
        }
      }
      if (tool === 'bbx_merge_branch' || tool === 'bbx_merge_main') {
        const rawBranch = Object.hasOwn(params, 'call_branch') ? params.call_branch
          : (Object.hasOwn(params, 'branch') ? unquote(params.branch) : undefined);
        if (rawBranch !== undefined) {
          if (!branch(rawBranch)) return null;
          item.call_branch = rawBranch;
        }
        if (Object.hasOwn(params, 'verified_sha')) {
          const sha = commitOid(unquote(params.verified_sha));
          if (!sha) return null;
          item.verified_sha = sha;
        }
      }
      for (const idKey of ['run_id', 'slice_id']) {
        if (Object.hasOwn(params, idKey) && params[idKey] != null) {
          const idVal = unquote(params[idKey]);
          if (!identifier(idVal)) return null;
          item[idKey] = idVal;
        }
      }
      if (cli) item.via_cli = true;
      bbx.push(item);
    }
    items.push(item);
  }
  return unverified
    ? { unverified: true, items, bbx, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells }
    : { items, bbx, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells };
}

// An incomplete error frame can identify an archived issues verdict without proving a pass.
export const isTruncatedIssuesReview = p => p?.ok === false && p.truncated === true &&
  p.evidence_incomplete === true && p.verdict === 'ISSUES_FOUND';

function receipt(row, tool, viaCli = false) {
  const truncatedContent = Array.isArray(row.truncated_fields) && row.truncated_fields.includes('content');
  let contentData = truncatedContent ? null : argumentObject(row.content);
  if (!contentData && viaCli && !truncatedContent && typeof row.content === 'string') {
    const outMatch = /(?:^|\r?\n)Command output:\r?\n([\s\S]+)$/.exec(row.content);
    if (outMatch) contentData = argumentObject(outMatch[1].trim());
  }
  const data = contentData ?? (row.error != null ? argumentObject(row.error) : null);
  const result = {};
  for (const key of ['preflight_event_id', 'instance_id', 'run_id', 'session_id']) {
    if (data?.[key] == null) continue;
    if (!identifier(data[key])) return null;
    result[key] = data[key];
  }
  // Ticket and review fields belong to their respective receipt types.
  if (tool === 'bbx_wait' || tool === 'bbx_review') {
    const wait = tool === 'bbx_wait';
    if (wait) {
      for (const key of ['lease_id', 'slice_id']) {
        if (data?.[key] == null) continue;
        if (!identifier(data[key])) return null;
        result[key] = data[key];
      }
    } else {
      if (data?.ok != null) {
        if (typeof data.ok !== 'boolean') return null;
        result.ok = data.ok;
      }
      const incompleteReview = isTruncatedIssuesReview(data);
      if (incompleteReview) {
        result.truncated = data.truncated;
        result.evidence_incomplete = data.evidence_incomplete;
        if (row.isError === true || data.isError === true) result.isError = true;
      }
      if (data?.verdict != null) {
        if (!['PASS', 'ISSUES_FOUND'].includes(data.verdict) || (data.ok === false && !incompleteReview)) return null;
        result.verdict = data.verdict;
      }
      if (data?.intent_aligned != null) {
        if (typeof data.intent_aligned !== 'boolean' || (data.ok === false && !incompleteReview)) return null;
        result.intent_aligned = data.intent_aligned;
      }
      if (data?.reason != null) {
        if (typeof data.reason !== 'string') return null;
        if (data.reason !== '') {
          if (!identifier(data.reason) || data.ok === true || data.verdict != null) return null;
          result.reason = data.reason;
        }
      }
    }
    for (const key of wait ? ['generation'] : ['round', 'contract_version']) {
      if (data?.[key] == null) continue;
      if (!positiveCount(data[key])) return null;
      result[key] = data[key];
    }
    const flag = wait ? 'timed_out' : 'gate_only_refresh';
    if (data?.[flag] != null) {
      if (typeof data[flag] !== 'boolean') return null;
      result[flag] = data[flag];
    }
    if (wait && data?.pending != null) {
      if (!Array.isArray(data.pending) || !data.pending.every(v => Boolean(identifier(v)))) return null;
      result.pending = data.pending;
    }
    if (!wait && data?.reviewed_sha != null) {
      const sha = commitOid(data.reviewed_sha);
      if (!sha) return null;
      result.reviewed_sha = sha;
    }
  }
  if (tool === 'bbx_delegate' && data) {
    if (data.ok != null) {
      if (typeof data.ok !== 'boolean') return null;
      result.ok = data.ok;
    }
    for (const key of ['delegation_id', 'parent_instance_id']) {
      if (data[key] == null) continue;
      if (!identifier(data[key])) return null;
      result[key] = data[key];
    }
    const rawChildId = data.child_instance_id ?? (data.takeover === true ? data.instance_id : undefined);
    if (rawChildId != null) {
      if (!identifier(rawChildId)) return null;
      result.child_instance_id = rawChildId;
    }
    const rawParentBr = data.parent_branch ?? (data.takeover === true ? data.dest_ref : undefined);
    if (rawParentBr != null) {
      if (!shortText(rawParentBr)) return null;
      result.parent_branch = rawParentBr.replace(/^refs\/heads\//, '');
    }
    const rawChildBr = data.child_branch ?? (data.takeover === true ? data.target_ref : undefined);
    if (rawChildBr != null) {
      if (!shortText(rawChildBr)) return null;
      result.child_branch = rawChildBr.replace(/^refs\/heads\//, '');
    }
    const rawGen = data.generation ?? data.delegation_generation;
    if (rawGen != null) {
      if (!positiveCount(rawGen)) return null;
      result.delegation_generation = rawGen;
    }
  }
  if ((tool === 'bbx_merge_branch' || tool === 'bbx_merge_main') && data) {
    if (Object.hasOwn(data, 'ok') && data.ok !== true) return null;
    if (data.verified_sha != null) {
      const sha = commitOid(data.verified_sha);
      if (!sha) return null;
      result.verified_sha = sha;
    }
    for (const refKey of ['target_ref', 'dest_ref']) {
      if (data[refKey] == null) continue;
      if (!branch(data[refKey])) return null;
      result[refKey] = data[refKey];
    }
  }
  // Branch configuration returns the snapshot directly, without a preflight ID.
  if (tool === 'bbx_branch' && data) {
    if (Object.hasOwn(data, 'ok') && data.ok !== true) return null;
    for (const key of ['branch', 'target_ref']) {
      if (!Object.hasOwn(data, key)) continue;
      if (!shortText(data[key])) return null;
      result[key] = data[key];
    }
    if (data.contract_version != null) {
      if (!Number.isSafeInteger(data.contract_version) || data.contract_version < 1) return null;
      result.contract_version = data.contract_version;
    }
  }
  return result;
}

const normBranchName = value => typeof value === 'string' && value
  ? (!value.includes('/') ? `feat/${value}` : value.replace(/^refs\/heads\//, ''))
  : '';

// A conversation pointer permits inspection only. A deduplicated receipt needs
// an explicit local target and independently established local identities.
function receiptMatch(step, receipts, localIds, delegateAuth = null) {
  if (step.tool_name === 'bbx_delegate') {
    if (step.preflight_event_id != null && receipts.get(step.preflight_event_id) === false) return false;
    const ev = step.preflight_event_id != null ? localIds?.delegateEvents?.get(step.preflight_event_id) : undefined;
    if (ev === false) return false;
    if (!step.repo || !delegateAuth?.hasRepoPath(step.repo)) return undefined;
    if (!delegateAuth.sessionAnchored || !ev || !identifier(step.delegation_id)) return undefined;
    if (step.ok === false ? ev.exit_code === 0 : ev.exit_code !== 0) return undefined;
    if (step.delegate_action && ev.action !== 'delegate_' + step.delegate_action) return undefined;
    if (ev.correlation_id && ev.correlation_id !== step.delegation_id) return undefined;
    const d = localIds?.delegations?.get(step.delegation_id);
    if (!d) return undefined;
    if (step.parent_instance_id !== d.parent_instance_id || step.child_instance_id !== d.child_instance_id) {
      return undefined;
    }
    if (!positiveCount(step.delegation_generation) || step.delegation_generation > d.generation) return undefined;
    if (step.parent_branch && normBranchName(step.parent_branch) !== normBranchName(d.parent_branch)) return undefined;
    if (step.child_branch && normBranchName(step.child_branch) !== normBranchName(d.child_branch)) return undefined;
    if (step.call_branch) {
      const expected = ev.action === 'delegate_open' ? d.parent_branch : d.child_branch;
      if (normBranchName(step.call_branch) !== normBranchName(expected)) return undefined;
    }
    return true;
  }
  if (step.preflight_event_id != null) return receipts.get(step.preflight_event_id);
  if (!step.repo || !localIds) return undefined;
  if (step.tool_name === 'bbx_status' || step.tool_name === 'bbx_help') return undefined;
  if (step.tool_name === 'bbx_review') {
    const sha = commitOid(step.reviewed_sha);
    if (step.ok === false || step.gate_only_refresh !== true || !identifier(step.instance_id) ||
        !localIds.instances?.has(step.instance_id) || !positiveCount(step.round) || !sha) {
      return undefined;
    }
    if (localIds.refreshReviews instanceof Map) {
      const rev = localIds.refreshReviews.get(`${step.instance_id}:${step.round}`);
      if (!rev || rev.reviewed_sha !== sha ||
          (step.call_branch && normBranchName(step.call_branch) !== rev.branch) ||
          ['verdict', 'intent_aligned', 'contract_version'].some(k =>
            step[k] != null && rev[k] != null && step[k] !== rev[k])) {
        return undefined;
      }
    }
    return true;
  }
  const ids = [[step.instance_id, localIds.instances], [step.run_id, localIds.runs],
    [step.session_id, localIds.sessions], [step.lease_id, localIds.leases]].filter(([id]) => id != null);
  const pendingOk = Array.isArray(step.pending) && step.pending.length > 0
    ? localIds.leases instanceof Set && step.pending.every(id => localIds.leases.has(id)) : null;
  if (!ids.length && pendingOk === null) return undefined;
  return (pendingOk ?? true) && ids.every(([id, known]) => known instanceof Set && known.has(id));
}

function newTranscriptIndex() {
  return { valid: true, steps: new Map(), calls: new Map(), rejected: new Map(), previous: null, bytes: 256 };
}

function indexTranscriptLine(index, conv_id, { value: row, error }) {
  const rejectStep = (step_index, info) => {
    index.steps.delete(step_index);
    if (!index.rejected.has(step_index)) index.bytes += Buffer.byteLength(JSON.stringify(info)) + 48;
    index.rejected.set(step_index, info);
  };
  if (error) index.valid = false;
  if (row?.type === 'PLANNER_RESPONSE') {
    index.previous = null;
    const step_index = count(row.step_index);
    const parsed = tools(row);
    const bbxRepos = parsed ? parsed.bbx.filter(item => Object.hasOwn(item, 'repo')).map(item => item.repo) : [];
    const hostRepos = parsed?.hostRepos ?? [];
    const hostCwds = parsed?.hostCwds ?? [];
    const hostReads = parsed?.hostReads ?? [];
    const hostRecursiveReads = parsed?.hostRecursiveReads ?? [];
    const hostWrites = parsed?.hostWrites ?? [];
    const hostShells = parsed?.hostShells ?? [];
    if (step_index == null || index.steps.has(step_index) || index.rejected.has(step_index)) {
      index.valid = false;
      if (step_index != null) {
        const prevStep = index.steps.get(step_index);
        const prevRej = index.rejected.get(step_index);
        const prevBbxRepos = prevRej?.bbxRepos ??
          (prevStep?.bbx_calls ?? (prevStep ? [prevStep] : []))
            .filter(item => Object.hasOwn(item, 'repo'))
            .map(item => item.repo);
        rejectStep(step_index, {
          duplicate: true,
          malformed: Boolean(prevRej?.malformed || !parsed),
          unverified: Boolean(prevRej?.unverified || parsed?.unverified),
          bbxRepos: [...prevBbxRepos, ...bbxRepos],
          hostRepos: [...(prevRej?.hostRepos ?? prevStep?.host_repos ?? []), ...hostRepos],
          hostCwds: [...(prevRej?.hostCwds ?? prevStep?.host_cwds ?? []), ...hostCwds],
          hostReads: [...(prevRej?.hostReads ?? prevStep?.host_reads ?? []), ...hostReads],
          hostRecursiveReads: [...(prevRej?.hostRecursiveReads ?? prevStep?.host_recursive_reads ?? []), ...hostRecursiveReads],
          hostWrites: [...(prevRej?.hostWrites ?? prevStep?.host_writes ?? []), ...hostWrites],
          hostShells: [...(prevRej?.hostShells ?? prevStep?.host_shells ?? []), ...hostShells],
        });
      }
      return;
    }
    if (!parsed || parsed.unverified) {
      rejectStep(step_index, {
        malformed: !parsed, unverified: Boolean(parsed?.unverified),
        bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells,
      });
      return;
    }
    const { items, bbx } = parsed;
    const stripInternal = ({ via_cli: _, ...rest }) => rest;
    const viaCliFlags = bbx.map(b => Boolean(b.via_cli));
    const step = { conv_id, step_index, created_at: stamp(row.created_at), model: shortText(row.model) ?? null,
      ...tokens(row.token_usage ?? row), tools: items.map(stripInternal),
      ...(hostRepos.length ? { host_repos: [...hostRepos] } : {}),
      ...(hostCwds.length ? { host_cwds: [...hostCwds] } : {}),
      ...(hostReads.length ? { host_reads: [...hostReads] } : {}),
      ...(hostRecursiveReads.length ? { host_recursive_reads: [...hostRecursiveReads] } : {}),
      ...(hostWrites.length ? { host_writes: [...hostWrites] } : {}),
      ...(hostShells.length ? { host_shells: [...hostShells] } : {}) };
    if (bbx.length === 1) Object.assign(step, stripInternal(bbx[0]));
    if (bbx.length > 1) step.bbx_calls = bbx.map(stripInternal);
    index.steps.set(step_index, step);
    index.bytes += Buffer.byteLength(JSON.stringify(step)) + 64;
    const targetCalls = step.bbx_calls ?? (bbx.length ? [step] : []);
    for (const [callIdx, item] of targetCalls.entries()) {
      const binding = {
        step, item, viaCli: Boolean(viaCliFlags[callIdx]),
        bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells,
      };
      if (item.call_id) {
        const other = index.calls.get(item.call_id);
        if (index.calls.has(item.call_id)) {
          if (other?.step.bbx_calls) {
            rejectStep(other.step.step_index, {
              malformed: true, bbxRepos: other.bbxRepos, hostRepos: other.hostRepos,
              hostCwds: other.hostCwds, hostReads: other.hostReads,
              hostRecursiveReads: other.hostRecursiveReads,
              hostWrites: other.hostWrites, hostShells: other.hostShells,
            });
          }
          if (step.bbx_calls) {
            rejectStep(step_index, { malformed: true, bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells });
          }
          index.calls.set(item.call_id, null);
        } else index.calls.set(item.call_id, binding);
      } else if (step.bbx_calls) {
        rejectStep(step_index, { malformed: true, bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells });
      }
      if (list(row.tool_calls).length === 1 && bbx.length === 1) index.previous = binding;
    }
    return;
  }
  if (row?.type === 'GENERIC') {
    const binding = row.tool_call_id != null ? index.calls.get(row.tool_call_id) : index.previous;
    if (binding?.item.tool_name && index.steps.has(binding.step.step_index)) {
      const { step, item, viaCli, bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells } = binding;
      const fields = receipt(row, item.tool_name, Boolean(viaCli));
      const branchMismatch = Boolean(fields && item.call_branch && fields.target_ref &&
        normBranchName(item.call_branch) !== normBranchName(fields.target_ref));
      if (!fields || branchMismatch || Object.keys(fields).some(k => item[k] != null && item[k] !== fields[k])) {
        rejectStep(step.step_index, { malformed: true, bbxRepos, hostRepos, hostCwds, hostReads, hostRecursiveReads, hostWrites, hostShells });
      } else {
        Object.assign(item, fields);
        index.bytes += Buffer.byteLength(JSON.stringify(fields));
      }
    }
  }
  index.previous = null;
}

async function indexTranscript(conv_id, cache) {
  const path = transcript(conv_id);
  const previous = cache?.get(path);
  cache?.delete(path);
  const cursor = previous?.cursor ?? new JsonlTailCursor();
  let index = previous?.index;
  await cursor.scan(path, line => indexTranscriptLine(index, conv_id, line), () => { index = newTranscriptIndex(); });
  cache?.set(path, { cursor, index, checkpoint: cursor.checkpoint }, index.bytes + Buffer.byteLength(path));
  return index;
}

// The caller supplies independently established ledger ownership by physical step. Never
// promote an entire conversation to the repo of the first matching receipt.
export async function ingestAgySteps(conv_id, { repo, stepRepos, stepWorkspaces = null, singleRepo = false,
  paths = new Set([repo]), receipts = new Map(), anchoredHint = false, localIds = null,
  localReadFiles = [], pathMemo = new Map(), expectedCommon = undefined,
  hasLocalPointer = false, authenticatedLock = undefined }, caches = createTraceCaches()) {
  if (!localPath(repo) || !(stepRepos instanceof Map)) throw invalid();
  const header = await headerAt(conv_id, caches);
  const auth = header?.payload;
  const locked = auth?.kind === 'locked' && auth.lock.repo === repo;
  const hasDelegateSessionAnchor = Boolean((authenticatedLock ?? locked) || hasLocalPointer || anchoredHint ||
    [...receipts.values()].includes(true));
  const anchored = anchoredHint === true || [...stepRepos.values()].includes(repo) || [...receipts.values()].includes(true);
  if (!locked && !(auth?.kind === 'coordinator' && anchored)) throw invalid();
  const indexed = await indexTranscript(conv_id, caches.transcripts);
  const boundaries = new Set(), conflicts = new Set();
  const candidateRepoPaths = new Set();
  for (const info of indexed.rejected.values()) {
    for (const p of info.bbxRepos ?? []) if (typeof p === 'string') candidateRepoPaths.add(p);
    for (const p of info.hostRepos ?? []) if (typeof p === 'string') candidateRepoPaths.add(p);
  }
  for (const rawStep of indexed.steps.values()) {
    for (const p of rawStep.host_repos ?? []) if (typeof p === 'string') candidateRepoPaths.add(p);
    if (typeof rawStep.repo === 'string') candidateRepoPaths.add(rawStep.repo);
    for (const item of rawStep.bbx_calls ?? []) if (typeof item.repo === 'string') candidateRepoPaths.add(item.repo);
    for (const item of rawStep.tools ?? []) if (typeof item.repo === 'string') candidateRepoPaths.add(item.repo);
  }
  const verifiedRepoPaths = await verifyRepoAliases(paths, candidateRepoPaths, pathMemo);
  const hasRepoPath = target => typeof target === 'string' &&
    (verifiedRepoPaths.has(target) || verifiedRepoPaths.has(systemPath(target)));
  const delegateAuth = { hasRepoPath, sessionAnchored: hasDelegateSessionAnchor };
  const runtimeRoots = roots();
  const ownBrainRoot = join(runtimeRoots.brain, conv_id);
  const agyRoot = dirname(runtimeRoots.brain);
  const homeRoot = dirname(dirname(agyRoot));
  const repoRoots = [...paths];
  const brainRoots = [ownBrainRoot];
  let trustedGuidanceRoots = null;
  let writeChecker = null, readChecker = null;
  const checkCache = new Map();
  const ownsTarget = async (target, allowReadGuidance = false) => {
    const cacheKey = `${allowReadGuidance ? 'r' : 'w'}:${target}`;
    if (checkCache.has(cacheKey)) return checkCache.get(cacheKey);
    if (allowReadGuidance) {
      if (!readChecker) {
        trustedGuidanceRoots ??= await resolveTrustedGuidanceRoots(runtimeRoots, pathMemo);
        readChecker = await compileHostPathChecker({
          repoRoots, brainRoots, otherRoots: trustedGuidanceRoots, exactFiles: localReadFiles,
          expectedCommon, primaryRepo: repo,
        }, pathMemo);
      }
    } else if (!writeChecker) {
      writeChecker = await compileHostPathChecker({
        repoRoots, brainRoots, expectedCommon, primaryRepo: repo,
      }, pathMemo);
    }
    const ok = await (allowReadGuidance ? readChecker : writeChecker)(target);
    checkCache.set(cacheKey, ok);
    return ok;
  };
  const verifyTargetPath = async (rawPath, allowReadGuidance = false) => {
    const walked = await resolvePhysicalPath(rawPath, pathMemo);
    if (!walked.ok) return { ok: false, unverified: true, conflict: false };
    const owned = await ownsTarget(rawPath, allowReadGuidance);
    if (!owned) return { ok: false, unverified: false, conflict: true };
    return { ok: true, physicalPath: walked.physicalPath, lexicalPath: walked.lexicalPath, missing: walked.missing };
  };
  const resolveShellOperand = (rawVal, baseCwd) => {
    if (typeof rawVal !== 'string' || !rawVal || /[\x00-\x1f\x7f]/.test(rawVal)) return { unverified: true };
    let val = rawVal;
    if (val.startsWith('file://')) {
      try {
        const url = new URL(val);
        if (url.hostname && url.hostname !== 'localhost') return { unverified: true };
        val = decodeURIComponent(url.pathname);
      } catch {
        return { unverified: true };
      }
    } else if (val === '~') {
      val = homeRoot;
    } else if (val.startsWith('~/')) {
      val = homeRoot + val.slice(1);
    }
    if (safePseudoDevices.has(val)) return { skip: true };
    const rawPath = joinRawPosix(baseCwd, val);
    return rawPath && localPath(resolve(rawPath)) ? { path: rawPath } : { unverified: true };
  };
  const evaluateShellCalls = async (shellCalls, defaultBaseCwd) => {
    let unverified = false, conflict = false;
    const applyCheck = checked => {
      if (checked.conflict) conflict = true;
      if (checked.unverified) unverified = true;
    };
    const advancePhysicalDir = async (rawDir, baseDir, { allowPseudoSkip = false } = {}) => {
      const r = resolveShellOperand(rawDir, baseDir);
      if (r.unverified || (r.skip && !allowPseudoSkip)) {
        unverified = true;
        return null;
      }
      if (r.skip) return baseDir;
      const checked = await verifyTargetPath(r.path, false);
      if (!checked.ok) {
        applyCheck(checked);
        return null;
      }
      return checked.physicalPath;
    };
    const resolveGitExecutionContext = async (seg, segCwd) => {
      let gitCwd = segCwd, sawC = false;
      const gitDirEntries = [], workTreeEntries = [];
      for (const envDir of seg.gitEnvDirs ?? []) {
        const list = envDir.flag === '--git-dir' ? gitDirEntries : workTreeEntries;
        list.push({ raw: envDir.path, atCwd: segCwd });
      }
      for (const gDir of seg.gitDirs ?? []) {
        if (gDir.flag === '-C') {
          sawC = true;
          if (gDir.unverified) { unverified = true; gitCwd = null; }
          else gitCwd = await advancePhysicalDir(gDir.path, gitCwd);
        } else if (gDir.flag === '--git-dir') {
          gitDirEntries.push(gDir.unverified ? null : { raw: gDir.path, atCwd: gitCwd });
        } else if (gDir.flag === '--work-tree') {
          workTreeEntries.push(gDir.unverified ? null : { raw: gDir.path, atCwd: gitCwd });
        }
      }
      if (!sawC && !(gitDirEntries.length > 0 && workTreeEntries.length > 0)) {
        if (!gitCwd) unverified = true;
        else applyCheck(await verifyTargetPath(gitCwd, false));
      }
      const verifyOverrideList = async entries => {
        let lastResolved = null;
        for (const entry of entries) {
          if (!entry) { unverified = true; lastResolved = null; continue; }
          const rFinal = resolveShellOperand(entry.raw, gitCwd);
          if (rFinal.unverified || rFinal.skip) {
            unverified = true;
            lastResolved = null;
          } else {
            const checked = await verifyTargetPath(rFinal.path, false);
            applyCheck(checked);
            lastResolved = checked.ok ? checked.physicalPath : null;
          }
          if (entry.atCwd && entry.atCwd !== gitCwd) {
            const rAt = resolveShellOperand(entry.raw, entry.atCwd);
            if (!rAt.unverified && !rAt.skip) applyCheck(await verifyTargetPath(rAt.path, false));
          }
        }
        return lastResolved;
      };
      await verifyOverrideList(gitDirEntries);
      const resolvedWorkTree = await verifyOverrideList(workTreeEntries);
      const cmdCwd = gitCwd ?? resolvedWorkTree;
      const altCwd = resolvedWorkTree && gitCwd && resolvedWorkTree !== gitCwd ? resolvedWorkTree : null;
      return { cmdCwd, altCwd };
    };
    const resolveBuildExecutionContext = async (seg, segCwd) => {
      if (!segCwd) unverified = true;
      else applyCheck(await verifyTargetPath(segCwd, false));
      let buildCwd = segCwd;
      const isMake = seg.buildTool === 'make' || seg.buildTool === 'gmake';
      const dirs = seg.buildDirs ?? [];
      if (!isMake && dirs.length > 1) unverified = true;
      for (const d of dirs) {
        if (d.unverified) {
          unverified = true;
          buildCwd = null;
          continue;
        }
        if (isMake) {
          buildCwd = await advancePhysicalDir(d.path, buildCwd);
        } else {
          const fromInitial = await advancePhysicalDir(d.path, segCwd);
          if (buildCwd && buildCwd !== segCwd) {
            await advancePhysicalDir(d.path, buildCwd);
          }
          buildCwd = fromInitial;
        }
      }
      if (!buildCwd) unverified = true;
      for (const rhs of seg.buildVarPaths ?? []) {
        for (const base of new Set([segCwd, buildCwd])) {
          const r = resolveShellOperand(rhs, base);
          if (r.unverified) unverified = true;
          else if (!r.skip) applyCheck(await verifyTargetPath(r.path, false));
        }
      }
      return {
        cmdCwd: buildCwd,
        altCwd: !isMake && segCwd && buildCwd && segCwd !== buildCwd ? segCwd : null,
      };
    };
      const verifyOpScope = async (scope, bases) => {
        for (const op of scope.readOps ?? []) {
          for (const base of bases) {
            const r = resolveShellOperand(op, base);
            if (r.unverified) unverified = true;
            else if (!r.skip) applyCheck(await verifyTargetPath(r.path, true));
          }
        }
        for (const op of scope.recursiveReadOps ?? []) {
          for (const base of bases) {
            const r = resolveShellOperand(op, base);
            if (r.unverified) unverified = true;
            else if (!r.skip) {
              const cachePrefix = r.path.startsWith(runtimeRoots.brain + '/') ? `${repo}:${conv_id}` : String(expectedCommon ?? repo);
              const scopeOutcome = await verifyRecursiveDirectoryScope(
                r.path, t => ownsTarget(t, true), t => ownsTarget(t, false), pathMemo, { cachePrefix },
              );
              if (scopeOutcome.conflict) conflict = true;
              else if (!scopeOutcome.ok) unverified = true;
            }
          }
        }
        for (const op of scope.writeOps ?? []) {
          for (const base of bases) {
            const r = resolveShellOperand(op, base);
            if (r.unverified) unverified = true;
            else if (!r.skip) applyCheck(await verifyTargetPath(r.path, false));
          }
        }
        for (const op of scope.recursiveWriteOps ?? []) {
          for (const base of bases) {
            const r = resolveShellOperand(op, base);
            if (r.unverified) unverified = true;
            else if (!r.skip) {
              const scopeOutcome = await verifyRecursiveDirectoryScope(
                r.path, t => ownsTarget(t, false), t => ownsTarget(t, false), pathMemo,
              );
              if (scopeOutcome.conflict) conflict = true;
              else if (!scopeOutcome.ok) unverified = true;
            }
          }
        }
        for (const gDirRaw of scope.globDirs ?? []) {
          for (const base of bases) {
            const r = resolveShellOperand(gDirRaw, base);
            if (r.unverified) unverified = true;
            else if (!r.skip) {
              const checked = await verifyTargetPath(r.path, true);
              applyCheck(checked);
              if (checked.ok && await directoryHasEscapingSymlink(checked.physicalPath, t => ownsTarget(t, true), pathMemo)) {
                conflict = true;
              }
            }
          }
        }
        for (const gDirRaw of scope.writeGlobDirs ?? []) {
          for (const base of bases) {
            const r = resolveShellOperand(gDirRaw, base);
            if (r.unverified) unverified = true;
            else if (!r.skip) {
              const checked = await verifyTargetPath(r.path, false);
              applyCheck(checked);
              if (checked.ok && await directoryHasEscapingSymlink(checked.physicalPath, t => ownsTarget(t, false), pathMemo)) {
                conflict = true;
              }
            }
          }
        }
      };
      const dedupCwds = list => {
        const uniq = [...new Set(list)];
        if (uniq.length > 32) {
          unverified = true;
          return [...uniq.slice(0, 32), null];
        }
        return uniq.length ? uniq : [null];
      };
    for (const call of shellCalls) {
      if (call.unverified || call.explicitCwdUnverified) unverified = true;
      const initialCwd = call.explicitCwd ?? defaultBaseCwd ?? null;
      if (call.explicitCwd) {
        applyCheck(await verifyTargetPath(call.explicitCwd, false));
      } else if (initialCwd) {
        applyCheck(await verifyTargetPath(initialCwd, false));
      }
      let entryCwds = [initialCwd];
      let pendingTrueCwds = [];
      let pendingFalseCwds = [];
      const cwdStack = [];
      for (const seg of call.segments ?? []) {
        for (let p = 0; p < (seg.openParens ?? 0); p++) {
          cwdStack.push({
            entryCwds: [...entryCwds],
            pendingTrueCwds: [...pendingTrueCwds],
            pendingFalseCwds: [...pendingFalseCwds],
          });
          pendingTrueCwds = [];
          pendingFalseCwds = [];
        }
        let segTrueCwds = [];
        let segFalseCwds = [];
        for (const shellCwd of entryCwds) {
          if (!shellCwd) unverified = true;
          if (seg.shellOps && shellOpScopeHasEntries(seg.shellOps)) {
            await verifyOpScope(seg.shellOps, [shellCwd]);
          }
          let segCwd = shellCwd;
          for (const wStep of seg.wrapperSteps ?? []) {
            if (wStep.kind === 'chdir') {
              if (wStep.unverified) { unverified = true; segCwd = null; }
              else segCwd = await advancePhysicalDir(wStep.path, segCwd);
            } else if (wStep.kind === 'ops') {
              await verifyOpScope(wStep.ops, [segCwd]);
            }
          }
          if (seg.cdUnknown) {
            unverified = true;
            segTrueCwds.push(null);
            segFalseCwds.push(shellCwd, null);
          } else if (seg.isCd) {
            let nextCwd = null;
            if (seg.cdPhysical) {
              const r = resolveShellOperand(seg.cdTarget, segCwd);
              if (r.unverified || r.skip) {
                unverified = true;
              } else {
                const checked = await verifyTargetPath(r.path, false);
                applyCheck(checked);
                if (checked.ok) nextCwd = checked.physicalPath;
              }
            } else {
              const r = resolveShellOperand(seg.cdTarget, segCwd);
              if (r.unverified || r.skip) {
                unverified = true;
              } else {
                const phys = await verifyTargetPath(r.path, false);
                applyCheck(phys);
                nextCwd = phys.ok ? r.path : null;
                if (segCwd && /(?:^|\/)\.\.(?:\/|$)/.test(seg.cdTarget)) {
                  const logicalFolded = resolve(segCwd, seg.cdTarget);
                  const logCheck = await verifyTargetPath(logicalFolded, false);
                  applyCheck(logCheck);
                  if (!logCheck.ok) {
                    nextCwd = null;
                  } else if (phys.ok && logCheck.physicalPath !== phys.physicalPath) {
                    unverified = true;
                    nextCwd = null;
                  } else {
                    nextCwd = logCheck.physicalPath;
                  }
                }
              }
            }
            if (seg.wrapperSteps?.length) {
              segTrueCwds.push(shellCwd);
              segFalseCwds.push(shellCwd);
            } else {
              segTrueCwds.push(nextCwd);
              if (seg.pipeStageIn) segTrueCwds.push(shellCwd);
              segFalseCwds.push(shellCwd);
            }
          } else {
            let cmdCwd = segCwd, altCwd = null;
            if (seg.isGit) {
              ({ cmdCwd, altCwd } = await resolveGitExecutionContext(seg, segCwd));
            } else if (seg.isBuild) {
              ({ cmdCwd, altCwd } = await resolveBuildExecutionContext(seg, segCwd));
            } else if (seg.needsCwd) {
              if (!cmdCwd) unverified = true;
              else applyCheck(await verifyTargetPath(cmdCwd, false));
            }
            await verifyOpScope(seg, altCwd ? [cmdCwd, altCwd] : [cmdCwd]);
            segTrueCwds.push(shellCwd);
            segFalseCwds.push(shellCwd);
          }
        }
        if (seg.separator === '|') {
          if (seg.closeParens) unverified = true;
          continue;
        }
        for (let p = 0; p < (seg.closeParens ?? 0); p++) {
          if (!cwdStack.length) {
            unverified = true;
            segTrueCwds = [null];
            segFalseCwds = [null];
            pendingTrueCwds = [];
            pendingFalseCwds = [];
          } else {
            const outer = cwdStack.pop();
            segTrueCwds = [...outer.entryCwds];
            segFalseCwds = [...outer.entryCwds];
            pendingTrueCwds = outer.pendingTrueCwds;
            pendingFalseCwds = outer.pendingFalseCwds;
          }
        }
        if (seg.separator === '&&') {
          entryCwds = dedupCwds([...pendingTrueCwds, ...segTrueCwds]);
          pendingFalseCwds = dedupCwds([...pendingFalseCwds, ...segFalseCwds]);
          pendingTrueCwds = [];
        } else if (seg.separator === '||') {
          entryCwds = dedupCwds([...pendingFalseCwds, ...segFalseCwds]);
          pendingTrueCwds = dedupCwds([...pendingTrueCwds, ...segTrueCwds]);
          pendingFalseCwds = [];
        } else {
          entryCwds = dedupCwds([...pendingTrueCwds, ...pendingFalseCwds, ...segTrueCwds, ...segFalseCwds]);
          pendingTrueCwds = [];
          pendingFalseCwds = [];
        }
      }
      if (cwdStack.length) unverified = true;
    }
    return { unverified, conflict };
  };
  const evaluateHostEvidence = async (stepIndex, {
    hostRepos = [], hostCwds = [], hostReads = [], hostRecursiveReads = [], hostWrites = [], hostShells = [],
  }) => {
    let conflict = false, unverified = false;
    if (hostRepos.some(target => !hasRepoPath(target))) conflict = true;
    for (const target of [...hostCwds, ...hostWrites]) {
      const checked = await verifyTargetPath(target, false);
      if (checked.conflict) conflict = true;
      if (checked.unverified) unverified = true;
    }
    for (const target of hostReads) {
      const checked = await verifyTargetPath(target, true);
      if (checked.conflict) conflict = true;
      if (checked.unverified) unverified = true;
    }
    for (const target of hostRecursiveReads) {
      const cachePrefix = target.startsWith(runtimeRoots.brain + '/') ? `${repo}:${conv_id}` : String(expectedCommon ?? repo);
      const scopeOutcome = await verifyRecursiveDirectoryScope(
        target, t => ownsTarget(t, true), t => ownsTarget(t, false), pathMemo, { cachePrefix },
      );
      if (scopeOutcome.conflict) conflict = true;
      else if (!scopeOutcome.ok) unverified = true;
    }
    if (hostShells.length) {
      const stepWs = stepWorkspaces?.get(stepIndex);
      const rawStepOwner = stepRepos.get(stepIndex);
      const baseCwd = (typeof stepWs === 'string' && stepWs.startsWith('/') ? stepWs : null) ??
        (typeof rawStepOwner === 'string' && rawStepOwner.startsWith('/') ? rawStepOwner : null) ??
        (locked ? repo : null);
      const shellOutcome = await evaluateShellCalls(hostShells, baseCwd);
      if (shellOutcome.conflict) conflict = true;
      if (shellOutcome.unverified) unverified = true;
    }
    return { conflict, unverified };
  };
  let complete = indexed.valid;
  function reject(index, conflict = false) {
    complete = false;
    boundaries.add(index);
    if (conflict) conflicts.add(index);
  }
  for (const [step_index, info] of indexed.rejected) {
    const hostCheck = await evaluateHostEvidence(step_index, info);
    const foreignCall = info.bbxRepos.some(target => !hasRepoPath(target)) || hostCheck.conflict;
    reject(step_index, foreignCall);
  }
  const facts = [];
  for (const rawStep of indexed.steps.values()) {
    const stepHostEvidence = {
      hostRepos: rawStep.host_repos ?? [],
      hostCwds: rawStep.host_cwds ?? [],
      hostReads: rawStep.host_reads ?? [],
      hostRecursiveReads: rawStep.host_recursive_reads ?? [],
      hostWrites: rawStep.host_writes ?? [],
      hostShells: rawStep.host_shells ?? [],
    };
    const step = { ...rawStep, tools: rawStep.tools.map(item => ({ ...item })),
      ...(rawStep.bbx_calls ? { bbx_calls: rawStep.bbx_calls.map(item => ({ ...item })) } : {}),
      ...(rawStep.pending ? { pending: [...rawStep.pending] } : {}) };
    delete step.host_repos;
    delete step.host_cwds;
    delete step.host_reads;
    delete step.host_recursive_reads;
    delete step.host_writes;
    delete step.host_shells;
    const owner = stepRepos.get(step.step_index) ?? (locked ? repo : null);
    if (owner !== repo) complete = false;
    const hostCheck = await evaluateHostEvidence(step.step_index, stepHostEvidence);
    if (hostCheck.conflict || hostCheck.unverified) {
      reject(step.step_index, hostCheck.conflict);
      continue;
    }
    const bbxCalls = step.bbx_calls ?? (step.tool_name ? [step] : []);
    if (bbxCalls.some(item => Object.hasOwn(item, 'repo') && !hasRepoPath(item.repo))) {
      reject(step.step_index, true);
      continue;
    }
    if (step.bbx_calls) {
      const group = step.bbx_calls;
      const targetOf = call => {
        if (call.delegation_id && localIds?.delegations?.get(call.delegation_id)) {
          return localIds.delegations.get(call.delegation_id).trace_id;
        }
        if (call.instance_id) return localIds?.traceByInstance?.get(call.instance_id) ?? `inst:${call.instance_id}`;
        if (call.run_id && localIds?.traceByRun?.has(call.run_id)) return localIds.traceByRun.get(call.run_id);
        if (call.lease_id && localIds?.traceByLease?.has(call.lease_id)) return localIds.traceByLease.get(call.lease_id);
        if (call.pending?.length && localIds?.traceByLease) {
          const trees = new Set(call.pending.map(id => localIds.traceByLease.get(id)));
          if (trees.size === 1 && !trees.has(undefined)) return [...trees][0];
        }
        return null;
      };
      const verifiedLocalTreeOf = call => {
        if (!localIds) return null;
        const trees = [];
        if (call.delegation_id != null) {
          const d = localIds.delegations?.get(call.delegation_id);
          if (!d?.trace_id) return null;
          trees.push(d.trace_id);
        }
        if (call.instance_id != null) {
          if (!localIds.instances?.has(call.instance_id)) return null;
          const tid = localIds.traceByInstance?.get(call.instance_id);
          if (!tid) return null;
          trees.push(tid);
        }
        if (call.run_id != null) {
          if (!localIds.runs?.has(call.run_id)) return null;
          const tid = localIds.traceByRun?.get(call.run_id);
          if (!tid) return null;
          trees.push(tid);
        }
        if (call.lease_id != null) {
          if (!localIds.leases?.has(call.lease_id)) return null;
          const tid = localIds.traceByLease?.get(call.lease_id);
          if (!tid) return null;
          trees.push(tid);
        }
        if (Array.isArray(call.pending) && call.pending.length > 0) {
          if (!(localIds.leases instanceof Set) || !call.pending.every(id => localIds.leases.has(id))) return null;
          const pTrees = new Set(call.pending.map(id => localIds.traceByLease?.get(id)));
          if (pTrees.size !== 1 || pTrees.has(undefined)) return null;
          trees.push([...pTrees][0]);
        }
        const unique = new Set(trees);
        return unique.size === 1 ? [...unique][0] : null;
      };
      const matches = group.map(call => receiptMatch(call, receipts, localIds, delegateAuth));
      const foreignReceipt = matches.includes(false);
      const explicitTargets = new Set(group.map(targetOf).filter(Boolean));
      const allVerifiedLocalTrees = !locked && group.every(call => Boolean(verifiedLocalTreeOf(call)));
      const hasCarrier = group.every(call => Boolean(call.instance_id || call.run_id || call.lease_id ||
        call.delegation_id || call.pending?.length || call.preflight_event_id));
      const sameRepo = group.every((call, i) => (!Object.hasOwn(call, 'repo') || hasRepoPath(call.repo)) && matches[i] === true);
      const ids = group.map(call => call.preflight_event_id).filter(Boolean);
      if (!hasCarrier || !sameRepo || (explicitTargets.size > 1 && !allVerifiedLocalTrees) || new Set(ids).size !== ids.length) {
        reject(step.step_index, foreignReceipt);
        continue;
      }
      facts.push(fact('agy_step_meta', conv_id + ':' + step.step_index, step, step.created_at, repo));
      continue;
    }
    const match = receiptMatch(step, receipts, localIds, delegateAuth);
    // Stop meters the workspace even when the tool queried another repository.
    // A missing target needs an independently matched receipt for this exact call.
    const implicit = step.tools.some(item => item.server_name === 'bbx' && !item.repo);
    if (match === false || (implicit && !(step.tool_name && match === true))) complete = false;
    if (match === false) reject(step.step_index, true);
    if (match === false || (owner !== repo && match !== true)) continue;
    facts.push(fact('agy_step_meta', conv_id + ':' + step.step_index, step, step.created_at, repo));
  }
  const totalSteps = indexed.steps.size + [...indexed.rejected.values()].filter(info => !info.duplicate).length;
  const single_repo = singleRepo === true && complete && totalSteps > 0 &&
    [...stepRepos.values()].every(owner => owner === repo);
  const boundary_steps = [...boundaries].sort((a, b) => a - b);
  const conflict_steps = [...conflicts].sort((a, b) => a - b);
  return [fact('agy_header', conv_id, { ...auth, single_repo,
    ...(boundary_steps.length ? { boundary_steps } : {}),
    ...(conflict_steps.length ? { conflict_steps } : {}) }, header.ts, repo), ...facts];
}

export async function sliceAgyTrajectory(conv_id, authGrant, caches = createTraceCaches()) {
  if (!agyDetailId(conv_id) || !(authGrant?.allowedSteps instanceof Set) || typeof authGrant.full !== 'boolean') throw invalid();
  const header = await headerAt(conv_id, caches);
  if (!['locked', 'coordinator'].includes(header?.payload.kind)) throw invalid();
  const { add, finish } = detailBuffer();
  const seen = new Set();
  const cursor = new JsonlTailCursor();
  const stats = await cursor.scan(transcript(conv_id), ({ value: row }) => {
    if (!object(row) || !identifier(row.type)) return;
    const ts = stamp(row.created_at), step_index = count(row.step_index) ?? null;
    if (authGrant.boundarySteps?.has(step_index)) return;
    if (!authGrant.full || authGrant.boundarySteps?.size) {
      if (row.type !== 'PLANNER_RESPONSE' || step_index == null || !authGrant.allowedSteps.has(step_index)) return;
      if (seen.has(step_index)) throw invalid();
      seen.add(step_index);
      const bbx = tools(row)?.bbx;
      if (bbx?.length) for (const call of bbx) add({ kind: row.type, ts, step_index, summary: call.tool_name });
      return;
    }
    const lockRow = isLock(row);
    const summary = lockRow ? '队长会话绑定' : goalSummary(row.content);
    if (summary == null) return;
    const step = { kind: row.type, ts, step_index, summary };
    const wasClipped = !lockRow && typeof row.content === 'string' && summary !== row.content;
    const rawBytes = wasClipped ? Buffer.byteLength(JSON.stringify({ ...step, summary: row.content })) + 1 : 0;
    add(step, { rawBytes, wasClipped });
  });
  return { kind: 'agy', session_id: conv_id, ...finish(), oversized_line: stats.oversized_line, invalid_json: stats.invalid_json };
}
