import { resolve } from 'node:path';
import { decode, QueryError, roots, withFile } from './source.mjs';
import { ObserverEvent, ObserverReadTurn } from './projection.mjs';
import { hash } from './repository.mjs';

export const readPolicies = new Set(['guard:rpc_roles.exec.readonly', 'guard:rpc_roles.exec.cow']);
const days = new Map();
const anchorSize = 256;

function immutable(value) {
  if (value && typeof value === 'object') {
    for (const field of Object.values(value)) immutable(field);
    Object.freeze(value);
  }
  return value;
}

function parseEvent(bytes) {
  const event = decode(bytes);
  if (typeof event?.event_id !== 'string' || !Number.isFinite(Date.parse(event.ts)) ||
      typeof event.action !== 'string') throw new QueryError('INVALID_EVENT');
  const local = event.local_only;
  const repo = local?.repo || local?.workspace;
  if (typeof repo !== 'string' || !repo.startsWith('/') || repo.includes('\0')) return;
  const metrics = event.metrics ?? {};
  const gate = event.action === 'review_gate_failed' || metrics.reason === 'REVIEW_GATE_FAILED' ||
    local.raw_diag === 'REVIEW_GATE_FAILED' || event.anomaly_type === 'REVIEW_GATE_FAILED';
  const retry = event.action === 'turn_failed' && event.anomaly_type === 'TURN_EXEC_ERROR' &&
    local.raw_diag === 'tier_retry';
  const label = metrics.branch || local.branch || null;
  const entry = {
    repo, workspace: local.workspace || repo, ts: event.ts, component: event.component,
    action: gate ? 'review_gate_failed' : retry ? 'tier_retry' : event.action, event_id: event.event_id,
    exit_code: event.exit_code ?? null, is_anomaly: event.is_anomaly,
    anomaly_type: event.action === 'verify_failed' && local.raw_diag === 'GIT_FENCE_DENY'
      ? 'GIT_FENCE_DENY' : event.action === 'turn_failed' && local.raw_diag === 'turn_loop_breaker'
        ? 'TURN_LOOP_BREAKER' : event.anomaly_type,
    correlation_id: event.correlation_id, preflight_event_id: event.preflight_event_id,
    lease_id: metrics.lease_id ?? event.correlation_id,
    instance_ref: metrics.instance_id ?? local.instance_id ?? (gate ? event.correlation_id ?? null : null),
    session_ref: local.conversation_id ? hash(local.conversation_id) : null,
    session_id: metrics.session_id || local.session_id || null,
    branch: label === 'exec:readonly' || label === 'exec:cow' ? null : label,
    approval_red: metrics.approval_red ?? 0, denial_rules: metrics.denial_rules ?? [],
    subagent_spawns: metrics.subagent_spawns ?? 0, policy_id: metrics.policy_id,
    duration_ms: event.duration_ms,
  };
  const projected = ObserverEvent(entry);
  if (!projected?.event_id || !projected.ts ||
      (readPolicies.has(entry.policy_id) && !ObserverReadTurn(entry))) throw new QueryError('INVALID_EVENT');
  return immutable(entry);
}

async function readDay(path) {
  return withFile(path, async ({ size, dev, ino, mtimeMs }, range) => {
    if (size > 64 * 1024 * 1024) throw new QueryError('OUTPUT_LIMIT');
    let prior = days.get(path);
    if (prior && (prior.dev !== dev || prior.ino !== ino || size < prior.size ||
        (size === prior.size && mtimeMs !== prior.mtimeMs) ||
        !prior.head.equals(await range(0, prior.head.length)) ||
        (prior.offset > anchorSize && !prior.tail.equals(await range(prior.offset - anchorSize, anchorSize))))) {
      prior = null;
    }
    if (prior && size === prior.size) return prior;
    // Resume at the last newline so an in-flight record is never committed twice.
    const start = prior?.offset ?? 0;
    const bytes = await range(start, size - start);
    const events = prior ? prior.events.slice() : [];
    let corrupt = prior?.corrupt ?? 0;
    let pos = 0;
    for (let end; (end = bytes.indexOf(10, pos)) >= 0; pos = end + 1) {
      try {
        const entry = parseEvent(bytes.subarray(pos, end));
        if (entry) events.push(entry);
      } catch {
        corrupt++;
      }
    }
    const offset = start + pos;
    // Derive anchors from the parsed bytes so a concurrent rewrite cannot authenticate stale events.
    const head = prior?.head.length === anchorSize ? prior.head :
      Buffer.concat([prior?.head ?? Buffer.alloc(0), bytes.subarray(0, Math.min(pos, anchorSize - start))]);
    const tail = pos >= anchorSize ? Buffer.from(bytes.subarray(pos - anchorSize, pos)) :
      Buffer.concat([prior?.tail ?? Buffer.alloc(0), bytes.subarray(0, pos)]).subarray(-anchorSize);
    const day = { size, dev, ino, mtimeMs, offset, head, tail, events, corrupt };
    days.set(path, day);
    return day;
  });
}

export async function readJournal(now = Date.now()) {
  const paths = [now - 86400000, now].map(date =>
    resolve(roots().logs, 'events', new Date(date).toISOString().slice(0, 10) + '.jsonl'));
  for (const key of days.keys()) if (!paths.includes(key)) days.delete(key);
  const journal = { events: [], corrupt: 0 };
  for (const path of paths) {
    try {
      const day = await readDay(path);
      journal.events = journal.events.concat(day.events);
      journal.corrupt += day.corrupt;
    } catch (error) {
      days.delete(path);
      if (error.code !== 'ENOENT') throw error;
    }
  }
  return journal;
}
