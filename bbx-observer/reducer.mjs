import { FlowNode, FlowEdge, DualBill, HardAlert, agySessionId, assertTopologicalDag, identifier, count, rate,
  timestamp, shortText, ruleId, signedInt, boolean, branch, handoffRound } from './projection.mjs';
import { SECURITY_DENY_THRESHOLD } from './config.mjs';

const tokens = ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens'];
const latency = ['queue_wait_ms', 'ttft_ms', 'decode_ms'];
const counters = ['step_count', 'compaction_count', 'subagent_spawns', 'approval_green', 'approval_red', 'tier_retries'];
const timings = ['setup_ms', 'exec_ms', 'postcheck_ms'];
const clean = row => Object.fromEntries(Object.entries(row).filter(([, v]) => v !== undefined));
const time = ts => Date.parse(ts);
const blocked = r => r.verdict === 'ISSUES_FOUND' || r.intent_aligned === false;
const turnKey = p => JSON.stringify([p.session_id, p.turn_id]);
const at = v => timestamp(v) ?? null;
const list = v => Array.isArray(v) ? v : [];

function totals(rows, fields, zero = []) {
  const result = {};
  for (const field of [...fields, ...zero]) {
    const valid = tokens.includes(field) || zero.includes(field) ? count : rate;
    const values = rows.map(r => valid(r[field])).filter(v => v !== undefined);
    result[field] = values.length || zero.includes(field) ? values.reduce((a, b) => a + b, 0) : null;
  }
  return result;
}

import { handoffDiagnostic } from './projection.mjs';

function unwrapInferencePart(p) {
  const src = p.event ?? p;
  const m = src.metrics ?? p.metrics;
  if (!m) return src;
  return {
    ...p, ...m, ...src,
    duration_ms: rate(src.duration_ms) ?? rate(m.duration_ms) ?? rate(p.duration_ms),
    started_at: src.started_at ?? m.started_at ?? p.started_at,
    ended_at: src.ended_at ?? m.ended_at ?? p.ended_at,
    ts: src.ts ?? m.ts ?? p.ts,
  };
}

function inference(parts, children, provider = 'codex') {
  const rows = parts.map(unwrapInferencePart);
  const sums = totals(rows, [...tokens, ...latency], counters);
  const last = rows.at(-1) ?? {};
  const subturns = [], child_turns = [], seen = new Set();
  for (const [i, part] of parts.entries()) {
    if (!identifier(part.turn_id)) continue;
    const row = rows[i];
    const duration = rate(row.duration_ms);
    const ended = at(row.ts ?? row.ended_at);
    const start = ended && duration != null ? time(ended) - duration : NaN;
    subturns.push(clean({ session_id: identifier(part.session_id), turn_id: part.turn_id,
      context_index: count(part.context_index), duration_ms: duration ?? null,
      started_at: at(row.started_at) ?? (Math.abs(start) < 8.64e15 ? new Date(start).toISOString() : null),
      ended_at: ended, ...totals([row], [...tokens, ...latency], counters) }));
    for (const child of children.get(turnKey(part)) ?? []) {
      const id = turnKey(child);
      if (seen.has(id)) continue;
      seen.add(id);
      child_turns.push(clean({ session_id: child.session_id, turn_id: child.turn_id,
        duration_ms: rate(child.duration_ms) ?? null,
        ...totals([child], [...tokens, ...latency], counters) }));
    }
  }
  return { provider, ...sums, subturns, child_turns, model: shortText(last.model) ?? null,
    effort: identifier(last.effort) ?? null, requested_tier: identifier(last.requested_tier) ?? null,
    resolved_tier: identifier(last.resolved_tier) ?? null,
    denial_rules: [...new Set(rows.flatMap(r => list(r.denial_rules)).filter(ruleId))],
    cache_hit_rate: sums.input_tokens && sums.cached_input_tokens != null && sums.cached_input_tokens <= sums.input_tokens
      ? sums.cached_input_tokens / sums.input_tokens : null,
    tok_per_sec: rate(last.tok_per_sec) ?? null,
    completeness: rows.length && rows.every(r => count(r.input_tokens) != null && count(r.output_tokens) != null &&
      (provider !== 'codex' || count(r.reasoning_tokens) != null)) ? 'complete' : 'partial' };
}

function gate(kind, verify, extra = {}) {
  const v = verify ?? {};
  return { gate_kind: kind, verify_ok: boolean(v.ok) ?? null, verify_reason: identifier(v.reason) ?? null,
    exit_code: signedInt(v.exit_code) ?? null, vacuous: boolean(v.vacuous) ?? null,
    ...totals([v], timings), ...extra };
}

