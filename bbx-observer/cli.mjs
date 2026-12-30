import { deepStrictEqual } from 'node:assert/strict';
import { resolve } from 'node:path';
import { ACTIVE_WINDOW_HOURS } from './config.mjs';
import { createReaderCaches, probeRepoActivity, readJournal, readPool, readRepos,
  readTraceReplay, readTraceSnapshot, turnRepository } from './reader.mjs';
import { assertTopologicalDag, count, FlowNode, identifier, positiveCount, publicError, QueryError, rate } from './projection.mjs';

const categories = { occ_instance: 'instances', occ_merge: 'merges', occ_run: 'runs',
  occ_delegation: 'delegations', ledger_turn: 'ledger_turns', ledger_agy_step: 'agy_steps',
  ledger_hook: 'hooks', ledger_occ_op: 'occ_ops' };
const times = ['setup_ms', 'exec_ms', 'postcheck_ms'];
const usage = ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens',
  'queue_wait_ms', 'ttft_ms', 'decode_ms'];
const counters = ['step_count', 'compaction_count', 'subagent_spawns', 'approval_green', 'approval_red', 'tier_retries'];
const turnKey = t => JSON.stringify([t.session_id, t.turn_id]);
function check(ok, code) {
  if (!ok) throw new QueryError(code);
}
function claim(set, key) {
  check(!set.has(key), 'DUPLICATE_ACCOUNTING');
  set.add(key);
}

function checkTotals(actual, rows, fields, zero = []) {
  for (const field of [...fields, ...zero]) {
    const validate = field.endsWith('_ms') ? rate : count;
    const values = rows.map(r => validate(r[field])).filter(v => v !== undefined);
    const expected = values.length || zero.includes(field) ? values.reduce((a, b) => a + b, 0) : null;
    check(actual[field] === expected, 'BILL_MISMATCH');
  }
}

// Count raw nested records even when their containing run or instance was orphaned.
function auditFacts({ snapshot, facts }, owners) {
  const { raw_counts: raw, accounted_counts: accounted, orphan_facts, traces } = snapshot;
  const orphans = new Map(), reasons = new Map();
  const missing = Object.fromEntries(Object.keys(accounted).map(k => [k, 0]));
  for (const { fact_id, reason_code } of orphan_facts) {
    check(reason_code && !orphans.has(fact_id) && !owners.has(fact_id), 'INVALID_ORPHAN');
    orphans.set(fact_id, reason_code);
    reasons.set(reason_code, (reasons.get(reason_code) ?? 0) + 1);
  }
  const rounds = new Set(), attempts = new Set(), reviews = new Map();
  for (const graph of traces) {
    for (const n of graph.nodes) {
      if (n.kind === 'local_gate') claim(rounds, JSON.stringify([n.run_id, n.slice_id, n.round]));
      if (n.kind === 'review_preflight' && n.round) reviews.set(`${n.instance_id}:${n.round}`, n);
    }
    for (const a of graph.attempts) claim(attempts, JSON.stringify([a.node_id, a.attempt_id]));
  }
  const seen = new Set();
  for (const { fact_id, kind, payload: p } of facts) {
    claim(seen, fact_id);
    const orphan = orphans.has(fact_id);
    check(orphan || owners.has(fact_id), 'UNACCOUNTED_FACT');
    if (orphan) {
      missing[categories[kind]]++;
      if (kind.startsWith('ledger_')) missing.ledger_events++;
    }
    if (kind === 'occ_instance' || kind === 'occ_merge') {
      const history = kind === 'occ_merge';
      for (const r of (history ? p.history : p)?.reviews ?? []) {
        if (orphan) missing[history ? 'history_reviews' : 'reviews']++;
        else check(reviews.has(`${p.instance_id}:${r.round}`), 'MISSING_REVIEW');
      }
    }
    if (kind !== 'occ_run') continue;
    for (const [sid, item] of Object.entries(p.slices)) {
      for (const [index, row] of item.rounds.entries()) {
        const states = { ...row.attempt_states, ...row.context_attempt_states };
        const ids = new Set([...(row.started_attempt_ids ?? []), ...(row.turn?.started_attempt_ids ?? []),
          ...(row.turn?.metrics?.started_attempt_ids ?? []), ...Object.keys(states).filter(k => states[k] === 'started')]);
        if (orphan) missing.slice_rounds++;
        else check(rounds.delete(JSON.stringify([p.run_id, sid, index + 1])), 'MISSING_ROUND');
        for (const id of ids) {
          if (states[id] === 'unused') continue;
          if (orphan) missing.started_attempts++;
          else check(attempts.delete(JSON.stringify([`worker_infer:${p.run_id}:${sid}:r${index + 1}`, id])), 'MISSING_ATTEMPT');
        }
      }
    }
  }
  check(!rounds.size && !attempts.size && seen.size === owners.size + orphans.size, 'EXTRA_FACT');
  for (const [key, value] of Object.entries(accounted)) {
    check(raw[key] === value + missing[key], 'FACT_COUNT_MISMATCH');
  }
  check(facts.length && owners.size, 'EMPTY_BASELINE');
  return { orphan_counts: missing, orphan_reasons: Object.fromEntries(reasons),
    connection_rate: owners.size / facts.length };
}

