import { CanonicalFact, OrphanFact, QueryError, detailId, identifier, localPath, positiveCount } from './projection.mjs';

const time = value => Date.parse(value);
const short = value => value?.replace(/^refs\/heads\//, '');
const key = (session, turn) => JSON.stringify([session, turn]);
const only = rows => rows?.length === 1 ? rows[0] : undefined;
const active = (row, ts) => time(row.created_at) <= time(ts) &&
  (row.merged_at == null || time(ts) <= time(row.merged_at));
const gateFailure = p => p.action === 'review_gate_failed' ||
  (p.action === 'verify_failed' && [p.reason, p.anomaly_type].includes('REVIEW_GATE_FAILED'));
const role = p => /^guard:rpc_roles\.(review|exec|consult|worker)(?:\.|$)/.exec(p.policy_id)?.[1];
const retry = p => p.action === 'tier_retry' || p.reason === 'tier_retry';
const started = p => !retry(p) && p.turn_started !== false && !p.start_unknown &&
  ![p.reason, p.anomaly_type, p.failure_class].some(value =>
    ['SESSION_BUSY', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED', 'POOL_UNAVAILABLE', 'PROXY_PREFLIGHT_FAIL'].includes(String(value).toUpperCase())) &&
  (p.action === 'turn_complete' || (p.action === 'turn_failed' && p.turn_started === true));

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
    row.plan ??= p.contract?.plan ?? p.plan;
    row.facts.push(fact.fact_id);
    if (merged) {
      row.merge = p;
      row.merged_at = history?.merged_at ?? p.merged_at ?? null;
    }
    for (const review of history?.reviews ?? p.reviews ?? []) {
      if (!positiveCount(review.round)) throw new QueryError('INVALID_REVIEW');
      const timing = evidence?.review_times?.[review.out_path] ?? review;
      const proof = p.review_evidence?.[review.round];
      const valid = proof && ['reviewed_sha', 'main_base_sha', 'contract_version'].every(k => proof[k] === review[k]);
      const bound = valid ? proof : {};
      const entry = { ...review, instance_id: id,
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

function bindReviews(instances, turns, used, orphan) {
  const candidates = new Map(), reverse = new Map();
  for (const event of turns) {
    if (role(event) !== 'review' || !started(event)) continue;
    for (const row of instances.values()) {
      if (!active(row, event.ts) || (event.instance_id && event.instance_id !== row.instance_id) ||
          (event.branch && short(event.branch) !== short(row.target_ref)) || (!event.instance_id && !event.branch)) continue;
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

function workerRound(run, slice_id, item, round, index, byAttempt, byEvent, used, grant) {
  const turn = round.turn, metrics = turn?.metrics ?? {};
  const lease = item.lease;
  const bound = index === item.rounds.length - 1 && lease && lease.run_id === run.run_id &&
    lease.slice_id === slice_id && identifier(lease.lease_id) && lease.lease_id === round.lease_id &&
    positiveCount(round.generation) && lease.generation === round.generation &&
    (item.generation == null || item.generation === round.generation);
  const unknown = bound && lease.state === 'UNKNOWN' && lease.detail !== 'DEPENDENCY_WAIT';
  const recover = bound && !turn && ['ACTIVE', 'UNKNOWN'].includes(lease.state) &&
    detailId(lease.thread_id) && detailId(lease.turn_id) && identifier(lease.pool_instance_id) &&
    (!round.pool_instance_id || round.pool_instance_id === lease.pool_instance_id) &&
    (!round.session_id || round.session_id === lease.thread_id);
  const deterministic = ['reverify', 'replay_tree', 'edits', 'inline_edits'].includes(round.dispatch_kind) ||
    (round.spec?.edits?.length && !round.rebase_conflicts && round.dispatch_kind !== 'worker');
  const states = { ...round.attempt_states, ...round.context_attempt_states };
  const ids = new Set([...(metrics.started_attempt_ids ?? []), ...(turn?.started_attempt_ids ?? []),
    ...(round.started_attempt_ids ?? []), ...Object.keys(states).filter(id => states[id] === 'started')]);
  const startedIds = [...ids].filter(id => states[id] !== 'unused');
  const context = id => Number(/:ctx(\d+)$/.exec(id)?.[1] ?? 0);
  const prior = round.prior_turn_ids ?? turn?.prior_turn_ids ?? [];
  // Dictionary order carries no chronology. Array positions are logical context indices.
  const priorAttempts = Array.isArray(prior) ? [] : Object.keys(prior).filter(id =>
    states[id] !== 'unused' && detailId(prior[id]));
  const priorTurns = Array.isArray(prior) ? prior.map((tid, i) => [i, tid]) :
    priorAttempts.map(id => [context(id), prior[id]]).sort(([a], [b]) => a - b);
  const priorIds = new Set(priorTurns.map(([, tid]) => tid));
  const nextContext = priorTurns.length ? priorTurns.at(-1)[0] + 1 : 0;
  const events = new Set();
  for (const id of new Set([...startedIds, ...priorAttempts, ...Object.keys(states), round.budget?.attempt_id])) {
    if (states[id] === 'unused') continue;
    for (const event of byAttempt.get(id) ?? []) events.add(event);
  }
  const terminal = only(byEvent.get(turn?.preflight_event_id));
  if (terminal) events.add(terminal);
  const linked = [...events].filter(e => !used.has(e) && !['review', 'exec', 'consult'].includes(role(e)) &&
    (!e.instance_id || e.instance_id === run.instance_id) && (!e.run_id || e.run_id === run.run_id) &&
    (!e.slice_id || e.slice_id === slice_id));
  const actual = linked.filter(started);
  const infer = !deterministic && !!(startedIds.length || actual.length || priorTurns.length || recover);
  const subturns = new Map();
  const session = turn?.session_id || (recover && lease.thread_id) || round.session_id;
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
      add(n, session, tid);
      grant(session, tid);
    }
    for (const e of actual) add(context(e.correlation_id), e.session_id, e.turn_id, e);
    const last = Math.max(0, ...subturns.keys());
    if (recover && !priorIds.has(lease.turn_id) && (!lease.attempt_id || states[lease.attempt_id] !== 'unused')) {
      add(Math.max(last, nextContext), lease.thread_id, lease.turn_id);
    } else if (turn && (startedIds.length || actual.length) && metrics.turn_started !== false &&
        !['session_busy', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED'].includes(turn.reason) &&
        (!turn.turn_id || !priorIds.has(turn.turn_id))) {
      const n = Math.max(last, nextContext);
      if (!turn.turn_id || startedIds.some(id => context(id) === n) || actual.some(e => e.turn_id === turn.turn_id)) {
        add(n, session, turn.turn_id);
        if (!subturns.get(n).event) subturns.get(n).metrics = metrics;
      }
    }
    for (const part of subturns.values()) grant(part.session_id, part.turn_id);
    for (const event of linked) used.add(event);
  }
  const tiers = startedIds.filter(id => !context(id));
  return { row: round, slice_id, round: index + 1, infer, unknown: !!unknown, startedIds,
    events: infer ? linked : [], subturns: [...subturns.values()].sort((a, b) => a.context_index - b.context_index),
    tier_retries: Math.max(0, tiers.length - 1, linked.filter(retry).length) };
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

function bindAgy(all, local, instances, links, runs, agy, orphan) {
  const headers = new Map(), calls = new Map(), owners = new Map(), seen = new Set();
  const steps = [], rows = [...instances.values()];
  for (const f of all) {
    const p = f.payload;
    if (f.kind === 'agy_header') append(headers, p.conv_id, p);
    if (f.kind === 'ledger_agy_step' || p.provider === 'agy') {
      const id = p.conv_id ?? p.conversation_id;
      if (!id) continue;
      if (!owners.has(id)) owners.set(id, new Set());
      owners.get(id).add(f.repo);
    }
  }
  for (const f of local) {
    const p = f.payload;
    if (!['agy_step_meta', 'ledger_hook', 'ledger_occ_op'].includes(f.kind) || p.provider === 'codex') continue;
    const id = p.conv_id ?? p.conversation_id;
    if (!id || !(p.tool_name?.startsWith('bbx_') || p.action === 'post_tool_bbx' || f.kind === 'ledger_occ_op')) continue;
    const row = instances.get(p.instance_id ?? runs.get(p.run_id)?.instance_id);
    append(calls, id, { row, ts: p.step_ts ?? p.created_at ?? f.ts, step_index: p.step_index, plan: p.plan });
  }
  for (const list of calls.values()) list.sort((a, b) => time(a.ts) - time(b.ts));
  for (const [id, list] of headers) {
    const header = only(list), lock = header?.lock;
    if (!header || !detailId(id)) continue;
    const repos = owners.get(id);
    const shared = !repos || [...repos].some(repo => !local.paths.has(repo));
    const allowedSteps = new Set((calls.get(id) ?? []).map(c => c.step_index).filter(Number.isSafeInteger));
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
      agy.set(id, { full: !repos || !shared, allowedSteps, instance_id: row.instance_id });
    } else if (header.kind === 'coordinator' && repos && [...repos].some(repo => local.paths.has(repo))) {
      agy.set(id, { full: !shared && header.single_repo === true, allowedSteps });
    }
  }
  for (const fact of local.filter(f => f.kind === 'ledger_agy_step')) {
    const p = fact.payload, id = p.conv_id, ts = p.step_ts ?? p.metrics?.created_at ?? fact.ts;
    const physical = key(id, p.step_index);
    if (seen.has(physical)) { orphan(fact, 'DUPLICATE_STEP'); continue; }
    seen.add(physical);
    const auth = agy.get(id), lead = instances.get(auth?.instance_id);
    const list = calls.get(id) ?? [];
    const before = list.findLast(c => time(c.ts) <= time(ts));
    const after = list.find(c => time(c.ts) >= time(ts));
    const near = [...new Set([before, after].filter(Boolean))];
    const targets = new Set(near.map(c => c.row?.trace_id));
    const refs = new Set(near.flatMap(c => c.row ? [c.row] : rows.filter(r => c.plan && r.plan === c.plan)));
    const owner = lead && active(lead, ts) ? lead : (!lead && targets.size === 1 &&
      near.every(c => c.row && active(c.row, ts)) ? near[0]?.row : null);
    steps.push({ ...p.metrics, ...p, fact_id: fact.fact_id, ts, instance_id: owner?.instance_id,
      trace_id: owner?.trace_id ?? 'unbound_stream', refs: owner ? [] : [...refs], lead: !!lead });
  }
  return steps;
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
  // A ledger entry without a turn ID needs an unambiguous local rollout.
  const exclusive = new Set(), conflicts = new Set();
  for (const { kind, payload: p, repo: owner } of all) {
    if (kind === 'ledger_turn' && !paths.has(owner)) conflicts.add(p.session_id);
    if (kind === 'codex_session_meta') {
      if (paths.has(p.cwd)) exclusive.add(p.session_id);
      else conflicts.add(p.session_id);
    }
  }
  for (const turn of live_turns) if (!paths.has(turn.repo)) conflicts.add(turn.session_id);
  const unnumbered = new Set();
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
      if (started(p) && p.provider === 'codex' && ['review', 'exec', 'consult'].includes(role(p))) {
        if (p.turn_id == null && detailId(p.session_id)) unnumbered.add(p.session_id);
        else grant(p.session_id, p.turn_id);
      } else if (!started(p) && !retry(p)) {
        conflicts.add(p.session_id);
      }
      append(byAttempt, p.correlation_id, p);
      for (const id of new Set([p.event_id, p.preflight_event_id])) append(byEvent, id, p);
      continue;
    }
    events.push(p);
  }
  if (unnumbered.size) {
    const candidates = new Map();
    for (const { kind, payload: p, repo: owner } of all) {
      if (kind !== 'codex_turn_span' || !unnumbered.has(p.session_id)) continue;
      if ((owner && !paths.has(owner)) || !detailId(p.turn_id) || candidates.has(p.session_id)) {
        conflicts.add(p.session_id);
      } else {
        candidates.set(p.session_id, p.turn_id);
      }
    }
    for (const [session, turn] of candidates) {
      if (exclusive.has(session) && !conflicts.has(session)) grant(session, turn);
    }
  }
  bindReviews(instances, turns, used, orphan);
  const runs = new Map();
  for (const fact of of('occ_run')) {
    const p = fact.payload, owner = instances.get(p.instance_id);
    if (!owner || (p.target_ref && p.target_ref !== owner.target_ref)) { orphan(fact, 'RUN_OWNER_MISSING'); continue; }
    if (runs.has(p.run_id)) { orphan(fact, 'DUPLICATE_RUN'); continue; }
    const run = { ...p, fact_id: fact.fact_id, trace_id: owner.trace_id, rounds: [],
      corrupt: p.pending_landing != null && p.pending_f3_landing != null };
    runs.set(p.run_id, run);
    for (const [sid, item] of Object.entries(p.slices ?? {})) {
      for (const [i, r] of (item.rounds ?? []).entries()) {
        run.rounds.push(workerRound(run, sid, item, r, i, byAttempt, byEvent, used, grant));
      }
    }
  }
  for (const event of turns) {
    if (used.has(event)) continue;
    if (started(event) && !['exec', 'consult'].includes(role(event))) { orphan(event, 'TURN_OWNER_MISSING'); continue; }
    if (retry(event)) { orphan(event, 'RETRY_OWNER_MISSING'); continue; }
    events.push({ ...event, inference: started(event) });
  }
  for (const event of events) {
    event.instance_id ??= runs.get(event.run_id)?.instance_id;
    const row = instances.get(event.instance_id);
    event.trace_id = row && active(row, event.ts) ? row.trace_id : 'unbound_stream';
  }
  const live = live_turns.filter(t => paths.has(t.repo));
  for (const t of live) grant(t.session_id, t.turn_id);
  const children = inheritChildren(all.filter(f => f.kind === 'codex_turn_span' && (!f.repo || paths.has(f.repo))), codex, grant);
  const steps = bindAgy(all, local, instances, delegations, runs, agy, orphan);
  return { repo, instances, delegations, runs, events, steps, live, children, grants: { codex, agy }, orphan_facts };
}