function graphBuilder(trace_id) {
  const nodes = [], edges = [], alerts = { active: [], closed: [] }, denials = new Map();
  const graph = { trace_id, nodes, edges, alerts, corrupt_runs: 0, reviews: [], attempts: [],
    timing_coverage: { total: 0, preflight_gate_ms: 0, review_llm_ms: 0 } };
  function alert(code, node, closed = false) {
    const item = HardAlert({ code, trace_id, node_id: node.id, ts: node.ended_at ?? node.started_at ?? null, closed: !!closed });
    alerts[closed ? 'closed' : 'active'].push(item);
  }
  function add(kind, id, fields, metrics) {
    const exec_kind = metrics.gate_kind ? 'det' : 'llm';
    const node = FlowNode(clean({ kind, id, trace_id, exec_kind, ...fields, [exec_kind + '_metrics']: metrics }));
    nodes.push(node);
    if (metrics.approval_red && !node.non_billing_ref) deny(node, node.session_id, metrics.approval_red);
    return node;
  }
  function deny(node, session, n) {
    const id = session ?? node.id;
    denials.set(id, { node, n: (denials.get(id)?.n ?? 0) + n });
  }
  function edge(from, to, kind, extra = {}) {
    edges.push(FlowEdge(clean({ from: from.id, to: to.id, kind, ...extra })));
  }
  function finish() {
    for (const { node, n } of denials.values()) if (n >= SECURITY_DENY_THRESHOLD) alert('SECURITY_DENY', node);
    const billed = nodes.filter(n => !n.non_billing_ref);
    graph.bill = DualBill({ llm: totals(billed.flatMap(n => n.llm_metrics ? [n.llm_metrics] : []), [...tokens, ...latency], counters),
      det: totals(billed.flatMap(n => n.det_metrics ? [n.det_metrics] : []), [...timings, 'child_gate_ms']) });
    assertTopologicalDag(graph);
    return graph;
  }
  return { graph, add, edge, alert, deny, finish };
}

function reviewNodes(g, row, children) {
  const result = [];
  for (const r of row.reviews) {
    const id = `${row.instance_id}:r${r.round}`;
    const fields = { instance_id: row.instance_id, round: r.round, started_at: at(r.started_at), ended_at: at(r.ended_at),
      detail_key: `review:${row.instance_id}/${r.round}` };
    const pre = g.add('review_preflight', 'review_preflight:' + id, fields,
      gate('review_preflight', { exec_ms: r.preflight_gate_ms }));
    let end = pre;
    if (r.mode !== 'gate_only_skip') {
      const e = r.event;
      const inf = inference(e ? [e] : [], children);
      end = g.add('review_infer', 'review_infer:' + id, { ...fields,
        started_at: fields.started_at ?? inf.subturns[0]?.started_at ?? null,
        ended_at: fields.ended_at ?? inf.subturns[0]?.ended_at ?? null,
        status: blocked(r) ? 'blocked' : 'passed',
        session_id: identifier(e?.session_id), turn_id: identifier(e?.turn_id), fact_ids: e ? [e.fact_id] : [] }, inf);
      g.edge(pre, end, 'review_input', { artifact_id: identifier(r.reviewed_sha) });
    }
    if (blocked(r)) g.alert('UNRESOLVED_BLOCK', end, row.merge || r !== row.reviews.at(-1));
    const coverage = g.graph.timing_coverage;
    coverage.total++;
    for (const k of ['preflight_gate_ms', 'review_llm_ms']) if (count(r[k]) != null) coverage[k]++;
    g.graph.reviews.push({ instance_id: row.instance_id, round: r.round, reviewed_sha: identifier(r.reviewed_sha) ?? null,
      preflight_gate_ms: count(r.preflight_gate_ms) ?? null, review_llm_ms: count(r.review_llm_ms) ?? null,
      verdict: identifier(r.verdict) ?? null, intent_aligned: boolean(r.intent_aligned) ?? null });
    result.push({ r, pre, end });
  }
  return result;
}

function roundOutcome(row, unknown, lease, superseded = false) {
  if (row.turn == null && !unknown && (
    ['SLICE_RECAST', 'SUPERSEDED_LEGACY_CANDIDATE'].includes(row.reason) ||
    (row.ended_at != null && ((lease?.state === 'ABORTED' && row.lease_id != null &&
      row.generation != null && row.lease_id === lease.lease_id && row.generation === lease.generation) ||
      (row.state === 'started' && row.owner_pid == null && (!lease || lease.state === 'ABORTED')))) ||
    (superseded && row.state === 'started' && row.ended_at == null && row.ok == null))) {
    return 'cancelled';
  }
  if (unknown) return 'unknown';
  if (row.turn?.exit_code === 130 && !row.pinned_oid) return 'cancelled';
  const verify = row.local_verify ?? row.verify;
  const settled = row.state === 'finished' || row.state === 'failed' || row.ended_at != null ||
    (row.state == null && row.ok != null) || superseded;
  if (row.fence_ok === false || verify?.ok === false || row.turn?.ok === false ||
      [row.reason, row.turn?.reason].some(v => v?.toUpperCase?.() === 'TURN_LOOP_BREAKER')) return 'failed';
  if (settled && row.ok === false && (row.worker_state ?? row.turn?.worker_state) === 'blocked') return 'blocked';
  if (row.state === 'failed' || (settled && row.ok === false)) return 'failed';
  return settled ? 'finished' : 'pending';
}

