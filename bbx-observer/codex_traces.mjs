import { join, relative, resolve } from 'node:path';
import { DETAIL_TEXT_BUDGET_BYTES as limit } from './config.mjs';
import { QueryError, agyDetailId, count, detailId, goalSummary, identifier, localPath,
  positiveCount, shortText } from './projection.mjs';
import { JsonlTailCursor, decode, inspect, names, read, roots, systemPath } from './vault.mjs';
import { createTraceCaches, detailBuffer, embedded, fact, invalid, list, object, stamp,
  unavailable } from './trace_common.mjs';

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
