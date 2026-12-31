import { CanonicalFact, OrphanFact, QueryError, agyDetailId, commitOid, detailId, identifier, localPath, positiveCount, rate } from './projection.mjs';

const mergeOid = value => commitOid(value) ?? value;
const reviewOid = value => commitOid(value) ?? identifier(value);

const time = value => Date.parse(value);
const short = value => value?.replace(/^refs\/heads\//, '');
const reviewBranch = value => typeof value === 'string' && value && !value.includes('/') ? `feat/${value}` : short(value);
const key = (...parts) => JSON.stringify(parts);
const only = rows => rows?.length === 1 ? rows[0] : undefined;
const active = (row, ts) => time(row.created_at) <= time(ts) &&
  (row.merged_at == null || time(ts) <= time(row.merged_at));
const gateFailure = p => p.action === 'review_gate_failed' ||
  (p.action === 'verify_failed' && [p.reason, p.anomaly_type].includes('REVIEW_GATE_FAILED'));
const role = p => /^guard:rpc_roles\.(review|exec|consult|worker)(?:\.|$)/.exec(p.policy_id)?.[1];
const retry = p => p.action === 'tier_retry' || p.reason === 'tier_retry';
const rejected = p => p?.action === 'budget_rejected' || [p?.reason, p?.anomaly_type, p?.failure_class].some(value =>
  ['SESSION_BUSY', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED', 'POOL_UNAVAILABLE', 'PROXY_PREFLIGHT_FAIL'].includes(String(value).toUpperCase()));
const explicitNonStart = p => p?.turn_started === false || p?.metrics?.turn_started === false;
const nonStart = p => explicitNonStart(p) || Boolean(p?.start_unknown || p?.metrics?.start_unknown);
const hasUsage = p => ['input_tokens', 'cached_input_tokens', 'output_tokens', 'reasoning_tokens'].some(k =>
  positiveCount(p?.[k]) || positiveCount(p?.metrics?.[k])) ||
  ['ttft_ms', 'decode_ms'].some(k => (rate(p?.[k]) ?? rate(p?.metrics?.[k]) ?? 0) > 0);
const hasStartedIds = p => [p?.started_attempt_ids, p?.metrics?.started_attempt_ids].some(ids =>
  Array.isArray(ids) && ids.length > 0);
const attemptContext = id => Number(/:ctx(\d+)$/.exec(id)?.[1] ?? 0);
const confirmedAttemptStartOnEvent = (p, roundStates = null) => {
  if (explicitNonStart(p)) return false;
  const sIds = p?.started_attempt_ids ?? p?.metrics?.started_attempt_ids;
  const uIds = p?.unknown_attempt_ids ?? p?.metrics?.unknown_attempt_ids ?? [];
  if (!Array.isArray(sIds) || !sIds.length) return false;
  if (!p?.correlation_id) {
    return (!Array.isArray(uIds) || uIds.length === 0) &&
      sIds.some(id => roundStates?.[id] !== 'unused');
  }
  const slot = attemptContext(p.correlation_id);
  if (sIds.includes(p.correlation_id)) {
    return !(Array.isArray(uIds) && uIds.includes(p.correlation_id)) &&
      roundStates?.[p.correlation_id] !== 'unused';
  }
  // A tier retry in the same logical context slot settles shared metrics on the tail ticket.
  return sIds.some(id => attemptContext(id) === slot &&
    !(Array.isArray(uIds) && uIds.includes(id)) && roundStates?.[id] !== 'unused');
};
const started = p => !retry(p) && !nonStart(p) && !rejected(p) &&
  (p.action === 'turn_complete' || (p.action === 'turn_failed' && p.turn_started === true));
const echo = p => p.turn_started === false || (['turn_failed', 'budget_rejected'].includes(p.action) && rejected(p) &&
  !hasStartedIds(p) && !hasUsage(p) && !positiveCount(p.step_count));

// Admission queue_wait_ms alone never proves start. Only confirmed execution or post-start expenditure meters an LLM turn.
const metered = (p, roundStates = null) => {
  if (p?.correlation_id && roundStates?.[p.correlation_id] === 'unused' && !confirmedAttemptStartOnEvent(p, roundStates)) {
    return false;
  }
  return started(p) || (!retry(p) && ['turn_failed', 'budget_rejected'].includes(p.action) &&
    !explicitNonStart(p) && (confirmedAttemptStartOnEvent(p, roundStates) || (!nonStart(p) && hasUsage(p))));
};

function append(index, id, row) {
  if (id == null || id === '') return;
  if (!index.has(id)) index.set(id, []);
  index.get(id).push(row);
}

function instanceRows(facts, orphan) {
  const instances = new Map();
  for (const fact of facts) {
    const p = fact.payload;
    const merged = fact.kind === 'occ_merge';
    const history = merged ? p.history : null;
    if (history && ['target_ref', 'instance_id', 'verified_sha'].some(k => history[k] !== p[k])) {
      orphan(fact, 'INVALID_HISTORY');
      continue;
    }
    const id = p.instance_id;
    const row = instances.get(id) ?? { instance_id: id, reviews: [], facts: [] };
    if (row.target_ref && p.target_ref !== row.target_ref) {
      orphan(fact, 'INSTANCE_CONFLICT');
      continue;
    }
    const evidence = p.gate_evidence?.instance_id === id ? p.gate_evidence : null;
    row.target_ref = p.target_ref;
    row.created_at ??= evidence?.created_at ?? history?.created_at ?? p.created_at ?? null;
    row.parent_instance_id ??= p.parent_instance_id;
    row.delegation_id ??= p.contract?.delegation_id ?? history?.delegation_id ?? null;
    const rawBaseRef = p.contract?.base_ref ?? history?.base_ref ?? p.base_ref ??
      (merged && p.dest_ref && p.dest_ref !== 'refs/heads/main' ? p.dest_ref : null);
    if (typeof rawBaseRef === 'string' && rawBaseRef && short(rawBaseRef) !== 'main') {
      row.base_ref ??= rawBaseRef.startsWith('refs/heads/') ? rawBaseRef : 'refs/heads/' + short(rawBaseRef);
    }
    row.plan ??= p.contract?.plan ?? p.plan;
    row.contract_version ??= p.contract_version ?? history?.contract_version;
    row.facts.push(fact.fact_id);
    if (merged) {
      row.merge = p;
      row.merged_at = history?.merged_at ?? p.merged_at ?? null;
    }
    const rawReviews = history?.reviews ?? p.reviews ?? [];
    const evidenceMap = p.review_evidence && typeof p.review_evidence === 'object' && !Array.isArray(p.review_evidence) &&
      Object.keys(p.review_evidence).length === rawReviews.length ? p.review_evidence : null;
    for (const review of rawReviews) {
      if (!positiveCount(review.round)) throw new QueryError('INVALID_REVIEW');
      const timing = evidence?.review_times?.[review.out_path] ?? review;
      const proof = evidenceMap?.[review.round];
      const valid = proof && ['reviewed_sha', 'main_base_sha', 'contract_version'].every(k => proof[k] === review[k]);
      const bound = valid ? proof : {};
      const entry = { ...review, instance_id: id,
        ...(review.gate_only_refresh == null && bound.gate_only_refresh != null
          ? { gate_only_refresh: bound.gate_only_refresh } : {}),
        prior_reviewed_sha: review.prior_reviewed_sha ?? bound.prior_reviewed_sha ?? null,
        mode: review.mode ?? review.review_mode ?? bound.review_mode ??
          (review.gate_only_refresh || bound.gate_only_refresh ? 'gate_only_skip' : 'trunk_final'),
        started_at: timing.started_at ?? null, ended_at: timing.ended_at ?? null,
        preflight_gate_ms: timing.preflight_gate_ms ?? null, review_llm_ms: timing.review_llm_ms ?? null };
      const previous = row.reviews.find(r => r.round === review.round);
      if (previous && ['reviewed_sha', 'verdict', 'intent_aligned'].some(k => previous[k] !== entry[k])) {
        throw new QueryError('REVIEW_CONFLICT');
      }
      if (!previous) row.reviews.push(entry);
      else for (const [k, v] of Object.entries(entry)) previous[k] ??= v;
    }
    row.reviews.sort((a, b) => a.round - b.round);
    instances.set(id, row);
  }
  return instances;
}

function connectTrees(instances, delegations, orphan) {
  const links = [];
  for (const fact of delegations) {
    const p = fact.payload;
    const parent = instances.get(p.parent_instance_id), child = instances.get(p.child_instance_id);
    if (!parent || !child || (child.parent_instance_id && child.parent_instance_id !== parent.instance_id) ||
        (p.parent_branch && short(parent.target_ref) !== short(p.parent_branch)) ||
        (p.child_branch && short(child.target_ref) !== short(p.child_branch))) {
      orphan(fact, 'DELEGATION_OWNER_MISSING');
      continue;
    }
    child.parent_instance_id = parent.instance_id;
    links.push({ ...p, fact_id: fact.fact_id, parent, child });
  }
  const byTarget = new Map();
  for (const row of instances.values()) {
    const name = short(row.target_ref);
    if (name) append(byTarget, name, row);
  }
  for (const row of instances.values()) {
    if (row.parent_instance_id || row.delegation_id || !row.base_ref) continue;
    const childName = short(row.target_ref), baseName = short(row.base_ref);
    if (!baseName || baseName === 'main' || baseName === childName || /--dep-/i.test(childName ?? '')) continue;
    const pool = (byTarget.get(baseName) ?? []).filter(cand => cand !== row);
    if (!pool.length) continue;
    const childAt = time(row.created_at), childMerged = time(row.merged_at);
    // Disambiguate reset histories: multiple base instances require finite creation timestamps on every candidate.
    if (pool.length > 1 && (!Number.isFinite(childAt) || pool.some(cand => !Number.isFinite(time(cand.created_at))))) {
      continue;
    }
    const matches = pool.filter(cand => {
      const parentAt = time(cand.created_at), parentMerged = time(cand.merged_at);
      if (Number.isFinite(parentAt) && Number.isFinite(childAt) && parentAt > childAt) return false;
      if (cand.merged_at != null && Number.isFinite(parentMerged) && Number.isFinite(childAt) && parentMerged < childAt) {
        return false;
      }
      if (cand.merged_at != null && row.merged_at != null && Number.isFinite(parentMerged) &&
          Number.isFinite(childMerged) && childMerged > parentMerged) {
        return false;
      }
      let anc = cand;
      const seen = new Set([row]);
      while (anc) {
        if (seen.has(anc)) return false;
        seen.add(anc);
        anc = instances.get(anc.parent_instance_id);
      }
      return true;
    });
    const parent = only(matches);
    if (parent) row.parent_instance_id = parent.instance_id;
  }
  for (const row of instances.values()) {
    let root = row;
    const seen = new Set();
    while (instances.has(root.parent_instance_id)) {
      if (seen.has(root)) throw new QueryError('DAG_CYCLE');
      seen.add(root);
      root = instances.get(root.parent_instance_id);
    }
    row.trace_id = 'tree:' + root.instance_id;
  }
  return links;
}

// Production review_engine writes an archived review record only on turn_complete (exit_code === 0).
// Metered failed review turns stand alone as billed execution failures and never compete for archive slots.
const archiveEligibleReview = event => role(event) === 'review' && metered(event) &&
  event.action === 'turn_complete' && (event.exit_code == null || event.exit_code === 0);

function bindReviews(instances, turns, used, orphan) {
  const candidates = new Map(), reverse = new Map();
  for (const event of turns) {
    if (!archiveEligibleReview(event)) continue;
    for (const row of instances.values()) {
      if (!active(row, event.ts) || (event.instance_id && event.instance_id !== row.instance_id) ||
          (event.branch && reviewBranch(event.branch) !== short(row.target_ref)) || (!event.instance_id && !event.branch)) continue;
      for (const review of row.reviews) {
        if (review.mode === 'gate_only_skip' || !(time(event.ts) >= time(review.started_at) - 2000 &&
            time(event.ts) <= time(review.ended_at) + 5000)) continue;
        append(candidates, event, review);
        append(reverse, review, event);
      }
    }
    if (!candidates.has(event)) candidates.set(event, []);
  }
  for (const [event, matches] of candidates) {
    used.add(event);
    const review = only(matches);
    if (review && only(reverse.get(review))) review.event = event;
    else orphan(event, matches.length ? 'AMBIGUOUS_REVIEW' : 'REVIEW_NOT_FOUND',
      review ? reverse.get(review).length : matches.length);
  }
}

function sliceTicket(run, sid, ticket) {
  return ticket && ticket.run_id === run.run_id && ticket.slice_id === sid &&
    (ticket.instance_id == null || ticket.instance_id === run.instance_id) &&
    identifier(ticket.lease_id) && positiveCount(ticket.generation);
}

const sameTicket = (ticket, row) => ticket && row && ticket.lease_id === row.lease_id &&
  ticket.generation === row.generation;

function currentLease(run, sid, item) {
  const lease = item.lease;
  if (!sliceTicket(run, sid, lease) || (item.generation != null && item.generation !== lease.generation)) return null;
  return lease;
}

function unknownLease(run, lease) {
  if (lease?.state !== 'UNKNOWN' || lease.detail === 'DEPENDENCY_WAIT') return false;
  const anchor = run.pending_f3_landing?.anchor_lease ?? run.pending_landing?.anchor_lease;
  return !(!run.corrupt && anchor?.state === 'SUBMITTED' && sliceTicket(run, lease.slice_id, anchor) && sameTicket(anchor, lease));
}

// The request receipt can contain several slice tickets. Match exactly one
// original lease, respecting the identity on each enclosing receipt record.
function openingTicket(receipt, ticket) {
  const matches = [], pending = [receipt];
  while (pending.length) {
    const record = pending.pop();
    if (!record || typeof record !== 'object') continue;
    if (['run_id', 'instance_id', 'slice_id'].some(k => record[k] != null && record[k] !== ticket[k])) continue;
    if (Object.hasOwn(record, 'lease_id')) {
      if (sameTicket(record, ticket)) matches.push(record);
      continue;
    }
    for (const value of Object.values(record)) if (value && typeof value === 'object') pending.push(value);
  }
  return only(matches);
}

// A manual continuation inherits the original fixed pins, never its pool binding.
function recoveryTicket(run, sid, item) {
  const ticket = item.recovery;
  if (!sliceTicket(run, sid, ticket) || ticket.instance_id !== run.instance_id) return null;
  const rounds = item.rounds ?? [];
  const matches = rounds.filter(row => sameTicket(ticket, row));
  const origin = only(matches);
  if (origin) return { ticket, origin, index: rounds.indexOf(origin) };
  const unstarted = ticket.state === 'ESCALATED' && identifier(ticket.detail) &&
    ['pool_instance_id', 'thread_id', 'turn_id', 'candidate_oid', 'manifest_sha256'].every(k => ticket[k] == null);
  if (matches.length || !unstarted || !openingTicket(run.request?.receipt, ticket)) return null;
  const first = rounds[0];
  if (!first || !identifier(first.lease_id) || first.lease_id === ticket.lease_id ||
      !positiveCount(first.generation) || first.generation <= ticket.generation) return null;
  return { ticket, origin: null, index: -1 };
}

function fixedPins(item, row, index, lease, recovery) {
  if (Array.isArray(lease?.read_pins) && lease.read_pins.length) return lease.read_pins;
  if (Array.isArray(row.read_pins) && row.read_pins.length) return row.read_pins;
  if (!recovery || !Array.isArray(recovery.ticket.read_pins)) return [];
  const { ticket, origin } = recovery;
  if (row === origin) return ticket.read_pins;
  if (!origin && row.generation <= ticket.generation) return [];
  if (index <= recovery.index || !identifier(row.lease_id) || !positiveCount(row.generation) ||
      row.generation < ticket.generation || row.lease_id === ticket.lease_id) return [];
  const receipt = row.request?.receipt ?? item.request?.receipt;
  if (receipt && !sameTicket(ticket, receipt) && Array.isArray(receipt.read_pins)) {
    return sameTicket(receipt, row) ? receipt.read_pins : [];
  }
  return ticket.read_pins;
}

function leaseThreadBinding(lease, round) {
  if (!lease || !detailId(lease.thread_id) || !identifier(lease.pool_instance_id)) return false;
  const attempt = lease.attempt_id;
  const prior = round.prior_turn_ids ?? round.turn?.prior_turn_ids;
  const knownAttempts = new Set([
    round.budget?.attempt_id,
    ...Object.keys(round.attempt_states ?? {}),
    ...Object.keys(round.context_attempt_states ?? {}),
    ...(prior && typeof prior === 'object' && !Array.isArray(prior) ? Object.keys(prior) : []),
  ].filter(Boolean));
  if (attempt && knownAttempts.size > 0 && !knownAttempts.has(attempt)) return false;
  return [round, round.turn, round.turn?.metrics].every(row => !row || (
    (!row.lease_id || row.lease_id === lease.lease_id) &&
    (row.generation == null || row.generation === lease.generation) &&
    (!row.pool_instance_id || row.pool_instance_id === lease.pool_instance_id) &&
    (!row.session_id || row.session_id === lease.thread_id) &&
    (!row.thread_id || row.thread_id === lease.thread_id)));
}

function workerBinding(lease, round) {
  return leaseThreadBinding(lease, round) && detailId(lease.turn_id) &&
    [round, round.turn, round.turn?.metrics].every(row => !row || (!row.turn_id || row.turn_id === lease.turn_id));
}

function confirmedDisconnect(round, lease, startedIds, context, nextContext) {
  const { turn } = round, metrics = turn.metrics ?? {};
  if (turn.turn_started === false || metrics.turn_started === false || turn.start_unknown || metrics.start_unknown) return false;
  const reason = turn.reason ?? metrics.reason ?? turn.failure_class ?? turn.anomaly_type;
  if (String(reason).toUpperCase() !== 'POOL_UNAVAILABLE' || !startedIds.length) return false;
  if (round.context_rounds != null && round.context_rounds !== nextContext) return false;
  const base = round.budget?.attempt_id;
  const finalIds = startedIds.filter(id => context(id) === nextContext);
  if (base && nextContext && !finalIds.includes(`${base}:ctx${nextContext}`)) return false;
  if (base && !nextContext && !finalIds.includes(base) &&
      !finalIds.some(id => Object.hasOwn(round.attempt_states ?? {}, id))) return false;
  return !lease.attempt_id || finalIds.includes(lease.attempt_id) ||
    (lease.attempt_id === base && startedIds.includes(base));
}

function workerRound(run, slice_id, item, round, index, byAttempt, byEvent, used, grant, current, recovery) {
  const turn = round.turn, metrics = turn?.metrics ?? {};
  const lease = index === item.rounds.length - 1 && sameTicket(current, round) ? current : null;
  const unknown = unknownLease(run, lease);
  const deterministic = ['reverify', 'replay_tree', 'edits', 'inline_edits'].includes(round.dispatch_kind) ||
    (round.spec?.edits?.length && !round.rebase_conflicts && round.dispatch_kind !== 'worker');
  const states = { ...round.attempt_states, ...round.context_attempt_states };
  const ids = new Set([...(metrics.started_attempt_ids ?? []), ...(turn?.started_attempt_ids ?? []),
    ...(round.started_attempt_ids ?? []), ...Object.keys(states).filter(id => states[id] === 'started')]);
  const startedIds = [...ids].filter(id => states[id] !== 'unused');
  const context = id => Number(/:ctx(\d+)$/.exec(id)?.[1] ?? 0);
  const prior = round.prior_turn_ids ?? turn?.prior_turn_ids ?? [];
  const executedAttempt = id => !Object.hasOwn(states, id) || ['started', 'consumed'].includes(states[id]);
  // Dictionary order carries no chronology. Array positions are logical context indices.
  const priorAttempts = Array.isArray(prior) ? [] : Object.keys(prior).filter(id =>
    executedAttempt(id) && detailId(prior[id]));
  const priorTurns = Array.isArray(prior) ? prior.map((tid, i) => [i, tid]) :
    priorAttempts.map(id => [context(id), prior[id]]).sort(([a], [b]) => a - b);
  const priorIds = new Set(priorTurns.map(([, tid]) => tid));
  const nextContext = Math.max(0, ...startedIds.map(context));
  const tiers = startedIds.filter(id => !context(id));
  // A persisted transport failure may follow confirm_start. Only the matching
  // unsettled ticket can supply its missing final rollout identity.
  const recover = lease && (lease.state === 'ACTIVE' || unknown) && workerBinding(lease, round) &&
    (!turn || (unknown && confirmedDisconnect(round, lease, startedIds, context, nextContext)));
  const resolvedTurnId = recover ? lease.turn_id : null;
  // A pool binding can precede confirmation of the next authorization. A tier
  // retry replaces the physical turn in ctx0, while a context read opens a slot.
  const authorized = Object.entries(states).filter(([id, state]) => {
    if (state !== 'authorized' || ids.has(id)) return false;
    const bound = lease?.attempt_id;
    if (bound && bound !== id && !(bound === round.budget?.attempt_id && startedIds.includes(bound))) return false;
    const n = context(id);
    if (!n) return Object.hasOwn(round.attempt_states ?? {}, id) && tiers.length > 0 &&
      nextContext === 0 && priorTurns.every(([index]) => index === 0) &&
      (!round.budget?.attempt_id || tiers.includes(round.budget.attempt_id));
    return Object.hasOwn(round.context_attempt_states ?? {}, id) && n > nextContext &&
      (round.context_rounds == null || n === round.context_rounds) &&
      (!round.budget?.attempt_id || id === `${round.budget.attempt_id}:ctx${n}`);
  });
  const pending = turn ? undefined : only(authorized)?.[0];
  const canRecover = recover && !priorIds.has(resolvedTurnId) && states[lease.attempt_id] !== 'unused' &&
    (!lease.attempt_id || states[lease.attempt_id] !== 'authorized' || pending === lease.attempt_id || !startedIds.length);
  const pendingTier = canRecover && pending != null && context(pending) === 0;
  const events = new Set();
  for (const id of new Set([...startedIds, ...priorAttempts, ...Object.keys(states), round.budget?.attempt_id])) {
    if (states[id] === 'unused') continue;
    for (const event of byAttempt.get(id) ?? []) events.add(event);
  }
  const unknownIds = new Set([
    ...(metrics.unknown_attempt_ids ?? []),
    ...(turn?.unknown_attempt_ids ?? []),
    ...Object.keys(states).filter(id => states[id] === 'unknown'),
  ]);
  const startedSlots = new Set(startedIds.filter(id => !unknownIds.has(id)).map(context));
  const allAuthIds = new Set([
    ...Object.keys(states),
    ...startedIds,
    ...(metrics.authorized_attempt_ids ?? []),
    ...(turn?.authorized_attempt_ids ?? []),
  ]);
  const lastAuthorizedSlot = allAuthIds.size ? Math.max(0, ...[...allAuthIds].map(context)) : 0;
  const terminalSlotStarted = startedSlots.has(lastAuthorizedSlot);
  const terminal = only(byEvent.get(turn?.preflight_event_id));
  const allowUnusedSlotSettlement = e => Boolean(e?.correlation_id && states[e.correlation_id] === 'unused' &&
    startedSlots.has(context(e.correlation_id)) && confirmedAttemptStartOnEvent(e, states));
  if (terminal && (!(terminal.correlation_id && states[terminal.correlation_id] === 'unused') ||
      allowUnusedSlotSettlement(terminal))) {
    events.add(terminal);
  }
  const linked = [...events].filter(e => !used.has(e) && !['review', 'exec', 'consult'].includes(role(e)) &&
    (!(e.correlation_id && states[e.correlation_id] === 'unused') || allowUnusedSlotSettlement(e)) &&
    (!e.instance_id || e.instance_id === run.instance_id) && (!e.run_id || e.run_id === run.run_id) &&
    (!e.slice_id || e.slice_id === slice_id));
  const actual = linked.filter(e => metered(e, states));
  const rejectedTurn = Boolean(turn && (rejected(turn) || rejected(metrics) || nonStart(turn)));
  const priorAttemptSet = new Set(priorAttempts);
  const terminalStartedIds = startedIds.filter(id => !priorAttemptSet.has(id) && !unknownIds.has(id));
  const hasAttemptTracking = Boolean(Object.keys(states).length || startedIds.length || priorAttempts.length ||
    unknownIds.size || (Array.isArray(prior) && prior.length > 0));
  const arrayPriorExhausted = Array.isArray(prior) && prior.length > 0 && startedIds.length <= prior.length;
  const turnMetered = Boolean(turn && !explicitNonStart(turn) && (hasAttemptTracking
    ? (!arrayPriorExhausted && (terminalStartedIds.length > 0 || terminalSlotStarted))
    : (!nonStart(turn) && hasUsage(turn))));
  const terminalContext = terminalStartedIds.length > 0
    ? Math.max(0, ...terminalStartedIds.map(context))
    : (terminalSlotStarted ? lastAuthorizedSlot : nextContext);
  const infer = !deterministic && !!(startedIds.length || actual.length || priorTurns.length || canRecover ||
    (!rejectedTurn && turn && !nonStart(turn) && !hasAttemptTracking && (turn.turn_id || hasUsage(turn))) || turnMetered);
  const subturns = new Map();
  const session = recover ? lease.thread_id : (!rejectedTurn && turn?.session_id) || round.session_id;
  const boundTicket = lease ?? (recovery?.origin === round ? recovery.ticket : null);
  const contestedSession = [turn?.reason, turn?.anomaly_type, turn?.failure_class, metrics?.reason]
    .some(v => ['SESSION_BUSY', 'POOL_BINDING_MISMATCH'].includes(String(v).toUpperCase()));
  const priorSession = session ?? (leaseThreadBinding(boundTicket, round) ? boundTicket.thread_id : null) ??
    (!boundTicket && !round.session_id && !contestedSession && priorTurns.length > 0 &&
      startedIds.length > 0 && !nonStart(turn) ? turn?.session_id : null);
  function add(n, sid, tid, event) {
    const part = subturns.get(n) ?? { context_index: n };
    if (detailId(tid)) part.turn_id = tid;
    if (detailId(sid)) part.session_id = sid;
    if (event) part.event = event;
    subturns.set(n, part);
  }
  if (infer) {
    for (const id of startedIds) add(context(id));
    for (const [n, tid] of priorTurns) {
      add(n, priorSession, tid);
      grant(priorSession, tid);
    }
    for (const e of actual) {
      const n = e === terminal ? terminalContext : context(e.correlation_id);
      const auth = started(e) && !(e.correlation_id && states[e.correlation_id] === 'unused');
      add(n, auth ? e.session_id : null, auth ? e.turn_id : null, e);
    }
    const last = Math.max(0, ...subturns.keys());
    if (canRecover) {
      const recovered = pending ? context(pending) : startedIds.length ? nextContext :
        priorTurns.length ? priorTurns.at(-1)[0] + 1 : last;
      const slot = Math.max(last, recovered);
      const occupied = subturns.get(slot);
      if (!occupied?.turn_id || occupied.turn_id === resolvedTurnId ||
          (slot === 0 && (tiers.length > 1 || pendingTier))) {
        if (occupied?.turn_id && occupied.turn_id !== resolvedTurnId) grant(occupied.session_id, occupied.turn_id);
        add(slot, lease.thread_id, resolvedTurnId);
        if (turnMetered && slot === terminalContext && !subturns.get(slot).event) {
          subturns.get(slot).metrics = metrics;
        }
      }
    } else if (turn && (turnMetered || actual.length || (!hasAttemptTracking && !rejectedTurn && turn.turn_id)) && !rejectedTurn &&
        (!turn.turn_id || !priorIds.has(turn.turn_id))) {
      const n = turnMetered ? terminalContext : Math.max(last, nextContext);
      const directTerminalStart = terminalStartedIds.some(id => context(id) === n) || (!hasAttemptTracking && n === 0);
      if (directTerminalStart || actual.some(e => e.turn_id === turn.turn_id)) {
        add(n, directTerminalStart ? session : null, directTerminalStart ? turn.turn_id : null);
      } else if (turnMetered) {
        add(n, null, null);
      }
      if (turnMetered && subturns.has(n) && !subturns.get(n).event) subturns.get(n).metrics = metrics;
    } else if (turn && turnMetered) {
      add(terminalContext, null, null);
      if (!subturns.get(terminalContext).event) subturns.get(terminalContext).metrics = metrics;
    }
    const attachedEvents = linked.filter(e => metered(e, states) || retry(e));
    for (const part of subturns.values()) grant(part.session_id, part.turn_id);
    for (const event of attachedEvents) used.add(event);
  }
  const superseded = index < item.rounds.length - 1 ||
    (positiveCount(item.generation) && positiveCount(round.generation) && round.generation < item.generation);
  return { row: round, slice_id, round: index + 1, infer, unknown: !!unknown, superseded, startedIds,
    lease, recovery: recovery?.origin === round ? recovery.ticket : null,
    read_pins: fixedPins(item, round, index, lease, recovery), audit_event_ids: [], failure_event_ids: [],
    events: infer ? linked.filter(e => metered(e, states) || retry(e)) : [], subturns: [...subturns.values()].sort((a, b) => a.context_index - b.context_index),
    tier_retries: Math.max(0, tiers.length - 1 + (pendingTier ? 1 : 0), linked.filter(retry).length) };
}

function inheritChildren(spans, codex, grant) {
  const children = new Map(), queue = [];
  for (const { payload: p } of spans) {
    const parent = key(p.session_id, p.turn_id);
    for (const child of p.child_turns ?? []) {
      if (detailId(child.session_id) && detailId(child.turn_id)) append(children, parent, child);
    }
  }
  for (const [sid, auth] of codex) for (const tid of auth.allowedTurnIds) queue.push(key(sid, tid));
  for (const parent of queue) {
    for (const child of children.get(parent) ?? []) {
      if (grant(child.session_id, child.turn_id)) queue.push(key(child.session_id, child.turn_id));
    }
  }
  return children;
}

// A cleaned merge has no contract body. Only a consistent frozen contract and
// a local branch receipt can reconnect its author's pre-branch planning step.
function recoverPlans(instances, runs, calls) {
  const frozen = new Map(), openings = new Map();
  for (const run of runs.values()) append(frozen, run.instance_id, run);
  for (const list of calls.values()) for (const call of list) {
    if (call.opening && call.verified && call.row) append(openings, call.row.instance_id, call);
  }
  for (const row of instances.values()) {
    if (row.plan || !row.merge) continue;
    const contracts = frozen.get(row.instance_id) ?? [], evidence = openings.get(row.instance_id) ?? [];
    if (!evidence.length || !contracts.some(r => localPath(r.branch_contract?.plan) && positiveCount(r.contract_version))) continue;
    const plans = new Set([...contracts.map(r => r.branch_contract?.plan), ...evidence.map(c => c.plan)].filter(Boolean));
    const versions = new Set([row.contract_version, ...contracts.map(r => r.contract_version),
      ...evidence.map(c => c.contract_version)].filter(v => v != null));
    const plan = only([...plans]), version = only([...versions]);
    if (!localPath(plan) || !positiveCount(version)) continue;
    row.plan = plan;
    row.contract_version = version;
  }
}

// An anonymous successful post_tool_bbx hook follows a verified preflight-less BBX call.
// Pair hooks only within a single verified step group when count <= group size.
function physicalCalls(list, blocked = null) {
  const bound = new Set(list.filter(c => c.transcript && c.row && c.receipt_id).map(c => c.receipt_id));
  const ordered = list.filter(c => !c.hook || c.row || !bound.has(c.receipt_id))
    .sort((a, b) => time(a.ts) - time(b.ts) ||
      ((a.step_index ?? Infinity) - (b.step_index ?? Infinity)) ||
      Number(b.transcript) - Number(a.transcript));
  const boundaryTimes = blocked
    ? [...blocked.values()].map(time).filter(Number.isFinite)
    : [];
  const groups = [];
  let current = null, lastTranscriptTs = null, lastPreflightStep = null;
  for (const call of ordered) {
    if (call.transcript) {
      const tsMs = time(call.ts);
      const eligible = Boolean(call.verified && !call.preflight_event_id && call.row?.trace_id);
      const verifiedPreflightSibling = Boolean(call.verified && call.preflight_event_id && call.step_index != null);
      const sameVerifiedStep = call.step_index != null && lastPreflightStep === call.step_index && tsMs === lastTranscriptTs;
      if (eligible) {
        if (current && !current.hooks.length && call.step_index != null && current.step_index === call.step_index) {
          current.calls.push(call);
        } else {
          const tiedWithPrior = lastTranscriptTs !== null && tsMs === lastTranscriptTs && !sameVerifiedStep;
          if (tiedWithPrior && current && !current.hooks.length) current.invalid = true;
          current = {
            calls: [call],
            hooks: [],
            step_index: call.step_index ?? null,
            trace_id: call.row.trace_id,
            tsMs,
            invalid: tiedWithPrior,
          };
          groups.push(current);
        }
      } else if (!(verifiedPreflightSibling && current && !current.hooks.length && current.step_index === call.step_index)) {
        if (current && !current.hooks.length && lastTranscriptTs !== null && tsMs === lastTranscriptTs) {
          current.invalid = true;
        }
        current = null;
      }
      lastTranscriptTs = tsMs;
      lastPreflightStep = verifiedPreflightSibling ? call.step_index : null;
      continue;
    }
    if (!call.anon_hook || !current || current.invalid) continue;
    const hookTs = time(call.ts);
    if (!(current.tsMs <= hookTs) ||
        (call.tool_name && !current.calls.some(c => c.tool_name === call.tool_name)) ||
        boundaryTimes.some(at => at > current.tsMs && at <= hookTs) ||
        (call.step_index != null && (current.step_index == null || call.step_index !== current.step_index))) {
      continue;
    }
    current.hooks.push(call);
  }
  const paired = new Set();
  for (const g of groups) {
    if (!g.invalid && g.hooks.length > 0 && g.hooks.length <= g.calls.length) {
      for (const h of g.hooks) paired.add(h);
    }
  }
  return ordered.filter(call => !paired.has(call));
}

const delegateActionRe = /^delegate_(?:open|shrink|escalate|takeover|abort)$/;

function originalTool(original) {
  if (!original) return null;
  const { kind, event } = original;
  if (kind === 'ledger_occ_op' && event.component === 'worktree_occ') {
    if (event.action === 'wait') return 'bbx_wait';
    if (event.action === 'merge_branch') return 'bbx_merge_branch';
    if (event.action === 'merge_main') return 'bbx_merge_main';
    if (event.action === 'land_batch') return 'bbx_land_batch';
    if (delegateActionRe.test(event.action)) return 'bbx_delegate';
  }
  if (kind === 'ledger_occ_op' && gateFailure(event)) return 'bbx_review';
  const command = role(event);
  if (kind === 'ledger_turn' && event.provider === 'codex' && ['exec', 'consult', 'review'].includes(command)) {
    if (command === 'exec' && event.branch === 'consult') return 'bbx_consult';
    return `bbx_${command}`;
  }
  return null;
}

function indexOccLeases(runs, instances) {
  const leases = new Map();
  function add(run, sid, lease_id, generation) {
    const row = instances.get(run.instance_id);
    if (!row || !identifier(lease_id)) return;
    const entries = leases.get(lease_id) ?? [];
    const existing = entries.find(e => e.run === run && e.slice_id === sid);
    if (!existing) {
      entries.push({ run, slice_id: sid, row, generations: new Set(positiveCount(generation) ? [generation] : []) });
      leases.set(lease_id, entries);
    } else if (positiveCount(generation)) {
      existing.generations.add(generation);
    }
  }
  for (const run of runs.values()) {
    if (run.corrupt) continue;
    for (const [sid, item] of Object.entries(run.slices ?? {})) {
      const current = currentLease(run, sid, item);
      if (current) add(run, sid, current.lease_id, current.generation);
      if (sliceTicket(run, sid, item.recovery)) add(run, sid, item.recovery.lease_id, item.recovery.generation);
      for (const r of item.rounds ?? []) if (identifier(r?.lease_id)) add(run, sid, r.lease_id, r.generation);
    }
    for (const t of run.publication_leases ?? []) {
      if (sliceTicket(run, t?.slice_id, t)) add(run, t.slice_id, t.lease_id, t.generation);
    }
    const pending = [run.request?.receipt];
    while (pending.length) {
      const rec = pending.pop();
      if (!rec || typeof rec !== 'object') continue;
      if (['run_id', 'instance_id'].some(k => rec[k] != null && rec[k] !== run[k])) continue;
      if (Object.hasOwn(rec, 'lease_id')) {
        if (identifier(rec.slice_id) && Object.hasOwn(run.slices ?? {}, rec.slice_id) &&
            identifier(rec.lease_id) && positiveCount(rec.generation)) {
          add(run, rec.slice_id, rec.lease_id, rec.generation);
        }
        continue;
      }
      for (const v of Object.values(rec)) if (v && typeof v === 'object') pending.push(v);
    }
  }
  return leases;
}

function resolveWaitTarget(p, event, row, run, instances, leasesById) {
  if (p.tool_name !== 'bbx_wait') return { ok: true, row, run };
  let resolvedRow = row, resolvedRun = run;
  if (p.lease_id || p.slice_id || p.generation != null) {
    const lease_id = p.lease_id ?? event?.lease_id;
    const sid = p.slice_id ?? event?.slice_id;
    const generation = p.generation ?? event?.generation;
    const entry = only(leasesById.get(lease_id));
    if (!entry || !identifier(lease_id) || !positiveCount(generation) || !entry.generations.has(generation)) {
      return { ok: false };
    }
    if ((sid != null && entry.slice_id !== sid) || (resolvedRun && entry.run !== resolvedRun) ||
        (resolvedRow && entry.row !== resolvedRow)) return { ok: false };
    resolvedRow = entry.row;
    resolvedRun = entry.run;
  }
  if (Array.isArray(p.pending) && p.pending.length > 0) {
    const matched = [];
    for (const lid of p.pending) {
      const entry = only(leasesById.get(lid));
      if (!entry || (p.run_id && entry.run.run_id !== p.run_id) ||
          (p.instance_id && entry.row.instance_id !== p.instance_id)) return { ok: false };
      matched.push(entry);
    }
    const trees = new Set(matched.map(e => e.row.trace_id));
    if (trees.size !== 1) return { ok: false };
    const uniqueRows = [...new Set(matched.map(e => e.row))];
    const uniqueRuns = [...new Set(matched.map(e => e.run))];
    const [traceId] = trees;
    const targetRow = only(uniqueRows) ?? instances.get(traceId.slice(5));
    if (!targetRow || (resolvedRow && resolvedRow.trace_id !== targetRow.trace_id)) return { ok: false };
    resolvedRow ??= targetRow;
    resolvedRun ??= only(uniqueRuns);
  }
  return { ok: true, row: resolvedRow, run: resolvedRun };
}

// An incomplete error frame can identify an archived issues verdict without proving a pass.
export const isTruncatedIssuesReview = p => p?.ok === false && p.truncated === true &&
  p.evidence_incomplete === true && p.verdict === 'ISSUES_FOUND';

function matchRefreshReview(p, row) {
  if (p.tool_name !== 'bbx_review' || p.preflight_event_id || !row) return null;
  if (!p.instance_id || p.instance_id !== row.instance_id) return null;
  if (p.ok === false || (p.exit_code != null && p.exit_code !== 0)) return null;
  if (p.gate_only_refresh !== true || !positiveCount(p.round)) return null;
  const sha = reviewOid(p.reviewed_sha);
  if (!sha || (p.call_branch && reviewBranch(p.call_branch) !== short(row.target_ref))) return null;
  return only((row.reviews ?? []).filter(r =>
    r.round === p.round &&
    (r.gate_only_refresh === true || r.mode === 'gate_only_skip') &&
    reviewOid(r.reviewed_sha) === sha &&
    ['verdict', 'intent_aligned', 'contract_version'].every(k =>
      p[k] == null || r[k] == null || p[k] === r[k])));
}

// Only compatible calls compete for an original event. Both ledger IDs refer
// to the same physical event, so aliases cannot authenticate two calls.
function transcriptClaims(all, originals) {
  const claims = new Map();
  for (const { kind, payload: p } of all) {
    if (kind !== 'agy_step_meta' || !p.preflight_event_id) continue;
    const original = only(originals.get(p.preflight_event_id));
    const tool = originalTool(original);
    if (p.boundary || (tool && (p.tool_name !== tool || !compatibleReceipt(p, original.event)))) continue;
    append(claims, original ?? p.preflight_event_id, p);
  }
  return claims;
}

function compatibleReceipt(p, event) {
  const fields = ['session_id', 'instance_id', 'run_id'];
  if (p.tool_name === 'bbx_wait') {
    fields.push('lease_id', 'slice_id', 'generation', 'timed_out');
    if (p.pending != null && event.pending != null && (!Array.isArray(p.pending) || !Array.isArray(event.pending) ||
        p.pending.length !== event.pending.length || p.pending.some((id, i) => id !== event.pending[i]))) return false;
  }
  if (p.tool_name === 'bbx_review') {
    if (gateFailure(event)) {
      if (event.instance_id == null && event.correlation_id != null && p.instance_id != null &&
          p.instance_id !== event.correlation_id) return false;
      if ([p.reviewed_sha, p.round, p.verdict, p.gate_only_refresh].some(v => v != null)) return false;
      if (p.reason != null && p.reason !== 'REVIEW_GATE_FAILED') return false;
    } else fields.push('reviewed_sha', 'round', 'contract_version', 'verdict', 'gate_only_refresh');
  }
  if (p.tool_name === 'bbx_delegate') {
    if (!delegateActionRe.test( event.action ?? '')) return null;
    if (p.delegate_action && event.action !== 'delegate_' + p.delegate_action) return null;
    if (!identifier(p.delegation_id) || (event.correlation_id && event.correlation_id !== p.delegation_id)) return false;
  }
  return fields.every(k => p[k] == null || event[k] == null || p[k] === event[k]);
}

function corroborateReceipt(p, original, row, run, instances, leasesById, delegateCtx = null) {
  const event = original?.event;
  if (!event || !compatibleReceipt(p, event)) return null;
  if (event.workspace_hash && p.tool_name !== 'bbx_delegate') return null;
  if (p.tool_name === 'bbx_delegate') {
    if (original.kind !== 'ledger_occ_op' || event.component !== 'worktree_occ' || !delegateActionRe.test(event.action)) {
      return null;
    }
    if (!delegateCtx || !p.repo || !delegateCtx.paths.has(p.repo) || !delegateCtx.sessionAnchored) return null;
    if (p.ok === false ? (event.exit_code ?? 0) === 0 : (event.exit_code ?? 0) !== 0) return null;
    if (!identifier(p.delegation_id) || (event.correlation_id && event.correlation_id !== p.delegation_id)) return null;
    const d = only((delegateCtx.links ?? []).filter(item => item.delegation_id === p.delegation_id));
    if (!d?.parent || !d?.child) return null;
    if (p.parent_instance_id !== d.parent.instance_id || p.child_instance_id !== d.child.instance_id) return null;
    if (!positiveCount(p.delegation_generation) || p.delegation_generation > d.generation) return null;
    if (p.parent_branch && reviewBranch(p.parent_branch) !== short(d.parent.target_ref)) return null;
    if (p.child_branch && reviewBranch(p.child_branch) !== short(d.child.target_ref)) return null;
    if (p.call_branch) {
      const expectedBranch = event.action === 'delegate_open' ? short(d.parent.target_ref) : short(d.child.target_ref);
      if (reviewBranch(p.call_branch) !== expectedBranch) return null;
    }
    const targetRow = event.action === 'delegate_open' || event.action === 'delegate_takeover' ? d.parent : d.child;
    return { ok: true, row: targetRow, run };
  }
  if (p.tool_name === 'bbx_merge_branch' || p.tool_name === 'bbx_merge_main') {
    if (original.kind !== 'ledger_occ_op' || event.component !== 'worktree_occ' ||
        event.action !== p.tool_name.slice(4) || (event.exit_code ?? 0) !== 0) {
      return null;
    }
    const targetBranch = p.target_ref ?? p.call_branch ?? event.branch;
    const targetSha = mergeOid(p.verified_sha ?? event.verified_sha);
    const targetRow = row ?? (targetBranch && targetSha
      ? only([...instances.values()].filter(r => r.merge && mergeOid(r.merge.verified_sha) === targetSha &&
          short(r.target_ref) === reviewBranch(targetBranch)))
      : null);
    if (!targetRow?.merge) return null;
    if (p.instance_id && targetRow.instance_id !== p.instance_id) return null;
    if (targetSha && targetRow.merge.verified_sha && mergeOid(targetRow.merge.verified_sha) !== targetSha) return null;
    if (targetBranch && short(targetRow.target_ref) !== reviewBranch(targetBranch)) return null;
    if (p.tool_name === 'bbx_merge_main'
      ? (targetRow.merge.dest_ref && short(targetRow.merge.dest_ref) !== 'main')
      : (targetRow.merge.dest_ref && short(targetRow.merge.dest_ref) === 'main')) {
      return null;
    }
    return { ok: true, row: targetRow, run };
  }
  if ((p.instance_id && !row) || (p.run_id && (!run || (row && run.instance_id !== row.instance_id)))) return null;
  if (p.tool_name === 'bbx_wait') {
    const waitTarget = resolveWaitTarget(p, event, row, run, instances, leasesById);
    if (!waitTarget.ok) return null;
    return waitTarget;
  }
  if (p.tool_name === 'bbx_review') {
    if (original.kind === 'ledger_occ_op' && gateFailure(event)) {
      const eventInstanceId = event.instance_id ?? event.correlation_id;
      const targetRow = row ?? instances.get(eventInstanceId);
      if (!targetRow || !eventInstanceId || targetRow.instance_id !== eventInstanceId || !active(targetRow, event.ts) ||
          (p.call_branch && reviewBranch(p.call_branch) !== short(targetRow.target_ref))) {
        return null;
      }
      return { ok: true, row: targetRow, run };
    }
    if ((p.ok === false && !isTruncatedIssuesReview(p)) || event.action !== 'turn_complete') {
      if (p.verdict != null || p.round != null || p.reviewed_sha != null || p.gate_only_refresh != null ||
          p.intent_aligned != null) return null;
      const targetRow = row ?? (event.instance_id ? instances.get(event.instance_id) : null) ??
        (event.branch ? only([...instances.values()].filter(r => short(r.target_ref) === reviewBranch(event.branch) && active(r, event.ts))) : null);
      if (!targetRow || !active(targetRow, event.ts) || (p.instance_id && p.instance_id !== targetRow.instance_id) ||
          (p.call_branch && reviewBranch(p.call_branch) !== short(targetRow.target_ref))) return null;
      return { ok: true, row: targetRow, run };
    }
    if (row && p.call_branch && reviewBranch(p.call_branch) !== short(row.target_ref)) return null;
    if (p.instance_id || p.reviewed_sha || p.round != null || p.verdict || p.intent_aligned != null) {
      if (!row) return null;
      const review = only(row.reviews.filter(r => r.event?.event_id === event.event_id));
      if (!review || ['round', 'verdict', 'intent_aligned', 'contract_version', 'gate_only_refresh'].some(k =>
        p[k] != null && review[k] != null && p[k] !== review[k])) return null;
      if (p.reviewed_sha != null && reviewOid(review.reviewed_sha) !== reviewOid(p.reviewed_sha)) return null;
    }
  }
  return { ok: true, row, run };
}

function bindAgy(all, local, instances, links, runs, agy, orphan) {
  const headers = new Map(), calls = new Map(), owners = new Map(), seen = new Set();
  const steps = [], rows = [...instances.values()], receipts = new Map(), plans = new Map();
  const pointers = new Map(), originals = new Map(), metadata = new Map();
  const leasesById = indexOccLeases(runs, instances);
  for (const f of all) {
    const p = f.payload;
    if ((f.kind === 'ledger_turn' || f.kind === 'ledger_occ_op') &&
        (!p.workspace_hash || (f.kind === 'ledger_occ_op' && p.component === 'worktree_occ' && delegateActionRe.test(p.action)))) {
      const event = { ...p.metrics, ...p, ts: f.ts ?? p.ts };
      const ids = f.kind === 'ledger_turn' ? [event.event_id, event.preflight_event_id] : [event.event_id];
      for (const eventId of new Set(ids)) append(originals, eventId, eventId === event.event_id ?
        { repo: f.repo, kind: f.kind, event } : originals.get(event.event_id).at(-1));
    }
    if (f.kind === 'agy_step_meta' && local.paths.has(f.repo)) append(metadata, key(p.conv_id, p.step_index), p);
    if (f.kind === 'agy_header') append(headers, p.conv_id, p);
    const runtime = p.component === 'runtime_hook' && p.provider !== 'codex' &&
      ['post_tool_bbx', 'stop_check'].includes(p.action);
    if (f.kind === 'ledger_agy_step' || p.provider === 'agy' || runtime) {
      const id = p.conv_id ?? p.conversation_id;
      if (!id) continue;
      if (!owners.has(id)) owners.set(id, new Set());
      owners.get(id).add(f.repo);
      if (runtime && p.workspace) owners.get(id).add(p.workspace);
      if (p.action === 'post_tool_bbx') {
        if (p.preflight_event_id) append(receipts, key(id, p.preflight_event_id), f.repo);
        // A local post hook can anchor a deduplicated call even when the
        // producer supplied no explicit session_pointer marker.
        else if (local.paths.has(f.repo) && (runtime || f.kind === 'ledger_hook') &&
            p.target_known !== false && (p.exit_code == null || p.exit_code === 0)) append(pointers, id, p);
      }
      if (runtime && p.action === 'stop_check' && local.paths.has(f.repo) && p.exit_code === 0) {
        const plan = p.plan ?? p.plan_path;
        if (localPath(plan) && plan.split('/').at(-2) === id) append(plans, id, { plan, ts: f.ts });
      }
    }
  }
  const boundaries = new Map(), conflicts = new Map(), expected = new Map(), verifiedCalls = new Map(), stepTimes = new Map();
  function markBoundary(id, index, stamp, conflict = false) {
    if (!Number.isSafeInteger(index) || index < 0) return;
    if (!boundaries.has(id)) boundaries.set(id, new Map());
    boundaries.get(id).set(index, stamp ?? stepTimes.get(key(id, index)));
    if (conflict) {
      if (!conflicts.has(id)) conflicts.set(id, new Set());
      conflicts.get(id).add(index);
    }
  }
  for (const f of all) {
    const p = f.payload;
    if (f.kind === 'ledger_agy_step') stepTimes.set(key(p.conv_id, p.step_index), p.step_ts ?? p.metrics?.created_at ?? f.ts);
  }
  for (const [id, list] of headers) for (const header of list) {
    const conflictSet = new Set(Array.isArray(header.conflict_steps) ? header.conflict_steps : []);
    if (Array.isArray(header.boundary_steps)) {
      for (const index of header.boundary_steps) markBoundary(id, index, undefined, conflictSet.has(index));
    }
    for (const index of conflictSet) markBoundary(id, index, undefined, true);
  }
  function expand(f) {
    const p = f.payload;
    if (f.kind !== 'agy_step_meta' || !Array.isArray(p.bbx_calls)) return [f];
    return p.bbx_calls.map(call => ({ ...f, payload: { conv_id: p.conv_id, step_index: p.step_index,
      created_at: p.created_at, ...call, multi_call: true } }));
  }
  const expanded = all.flatMap(expand);
  const claims = transcriptClaims(expanded, originals);
  const refreshClaims = new Map();
  for (const { kind, payload: p } of expanded) {
    if (kind !== 'agy_step_meta' || p.boundary || p.preflight_event_id || p.tool_name !== 'bbx_review') continue;
    const targetRow = instances.get(p.instance_id);
    const matched = matchRefreshReview(p, targetRow);
    if (matched) append(refreshClaims, key(targetRow.instance_id, matched.round), p);
  }
  for (const f of expanded) {
    if (!local.paths.has(f.repo)) continue;
    const p = f.payload;
    if (f.kind === 'agy_step_meta') {
      if (p.boundary || metadata.get(key(p.conv_id, p.step_index))?.length !== 1) {
        markBoundary(p.conv_id, p.step_index, p.created_at, Boolean(p.conflict));
        continue;
      }
      if (boundaries.get(p.conv_id)?.has(p.step_index)) continue;
      if (p.multi_call || p.preflight_event_id) append(expected, key(p.conv_id, p.step_index), p);
    }
    if (!['agy_step_meta', 'ledger_hook', 'ledger_occ_op'].includes(f.kind) || p.provider === 'codex' ||
        p.component === 'codex_hook' || p.action === 'stop_check' || p.session_pointer === true) continue;
    const id = p.conv_id ?? p.conversation_id;
    if (!id || !(p.tool_name?.startsWith('bbx_') || p.action === 'post_tool_bbx' || f.kind === 'ledger_occ_op')) continue;
    const transcript = f.kind === 'agy_step_meta';
    const candidates = p.preflight_event_id ? originals.get(p.preflight_event_id) : undefined;
    const original = only(candidates), tool = originalTool(original);
    let run = runs.get(p.run_id ?? (transcript ? original?.event.run_id : undefined));
    if (run && p.instance_id && run.instance_id !== p.instance_id) continue;
    const originalInstanceId = original?.event.instance_id ??
      (original && gateFailure(original.event) ? original.event.correlation_id : undefined);
    let row = instances.get(p.instance_id ?? run?.instance_id ?? (transcript ? originalInstanceId : undefined));
    const receipt = receipts.get(key(id, p.preflight_event_id));
    if (receipt && !receipt.every(path => local.paths.has(path))) {
      if (transcript && Number.isSafeInteger(p.step_index)) markBoundary(id, p.step_index, p.created_at, true);
      continue;
    }
    // A deduplicated runtime hook retains the conversation and target, but
    // carries no preflight ID. The transcript must supply the missing proof.
    const pointer = transcript && (pointers.get(id) ?? []).some(h =>
      (!h.tool_name?.startsWith('bbx_') || h.tool_name === p.tool_name) &&
      (!h.session_id || !p.session_id || h.session_id === p.session_id));
    if (transcript && candidates && (!original || !local.paths.has(original.repo))) {
      if (candidates.some(c => !local.paths.has(c.repo)) && Number.isSafeInteger(p.step_index)) {
        markBoundary(id, p.step_index, p.created_at, true);
      }
      continue;
    }
    if (transcript && p.preflight_event_id) {
      if (only(claims.get(original ?? p.preflight_event_id)) !== p) continue;
      if (original) {
        if (tool !== p.tool_name && (tool || ['bbx_wait', 'bbx_review', 'bbx_exec', 'bbx_consult', 'bbx_delegate'].includes(p.tool_name))) continue;
        const hdr = only(headers.get(id));
        const hasAuthLock = Boolean(hdr?.lock && local.paths.has(hdr.lock.repo) && (() => {
          const hTs = hdr.headerAt ?? hdr.created_at ?? all.find(x => x.payload === hdr)?.ts;
          const lockedRow = only(rows.filter(r => short(r.target_ref) === hdr.lock.branch && active(r, hTs)));
          if (!lockedRow) return false;
          if (hdr.lock.role === 'squad_lead') return true;
          if (hdr.lock.role !== 'deputy') return false;
          const d = links.find(item => item.delegation_id === hdr.lock.delegation_id && item.child === lockedRow);
          return Boolean(d && short(d.parent.target_ref) === hdr.lock.parent_branch &&
            positiveCount(hdr.lock.generation) && hdr.lock.generation <= d.generation &&
            time(d.created_at) <= time(hTs) && (d.ended_at == null || time(hTs) <= time(d.ended_at)));
        })());
        const hasLocalReceipt = Boolean(receipt?.length && receipt.every(path => local.paths.has(path)));
        const corroborated = corroborateReceipt(p, original, row, run, instances, leasesById, {
          paths: local.paths, links, sessionAnchored: hasAuthLock || pointer || hasLocalReceipt,
        });
        if (!corroborated) continue;
        row = corroborated.row;
        run = corroborated.run;
      } else {
        if (!receipt) continue;
        // Branch and submit hooks carry their own OCC-backed instance identity.
        // A hook alone cannot bind a missing model turn or wait ticket to a tree.
        if (['bbx_wait', 'bbx_review', 'bbx_exec', 'bbx_consult', 'bbx_delegate'].includes(p.tool_name)) row = undefined;
        else if ((p.run_id && !run) || (p.instance_id && !row)) continue;
      }
    } else if (transcript) {
      if (p.tool_name === 'bbx_status' || p.tool_name === 'bbx_help') {
        row = undefined;
        run = undefined;
      } else if (['bbx_exec', 'bbx_consult', 'bbx_delegate'].includes(p.tool_name)) {
        continue;
      } else if (p.tool_name === 'bbx_wait') {
        if (!(p.lease_id || p.pending?.length)) continue;
        const waitTarget = resolveWaitTarget(p, null, row, run, instances, leasesById);
        if (!waitTarget.ok) continue;
        row = waitTarget.row;
        run = waitTarget.run;
      } else if (p.tool_name === 'bbx_review') {
        const matchedRefresh = matchRefreshReview(p, row);
        const refreshing = Boolean(matchedRefresh &&
          only(refreshClaims.get(key(row.instance_id, matchedRefresh.round))) === p);
        if (!refreshing) continue;
      } else if (['bbx_run', 'bbx_reverify', 'bbx_update_spec', 'bbx_recast', 'bbx_lead'].includes(p.tool_name)) {
        if (p.ok === false || (p.exit_code != null && p.exit_code !== 0) || !row ||
            (p.run_id && (!run || (p.slice_id && !Object.hasOwn(run.slices ?? {}, p.slice_id))))) {
          continue;
        }
      }
    }
    if (transcript && !row && (p.tool_name === 'bbx_merge_branch' || p.tool_name === 'bbx_merge_main') &&
        !p.instance_id && (p.target_ref || p.call_branch) && p.verified_sha) {
      const targetSha = mergeOid(p.verified_sha);
      row = only(rows.filter(r => r.merge && mergeOid(r.merge.verified_sha) === targetSha &&
        short(r.target_ref) === reviewBranch(p.target_ref ?? p.call_branch)));
    }
    const eventMatch = pointer && tool != null && tool === p.tool_name;
    const opening = p.tool_name === 'bbx_branch' && !!p.instance_id && p.instance_id === row?.instance_id &&
      (p.exit_code == null || p.exit_code === 0) && (!p.branch || reviewBranch(p.branch) === short(row.target_ref)) &&
      (!p.target_ref || short(p.target_ref) === short(row.target_ref));
    if (transcript && p.tool_name === 'bbx_branch' && !opening) continue;
    const isMergeTool = p.tool_name === 'bbx_merge_branch' || p.tool_name === 'bbx_merge_main';
    const merging = isMergeTool && !!row?.merge &&
      (!p.instance_id || p.instance_id === row.instance_id) &&
      (!p.verified_sha || !row.merge.verified_sha || mergeOid(row.merge.verified_sha) === mergeOid(p.verified_sha)) &&
      (!p.call_branch || reviewBranch(p.call_branch) === short(row.target_ref)) &&
      (p.tool_name === 'bbx_merge_main'
        ? (!row.merge.dest_ref || short(row.merge.dest_ref) === 'main')
        : (!row.merge.dest_ref || short(row.merge.dest_ref) !== 'main')) &&
      (p.exit_code == null || p.exit_code === 0);
    if (transcript && isMergeTool && !merging) continue;
    const hook = p.action === 'post_tool_bbx';
    const verified = !!row || !!receipt || !!eventMatch || (f.kind === 'ledger_hook' && hook);
    if (transcript && verified && (p.multi_call || p.preflight_event_id)) {
      append(verifiedCalls, key(id, p.step_index), { row, run });
    }
    const anon_hook = hook && !row && !p.instance_id && !p.run_id && !p.preflight_event_id &&
      p.exit_code === 0 && p.target_known !== false &&
      (!p.tool_name || !['bbx_status', 'bbx_help'].includes(p.tool_name));
    const callTs = p.step_ts ?? p.created_at ?? f.ts;
    append(calls, id, { row, ts: callTs, tsMs: time(callTs), step_index: p.step_index,
      verified, plan: p.plan ?? p.plan_path, transcript, opening, merging, anon_hook, hook,
      tool_name: p.tool_name, contract_version: p.contract_version, preflight_event_id: p.preflight_event_id,
      receipt_id: receipt?.length === 1 ? p.preflight_event_id : null });
  }
  for (const [physical, requests] of expected) {
    const matches = verifiedCalls.get(physical) ?? [];
    const p = requests[0];
    const isLocked = Boolean(only(headers.get(p.conv_id))?.lock);
    const missingTarget = matches.length !== requests.length || (requests.length > 1 && matches.some(m => !m.row));
    const lockedCrossTree = isLocked && requests.length > 1 &&
      matches.some(m => !m.row || m.row.trace_id !== matches[0]?.row?.trace_id);
    if (missingTarget || lockedCrossTree) {
      markBoundary(p.conv_id, p.step_index, p.created_at);
    }
  }
  for (const [id, list] of calls) {
    const blocked = boundaries.get(id);
    calls.set(id, physicalCalls(list.filter(c => !blocked?.has(c.step_index)), blocked));
  }
  recoverPlans(instances, runs, calls);
  for (const [id, list] of headers) {
    const header = only(list), lock = header?.lock;
    if (!header || !agyDetailId(id)) continue;
    const repos = owners.get(id);
    const shared = !repos || [...repos].some(repo => !local.paths.has(repo));
    const blocked = boundaries.get(id);
    const allowedSteps = new Set((calls.get(id) ?? []).filter(c => c.transcript && c.verified && !blocked?.has(c.step_index))
      .map(c => c.step_index).filter(Number.isSafeInteger));
    if (lock && local.paths.has(lock.repo)) {
      const ts = header.headerAt ?? header.created_at ?? all.find(f => f.payload === header)?.ts;
      const row = only(rows.filter(r => short(r.target_ref) === lock.branch && active(r, ts)));
      if (!row) continue;
      if (lock.role === 'deputy') {
        const d = links.find(d => d.delegation_id === lock.delegation_id && d.child === row);
        if (!d || short(d.parent.target_ref) !== lock.parent_branch || !positiveCount(lock.generation) ||
            !(lock.generation <= d.generation) || !(time(d.created_at) <= time(ts)) ||
            (d.ended_at != null && !(time(ts) <= time(d.ended_at)))) continue;
      } else if (lock.role !== 'squad_lead') continue;
      agy.set(id, { full: !blocked?.size && (!repos || !shared) && header.single_repo !== false,
        allowedSteps, instance_id: row.instance_id });
    } else if (header.kind === 'coordinator' && repos && [...repos].some(repo => local.paths.has(repo))) {
      agy.set(id, { full: !blocked?.size && !shared && header.single_repo === true, allowedSteps });
    }
  }
  const stepIndexCounts = new Map();
  const seenForCount = new Set();
  for (const fact of local.filter(f => f.kind === 'ledger_agy_step')) {
    const p = fact.payload, id = p.conv_id, rawTs = p.step_ts ?? p.metrics?.created_at ?? fact.ts ?? null;
    const phys = key(id, rawTs, p.step_index);
    if (seenForCount.has(phys)) continue;
    seenForCount.add(phys);
    const idxKey = key(id, p.step_index);
    stepIndexCounts.set(idxKey, (stepIndexCounts.get(idxKey) ?? 0) + 1);
  }
  for (const fact of local.filter(f => f.kind === 'ledger_agy_step')) {
    const p = fact.payload, id = p.conv_id;
    const rawTs = p.step_ts ?? p.metrics?.created_at ?? fact.ts ?? null;
    const ts = rawTs ?? fact.ts;
    const tsMs = time(ts);
    const physical = key(id, rawTs, p.step_index);
    if (seen.has(physical)) { orphan(fact, 'DUPLICATE_STEP'); continue; }
    seen.add(physical);
    const sharedStepIndex = (stepIndexCounts.get(key(id, p.step_index)) ?? 0) > 1;
    const barriers = boundaries.get(id);
    const lockConflicts = conflicts.get(id);
    const boundary = barriers?.has(p.step_index) ?? false;
    function crosses(c) {
      if (boundary) return true;
      if (!barriers) return false;
      for (const [index, stamp] of barriers) {
        if (Number.isSafeInteger(c.step_index)) {
          if (index >= Math.min(p.step_index, c.step_index) && index <= Math.max(p.step_index, c.step_index)) return true;
        } else {
          const at = time(stamp);
          if (!Number.isFinite(at) || !Number.isFinite(c.tsMs) ||
              (at >= Math.min(tsMs, c.tsMs) && at <= Math.max(tsMs, c.tsMs))) return true;
        }
      }
      return false;
    }
    const auth = agy.get(id);
    const lockRevoked = lockConflicts && [...lockConflicts].some(index => index <= p.step_index);
    const list = (calls.get(id) ?? []).filter(c => !crosses(c));
    const direct = Number.isSafeInteger(p.step_index)
      ? list.filter(c => c.step_index === p.step_index && (!sharedStepIndex || (c.transcript && c.ts === rawTs)))
      : [];
    const ambiguousStep = sharedStepIndex && !direct.length;
    const lead = boundary || lockRevoked || ambiguousStep ? null : instances.get(auth?.instance_id);
    const sameCallStep = (a, b) => (Number.isSafeInteger(a.step_index) || Number.isSafeInteger(b.step_index))
      ? a.step_index === b.step_index : a.tsMs === b.tsMs;
    const beforeAnchor = ambiguousStep ? null : list.findLast(c => c.tsMs < tsMs || (c.tsMs === tsMs &&
      (!Number.isSafeInteger(c.step_index) || !Number.isSafeInteger(p.step_index) || c.step_index <= p.step_index)));
    const afterAnchor = ambiguousStep ? null : list.find(c => c.tsMs > tsMs || (c.tsMs === tsMs &&
      (!Number.isSafeInteger(c.step_index) || !Number.isSafeInteger(p.step_index) || c.step_index >= p.step_index)));
    const beforeGroup = beforeAnchor ? list.filter(c => sameCallStep(c, beforeAnchor)) : [];
    const afterGroup = afterAnchor ? list.filter(c => sameCallStep(c, afterAnchor)) : [];
    const near = direct.length ? direct : (ambiguousStep ? [] : [...new Set([...beforeGroup, ...afterGroup])]);
    const targets = new Set(near.map(c => c.row?.trace_id));
    // Frozen stop_check plan pointers remain independent non-billing evidence.
    const refs = new Set(near.flatMap(c => c.row ? [c.row] : []));
    if (!ambiguousStep) {
      for (const pointer of plans.get(id) ?? []) {
        if (!(time(ts) <= time(pointer.ts))) continue;
        for (const row of rows) {
          if (row.plan === pointer.plan && time(pointer.ts) <= time(row.created_at)) refs.add(row);
        }
      }
    }
    for (const c of near) {
      if (!c.verified || !localPath(c.plan)) continue;
      for (const row of rows) if (row.plan === c.plan && time(ts) <= time(row.created_at)) refs.add(row);
    }
    const sameTree = targets.size === 1 ? [...targets][0] : null;
    const treeRoot = sameTree?.startsWith('tree:') ? instances.get(sameTree.slice(5)) : null;
    const uniqueRow = only([...new Set(near.map(c => c.row))]);
    const directMergeOwner = direct.length > 0 && direct.every(c => c.merging && c.verified && c.row &&
      time(c.row.created_at) <= time(ts));
    const nearValid = near.every(c => c.verified && c.row &&
      (active(c.row, ts) || (directMergeOwner && direct.includes(c)) ||
       (treeRoot && (active(treeRoot, ts) || directMergeOwner) && (active(c.row, c.ts) || c.merging))));
    const owner = boundary || ambiguousStep ? null : lead && active(lead, ts) ? lead : (!lead && sameTree && nearValid
      ? (uniqueRow && (active(uniqueRow, ts) || directMergeOwner)
        ? uniqueRow
        : (treeRoot && (active(treeRoot, ts) || directMergeOwner) ? treeRoot : null))
      : null);
    // Transcript metadata supplies model identity only. Usage belongs to the ledger.
    const metaRow = only(metadata.get(key(id, p.step_index)));
    const model = p.metrics?.model ?? p.model ?? (!sharedStepIndex || metaRow?.created_at === rawTs ? metaRow?.model : undefined);
    const metrics = typeof model === 'string' && model ? { ...p.metrics, model } : p.metrics;
    steps.push({ ...p.metrics, ...p, ...(rawTs != null ? { step_ts: rawTs } : {}),
      ...(metrics?.model ? { metrics, model: metrics.model } : {}),
      fact_id: fact.fact_id, ts, instance_id: owner?.instance_id,
      trace_id: owner?.trace_id ?? 'unbound_stream', refs: owner || ambiguousStep ? [] : [...refs], lead: !!lead, boundary });
  }
  return steps;
}

function matchesSpan(event, span) {
  const end = time(event.ts), duration = event.duration_ms;
  const start = time(span.started_at), finish = time(span.ended_at);
  return Number.isFinite(duration) && duration >= 0 && start <= finish &&
    start >= end - duration - 2000 && finish <= end + 2000 && finish >= end - duration && start <= end;
}

// Match both ways across physical turns. Failed resume echoes have no execution
// interval and cannot claim or invalidate another repository's completed turn.
function bindRollouts(all, paths, turns, live, grant) {
  const spans = new Map(), meta = new Map(), foreign = new Map(), reserved = new Set(), denied = new Set();
  for (const f of all) {
    const p = f.payload, sid = p.session_id;
    if (f.kind === 'codex_session_meta') append(meta, sid, p);
    if (f.kind === 'codex_turn_span') {
      if (f.repo && !paths.has(f.repo)) denied.add(key(sid, p.turn_id));
      else append(spans, sid, p);
    }
    if (f.kind !== 'ledger_turn' || paths.has(f.repo)) continue;
    const event = { ...p.metrics, ...p, ts: f.ts ?? p.ts };
    if (echo(event) || retry(event) || event.provider !== 'codex') continue;
    if (detailId(event.turn_id)) denied.add(key(event.session_id, event.turn_id));
    else append(foreign, event.session_id, event);
  }
  for (const p of live) if (!paths.has(p.repo)) denied.add(key(p.session_id, p.turn_id));
  for (const [sid, requests] of foreign) {
    for (const span of spans.get(sid) ?? []) {
      if (requests.some(e => matchesSpan(e, span) ||
          ((!Number.isFinite(e.duration_ms) || e.duration_ms < 0) &&
            (!Number.isFinite(time(e.ts)) || time(span.ended_at) <= time(e.ts) + 2000)))) {
        denied.add(key(sid, span.turn_id));
      }
    }
  }
  const forward = new Map(), reverse = new Map();
  for (const e of turns) {
    if (!started(e) || e.provider !== 'codex' || !['review', 'exec', 'consult'].includes(role(e))) continue;
    if (e.turn_id != null) {
      const id = key(e.session_id, e.turn_id);
      if (!denied.has(id)) grant(e.session_id, e.turn_id);
      reserved.add(id);
    }
  }
  for (const e of turns) {
    const sid = e.session_id, session = only(meta.get(sid));
    if (e.turn_id != null || !started(e) || e.provider !== 'codex' || !detailId(sid) ||
        !['review', 'exec', 'consult'].includes(role(e)) || !session || session.parent_thread_id) continue;
    // A resumed thread retains its original cwd. The ledger records this turn's workspace.
    if (!paths.has(session.cwd) && !(localPath(session.cwd) && paths.has(e.workspace))) continue;
    for (const span of spans.get(sid) ?? []) {
      if (span.ambiguous || !detailId(span.turn_id) || reserved.has(key(sid, span.turn_id)) || !matchesSpan(e, span)) continue;
      append(forward, e, span);
      append(reverse, span, e);
    }
  }
  for (const [event, matches] of forward) {
    const span = only(matches);
    if (!span || only(reverse.get(span)) !== event || denied.has(key(event.session_id, span.turn_id))) continue;
    event.turn_id = span.turn_id;
    grant(event.session_id, span.turn_id);
  }
}

// Enrichment follows authorization and never creates a grant. Both the root
// span and its billing owner must be unique.
function bindRootUsage(all, paths, codex, runs, instances, turns, used) {
  const sessions = new Map(), spans = new Map(), owners = new Map();
  for (const f of all) {
    if (f.repo && !paths.has(f.repo)) continue;
    const p = f.payload;
    if (f.kind === 'codex_session_meta') append(sessions, p.session_id, p);
    if (f.kind === 'codex_turn_span') append(spans, key(p.session_id, p.turn_id), p);
  }
  function register(part, worker = false) {
    if (!part || !codex.get(part.session_id)?.allowedTurnIds.has(part.turn_id)) return;
    const meta = only(sessions.get(part.session_id));
    if (!meta || meta.parent_thread_id) return;
    append(owners, key(part.session_id, part.turn_id), { part, worker });
  }
  for (const run of runs.values()) for (const round of run.rounds) {
    if (round.infer) for (const part of round.subturns) register(part, true);
  }
  for (const row of instances.values()) for (const review of row.reviews) register(review.event);
  for (const event of turns) {
    if (!used.has(event) && event.provider === 'codex' && started(event) && metered(event) &&
        ['review', 'exec', 'consult'].includes(role(event))) register(event);
  }
  for (const [id, list] of owners) {
    const owner = only(list), span = only(spans.get(id));
    if (!owner || !span || span.ambiguous || !Number.isSafeInteger(span.reasoning_tokens) || span.reasoning_tokens < 0) continue;
    const { part, worker } = owner;
    const target = worker ? part.event ?? part.metrics ?? part : part;
    if (target.reasoning_tokens != null || target.metrics?.reasoning_tokens != null ||
        (target.turn_id && target.turn_id !== part.turn_id) ||
        (target.session_id && target.session_id !== part.session_id)) continue;
    if (worker && !part.event) part.metrics = { ...target, reasoning_tokens: span.reasoning_tokens };
    else {
      target.reasoning_tokens = span.reasoning_tokens;
      if (target.metrics) target.metrics = { ...target.metrics, reasoning_tokens: span.reasoning_tokens };
    }
  }
}

function bindFenceAudits(events, runs) {
  const byLease = new Map();
  for (const run of runs.values()) for (const part of run.rounds) {
    if (part.row.fence_ok === false && identifier(part.row.lease_id)) append(byLease, part.row.lease_id, { run, part });
  }
  for (const event of events) {
    delete event.bound_round;
    if (event.component !== 'worktree_occ' || event.action !== 'verify_failed' || event.anomaly_type !== 'GIT_FENCE_DENY') continue;
    const match = only((byLease.get(event.lease_id) ?? []).filter(({ run, part }) =>
      (!event.instance_id || event.instance_id === run.instance_id) && (!event.run_id || event.run_id === run.run_id) &&
      (!event.slice_id || event.slice_id === part.slice_id) && (event.generation == null || event.generation === part.row.generation) &&
      (!event.round_id || event.round_id === (part.row.round_id ?? `r${part.round}`))));
    if (!match) continue;
    const { run, part } = match;
    event.instance_id = run.instance_id;
    event.bound_round = { run_id: run.run_id, slice_id: part.slice_id, round_id: part.row.round_id ?? `r${part.round}` };
    part.audit_event_ids.push(event.event_id);
  }
}

function bindWorkerFailures(events, runs) {
  const byReceipt = new Map(), byAttemptId = new Map();
  for (const run of runs.values()) for (const part of run.rounds) {
    part.failure_event_ids.length = 0;
    const r = part.row;
    const states = { ...r.attempt_states, ...r.context_attempt_states };
    const attemptIds = new Set([
      r.budget?.attempt_id,
      ...Object.keys(states),
      ...(r.turn?.metrics?.authorized_attempt_ids ?? []),
      ...(r.turn?.authorized_attempt_ids ?? []),
    ].filter(id => typeof id === 'string' && id.length > 0));
    if (typeof r.budget?.attempt_id === 'string' && r.budget.attempt_id.length > 0 && r.turn?.ok === false) {
      attemptIds.add(`${r.budget.attempt_id}:ctx${(r.context_rounds ?? 0) + 1}`);
    }
    const entry = { run, part, attemptIds };
    if (typeof r.turn?.preflight_event_id === 'string' && r.turn.preflight_event_id) {
      append(byReceipt, r.turn.preflight_event_id, entry);
    }
    for (const aid of attemptIds) append(byAttemptId, aid, entry);
  }
  const candidates = [], byRound = new Map();
  for (const event of events) {
    if (event.bound_round || event.inference || event.provider !== 'codex' ||
        !['turn_failed', 'budget_rejected'].includes(event.action) ||
        ['review', 'exec', 'consult'].includes(role(event))) continue;
    const explicitLeaseId = event.metrics?.lease_id ??
      (event.lease_id && event.lease_id !== event.correlation_id ? event.lease_id : null);
    const compatible = ({ run, part, attemptIds }) =>
      (!event.instance_id || event.instance_id === run.instance_id) &&
      (!event.run_id || event.run_id === run.run_id) &&
      (!event.slice_id || event.slice_id === part.slice_id) &&
      (!explicitLeaseId || !part.row.lease_id || explicitLeaseId === part.row.lease_id) &&
      (event.generation == null || part.row.generation == null || event.generation === part.row.generation) &&
      (!event.correlation_id || !attemptIds.size || attemptIds.has(event.correlation_id));
    const matchesReceipt = entry => {
      const pf = entry.part.row.turn?.preflight_event_id;
      return Boolean(pf && (event.event_id === pf || event.preflight_event_id === pf));
    };
    const receiptPool = [
      ...(byReceipt.get(event.event_id) ?? []),
      ...(event.preflight_event_id && event.preflight_event_id !== event.event_id
        ? (byReceipt.get(event.preflight_event_id) ?? []) : []),
    ].filter(compatible);
    const uniqueReceipt = [...new Set(receiptPool)];
    let match = only(uniqueReceipt);
    if (!match && !uniqueReceipt.length && event.correlation_id) {
      const attemptPool = [...new Set((byAttemptId.get(event.correlation_id) ?? []).filter(entry =>
        compatible(entry) && (!entry.part.row.turn?.preflight_event_id || matchesReceipt(entry))))];
      match = only(attemptPool);
    }
    if (!match) continue;
    candidates.push({ event, match });
    append(byRound, match.part, event);
  }
  for (const { event, match } of candidates) {
    if (byRound.get(match.part)?.length !== 1) continue;
    const { run, part } = match;
    event.instance_id = run.instance_id;
    event.bound_round = {
      run_id: run.run_id,
      slice_id: part.slice_id,
      round_id: part.row.round_id ?? `r${part.round}`,
    };
    part.failure_event_ids.push(event.event_id);
  }
}

// Only the reader supplies authenticated checkout aliases. Never infer repo ownership from a basename.
export function correlateFacts({ repo, facts, checkoutPaths = [], live_turns = [] }) {
  if (!localPath(repo)) throw new QueryError('INVALID_REPO');
  const paths = new Set([repo, ...checkoutPaths.filter(localPath)]);
  const all = facts.map(CanonicalFact).sort((a, b) => a.fact_id < b.fact_id ? -1 : a.fact_id > b.fact_id ? 1 : 0);
  const local = all.filter(f => paths.has(f.repo));
  local.paths = paths;
  const of = kind => local.filter(f => f.kind === kind);
  const orphan_facts = [], used = new Set(), codex = new Map(), agy = new Map();
  function orphan(f, reason_code, candidate_count = 0) {
    orphan_facts.push(OrphanFact({ fact_id: f.fact_id, source: f.source, reason_code, candidate_count }));
  }
  function grant(sid, tid) {
    if (!detailId(sid) || !detailId(tid)) return false;
    if (!codex.has(sid)) codex.set(sid, { allowedTurnIds: new Set() });
    const ids = codex.get(sid).allowedTurnIds;
    if (ids.has(tid)) return false;
    ids.add(tid);
    return true;
  }
  const instances = instanceRows([...of('occ_instance'), ...of('occ_merge')], orphan);
  const delegations = connectTrees(instances, of('occ_delegation'), orphan);
  const turns = [], events = [], byAttempt = new Map(), byEvent = new Map(), seen = new Set();
  for (const fact of local) {
    if (!['ledger_turn', 'ledger_occ_op', 'ledger_hook'].includes(fact.kind)) continue;
    const p = { ...fact.payload.metrics, ...fact.payload, fact_id: fact.fact_id, source: fact.source, ts: fact.ts ?? fact.payload.ts };
    if (seen.has(p.event_id)) { orphan(fact, 'DUPLICATE_EVENT'); continue; }
    seen.add(p.event_id);
    if (gateFailure(p)) {
      p.instance_id ??= p.correlation_id;
      const row = instances.get(p.instance_id);
      if (!row || !active(row, p.ts)) { orphan(fact, 'GATE_OWNER_MISSING'); continue; }
      p.gate_failure = true;
    } else if (fact.kind === 'ledger_turn') {
      turns.push(p);
      if (!started(p)) delete p.turn_id;
      append(byAttempt, p.correlation_id, p);
      for (const id of new Set([p.event_id, p.preflight_event_id])) append(byEvent, id, p);
      continue;
    }
    events.push(p);
  }
  bindRollouts(all, paths, turns, live_turns, grant);
  bindReviews(instances, turns, used, orphan);
  const runs = new Map();
  for (const fact of of('occ_run')) {
    const p = fact.payload, owner = instances.get(p.instance_id);
    if (!owner || (p.target_ref && p.target_ref !== owner.target_ref)) { orphan(fact, 'RUN_OWNER_MISSING'); continue; }
    if (runs.has(p.run_id)) { orphan(fact, 'DUPLICATE_RUN'); continue; }
    const run = { ...p, fact_id: fact.fact_id, trace_id: owner.trace_id, rounds: [], unknown_leases: [],
      corrupt: p.pending_landing != null && p.pending_f3_landing != null };
    runs.set(p.run_id, run);
    for (const [sid, item] of Object.entries(p.slices ?? {})) {
      const current = currentLease(run, sid, item), recovery = recoveryTicket(run, sid, item);
      if (!item.rounds?.length && unknownLease(run, current)) run.unknown_leases.push(current);
      for (const [i, r] of (item.rounds ?? []).entries()) {
        run.rounds.push(workerRound(run, sid, item, r, i, byAttempt, byEvent, used, grant, current, recovery));
      }
    }
    for (const lease of run.publication_leases ?? []) {
      if (unknownLease(run, lease)) run.unknown_leases.push(lease);
    }
  }
  bindRootUsage(all, paths, codex, runs, instances, turns, used);
  for (const event of turns) {
    if (used.has(event)) continue;
    const turnRole = role(event);
    const failedReview = turnRole === 'review' && !archiveEligibleReview(event);
    if (metered(event) && !['exec', 'consult'].includes(turnRole) && !failedReview) {
      orphan(event, 'TURN_OWNER_MISSING');
      continue;
    }
    if (retry(event)) { orphan(event, 'RETRY_OWNER_MISSING'); continue; }
    events.push({ ...event, inference: metered(event), ...(failedReview ? { failed_review: true } : {}) });
  }
  bindFenceAudits(events, runs);
  bindWorkerFailures(events, runs);
  for (const event of events) {
    event.session_ref = event.host_session_id ?? event.conv_id ?? null;
    if (!event.instance_id && event.component === 'worktree_occ' &&
        delegateActionRe.test(event.action ?? '') && event.correlation_id) {
      const matchedDel = only(delegations.filter(d => d.delegation_id === event.correlation_id));
      if (matchedDel) {
        event.instance_id = event.action === 'delegate_open' || event.action === 'delegate_takeover'
          ? matchedDel.parent.instance_id : matchedDel.child.instance_id;
      }
    }
    if (!event.instance_id && event.failed_review && event.branch) {
      const matchedInst = only([...instances.values()].filter(r =>
        active(r, event.ts) && reviewBranch(event.branch) === short(r.target_ref)));
      if (matchedInst) event.instance_id = matchedInst.instance_id;
    }
    event.instance_id ??= runs.get(event.run_id)?.instance_id;
    const row = instances.get(event.instance_id);
    const boundRun = event.bound_round ? runs.get(event.bound_round.run_id) : null;
    event.trace_id = boundRun?.trace_id ?? (row && active(row, event.ts) ? row.trace_id : 'unbound_stream');
  }
  const live = live_turns.filter(t => paths.has(t.repo));
  for (const t of live) grant(t.session_id, t.turn_id);
  const children = inheritChildren(all.filter(f => f.kind === 'codex_turn_span' && (!f.repo || paths.has(f.repo))), codex, grant);
  const steps = bindAgy(all, local, instances, delegations, runs, agy, orphan);
  return { repo, instances, delegations, runs, events, steps, live, children, grants: { codex, agy }, orphan_facts };
}