function materializeRounds(g, run, wave, owner, children, failedLocalGates = null) {
  const gates = new Map();
  const absorbed = new Set();
  for (const pub of run.publications ?? [run.landed ?? run.partial_landed]) {
    for (const [sid, oid] of Object.entries(pub?.slice_heads ?? {})) {
      if (identifier(oid)) absorbed.add(sid);
    }
  }
  for (const part of run.rounds) {
    const { row, slice_id, round, unknown } = part;
    const suffix = `${run.run_id}:${slice_id}:r${round}`;
    const fields = { instance_id: run.instance_id, run_id: run.run_id, slice_id, round,
      started_at: at(row.started_at), ended_at: unknown ? null : at(row.ended_at),
      detail_key: `slice:${run.run_id}/${slice_id}/${round}` };
    const status = roundOutcome(row, unknown, part.lease, part.superseded === true);
    const previous = gates.get(slice_id);
    let origin = previous ?? wave, label = previous ? 'rework_r1' : 'map_slice';
    if (part.infer) {
      const last = part.subturns.at(-1);
      const metrics = inference(part.subturns, children);
      metrics.tier_retries = part.tier_retries;
      const infer = g.add('worker_infer', 'worker_infer:' + suffix, { ...fields,
        session_id: identifier(last?.session_id), turn_id: identifier(last?.turn_id),
        status: ['unknown', 'blocked', 'cancelled'].includes(status) ? status :
          row.turn ? 'finished' : status === 'pending' ? 'in_flight' : status,
        fact_ids: part.events.map(e => e.fact_id) }, metrics);
      g.edge(origin, infer, label);
      origin = infer;
      label = 'edits';
      for (const attempt_id of part.startedIds) g.graph.attempts.push({ node_id: infer.id, attempt_id });
    }
    const verify = row.local_verify ?? row.verify;
    const loop = [row.reason, row.turn?.reason].some(v => v?.toUpperCase?.() === 'TURN_LOOP_BREAKER');
    const local = g.add('local_gate', 'local_gate:' + suffix, { ...fields, status }, gate('local_gate', verify, {
      fence_ok: status === 'cancelled' ? null : boolean(row.fence_ok) ?? null,
      failure_class: loop ? 'TURN_LOOP_BREAKER' : identifier(row.reason ?? row.turn?.reason) ??
        (status === 'blocked' ? 'WORKER_NOT_COMPLETED' : null),
      deliverables: list(row.deliverables ?? row.turn?.deliverables).map(v => typeof v === 'string' ? v : v?.path)
        .filter(v => shortText(v) !== undefined && v.length),
      read_pins_count: (part.read_pins ?? part.lease?.read_pins ?? []).length,
      dynamic_read_pins_count: Array.isArray(row.dynamic_read_pins)
        ? new Set(row.dynamic_read_pins.map(p => p?.path).filter(p => typeof p === 'string' && p.length > 0)).size
        : Object.keys(row.dynamic_read_pins ?? {}).length }));
    g.edge(origin, local, label);
    gates.set(slice_id, local);
    gates.set(row, local);
    if (status === 'failed' || status === 'blocked') {
      if (status === 'failed') failedLocalGates?.add(local.id);
      const later = run.slices[slice_id].rounds.slice(round);
      const settledRow = r => r && (r.state === 'finished' || r.ended_at != null || r.ok != null ||
        r.fence_ok != null || r.turn?.exit_code != null || (r.local_verify ?? r.verify)?.ok != null);
      const superseded = later.some(settledRow);
      const laterSuccess = later.some(r => r?.ok === true && r.turn?.exit_code !== 130 &&
        r.fence_ok !== false && (r.local_verify ?? r.verify)?.ok !== false);
      const blocked = status === 'blocked';
      const code = blocked ? 'UNRESOLVED_BLOCK' :
        row.fence_ok === false || row.reason === 'GIT_FENCE_DENY' ? 'SECURITY_DENY' : 'HARD_EXEC_FAIL';
      g.alert(code, local, owner.merge || (blocked ? laterSuccess : superseded) ||
        absorbed.has(slice_id) || run.slices[slice_id].lease?.state === 'ABSORBED');
    }
  }
  return gates;
}

// Only the staged sources belong to the latest manual publication. The old
// cumulative prefix retains its own heads and has no inferred verification time.
function manualMembers(pub, commits) {
  if (!['handoff', 'full'].includes(pub.mode)) return null;
  const staged = new Set(list(pub.staged_checks).filter(Array.isArray).map(pair => pair[1]).filter(identifier));
  const boundary = commits.findLastIndex(c => c.landed_oid === pub.current_tip);
  if (!staged.size && boundary < 0) return null;
  return new Set(commits.filter((c, i) => i > boundary && (!staged.size || staged.has(c.source_oid)))
    .map(c => c.slice_id));
}

