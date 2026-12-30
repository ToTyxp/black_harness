import { dirname, join, relative, resolve } from 'node:path';
import { AGY_HEADER_CACHE_MAX_BYTES, DETAIL_TEXT_BUDGET_BYTES as limit,
  MAX_JSONL_LINE_BYTES, ROLLOUT_INDEX_MAX_BYTES } from './config.mjs';
import { authenticate, isLock, parseSubagentLock, transcriptLines } from './lock.mjs';
import { CanonicalFact, QueryError, count, detailId, goalSummary, identifier, localPath,
  positiveCount, shortText, timestamp } from './projection.mjs';
import { ByteBudgetLru, JsonlTailCursor, compileHostPathChecker, decode, hash, inspect, names, pathKey, read, roots,
  systemPath, withFile } from './vault.mjs';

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
    usage: Object.create(null), pendingUsage: {}, startedMs: null,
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
  if (path !== systemPath(resolve(cache, suffix)) && !(detailId(id) &&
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
  if (!detailId(conv_id)) throw invalid();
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

function extractExplicitCwd(args) {
  const raw = operand(args, ['Cwd', 'cwd', 'WorkingDirectory', 'working_directory'], undefined);
  if (raw === null) return { malformed: true };
  if (raw === undefined) return {};
  const path = unquote(raw);
  if (typeof path !== 'string') return { malformed: true };
  if (!path.trim()) return {};
  if (!localPath(path) || resolve(path) !== path) return { unverified: true };
  return { cwd: path };
}

function hostFileEvidence(toolLower, args) {
  const cwdInfo = extractExplicitCwd(args);
  if (cwdInfo.malformed) return null;
  const cwds = cwdInfo.cwd ? [cwdInfo.cwd] : [];
  const readTargets = [], writeTargets = [];
  let unverified = Boolean(cwdInfo.unverified);
  const bucket = hostFileReads.has(toolLower) ? readTargets : writeTargets;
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
        const resolved = resolve(p);
        if (localPath(resolved)) bucket.push(resolved);
        if (!localPath(p) || resolved !== p) unverified = true;
      } else if (cwdInfo.cwd) {
        const resolved = resolve(cwdInfo.cwd, p);
        if (localPath(resolved)) bucket.push(resolved);
        else unverified = true;
      } else {
        unverified = true;
      }
    }
  }
  if (!sawPathField && !cwds.length) unverified = true;
  return { cwds, readTargets, writeTargets, unverified };
}