function auditHandoffCandidate(runId, pub, laterOids, sid, diagnostic, item) {
  const rounds = Array.isArray(item?.rounds) ? item.rounds : [];
  const cutoff = Date.parse(pub.landed_at ?? pub.ended_at);
  const postBases = new Set(laterOids.filter(oid => identifier(oid) && oid !== pub.current_tip));
  if (identifier(pub.landed_oid) && pub.landed_oid !== pub.current_tip) postBases.add(pub.landed_oid);
  const rebases = [...(Array.isArray(item?.rebases) ? item.rebases : []),
    item?.pending_rebase, item?.pending_f3_rebase].filter(Boolean);
  const postGens = rebases.filter(r => postBases.has(r.target_tip) && positiveCount(r.generation)).map(r => r.generation);
  const minPostGen = postGens.length ? Math.min(...postGens) : Infinity;
  let boundary = rounds.length;
  for (let i = 0; i < rounds.length; i++) {
    const r = rounds[i];
    if ((Number.isFinite(cutoff) && Date.parse(r?.started_at ?? r?.ended_at) > cutoff) ||
        postBases.has(r?.base_sha) || postBases.has(r?.expected_head_sha) ||
        (positiveCount(r?.generation) && r.generation >= minPostGen)) {
      boundary = i;
      break;
    }
  }
  const forbidden = new Set(rounds.slice(boundary).map((_, offset) => `local_gate:${runId}:${sid}:r${boundary + offset + 1}`));
  const source = diagnostic.source_oid ?? diagnostic.pinned_oid;
  const pre = rounds.slice(0, boundary);
  const candidates = pre.filter(r => identifier(r?.pinned_oid) && r.ok !== false && r.fence_ok !== false &&
    (r.local_verify ?? r.verify)?.ok !== false && (source == null || source === r.pinned_oid) &&
    (diagnostic.lease_id == null || diagnostic.lease_id === r.lease_id) &&
    (diagnostic.generation == null || diagnostic.generation === r.generation) &&
    (diagnostic.round_id == null || diagnostic.round_id === r.round_id) &&
    !(Date.parse(r.ended_at ?? r.started_at) > cutoff));
  if (!candidates.length) return { row: undefined, forbidden };
  if ((source != null || diagnostic.round_id != null) && candidates.length === 1) return { row: candidates[0], forbidden };
  const staged = new Set();
  const currentPre = item?.staged_round_id != null && pre.some(r => r?.round_id === item.staged_round_id);
  if (item?.staged_round_id != null && identifier(item.staged_oid)) {
    for (const r of candidates) if (r.round_id === item.staged_round_id && r.pinned_oid === item.staged_oid) staged.add(r);
    if (currentPre && !staged.size && source == null && !Number.isFinite(cutoff)) return { row: undefined, forbidden };
  }
  for (const entry of [...(Array.isArray(item?.recasts) ? item.recasts : []), item?.pending_recast].filter(Boolean)) {
    if (!identifier(entry?.old_staged_oid)) continue;
    for (const r of candidates) {
      if (r.pinned_oid === entry.old_staged_oid &&
          (entry.old_staged_round_id == null || r.round_id === entry.old_staged_round_id)) staged.add(r);
    }
  }
  for (const entry of rebases) {
    if (!identifier(entry?.old_staged_oid)) continue;
    for (const r of candidates) {
      if (r.pinned_oid !== entry.old_staged_oid) continue;
      if (identifier(entry.old_base_sha) && identifier(r.base_sha) && r.base_sha !== entry.old_base_sha) continue;
      if (positiveCount(entry.generation) && positiveCount(r.generation) && r.generation >= entry.generation) continue;
      staged.add(r);
    }
  }
  if (identifier(pub.landed_oid)) {
    const direct = rebases.filter(r => r.target_tip === pub.landed_oid && identifier(r.old_staged_oid));
    if (direct.length === 1) {
      const exact = [...staged].filter(r => r.pinned_oid === direct[0].old_staged_oid &&
        (!identifier(direct[0].old_base_sha) || !identifier(r.base_sha) || r.base_sha === direct[0].old_base_sha) &&
        (!positiveCount(direct[0].generation) || !positiveCount(r.generation) || r.generation < direct[0].generation));
      if (exact.length === 1) return { row: exact[0], forbidden };
    }
  }
  if (staged.size === 1) return { row: [...staged][0], forbidden };
  if (staged.size > 1 && source == null && !Number.isFinite(cutoff)) return { row: undefined, forbidden };
  if (candidates.length === 1) return { row: candidates[0], forbidden };
  if (Number.isFinite(cutoff) && candidates.every(r => Number.isFinite(Date.parse(r.ended_at)))) {
    const latest = Math.max(...candidates.map(r => Date.parse(r.ended_at)));
    const matches = candidates.filter(r => Date.parse(r.ended_at) === latest);
    if (matches.length === 1) return { row: matches[0], forbidden };
  }
  const unsettled = candidates.filter(r => !r.join_verify && !r.failure_attribution);
  return { row: unsettled.length === 1 ? unsettled[0] : undefined, forbidden };
}