function replayFailure(part) {
  const { row } = part, ticket = part.recovery ?? part.lease;
  const candidate = row.pinned_oid ?? row.head_sha;
  if (ticket?.state !== 'ESCALATED' || row.ok !== true || row.fence_ok === false ||
      (row.local_verify ?? row.verify)?.ok === false || row.join_verify || row.failure_attribution ||
      !identifier(candidate) || ticket.candidate_oid !== candidate || !identifier(ticket.detail) ||
      !/^(?:(?:[A-Z]+_)*CONFLICT|EMPTY_DELTA|API_PIN_DRIFT|CANDIDATE_REBUILD_REQUIRED)$/.test(ticket.detail)) return null;
  return ticket;
}

function publicationBases(pubs, index) {
  return pubs.slice(index).map(p => p?.landed_oid).filter(identifier);
}

function publicationFailure(pub, sid, item, postBases = []) {
  const diagnostic = handoffDiagnostic(pub, sid);
  const first = pub.first_failure;
  if (diagnostic) {
    const row = handoffRound(pub, sid, item, postBases);
    const verify = diagnostic.verify ?? { ok: false, reason: diagnostic.code };
    return { failed: sid, handoff: true, attribution: diagnostic.failure_attribution ?? row?.failure_attribution,
      reason: identifier(diagnostic.code ?? verify.reason), members: [{ sid, row, verify }] };
  }
  if ((first?.slice_id ?? first) !== sid) return;
  const row = item?.rounds?.at(-1);
  if (!row) return;
  return { failed: sid, attribution: first.failure_attribution ?? row.failure_attribution,
    members: [{ sid, row, verify: row.join_verify ?? first.join_verify ?? first.verify ?? pub.group_verifies?.[sid] }] };
}

// Raw verification stays inside the kernel. The reader applies its bounded
// detail projection after checking the repository and slice grant.
export function joinVerification(run, sid, row, item) {
  if (!row) return null;
  const pubs = (run.publications ?? [run.landed ?? run.partial_landed]).filter(Boolean);
  const latest = row === item.rounds.at(-1) &&
    (!row.lease_id || !item.lease || row.lease_id === item.lease.lease_id) &&
    (row.generation == null || !item.lease || row.generation === item.lease.generation);
  for (let i = pubs.length - 1; i >= 0; i--) {
    const pub = pubs[i];
    const failure = publicationFailure(pub, sid, item, publicationBases(pubs, i));
    if (failure?.members[0].row === row && (latest || failure.handoff)) {
      return failure.members[0].verify;
    }
    if (row.join_verify != null) return row.join_verify;
    if (!latest) continue;
    const head = pub.slice_heads?.[sid];
    if (pub.commit_map?.some(c => c.slice_id === sid && c.landed_oid && (!pub.slice_heads || c.landed_oid === head))) {
      return pub.group_verifies?.[sid];
    }
    if (head && head === pub.landed_oid && (!pub.lease_id || pub.lease_id === row.lease_id)) return pub.join_verify ?? pub.verify;
  }
  return row.join_verify ?? null;
}

// commit_map orders the cumulative history. Each settled round owns its verification.
function publications(run) {
  const batches = [], failures = new Set(), absorbed = new Set();
  const landing = run.landed ?? run.partial_landed;
  const pubs = (run.publications ?? (landing ? [landing] : [])).filter(Boolean);
  for (const [pubIndex, pub] of pubs.entries()) {
    const heads = new Map(Object.entries(pub.slice_heads ?? {}));
    const commits = list(pub.commit_map).filter(c => identifier(c.landed_oid) &&
      (!pub.slice_heads || heads.get(c.slice_id) === c.landed_oid));
    const order = new Map(commits.map(c => [c.slice_id, c]));
    const current = manualMembers(pub, commits);
    const groups = new Map();
    const failed = identifier(pub.first_failure?.slice_id ?? pub.first_failure);
    function member(sid, head, source) {
      const rounds = run.slices[sid]?.rounds;
      if (!rounds?.length || sid === failed || !identifier(head)) return;
      const row = source ? rounds.findLast(r => r.pinned_oid === source) : rounds.at(-1);
      if (!row) return;
      const grouped = list(row.group_lease_ids).length && row.group_lease_ids.includes(row.lease_id);
      const finalGroup = pub.group_verifies && Object.hasOwn(pub.group_verifies, sid);
      const manual = ['full', 'handoff'].includes(pub.mode) && !row.join_verify &&
        (current ? current.has(sid) : true);
      const oid = grouped ? row.group_landed_oid : finalGroup || manual ? pub.landed_oid : head;
      if (!identifier(oid)) return;
      absorbed.add(row);
      const id = JSON.stringify([oid, grouped ? row.group_lease_ids : null]);
      if (!groups.has(id)) groups.set(id, { oid, oids: new Set([oid]), members: [], historical: oid !== pub.landed_oid,
        ts: oid === pub.landed_oid ? pub.landed_at ?? pub.ended_at : null });
      const batch = groups.get(id);
      batch.oids.add(head);
      if (batch.ts == null && row.landed_at != null) batch.ts = row.landed_at;
      const verify = row.join_verify ?? pub.group_verifies?.[sid] ??
        (head === pub.landed_oid ? pub.join_verify ?? pub.verify : null);
      groups.get(id).members.push({ sid, row, verify });
    }
    for (const [sid, head] of heads) if (!order.has(sid)) member(sid, head);
    for (const [sid, c] of order) member(sid, c.landed_oid, c.source_oid);
    batches.push(...groups.values());
    const failedSlices = new Set(Object.keys(pub.conflict_diagnostics ?? {}));
    if (failed) failedSlices.add(failed);
    const postBases = publicationBases(pubs, pubIndex);
    for (const sid of failedSlices) {
      const failure = publicationFailure(pub, sid, run.slices[sid], postBases);
      if (!failure) continue;
      const { row } = failure.members[0];
      if (row && (failures.has(row) || absorbed.has(row))) continue;
      if (row) failures.add(row);
      batches.push(failure);
    }
  }
  for (const part of run.rounds) {
    const { slice_id: sid, row } = part;
    if (failures.has(row) || absorbed.has(row)) continue;
    const ticket = replayFailure(part);
    if (!ticket && !(row.join_verify?.ok === false || row.failure_attribution)) continue;
    const failure = { failed: sid, attribution: row.failure_attribution, reason: ticket?.detail,
      members: [{ sid, row, verify: row.join_verify, ticket }] };
    const later = batches.findIndex(b => !b.failed && b.members.some(m => m.sid === sid &&
      run.slices[sid].rounds.indexOf(m.row) >= part.round));
    if (later < 0) batches.push(failure);
    else batches.splice(later, 0, failure);
  }
  return batches;
}