function decodeSimpleShellPath(rawToken) {
  if (!rawToken || /[$`*?~]/.test(rawToken)) return { unverified: true };
  if ((rawToken.startsWith('"') && rawToken.endsWith('"')) ||
      (rawToken.startsWith("'") && rawToken.endsWith("'"))) {
    if (rawToken.startsWith('"') && /[$`\\!]/.test(rawToken.slice(1, -1))) return { unverified: true };
    return { path: rawToken.slice(1, -1) };
  }
  if (/['"\\]/.test(rawToken)) return { unverified: true };
  return { path: rawToken };
}

function inspectShellSegments(line) {
  const cwds = [];
  let hasBbx = false, cwdUnverified = false;
  const segments = line.split(/\r?\n|&&|\|\||[;|]/);
  for (const rawSeg of segments) {
    const seg = rawSeg.replace(/^[\s(]+/, '').trim();
    if (!seg) continue;
    const tokens = seg.match(/(?:'[^']*'|"(?:\\[\s\S]|[^"\\])*"|\\[\s\S]|[^\s()<>'"])+/g) ?? [];
    if (!tokens.length) continue;
    let k = 0;
    while (k < tokens.length) {
      const clean = tokens[k].replace(/\\\n|['"\\]/g, '');
      const eq = clean.indexOf('=');
      if (eq <= 0 || !/^[A-Za-z_][A-Za-z0-9_]*$/.test(clean.slice(0, eq))) break;
      if (clean.slice(0, eq).toUpperCase() === 'BBX_RUNTIME_BIN') hasBbx = true;
      k++;
    }
    while (k < tokens.length) {
      const clean = tokens[k].replace(/\\\n|['"\\]/g, '').split('/').at(-1).toLowerCase();
      if (!shellWrappers.has(clean)) break;
      const isEnv = clean === 'env';
      k++;
      while (k < tokens.length) {
        const opt = tokens[k].replace(/\\\n|['"\\]/g, '');
        if (opt === '--') { k++; break; }
        if (opt.startsWith('-')) { k++; continue; }
        if (isEnv && /^[A-Za-z_][A-Za-z0-9_]*=/.test(opt)) {
          if (opt.toUpperCase().startsWith('BBX_RUNTIME_BIN=')) hasBbx = true;
          k++;
          continue;
        }
        break;
      }
    }
    const rawExec = tokens[k];
    if (!rawExec) continue;
    if (/[$`]/.test(rawExec)) {
      hasBbx = true;
      continue;
    }
    const cleanExec = rawExec.replace(/\\\n|['"\\]/g, '');
    const execBase = cleanExec.split('/').at(-1).toLowerCase();
    if (execBase === 'git') {
      for (let m = k + 1; m < tokens.length; m++) {
        const tok = tokens[m], cleanTok = tok.replace(/\\\n|['"\\]/g, '');
        if (cleanTok === '--') break;
        if (cleanTok === '-C') {
          const nextTok = tokens[++m];
          const decoded = decodeSimpleShellPath(nextTok);
          if (decoded.unverified) cwdUnverified = true;
          else if (localPath(decoded.path) && resolve(decoded.path) === decoded.path) cwds.push(decoded.path);
          else if (decoded.path.startsWith('/') || decoded.path.startsWith('~') || decoded.path.includes('..')) {
            cwdUnverified = true;
          }
          continue;
        }
        if (cleanTok.startsWith('-C') && cleanTok.length > 2) {
          const decoded = decodeSimpleShellPath(tok.replace(/^-C/, ''));
          if (decoded.unverified) cwdUnverified = true;
          else if (localPath(decoded.path) && resolve(decoded.path) === decoded.path) cwds.push(decoded.path);
          else if (decoded.path.startsWith('/') || decoded.path.startsWith('~') || decoded.path.includes('..')) {
            cwdUnverified = true;
          }
          continue;
        }
        if (!cleanTok.startsWith('-')) break;
      }
      continue;
    }
    if (execBase === 'cd') {
      const targetTok = tokens[k + 1];
      if (targetTok && targetTok !== '-') {
        const decoded = decodeSimpleShellPath(targetTok);
        if (decoded.unverified) {
          if (targetTok.startsWith('~') || targetTok.includes('/')) cwdUnverified = true;
        } else if (localPath(decoded.path) && resolve(decoded.path) === decoded.path) {
          cwds.push(decoded.path);
        } else if (decoded.path.startsWith('/') || decoded.path.startsWith('~')) {
          cwdUnverified = true;
        }
      }
      continue;
    }
    if (['sh', 'bash', 'zsh'].includes(execBase)) {
      const hasDashC = tokens.slice(k + 1).some(t => /^-[A-Za-z]*c$/.test(t.replace(/\\\n|['"\\]/g, '')));
      if (hasDashC && (rawBbx(seg) || rawBbx(seg.replace(/\\\n|['"\\]/g, '')))) hasBbx = true;
      continue;
    }
    if (isPythonBin(cleanExec)) {
      let m = k + 1;
      while (m < tokens.length && /^-[BEISs]+$/.test(tokens[m].replace(/\\\n|['"\\]/g, ''))) m++;
      if (tokens[m]?.replace(/\\\n|['"\\]/g, '') === '--') m++;
      const scriptRaw = tokens[m] ?? '';
      const scriptClean = scriptRaw.replace(/\\\n|['"\\]/g, '');
      if (scriptClean === '-m') {
        const modClean = (tokens[m + 1] ?? '').replace(/\\\n|['"\\]/g, '');
        if (/bbx/i.test(modClean)) hasBbx = true;
      } else if (/[$`]/.test(scriptRaw) ||
          /(?:^|\/)(?:bbx|bbx\.py|bbx_cli\.py)$/i.test(scriptClean) ||
          /assembly\/bbx_cli|bbx[-_]runtime\/(?:bin|assembly)\//i.test(scriptClean)) {
        hasBbx = true;
      }
      continue;
    }
    if (['bbx', 'bbx.py', 'bbx_cli.py'].includes(execBase) ||
        /(?:^|\/)bbx[-_]runtime\/bin\//i.test(cleanExec)) {
      hasBbx = true;
    }
  }
  return { hasBbx, cwds, cwdUnverified };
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

// Only a single literal argv can establish a CLI target. Ordinary host commands
// without a BBX token stay neutral; unparseable BBX shell lines withhold body auth.
function cliTool(args) {
  const cwdInfo = extractExplicitCwd(args);
  if (cwdInfo.malformed) return null;
  const cwds = cwdInfo.cwd ? [cwdInfo.cwd] : [];
  let cwdUnverified = Boolean(cwdInfo.unverified);
  const attachCwds = obj => (cwds.length ? { ...obj, cwds } : obj);
  const line = unquote(operand(args, ['CommandLine', 'commandLine', 'command_line', 'command']));
  if (typeof line !== 'string' || !line.trim() || /[\x00-\x08\x0b-\x1f\x7f]/.test(line)) return null;
  const shellInfo = inspectShellSegments(line);
  if (shellInfo.cwds.length) cwds.push(...shellInfo.cwds);
  if (shellInfo.cwdUnverified) cwdUnverified = true;
  if (!shellInfo.hasBbx) {
    if (Object.hasOwn(args, 'repo')) return null;
    return cwdUnverified ? attachCwds({ unverified: true }) : attachCwds({});
  }
  if (Object.hasOwn(args, 'repo') || /[\n\\$`]/.test(line)) return attachCwds({ unverified: true });
  const source = line.trim(), rawArgv = [];
  const word = /[ \t]*(?:"([^"]*)"|'([^']*)'|([^ \t"']+))(?=[ \t]|$)/y;
  while (word.lastIndex < source.length) {
    const match = word.exec(source);
    if (!match) return attachCwds({ unverified: true });
    if (match[1] !== undefined && match[1].includes('!')) return attachCwds({ unverified: true });
    if (match[3] !== undefined && /[;&|<>(){}*?!~#\[\]]/.test(match[3])) return attachCwds({ unverified: true });
    rawArgv.push(match[1] ?? match[2] ?? match[3]);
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
  if (!validEntry || !/^[a-z][a-z0-9_-]*$/.test(verb ?? '')) return attachCwds({ unverified: true });
  if (verb === 'status') {
    const pos = [];
    for (let i = 2; i < argv.length; i++) {
      const arg = argv[i];
      if (['--pool', '--probe', '--stats'].includes(arg)) continue;
      if (arg.startsWith('-')) return attachCwds({ unverified: true });
      pos.push(arg);
    }
    const [repo, runId, sliceId, ...extra] = pos;
    if (!repo || !localPath(repo) || resolve(repo) !== repo) return attachCwds({ unverified: true });
    if (extra.length || (runId !== undefined && !identifier(runId)) ||
        (sliceId !== undefined && !identifier(sliceId))) {
      return attachCwds({ unverified: true, repo });
    }
    if (cwdUnverified) return attachCwds({ unverified: true, repo });
    return attachCwds({ tool: 'bbx_status', params: { repo } });
  }
  let next = 2;
  if (argv[next] === '--repo') next++;
  const repo = argv[next++]?.replace(/^--repo=/, '');
  if (!localPath(repo) || resolve(repo) !== repo) return attachCwds({ unverified: true });
  const params = { repo };
  while (next < argv.length) {
    const option = argv[next++];
    if (/^--repo(?:=|$)/.test(option)) return attachCwds({ unverified: true });
    if (!/^--[a-z][a-z0-9_-]*(?:=.*)?$/.test(option)) return attachCwds({ unverified: true, repo });
    const equal = option.indexOf('=');
    const value = equal >= 0 ? option.slice(equal + 1)
      : next < argv.length && !argv[next].startsWith('-') ? argv[next++] : null;
    if (option.split('=', 1)[0] === '--plan') {
      if (Object.hasOwn(params, 'plan') || !localPath(value) || resolve(value) !== value) {
        return attachCwds({ unverified: true, repo });
      }
      params.plan = value;
    }
  }
  if (cwdUnverified) return attachCwds({ unverified: true, repo });
  return attachCwds({ tool: 'bbx_' + verb.replaceAll('-', '_'), params });
}

// CLI and MCP calls share target validation. A null result invalidates the
// whole step, including any otherwise local sibling call.
function tools(row) {
  if (row.tool_calls != null && !Array.isArray(row.tool_calls)) return null;
  const items = [], bbx = [], hostRepos = [], hostCwds = [], hostReads = [], hostWrites = [];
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
      bbx.push(item);
    }
    items.push(item);
  }
  return unverified
    ? { unverified: true, items, bbx, hostRepos, hostCwds, hostReads, hostWrites }
    : { items, bbx, hostRepos, hostCwds, hostReads, hostWrites };
}

function receipt(row, tool) {
  const contentData = Array.isArray(row.truncated_fields) && row.truncated_fields.includes('content')
    ? null : argumentObject(row.content);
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
      if (data?.verdict != null) {
        if (!['PASS', 'ISSUES_FOUND'].includes(data.verdict) || data.ok === false) return null;
        result.verdict = data.verdict;
      }
      if (data?.intent_aligned != null) {
        if (typeof data.intent_aligned !== 'boolean' || data.ok === false) return null;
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
      const isOid = value => typeof value === 'string' && /^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(value);
      if (!isOid(data.reviewed_sha)) return null;
      result.reviewed_sha = data.reviewed_sha;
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

// A conversation pointer permits inspection only. A deduplicated receipt needs
// an explicit local target and independently established local identities.
function receiptMatch(step, receipts, localIds) {
  if (step.preflight_event_id != null) return receipts.get(step.preflight_event_id);
  if (!step.repo || !localIds) return undefined;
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
    if (step_index == null || index.steps.has(step_index) || index.rejected.has(step_index)) {
      index.valid = false;
      if (step_index != null) rejectStep(step_index, { duplicate: true, bbxRepos: [] });
      return;
    }
    const parsed = tools(row);
    const bbxRepos = parsed ? parsed.bbx.filter(item => Object.hasOwn(item, 'repo')).map(item => item.repo) : [];
    const hostRepos = parsed?.hostRepos ?? [];
    const hostCwds = parsed?.hostCwds ?? [];
    const hostReads = parsed?.hostReads ?? [];
    const hostWrites = parsed?.hostWrites ?? [];
    if (!parsed || parsed.unverified) {
      rejectStep(step_index, {
        malformed: !parsed, unverified: Boolean(parsed?.unverified), bbxRepos, hostRepos, hostCwds, hostReads, hostWrites,
      });
      return;
    }
    const { items, bbx } = parsed;
    const step = { conv_id, step_index, created_at: stamp(row.created_at), model: shortText(row.model) ?? null,
      ...tokens(row.token_usage ?? row), tools: items.map(item => ({ ...item })),
      ...(hostRepos.length ? { host_repos: [...hostRepos] } : {}),
      ...(hostCwds.length ? { host_cwds: [...hostCwds] } : {}),
      ...(hostReads.length ? { host_reads: [...hostReads] } : {}),
      ...(hostWrites.length ? { host_writes: [...hostWrites] } : {}) };
    if (bbx.length === 1) Object.assign(step, bbx[0]);
    if (bbx.length > 1) step.bbx_calls = bbx.map(item => ({ ...item }));
    index.steps.set(step_index, step);
    index.bytes += Buffer.byteLength(JSON.stringify(step)) + 64;
    for (const item of step.bbx_calls ?? (bbx.length ? [step] : [])) {
      const binding = { step, item, bbxRepos, hostRepos, hostCwds, hostReads, hostWrites };
      if (item.call_id) {
        const other = index.calls.get(item.call_id);
        if (index.calls.has(item.call_id)) {
          if (other?.step.bbx_calls) {
            rejectStep(other.step.step_index, {
              malformed: true, bbxRepos: other.bbxRepos, hostRepos: other.hostRepos,
              hostCwds: other.hostCwds, hostReads: other.hostReads, hostWrites: other.hostWrites,
            });
          }
          if (step.bbx_calls) {
            rejectStep(step_index, { malformed: true, bbxRepos, hostRepos, hostCwds, hostReads, hostWrites });
          }
          index.calls.set(item.call_id, null);
        } else index.calls.set(item.call_id, binding);
      } else if (step.bbx_calls) {
        rejectStep(step_index, { malformed: true, bbxRepos, hostRepos, hostCwds, hostReads, hostWrites });
      }
      if (list(row.tool_calls).length === 1 && bbx.length === 1) index.previous = binding;
    }
    return;
  }
  if (row?.type === 'GENERIC') {
    const binding = row.tool_call_id != null ? index.calls.get(row.tool_call_id) : index.previous;
    if (binding?.item.tool_name && index.steps.has(binding.step.step_index)) {
      const { step, item, bbxRepos, hostRepos, hostCwds, hostReads, hostWrites } = binding;
      const fields = receipt(row, item.tool_name);
      if (!fields || Object.keys(fields).some(k => item[k] != null && item[k] !== fields[k])) {
        rejectStep(step.step_index, { malformed: true, bbxRepos, hostRepos, hostCwds, hostReads, hostWrites });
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
export async function ingestAgySteps(conv_id, { repo, stepRepos, singleRepo = false,
  paths = new Set([repo]), receipts = new Map(), anchoredHint = false, localIds = null,
  localReadFiles = [], pathMemo = new Map() }, caches = createTraceCaches()) {
  if (!localPath(repo) || !(stepRepos instanceof Map)) throw invalid();
  const header = await headerAt(conv_id, caches);
  const auth = header?.payload;
  const locked = auth?.kind === 'locked' && auth.lock.repo === repo;
  const anchored = anchoredHint === true || [...stepRepos.values()].includes(repo) || [...receipts.values()].includes(true);
  if (!locked && !(auth?.kind === 'coordinator' && anchored)) throw invalid();
  const indexed = await indexTranscript(conv_id, caches.transcripts);
  const boundaries = new Set(), conflicts = new Set();
  const norm = p => process.platform === 'darwin' ? pathKey(p) : p;
  const normPaths = [...paths].map(norm);
  const normRepoSet = new Set(normPaths);
  const hasRepoPath = target => paths.has(target) || normRepoSet.has(norm(target));
  const runtimeRoots = roots();
  const ownBrainRoot = join(runtimeRoots.brain, conv_id);
  const agyRoot = dirname(runtimeRoots.brain);
  const homeRoot = dirname(dirname(agyRoot));
  const writeAllowedRoots = [...paths, ownBrainRoot];
  const readAllowedRoots = [
    ...writeAllowedRoots,
    join(homeRoot, '.gemini/config'),
    join(agyRoot, 'builtin'),
    join(agyRoot, 'mcp'),
    join(homeRoot, '.agents/skills'),
  ];
  let writeChecker = null, readChecker = null;
  const checkCache = new Map();
  const ownsTarget = async (target, allowReadGuidance = false) => {
    const cacheKey = `${allowReadGuidance ? 'r' : 'w'}:${target}`;
    if (checkCache.has(cacheKey)) return checkCache.get(cacheKey);
    if (allowReadGuidance) {
      readChecker ??= await compileHostPathChecker({ roots: readAllowedRoots, exactFiles: localReadFiles }, pathMemo);
    } else {
      writeChecker ??= await compileHostPathChecker({ roots: writeAllowedRoots }, pathMemo);
    }
    const ok = await (allowReadGuidance ? readChecker : writeChecker)(target);
    checkCache.set(cacheKey, ok);
    return ok;
  };
  const hasForeignHostEvidence = async ({ hostRepos = [], hostCwds = [], hostReads = [], hostWrites = [] }) => {
    if (hostRepos.some(target => !hasRepoPath(target))) return true;
    for (const target of [...hostCwds, ...hostWrites]) {
      if (!(await ownsTarget(target, false))) return true;
    }
    for (const target of hostReads) {
      if (!(await ownsTarget(target, true))) return true;
    }
    return false;
  };
  let complete = indexed.valid;
  function reject(index, conflict = false) {
    complete = false;
    boundaries.add(index);
    if (conflict) conflicts.add(index);
  }
  for (const [step_index, info] of indexed.rejected) {
    if (info.duplicate) {
      complete = false;
      continue;
    }
    const foreignCall = info.bbxRepos.some(target => !hasRepoPath(target)) ||
      await hasForeignHostEvidence(info);
    reject(step_index, foreignCall);
  }
  const facts = [];
  for (const rawStep of indexed.steps.values()) {
    const stepHostEvidence = {
      hostRepos: rawStep.host_repos ?? [],
      hostCwds: rawStep.host_cwds ?? [],
      hostReads: rawStep.host_reads ?? [],
      hostWrites: rawStep.host_writes ?? [],
    };
    const step = { ...rawStep, tools: rawStep.tools.map(item => ({ ...item })),
      ...(rawStep.bbx_calls ? { bbx_calls: rawStep.bbx_calls.map(item => ({ ...item })) } : {}),
      ...(rawStep.pending ? { pending: [...rawStep.pending] } : {}) };
    delete step.host_repos;
    delete step.host_cwds;
    delete step.host_reads;
    delete step.host_writes;
    const owner = stepRepos.get(step.step_index) ?? (locked ? repo : null);
    if (owner !== repo) complete = false;
    if (await hasForeignHostEvidence(stepHostEvidence)) {
      reject(step.step_index, true);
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
        if (call.instance_id) return localIds?.traceByInstance?.get(call.instance_id) ?? `inst:${call.instance_id}`;
        if (call.run_id && localIds?.traceByRun?.has(call.run_id)) return localIds.traceByRun.get(call.run_id);
        if (call.lease_id && localIds?.traceByLease?.has(call.lease_id)) return localIds.traceByLease.get(call.lease_id);
        if (call.pending?.length && localIds?.traceByLease) {
          const trees = new Set(call.pending.map(id => localIds.traceByLease.get(id)));
          if (trees.size === 1 && !trees.has(undefined)) return [...trees][0];
        }
        return null;
      };
      const matches = group.map(call => receiptMatch(call, receipts, localIds));
      const foreignReceipt = matches.includes(false);
      const explicitTargets = new Set(group.map(targetOf).filter(Boolean));
      const hasCarrier = group.every(call => Boolean(call.instance_id || call.run_id || call.lease_id ||
        call.pending?.length || call.preflight_event_id));
      const sameRepo = group.every((call, i) => (call.repo ?? repo) === (group[0].repo ?? repo) && matches[i] === true);
      const ids = group.map(call => call.preflight_event_id).filter(Boolean);
      if (!hasCarrier || !sameRepo || explicitTargets.size > 1 || new Set(ids).size !== ids.length) {
        reject(step.step_index, foreignReceipt);
        continue;
      }
      facts.push(fact('agy_step_meta', conv_id + ':' + step.step_index, step, step.created_at, repo));
      continue;
    }
    const match = receiptMatch(step, receipts, localIds);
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
  if (!detailId(conv_id) || !(authGrant?.allowedSteps instanceof Set) || typeof authGrant.full !== 'boolean') throw invalid();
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