// Audit raw settlement evidence against the actual candidate edges. Equal or
// absent timings alone cannot distinguish two consecutive manual publications.
function auditJoins(run, nodes, merge) {
  const expected = new Map(), settled = new Set(), accepted = new Map();
  const landing = run.landed ?? run.partial_landed;
  function include(batch, sid, row, verify, failed = false, reason = null, attribution = row?.failure_attribution, forbidden = null) {
    if (!expected.has(batch)) expected.set(batch, { inputs: new Map(), checks: new Map(), failed, reason, forbidden: new Set() });
    const entry = expected.get(batch);
    if (forbidden) for (const id of forbidden) entry.forbidden.add(id);
    const round = row ? run.slices[sid].rounds.indexOf(row) + 1 : undefined;
    const input = row ? `local_gate:${run.run_id}:${sid}:r${round}` : `wave_dispatch:${run.run_id}`;
    entry.inputs.set(input, identifier(row?.pinned_oid));
    if (failed) Object.assign(entry, { sid, round, verify });
    else accepted.set(sid, round);
    if (row) settled.add(row);
    // Rebuild the execution set from raw OCC records independently of the DAG.
    function record(result, tree) {
      if (!result) return;
      const { command } = result;
      const identity = command ?? row?.spec?.verify_cmd ?? result.execution_id ?? result.batch_id ?? sid;
      const execution = JSON.stringify([result.tree_oid ?? tree, identity]);
      if (!entry.checks.has(execution)) entry.checks.set(execution, result);
    }
    record(verify, attribution?.tree_oid);
    const probe = attribution?.probe_failure;
    if (probe) record(probe.verify, probe.tree_oid);
  }
  if (!(run.pending_landing != null && run.pending_f3_landing != null)) {
    const pubs = (run.publications ?? (landing ? [landing] : [])).filter(Boolean);
    for (const [pubIndex, pub] of pubs.entries()) {
      const laterOids = pubs.slice(pubIndex).map(p => p?.landed_oid).filter(identifier);
      const failure = pub.first_failure, failed = failure?.slice_id ?? failure;
      const commits = (pub.commit_map ?? []).filter(c => identifier(c.landed_oid) &&
        (!pub.slice_heads || pub.slice_heads[c.slice_id] === c.landed_oid));
      const heads = pub.slice_heads ?? Object.fromEntries(commits.map(c => [c.slice_id, c.landed_oid]));
      const staged = (pub.staged_checks ?? []).filter(Array.isArray).map(pair => pair[1]).filter(identifier);
      const tip = commits.findLastIndex(c => c.landed_oid === pub.current_tip);
      for (const [sid, head] of Object.entries(heads)) {
        if (!identifier(head) || sid === failed) continue;
        const index = commits.findLastIndex(c => c.slice_id === sid && c.landed_oid === head);
        const source = commits[index]?.source_oid, rounds = run.slices[sid]?.rounds;
        const row = source ? rounds?.findLast(r => r.pinned_oid === source) : rounds?.at(-1);
        if (!row) continue;
        const group = pub.group_verifies?.[sid];
        const latest = (!staged.length && tip < 0) || (index > tip && (!staged.length || staged.includes(source)));
        const manual = ['handoff', 'full'].includes(pub.mode) && latest && !row.join_verify;
        const shared = Array.isArray(row.group_lease_ids) && row.group_lease_ids.includes(row.lease_id);
        const oid = shared ? row.group_landed_oid : group || manual ? pub.landed_oid : head;
        if (!identifier(oid)) continue;
        include(JSON.stringify([oid, shared ? row.group_lease_ids : null]), sid, row,
          row.join_verify ?? group ?? (head === pub.landed_oid ? pub.join_verify ?? pub.verify : null));
      }
      const diagnosed = new Set();
      for (const [sid, diagnostic] of Object.entries(pub.conflict_diagnostics ?? {})) {
        if ((pub.mode != null && pub.mode !== 'handoff') || pub.slice_heads?.[sid] != null ||
            (Array.isArray(pub.conflicted_slices) && !pub.conflicted_slices.includes(sid))) continue;
        const conflict = diagnostic?.ok === false && diagnostic.verify == null &&
          ['API_PIN_DRIFT', 'BATCH_CONFLICT', 'EMPTY_DELTA'].includes(diagnostic.code);
        if (!conflict && diagnostic?.verify?.ok !== false) continue;
        diagnosed.add(sid);
        const item = run.slices[sid];
        const { row, forbidden } = auditHandoffCandidate(run.run_id, pub, laterOids, sid, diagnostic, item);
        if (row && settled.has(row)) continue;
        const identity = row ? item.rounds.indexOf(row) : `publication:${expected.size}`;
        include(`failure:${sid}:${identity}`, sid, row, diagnostic.verify ?? { ok: false, reason: diagnostic.code },
          true, conflict ? diagnostic.code : null, row?.failure_attribution ?? diagnostic.failure_attribution, forbidden);
      }
      const row = run.slices[failed]?.rounds.at(-1);
      if (failed && row && !settled.has(row) && !diagnosed.has(failed)) {
        include(`failure:${failed}:${run.slices[failed].rounds.indexOf(row)}`, failed, row,
          row.join_verify ?? failure.join_verify ?? failure.verify ?? pub.group_verifies?.[failed], true, null,
          row.failure_attribution ?? failure.failure_attribution);
      }
    }
    for (const [sid, item] of Object.entries(run.slices)) {
      for (const [i, row] of item.rounds.entries()) {
        if (settled.has(row)) continue;
        const batch = `failure:${sid}:${i}`;
        if (row.join_verify?.ok === false || row.failure_attribution) {
          include(batch, sid, row, row.join_verify, true);
          continue;
        }
        if (row.ok !== true || row.fence_ok === false || (row.local_verify ?? row.verify)?.ok === false ||
            row.join_verify || !identifier(row.pinned_oid ?? row.head_sha) || !identifier(row.lease_id) ||
            !positiveCount(row.generation)) continue;
        const tickets = [];
        if (i === item.rounds.length - 1 && (item.generation == null || item.generation === row.generation)) tickets.push(item.lease);
        if (item.recovery?.instance_id === run.instance_id && item.rounds.filter(r =>
          r.lease_id === row.lease_id && r.generation === row.generation).length === 1) tickets.push(item.recovery);
        const ticket = tickets.find(t => t?.state === 'ESCALATED' && t.run_id === run.run_id && t.slice_id === sid &&
          (t.instance_id == null || t.instance_id === run.instance_id) && t.lease_id === row.lease_id &&
          t.generation === row.generation && t.candidate_oid === (row.pinned_oid ?? row.head_sha) && identifier(t.detail) &&
          /^(?:(?:[A-Z]+_)*CONFLICT|EMPTY_DELTA|API_PIN_DRIFT|CANDIDATE_REBUILD_REQUIRED)$/.test(t.detail));
        if (ticket) include(batch, sid, row, null, true, ticket.detail);
      }
    }
  }
  check(nodes.length === expected.size, 'JOIN_COUNT_MISMATCH');
  const remaining = [...nodes];
  for (const { inputs, checks, failed, reason, sid, round, verify, forbidden } of expected.values()) {
    for (const { node, edges } of remaining) {
      if (failed && node.status === 'failed' && node.slice_id === sid) {
        check(!edges.some(e => forbidden.has(e.from)), 'JOIN_CANDIDATE_MISMATCH');
      }
    }
    const index = remaining.findIndex(({ node, edges }) => node.status === (failed ? 'failed' : 'absorbed') &&
      edges.length === inputs.size && new Set(edges.map(e => e.from)).size === inputs.size &&
      edges.every(e => !forbidden.has(e.from) && inputs.has(e.from) && inputs.get(e.from) === e.artifact_id));
    check(index >= 0, 'JOIN_CANDIDATE_MISMATCH');
    const [{ node, edges, alerts }] = remaining.splice(index, 1);
    if (reason) {
      check(node.det_metrics.failure_class === reason && node.det_metrics.verify_reason === reason &&
        edges.every(e => e.failure_attribution?.includes(node.slice_id)), 'JOIN_FAILURE_MISMATCH');
    }
    if (failed) {
      const closed = accepted.get(sid) > round || (merge?.instance_id === run.instance_id &&
        merge.slice_dispositions?.[run.run_id]?.[sid] === 'coordinator_resolved');
      const matches = a => a.code === 'HARD_EXEC_FAIL' && a.node_id === node.id;
      check(node.slice_id === sid && node.det_metrics.verify_ok === false, 'JOIN_FAILURE_MISMATCH');
      if (verify) check(node.det_metrics.verify_reason === (identifier(verify.reason) ?? null), 'JOIN_FAILURE_MISMATCH');
      check(alerts.active.filter(matches).length === (closed ? 0 : 1) &&
        alerts.closed.filter(matches).length === (closed ? 1 : 0), 'JOIN_ALERT_MISMATCH');
    }
    for (const field of times) {
      const values = [...checks.values()].map(r => rate(r[field])).filter(v => v !== undefined);
      check(node.det_metrics[field] === (values.length ? values.reduce((a, b) => a + b, 0) : null), 'JOIN_BILL_MISMATCH');
    }
  }
}