// A failed group check and its isolation probe may run the same command on
// different trees. Keep execution identities private to the publication.
function collectChecks(unique, member, attribution) {
  const { row, sid, verify } = member;
  const probe = attribution?.probe_failure;
  for (const [check, tree] of [[verify, attribution?.tree_oid], [probe?.verify, probe?.tree_oid]]) {
    if (!check) continue;
    const { command } = check;
    const treeId = check.tree_oid ?? tree;
    const execution = command ?? row?.spec?.verify_cmd ?? check.execution_id ?? check.batch_id ?? sid;
    const id = JSON.stringify([treeId, execution]);
    if (!unique.has(id)) unique.set(id, check);
  }
}

function publish(g, run, gates, prior, merge, wave) {
  const dispositions = merge?.instance_id === run.instance_id ? merge.slice_dispositions?.[run.run_id] : null;
  const outputs = [], batches = publications(run);
  const accepted = new Map();
  for (const batch of batches) if (!batch.failed) {
    for (const { sid, row } of batch.members) accepted.set(sid, run.slices[sid].rounds.indexOf(row));
  }
  let seq = 0;
  for (const { oid, oids, members, failed, attribution, ts, historical, reason } of batches) {
    const unique = new Map(), dates = [];
    for (const member of members) {
      const { sid, row, ticket } = member;
      if (!row) {
        collectChecks(unique, member, attribution);
        continue;
      }
      const lease = ticket ?? run.slices[sid].lease;
      const settled = lease && lease.lease_id === row.lease_id && lease.generation === row.generation &&
        ['ABSORBED', 'ESCALATED'].includes(lease.state) && Number.isFinite(lease.updated_ts) &&
        Math.abs(lease.updated_ts) < 8.64e12 ? new Date(lease.updated_ts * 1000).toISOString() : null;
      const date = settled ?? row.ended_at;
      if (at(date)) dates.push(date);
      collectChecks(unique, member, row.failure_attribution ?? attribution);
    }
    const checks = [...unique.values()];
    const contributors = list(attribution?.contributing_slices).filter(identifier);
    const slices = contributors.length ? contributors : members.map(m => m.sid);
    const node = g.add('join_gate', `join_gate:${run.run_id}:pub${++seq}`, { run_id: run.run_id,
      instance_id: run.instance_id, slice_id: failed, status: failed ? 'failed' : 'absorbed',
      ended_at: at(ts ?? dates.sort((a, b) => time(b) - time(a))[0] ?? (historical ? null : run.ended_at)) },
    gate('join_gate', checks[0] ?? (reason ? { reason } : null), { ...totals(checks, timings), contributing_slices: slices,
      failure_class: identifier(attribution?.failure_class ?? reason) ?? null, verify_ok: !failed }));
    for (const { row } of members) {
      g.edge(row ? gates.get(row) : wave, node, 'candidate', { artifact_id: identifier(row?.pinned_oid),
        failure_attribution: failed ? slices : undefined });
    }
    if (!failed) outputs.push({ node, oid, oids, landed_at: ts ?? null, prior });
    else g.alert('HARD_EXEC_FAIL', node, dispositions?.[failed] === 'coordinator_resolved' ||
      (!!members[0].row && accepted.get(failed) > run.slices[failed].rounds.indexOf(members[0].row)));
  }
  return outputs;
}

function rework(reviews, run) {
  const paths = new Set([run.prior_review, ...run.rounds.map(p => p.row.spec?.prior_review)].filter(Boolean));
  const matches = reviews.filter(({ r }) => blocked(r) && (paths.has(r.out_path) || paths.has(r.round)) &&
    (!run.created_at || !r.ended_at || time(run.created_at) >= time(r.ended_at)));
  return matches.length === 1 ? matches[0] : null;
}

function covered(output, reviews, ancestors) {
  const landed = time(output.landed_at);
  for (const [i, { r, pre }] of reviews.entries()) {
    if (output.prior && r.round <= output.prior.r.round) continue;
    const previous = reviews[i - 1]?.r;
    if (Number.isFinite(landed) && (!(landed < time(r.started_at)) ||
        (previous && !(landed > time(previous.ended_at))))) continue;
    const priorSha = identifier(r.prior_reviewed_sha);
    const priorArchived = priorSha && reviews.slice(0, i).some(item => item.r.reviewed_sha === priorSha);
    for (const oid of output.oids ?? [output.oid]) {
      if (priorArchived && (oid === priorSha || ancestors.get(priorSha)?.has(oid))) continue;
      if (oid === r.reviewed_sha || list(r.ancestor_oids).includes(oid) ||
          ancestors.get(r.reviewed_sha)?.has(oid)) return { pre, oid };
    }
  }
}