function nativeUsageAudit(replay) {
  const sessions = new Map(), spans = new Map();
  for (const { kind, payload } of replay.rollouts ?? []) {
    if (kind === 'codex_session_meta') {
      const id = payload.session_id;
      sessions.set(id, sessions.has(id) ? null : payload);
    } else if (kind === 'codex_turn_span') {
      const id = turnKey(payload);
      spans.set(id, spans.has(id) ? null : payload);
    }
  }
  return (source, identity) => {
    if (source.reasoning_tokens != null || !identity?.session_id || !identity.turn_id) return source;
    if ((source.session_id && source.session_id !== identity.session_id) ||
        (source.turn_id && source.turn_id !== identity.turn_id)) return source;
    const session = sessions.get(identity.session_id), span = spans.get(turnKey(identity));
    if (!session || session.parent_thread_id || !span || span.ambiguous || count(span.reasoning_tokens) == null ||
        !replay.linked.grants.codex.get(identity.session_id)?.allowedTurnIds.has(identity.turn_id)) return source;
    return { ...source, reasoning_tokens: span.reasoning_tokens };
  };
}

const hasInferUsage = obj => usage.slice(0, 4).some(k => count(obj?.[k]) > 0) ||
  ['ttft_ms', 'decode_ms'].some(k => (rate(obj?.[k]) ?? 0) > 0);