// ancestors maps reviewed SHAs to proven ancestors. Unknown ancestry never creates a reduce_join edge.
export function reduceTraceGraphs(linked, { ancestors = new Map(), corrupt_runs = 0, leases = [] } = {}) {
  const { instances, runs, delegations, events, steps, children } = linked;
  const graphs = new Map(), branches = new Map(), unknownTickets = new Set(), hostDenials = new Map();
  const failedLocalGates = new Set();
  function lost(g, node, lease) {
    if (lease.state !== 'UNKNOWN' || lease.detail === 'DEPENDENCY_WAIT') return;
    const id = JSON.stringify([lease.run_id, lease.slice_id, lease.lease_id, lease.generation]);
    if (unknownTickets.has(id)) return;
    unknownTickets.add(id);
    g.alert('LEASE_UNKNOWN', node);
  }
  function graph(id) {
    if (!graphs.has(id)) graphs.set(id, graphBuilder(id));
    return graphs.get(id);
  }
  for (const row of instances.values()) {
    const g = graph(row.trace_id), id = row.instance_id;
    const open = g.add('branch_open', 'branch_open:' + id, { instance_id: id, branch: branch(row.target_ref),
      fact_ids: row.facts, started_at: at(row.created_at) }, gate('branch_open'));
    const reviews = reviewNodes(g, row, children);
    const state = { row, g, open, reviews, outputs: [], leads: [] };
    branches.set(id, state);
    if (row.merge) {
      state.merge = g.add('merge_commit', 'merge_commit:' + id, { instance_id: id, ended_at: at(row.merged_at) },
        gate('merge_commit', null, { child_gate_ms: rate(row.merge.timing?.child_gate_ms) ?? null }));
      const last = reviews.at(-1);
      if (last && last.r.verdict === 'PASS' && last.r.intent_aligned === true && last.r.reviewed_sha === row.merge.verified_sha) {
        g.edge(last.end, state.merge, 'review_verdict', { artifact_id: row.merge.verified_sha });
      }
    }
  }
  const stepKeyCounts = new Map();
  for (const step of steps) {
    const baseKey = `${step.conv_id}\0${step.step_index}`;
    stepKeyCounts.set(baseKey, (stepKeyCounts.get(baseKey) ?? 0) + 1);
  }
  for (const step of steps) {
    const g = graph(step.trace_id), state = branches.get(step.instance_id);
    const kind = step.lead ? 'lead_orchestrate' : 'plan';
    const baseKey = `${step.conv_id}\0${step.step_index}`;
    const rawStepTs = step.step_ts ?? step.ts;
    const id = stepKeyCounts.get(baseKey) > 1 && rawStepTs
      ? `${kind}:${step.conv_id}:${step.step_index}:${rawStepTs}`
      : `${kind}:${step.conv_id}:${step.step_index}`;
    const fields = { session_id: step.conv_id, started_at: at(step.ts), fact_ids: [step.fact_id],
      instance_id: step.instance_id, detail_key: !step.boundary && linked.grants.agy.has(step.conv_id) ? 'agy:' + step.conv_id : null };
    const node = g.add(kind, id, fields, inference([step], children, 'agy'));
    if (state) {
      g.edge(state.open, node, 'contract');
      state.leads.push(node);
    }
    for (const ref of step.refs) {
      const b = branches.get(ref.instance_id);
      const pointer = b.g.add('plan', `ref:${ref.instance_id}:${id}`, { ...fields, non_billing_ref: true,
        instance_id: ref.instance_id }, { provider: 'agy', completeness: 'reference' });
      b.g.edge(pointer, b.open, 'contract', { non_billing_ref: true });
    }
  }
  for (const run of runs.values()) {
    const state = branches.get(run.instance_id), { g, reviews, open, row } = state;
    const wave = g.add('wave_dispatch', 'wave_dispatch:' + run.run_id, { run_id: run.run_id, instance_id: run.instance_id,
      started_at: at(run.created_at), fact_ids: [run.fact_id] }, gate('wave_dispatch'));
    const prior = rework(reviews, run);
    if (prior) g.edge(prior.end, wave, 'rework_r2');
    else {
      const lead = state.leads.filter(n => time(n.started_at) <= time(run.created_at)).sort((a, b) => time(b.started_at) - time(a.started_at))[0];
      g.edge(lead ?? open, wave, 'dispatch');
    }
    const gates = materializeRounds(g, run, wave, row, children, failedLocalGates);
    if (run.corrupt) {
      g.graph.corrupt_runs++;
      g.alert('CONTROL_STATE_INCOMPLETE', wave);
    } else state.outputs.push(...publish(g, run, gates, prior, row.merge, wave));
    for (const part of run.rounds) if (part.unknown) lost(g, gates.get(part.row), part.lease);
    for (const lease of run.unknown_leases) lost(g, wave, lease);
  }
  // Register child receipts before consuming any parent's inputs. An intermediate
  // branch can merge without a review of its own, regardless of iteration order.
  const delegated = new Set(delegations.map(d => d.child.instance_id));
  for (const { row, open, merge } of branches.values()) {
    const parent = branches.get(row.parent_instance_id);
    if (parent && !delegated.has(row.instance_id)) {
      parent.g.edge(parent.open, open, 'subbranch');
      if (merge && identifier(row.merge.main_after)) {
        parent.outputs.push({ node: merge, oid: row.merge.main_after, landed_at: row.merged_at ?? null });
      }
    }
  }
  for (const d of delegations) {
    const parent = branches.get(d.parent.instance_id), child = branches.get(d.child.instance_id), g = parent.g;
    g.edge(parent.open, child.open, 'delegate', { artifact_id: d.delegation_id });
    const oid = identifier(d.takeover_oid ?? d.merged_oid);
    const kind = d.takeover_oid ? 'takeover' : oid ? 'join_gate' : 'delegation';
    const node = g.add(kind, `${kind}:delegation:${d.delegation_id}`.replace('takeover:delegation:', 'takeover:'),
      { delegation_id: d.delegation_id, instance_id: d.parent.instance_id, fact_ids: [d.fact_id],
        ended_at: at(d.ended_at ?? d.updated_at), status: identifier(d.state) }, gate(kind));
    const inputs = child.merge ? [child.merge] : child.outputs.length ? child.outputs.map(o => o.node) : [child.open];
    for (const input of inputs) g.edge(input, node, 'reduce_join', { artifact_id: identifier(d.frozen_draft_sha) });
    if (oid) parent.outputs.push({ node, oid, landed_at: d.ended_at ?? null });
    if (d.unknown_child_leases > 0) g.alert('LEASE_UNKNOWN', node);
    if (['ESCALATED', 'ABORTED'].includes(d.state)) g.alert('UNRESOLVED_BLOCK', node, oid || parent.merge);
  }
  for (const state of branches.values()) {
    const { row, g, open, reviews, outputs, merge, leads } = state;
    const coveredReviews = new Set();
    for (const output of outputs) {
      const match = covered(output, reviews, ancestors);
      if (match) {
        coveredReviews.add(match.pre);
        g.edge(output.node, match.pre, 'reduce_join', { artifact_id: match.oid });
      } else if (merge && !reviews.length) {
        g.edge(output.node, merge, 'reduce_join', { artifact_id: output.oid });
      }
    }
    if (reviews.length) {
      for (const [idx, curr] of reviews.entries()) {
        if (coveredReviews.has(curr.pre)) continue;
        const currStart = time(curr.r.started_at);
        if (idx === 0) {
          const hasPriorOutput = outputs.some(output => {
            const landed = time(output.landed_at);
            return Number.isFinite(landed) && Number.isFinite(currStart)
              ? landed < currStart
              : !coveredReviews.size;
          });
          if (!hasPriorOutput) {
            const lead = leads.filter(n => curr.r.started_at == null || time(n.started_at) <= currStart)
              .sort((a, b) => time(b.started_at) - time(a.started_at))[0];
            g.edge(lead ?? open, curr.pre, 'reduce_join', { artifact_id: identifier(curr.r.reviewed_sha) });
          }
          continue;
        }
        const prev = reviews[idx - 1];
        const prevSha = identifier(prev.r.reviewed_sha);
        const currSha = identifier(curr.r.reviewed_sha);
        const provenFollowup = Boolean(prevSha && currSha && (
          currSha === prevSha ||
          curr.r.prior_reviewed_sha === prevSha ||
          list(curr.r.ancestor_oids).includes(prevSha) ||
          ancestors.get(currSha)?.has(prevSha)
        ));
        if (!provenFollowup) continue;
        const prevEnd = time(prev.r.ended_at);
        const hasWindowOutput = outputs.some(output => {
          const landed = time(output.landed_at);
          return Number.isFinite(landed) && Number.isFinite(currStart) &&
            landed < currStart && (!Number.isFinite(prevEnd) || landed > prevEnd);
        });
        if (!hasWindowOutput) {
          g.edge(prev.end, curr.pre, 'reduce_join', { artifact_id: currSha });
        }
      }
    } else if (merge && !outputs.length) {
      const lead = leads.filter(n => row.merged_at == null || time(n.started_at) <= time(row.merged_at))
        .sort((a, b) => time(b.started_at) - time(a.started_at))[0];
      g.edge(lead ?? open, merge, 'reduce_join', { artifact_id: identifier(row.merge.verified_sha) });
    }
  }
  for (const e of events) {
    const g = graph(e.trace_id), state = branches.get(e.instance_id);
    const kind = e.gate_failure ? 'review_preflight'
      : e.inference ? (e.failed_review ? 'review_infer' : 'exec_infer') : 'control_event';
    const id = e.gate_failure ? `rev_gate_fail:${e.instance_id}:${e.event_id}` : 'event:' + e.event_id;
    const inf = e.inference ? inference([e], children) : null;
    const codexDetail = e.inference && identifier(e.session_id) && identifier(e.turn_id) &&
      linked.grants.codex.get(e.session_id)?.allowedTurnIds.has(e.turn_id)
      ? `codex:${e.session_id}/${e.turn_id}` : undefined;
    const node = g.add(kind, id, { fact_ids: [e.fact_id],
      ...(inf?.subturns[0]?.started_at ? { started_at: inf.subturns[0].started_at } : {}),
      ended_at: at(e.ts),
      ...(e.failed_review ? { status: 'failed' } : {}),
      ...(codexDetail ? { detail_key: codexDetail } : {}),
      instance_id: e.trace_id === 'unbound_stream' ? undefined : identifier(e.instance_id),
      session_id: e.inference ? identifier(e.session_id) : undefined, turn_id: e.inference ? identifier(e.turn_id) : undefined },
    inf ?? gate(kind, { exit_code: e.exit_code }));
    if (e.gate_failure) {
      g.edge(state.open, node, 'contract');
      g.alert('HARD_EXEC_FAIL', node, state.merge || state.reviews.some(r => time(r.r.ended_at) > time(e.ts)));
    } else {
      const boundGateId = e.bound_round
        ? `local_gate:${e.bound_round.run_id}:${e.bound_round.slice_id}:${e.bound_round.round_id}`
        : null;
      const coveredByLocalGate = Boolean(boundGateId && failedLocalGates.has(boundGateId));
      if (e.failed_review && state && e.trace_id === state.g.graph.trace_id) g.edge(state.open, node, 'contract');
      if (e.action === 'pre_tool_deny' || e.anomaly_type === 'SUBAGENT_GUARD_DENY') {
        if (!agySessionId(e.session_ref)) continue;
        const session = 'host:' + e.session_ref;
        if (!hostDenials.has(session)) hostDenials.set(session, []);
        hostDenials.get(session).push({ g, node });
      } else if (e.anomaly_type === 'GIT_FENCE_DENY' && !coveredByLocalGate) g.alert('SECURITY_DENY', node);
      else if ((e.action === 'turn_failed' && e.exit_code !== 130 && e.is_anomaly !== false && !coveredByLocalGate) ||
               (e.failed_review && e.action === 'budget_rejected')) {
        g.alert('HARD_EXEC_FAIL', node);
      }
    }
  }
  // Correlation has already deduplicated physical event IDs across the repo.
  for (const strikes of hostDenials.values()) {
    if (strikes.length < SECURITY_DENY_THRESHOLD) continue;
    strikes.sort((a, b) => time(a.node.ended_at) - time(b.node.ended_at));
    const { g, node } = strikes[SECURITY_DENY_THRESHOLD - 1];
    g.alert('SECURITY_DENY', node);
  }
  const rendered = new Set([...graphs.values()].flatMap(g => g.graph.nodes.flatMap(n =>
    (n.llm_metrics?.subturns ?? []).map(turnKey))));
  for (const live of linked.live) {
    if (!identifier(live.session_id) || !identifier(live.turn_id) || rendered.has(turnKey(live))) continue;
    rendered.add(turnKey(live));
    const run = runs.get(live.run_id), g = graph(run?.trace_id ?? 'unbound_stream');
    g.add('live_turn', `live:${live.session_id}:${live.turn_id}`, { session_id: live.session_id, turn_id: live.turn_id,
      status: 'in_flight', non_billing_ref: true }, inference([live], children));
  }
  if (corrupt_runs || leases.length) {
    const g = graph('unbound_stream');
    g.graph.corrupt_runs += corrupt_runs;
    const node = g.add('control_state', 'control_state', {}, gate('control_state'));
    if (corrupt_runs) g.alert('CONTROL_STATE_INCOMPLETE', node);
    for (const lease of leases) lost(g, node, lease);
  }
  return [...graphs.values()].map(g => g.finish());
}