const rawOccMetricFields = ['input_tokens', 'cached_input_tokens', 'output_tokens', 'queue_wait_ms', 'ttft_ms', 'decode_ms'];
const rawMetricValue = (obj, k) => (k.endsWith('_ms') ? rate(obj?.[k]) : count(obj?.[k])) ?? null;
const isRejectedSource = p => p?.action === 'budget_rejected' || [p?.reason, p?.anomaly_type, p?.failure_class].some(v =>
  ['SESSION_BUSY', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED', 'POOL_UNAVAILABLE', 'PROXY_PREFLIGHT_FAIL']
    .includes(String(v).toUpperCase()));

const attemptContext = id => Number(/:ctx(\d+)$/.exec(id)?.[1] ?? 0);

function rawEventProvenStart(rawPayload, roundStates = null) {
  if (!rawPayload) return false;
  const source = { ...rawPayload.metrics, ...rawPayload };
  if (source.action === 'tier_retry' || source.reason === 'tier_retry' || source.turn_started === false) return false;
  const nonStart = Boolean(source.start_unknown);
  const sIds = source.started_attempt_ids;
  const uIds = source.unknown_attempt_ids ?? [];
  const sameSlotConfirmed = Array.isArray(sIds) && sIds.length > 0 && (source.correlation_id
    ? (sIds.includes(source.correlation_id)
      ? !(Array.isArray(uIds) && uIds.includes(source.correlation_id)) && roundStates?.[source.correlation_id] !== 'unused'
      : sIds.some(id => attemptContext(id) === attemptContext(source.correlation_id) &&
          !(Array.isArray(uIds) && uIds.includes(id)) && roundStates?.[id] !== 'unused'))
    : (!Array.isArray(uIds) || uIds.length === 0) && sIds.some(id => roundStates?.[id] !== 'unused'));
  if (source.correlation_id && roundStates?.[source.correlation_id] === 'unused' && !sameSlotConfirmed) return false;
  const normalStarted = !nonStart && !isRejectedSource(source) &&
    (source.action === 'turn_complete' || (source.action === 'turn_failed' && source.turn_started === true));
  if (normalStarted) return true;
  if (!['turn_failed', 'budget_rejected'].includes(source.action)) return false;
  return sameSlotConfirmed || (!nonStart && hasInferUsage(source));
}

function terminalTurnSlot(row) {
  const turn = row?.turn, turnMetrics = turn?.metrics;
  if (!turn || !turnMetrics) return null;
  if (turn.turn_started === false || turnMetrics.turn_started === false) return null;
  const states = { ...row.attempt_states, ...row.context_attempt_states };
  const rawStarted = new Set([
    ...(turnMetrics.started_attempt_ids ?? []),
    ...(turn.started_attempt_ids ?? []),
    ...(row.started_attempt_ids ?? []),
    ...Object.keys(states).filter(id => states[id] === 'started'),
  ]);
  const unknownIds = new Set([
    ...(turnMetrics.unknown_attempt_ids ?? []),
    ...(turn.unknown_attempt_ids ?? []),
    ...Object.keys(states).filter(id => states[id] === 'unknown'),
  ]);
  const startedIds = [...rawStarted].filter(id => states[id] !== 'unused');
  const prior = row.prior_turn_ids ?? turn.prior_turn_ids ?? [];
  const executed = id => !Object.hasOwn(states, id) || ['started', 'consumed'].includes(states[id]);
  const priorAttempts = Array.isArray(prior) ? [] : Object.keys(prior).filter(id => executed(id) && Boolean(prior[id]));
  const startedSlots = new Set(startedIds.filter(id => !unknownIds.has(id)).map(attemptContext));
  const allAuthIds = new Set([
    ...Object.keys(states),
    ...startedIds,
    ...(turnMetrics.authorized_attempt_ids ?? []),
    ...(turn.authorized_attempt_ids ?? []),
  ]);
  const lastAuthorizedSlot = allAuthIds.size ? Math.max(0, ...[...allAuthIds].map(attemptContext)) : 0;
  if (Object.keys(states).length || startedIds.length || priorAttempts.length ||
      unknownIds.size || (Array.isArray(prior) && prior.length > 0)) {
    if (Array.isArray(prior) && prior.length > 0 && startedIds.length <= prior.length) return null;
    const priorSet = new Set(priorAttempts);
    const terminalIds = startedIds.filter(id => !priorSet.has(id) && !unknownIds.has(id));
    if (terminalIds.length) return Math.max(0, ...terminalIds.map(attemptContext));
    return startedSlots.has(lastAuthorizedSlot) ? lastAuthorizedSlot : null;
  }
  if (turn.start_unknown || turnMetrics.start_unknown) return null;
  return hasInferUsage(turnMetrics) ? 0 : null;
}

function auditMetering(facts, owners, workers, orphans, nativeUsage, nodesById) {
  const raw = new Map(facts.map(f => [f.fact_id, f.payload]));
  const orphanReasonById = new Map(orphans.map(o => [o.fact_id, o.reason_code]));
  const ignored = new Set(orphanReasonById.keys());
  const roundStatesByFact = new Map(), roundStatesByEventId = new Map();
  const roundStatesByAttempt = new Map(), rawWorkerRounds = new Map();
  const putUnique = (map, k, v) => {
    if (!k) return;
    map.set(k, map.has(k) && map.get(k) !== v ? null : v);
  };
  for (const { kind, fact_id, payload: run } of facts) {
    if (kind !== 'occ_run' || ignored.has(fact_id)) continue;
    for (const [sliceId, item] of Object.entries(run.slices ?? {})) {
      for (const [idx, rawRound] of (item.rounds ?? []).entries()) {
        const workerId = `worker_infer:${run.run_id}:${sliceId}:r${idx + 1}`;
        rawWorkerRounds.set(workerId, rawRound);
        const states = { ...rawRound.attempt_states, ...rawRound.context_attempt_states };
        const pfId = rawRound.turn?.preflight_event_id;
        if (pfId) putUnique(roundStatesByEventId, pfId, states);
        const attemptIds = new Set([
          ...Object.keys(states),
          ...(rawRound.started_attempt_ids ?? []),
          ...(rawRound.turn?.started_attempt_ids ?? []),
          ...(rawRound.turn?.authorized_attempt_ids ?? []),
          ...(rawRound.turn?.metrics?.authorized_attempt_ids ?? []),
          ...(rawRound.turn?.metrics?.started_attempt_ids ?? []),
        ]);
        for (const aid of attemptIds) {
          putUnique(roundStatesByAttempt, aid, states);
          if (run.run_id && sliceId) putUnique(roundStatesByAttempt, `${run.run_id}\0${sliceId}\0${aid}`, states);
        }
      }
    }
  }
  for (const part of workers.values()) {
    const states = { ...part.row?.attempt_states, ...part.row?.context_attempt_states };
    for (const e of part.events ?? []) roundStatesByFact.set(e.fact_id, states);
  }
  const resolveRoundStates = (factId, payload) => {
    const source = { ...payload.metrics, ...payload };
    return roundStatesByFact.get(factId) ??
      roundStatesByEventId.get(source.event_id) ??
      roundStatesByEventId.get(source.preflight_event_id) ??
      (source.run_id && source.slice_id && source.correlation_id
        ? roundStatesByAttempt.get(`${source.run_id}\0${source.slice_id}\0${source.correlation_id}`)
        : null) ??
      (source.correlation_id ? roundStatesByAttempt.get(source.correlation_id) : null) ??
      null;
  };
  const rawAgyStepsSeen = new Set();
  for (const { kind, fact_id, payload, ts } of facts) {
    if (!['ledger_turn', 'ledger_agy_step'].includes(kind)) continue;
    const source = { ...payload.metrics, ...payload };
    if (source.action === 'tier_retry' || source.reason === 'tier_retry') continue;
    if (kind === 'ledger_agy_step') {
      const rawStepKey = JSON.stringify([
        payload.conv_id,
        payload.step_ts ?? payload.metrics?.created_at ?? ts ?? null,
        payload.step_index,
      ]);
      const isDuplicateAgyStep = rawAgyStepsSeen.has(rawStepKey);
      rawAgyStepsSeen.add(rawStepKey);
      if (ignored.has(fact_id)) {
        check(isDuplicateAgyStep && orphanReasonById.get(fact_id) === 'DUPLICATE_STEP', 'ORPHANED_METERED_TURN');
        continue;
      }
      check(!isDuplicateAgyStep, 'DUPLICATE_ACCOUNTING');
    } else {
      const provenTurn = rawEventProvenStart(payload, resolveRoundStates(fact_id, payload));
      const turnRole = /^guard:rpc_roles\.(review|exec|consult|worker)(?:\.|$)/.exec(source.policy_id)?.[1];
      const standaloneMeteredTurn = provenTurn && (['exec', 'consult'].includes(turnRole) ||
        (turnRole === 'review' && (source.action !== 'turn_complete' || (source.exit_code != null && source.exit_code !== 0))));
      if (ignored.has(fact_id)) {
        check(!(standaloneMeteredTurn && orphanReasonById.get(fact_id) !== 'DUPLICATE_EVENT'), 'ORPHANED_METERED_TURN');
        continue;
      }
      if (!provenTurn) continue;
    }
    const owner = owners.get(fact_id);
    check(owner?.exec_kind === 'llm', 'MISSING_METERED_TURN');
    if (owner.kind !== 'worker_infer') {
      const identity = owner.llm_metrics.subturns[0] ?? owner;
      checkTotals(owner.llm_metrics, [kind === 'ledger_turn' ? nativeUsage(source, identity) : source], usage);
    }
    else check(workers.get(owner.id)?.subturns.some(p => p.event?.fact_id === fact_id), 'MISSING_METERED_TURN');
  }
  for (const [id, rawRound] of rawWorkerRounds) {
    const slot = terminalTurnSlot(rawRound);
    if (slot === null) continue;
    const part = workers.get(id);
    const node = nodesById.get(id);
    check(part?.infer && node?.exec_kind === 'llm' && Array.isArray(part.subturns) && part.subturns.length > 0,
      'MISSING_METERED_TURN');
    const slotSubturn = part.subturns.find(p => count(p.context_index) === slot);
    check(slotSubturn, 'MISSING_METERED_TURN');
    if (!slotSubturn.event) {
      const turnMetrics = rawRound.turn?.metrics ?? {};
      check(rawOccMetricFields.every(k => rawMetricValue(slotSubturn.metrics, k) === rawMetricValue(turnMetrics, k)),
        'MISSING_METERED_TURN');
    }
  }
  for (const [id, part] of workers) {
    const rawRound = rawWorkerRounds.get(id) ?? part.row;
    const turn = rawRound?.turn, turnMetrics = turn?.metrics;
    const slot = terminalTurnSlot(rawRound);
    const meteredEvents = (part.events ?? []).filter(e => !(e.action === 'tier_retry' || e.reason === 'tier_retry'));
    if (!meteredEvents.length && slot !== null) {
      const node = nodesById.get(id);
      check(part.infer && node?.exec_kind === 'llm' && Array.isArray(part.subturns) && part.subturns.length > 0,
        'MISSING_METERED_TURN');
      const matchesSlot = p => count(p.context_index) === slot;
      check(part.subturns.some(p => matchesSlot(p) &&
        rawOccMetricFields.every(k => rawMetricValue(p.metrics, k) === rawMetricValue(turnMetrics, k))),
      'MISSING_METERED_TURN');
      const rows = part.subturns.map(p => nativeUsage(matchesSlot(p)
        ? { ...turnMetrics, reasoning_tokens: turnMetrics?.reasoning_tokens ?? null }
        : { ...(p.metrics ?? {}), reasoning_tokens: p.metrics?.reasoning_tokens ?? null }, p));
      checkTotals(node.llm_metrics, rows, usage);
    }
    if (!part.infer || !meteredEvents.length) continue;
    const node = owners.get(meteredEvents[0].fact_id);
    check(node?.id === id, 'MISSING_METERED_TURN');
    const rows = part.subturns.map(p => {
      if (!p.event) {
        const matchesTurn = slot !== null && count(p.context_index) === slot;
        const original = matchesTurn ? turnMetrics : null;
        return nativeUsage(matchesTurn
          ? { ...original, reasoning_tokens: original?.reasoning_tokens ?? null }
          : { ...p.metrics, reasoning_tokens: null }, p);
      }
      const source = raw.get(p.event.fact_id);
      check(source, 'MISSING_METERED_TURN');
      return nativeUsage({ ...source.metrics, ...source }, p);
    });
    checkTotals(node.llm_metrics, rows, usage);
  }
}

export function auditReplay(replay) {
  const { snapshot, linked } = replay;
  const nativeUsage = nativeUsageAudit(replay);
  const ledger = new Map(replay.facts.filter(f => f.kind === 'ledger_turn').map(f => [f.fact_id, f.payload]));
  const owners = new Map(), roots = new Set(), children = new Set(), steps = new Set();
  const joins = new Map(), workers = new Map(), reviews = new Map();
  const merges = new Map(), billedMerges = new Set();
  const orphanIds = new Set(snapshot.orphan_facts.map(o => o.fact_id));
  for (const { kind, fact_id, payload } of replay.facts) {
    if (kind !== 'occ_merge' || orphanIds.has(fact_id)) continue;
    check(!merges.has(payload.instance_id), 'DUPLICATE_MERGE');
    merges.set(payload.instance_id, payload);
  }
  for (const run of linked.runs.values()) {
    joins.set(run.run_id, []);
    for (const part of run.rounds) workers.set(`worker_infer:${run.run_id}:${part.slice_id}:r${part.round}`, part);
  }
  for (const row of linked.instances.values()) {
    for (const r of row.reviews) reviews.set(`review_infer:${row.instance_id}:r${r.round}`, r);
  }
  const rawFactsById = new Map(replay.facts.map(f => [f.fact_id, f]));
  const events = new Map([...linked.events, ...linked.steps].map(e => [e.fact_id, e]));
  const rawRunsById = new Map(replay.facts.filter(f => f.kind === 'occ_run' && !orphanIds.has(f.fact_id))
    .map(f => [f.payload.run_id, f.payload]));
  const rawReviewPreflightMs = new Map();
  for (const { kind, fact_id, payload: p } of replay.facts) {
    if (!['occ_instance', 'occ_merge'].includes(kind) || orphanIds.has(fact_id)) continue;
    const history = kind === 'occ_merge' ? p.history : null;
    const evidence = p.gate_evidence?.instance_id === p.instance_id ? p.gate_evidence : null;
    for (const r of history?.reviews ?? p.reviews ?? []) {
      const rKey = `${p.instance_id}:${r.round}`;
      const val = rate(evidence?.review_times?.[r.out_path]?.preflight_gate_ms ?? r.preflight_gate_ms) ?? null;
      if (!rawReviewPreflightMs.has(rKey) || rawReviewPreflightMs.get(rKey) == null) {
        rawReviewPreflightMs.set(rKey, val);
      }
    }
  }
  for (const graph of snapshot.traces) {
    assertTopologicalDag(graph);
    const llm = [], det = [], candidates = new Map();
    for (const edge of graph.edges) if (edge.kind === 'candidate') {
      if (!candidates.has(edge.to)) candidates.set(edge.to, []);
      candidates.get(edge.to).push(edge);
    }
    for (const node of graph.nodes) {
      FlowNode(node);
      if (node.non_billing_ref) continue;
      for (const id of node.fact_ids ?? []) {
        check(!owners.has(id), 'DUPLICATE_ACCOUNTING');
        owners.set(id, node);
      }
      if (node.exec_kind === 'det') {
        det.push(node.det_metrics);
        if (node.kind === 'merge_commit') {
          const receipt = merges.get(node.instance_id);
          check(receipt, 'MISSING_MERGE_RECEIPT');
          claim(billedMerges, node.instance_id);
          check(node.det_metrics.child_gate_ms === (rate(receipt.timing?.child_gate_ms) ?? null), 'CHILD_GATE_MISMATCH');
        } else check(node.det_metrics.child_gate_ms == null, 'CHILD_GATE_DOUBLE_BILLED');
        if (node.kind === 'local_gate') {
          const rawRound = rawRunsById.get(node.run_id)?.slices?.[node.slice_id]?.rounds?.[node.round - 1];
          const rawVerify = rawRound?.local_verify ?? rawRound?.verify;
          for (const k of times) {
            check(node.det_metrics[k] === (rate(rawVerify?.[k]) ?? null), 'LOCAL_GATE_TIMING_MISMATCH');
          }
        }
        if (node.kind === 'review_preflight' && node.round != null) {
          const expectedMs = rawReviewPreflightMs.get(`${node.instance_id}:${node.round}`) ?? null;
          check(node.det_metrics.exec_ms === expectedMs && node.det_metrics.setup_ms === null &&
            node.det_metrics.postcheck_ms === null, 'REVIEW_PREFLIGHT_TIMING_MISMATCH');
        }
        if (node.kind === 'join_gate' && node.run_id) {
          check(joins.has(node.run_id), 'UNKNOWN_JOIN_RUN');
          joins.get(node.run_id).push({ node, edges: candidates.get(node.id) ?? [], alerts: graph.alerts });
        }
        continue;
      }
      const metrics = node.llm_metrics;
      llm.push(metrics);
      let sources;
      if (node.kind === 'worker_infer') {
        const part = workers.get(node.id);
        check(part?.infer && part.subturns.length, 'AIR_LLM_NODE');
        const roundStates = { ...part.row?.attempt_states, ...part.row?.context_attempt_states };
        for (const p of part.subturns) {
          if (p.event) check(rawEventProvenStart(ledger.get(p.event.fact_id), roundStates), 'AIR_LLM_NODE');
        }
        const rawPrior = part.row?.prior_turn_ids ?? part.row?.turn?.prior_turn_ids ?? [];
        const hasRawPrior = Array.isArray(rawPrior) ? rawPrior.length > 0
          : Object.keys(rawPrior).some(k => (!Object.hasOwn(roundStates, k) || ['started', 'consumed'].includes(roundStates[k])) && Boolean(rawPrior[k]));
        const hasRawStarted = (part.startedIds?.length ?? 0) > 0 || terminalTurnSlot(part.row) !== null ||
          Boolean(!part.row?.turn && part.lease && ['ACTIVE', 'UNKNOWN'].includes(part.lease.state) && part.lease.turn_id) ||
          Boolean(!Object.keys(roundStates).length && part.row?.turn && !isRejectedSource(part.row.turn) &&
            part.row.turn.turn_started !== false && !part.row.turn.start_unknown &&
            (part.row.turn.turn_id || hasInferUsage(part.row.turn.metrics ?? part.row.turn)));
        const hasRawLedger = part.subturns.some(p => p.event && rawEventProvenStart(ledger.get(p.event.fact_id), roundStates));
        check(hasRawStarted || hasRawPrior || hasRawLedger, 'AIR_LLM_NODE');
        sources = part.subturns.map(p => p.event ?? p.metrics ?? p);
        check(metrics.tier_retries === part.tier_retries, 'RETRY_MISMATCH');
      } else if (node.kind === 'review_infer' && reviews.has(node.id)) {
        const review = reviews.get(node.id);
        check(review && review.mode !== 'gate_only_skip', 'AIR_LLM_NODE');
        sources = review.event ? [review.event] : [];
      } else {
        const event = events.get(node.fact_ids?.[0]);
        const rawTurn = ledger.get(node.fact_ids?.[0]);
        check(event && (event.action === 'agy_response' || (rawTurn && rawEventProvenStart(rawTurn))), 'AIR_LLM_NODE');
        if (event.action === 'agy_response') {
          const rawFact = rawFactsById.get(node.fact_ids?.[0]);
          const stepTs = event.step_ts ?? event.metrics?.created_at ?? rawFact?.ts ?? event.ts ?? null;
          claim(steps, JSON.stringify([event.conv_id, stepTs, event.step_index]));
        }
        sources = [event];
      }
      checkTotals(metrics, sources, usage);
      if (metrics.provider === 'codex' && sources.length) {
        const part = workers.get(node.id);
        const termSlot = part ? terminalTurnSlot(part.row) : null;
        const expected = sources.map((source, i) => {
          const identity = part?.subturns[i] ?? source;
          const raw = ledger.get(source.fact_id);
          const turn = part?.row.turn;
          const matchesTurn = Boolean(turn && ((termSlot !== null && count(identity.context_index) === termSlot) ||
            (turn.turn_id && turn.turn_id === identity.turn_id)));
          const original = raw ? { ...raw.metrics, ...raw } : { ...source,
            reasoning_tokens: matchesTurn ? turn.metrics?.reasoning_tokens ?? null : null };
          return nativeUsage(original, identity);
        });
        checkTotals(metrics, expected, ['reasoning_tokens']);
        const complete = expected.every(r => count(r.input_tokens) != null && count(r.output_tokens) != null &&
          count(r.reasoning_tokens) != null);
        check(metrics.completeness === (complete ? 'complete' : 'partial'), 'CODEX_COMPLETENESS_MISMATCH');
        const identified = expected.filter((_, i) => identifier((part?.subturns[i] ?? sources[i]).turn_id));
        check(identified.length === metrics.subturns.length && identified.every((r, i) =>
          (count(r.reasoning_tokens) ?? null) === metrics.subturns[i].reasoning_tokens), 'ROOT_REASONING_MISMATCH');
      }
      for (const turn of metrics.subturns) {
        if (turn.session_id) claim(roots, turnKey(turn));
      }
      for (const child of metrics.child_turns) children.add(turnKey(child));
    }
    checkTotals(graph.bill.llm, llm, usage, counters);
    checkTotals(graph.bill.det, det, [...times, 'child_gate_ms']);
  }
  check(billedMerges.size === merges.size, 'MISSING_MERGE_BILL');
  for (const child of children) check(!roots.has(child), 'CHILD_DOUBLE_BILLED');
  const nodesById = new Map(snapshot.traces.flatMap(g => g.nodes.filter(n => !n.non_billing_ref).map(n => [n.id, n])));
  auditMetering(replay.facts, owners, workers, snapshot.orphan_facts, nativeUsage, nodesById);
  const rawRuns = new Map(replay.facts.filter(f => f.kind === 'occ_run').map(f => [f.fact_id, f.payload]));
  for (const run of linked.runs.values()) {
    const raw = rawRuns.get(run.fact_id);
    check(raw?.run_id === run.run_id, 'MISSING_RUN');
    auditJoins(raw, joins.get(run.run_id), merges.get(raw.instance_id));
  }
  return { ...auditFacts(replay, owners), dag_cycles: 0, mixed_exec_kind_nodes: 0, air_llm_nodes: 0,
    billed_agy_steps: steps.size, codex_root_turns: roots.size, child_turns: children.size, dual_bill_ok: true };
}

async function verifyRepo(repo, now, pool) {
  const result = { repo, ok: false };
  try {
    const options = { caches: createReaderCaches(), pool };
    const replay = await readTraceReplay(repo, now, options);
    const cold = replay.snapshot;
    const warm = await readTraceSnapshot(repo, now, options);
    Object.assign(result, { raw_counts: cold.raw_counts, accounted_counts: cold.accounted_counts,
      corrupt: cold.corrupt, timing_ms: { cold: cold.timing_ms, warm: warm.timing_ms } });
    for (const key of ['traces', 'alerts', 'raw_counts', 'accounted_counts', 'orphan_facts', 'corrupt']) {
      try {
        deepStrictEqual(cold[key], warm[key]);
      } catch (error) {
        if (error.code !== 'ERR_ASSERTION') throw error;
        throw new QueryError('REPLAY_MISMATCH');
      }
    }
    Object.assign(result, { idempotent: true }, auditReplay(replay), { ok: true });
  } catch (error) {
    result.error = publicError(error);
  }
  return result;
}

async function selectDefaultActiveRepos(now, pool) {
  const activeCutoff = now - ACTIVE_WINDOW_HOURS * 3600 * 1000;
  const recent = ts => Number.isFinite(Date.parse(ts)) && Date.parse(ts) >= activeCutoff;
  const journal = await readJournal(now);
  const refs = await readRepos(now, journal);
  if (!refs.length) return [];
  const hasLiveTurns = Boolean(pool?.running && (pool.live_turns ?? []).length > 0);
  const localFacts = journal.facts.filter(f => typeof f.repo === 'string');
  const probed = await Promise.all(refs.map(async ref => {
    const isRecent = recent(ref.updated_at);
    if (isRecent && !hasLiveTurns) return { ref, active: true, status: null };
    try {
      const info = await probeRepoActivity(ref.repo, localFacts, activeCutoff);
      return { ref, active: isRecent || info.active, status: info.status };
    } catch (error) {
      if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM', 'ELOOP'].includes(error?.code)) {
        throw error;
      }
      return { ref, active: isRecent || error?.code !== 'ENOENT', status: null };
    }
  }));
  const liveRepos = new Set(hasLiveTurns
    ? pool.live_turns.map(turn => turnRepository(probed, turn)).filter(Boolean)
    : []);
  return probed.filter(item => item.active || liveRepos.has(item.ref.repo)).map(item => item.ref.repo);
}

export async function verify(path, now = Date.now(), options = {}) {
  const repos = [];
  try {
    let pool = options.pool;
    if (!pool) {
      try {
        pool = await readPool();
      } catch (error) {
        if (!(error instanceof QueryError)) throw error;
        pool = { running: false, live_turns: [], error: publicError(error) };
      }
    }
    const paths = path ? [resolve(path)] : await selectDefaultActiveRepos(now, pool);
    check(paths.length, 'NO_REPOSITORIES');
    for (const repo of paths) repos.push(await verifyRepo(repo, now, pool));
    return { ok: repos.every(r => r.ok), now, repos };
  } catch (error) {
    return { ok: false, now, repos, error: publicError(error) };
  }
}
