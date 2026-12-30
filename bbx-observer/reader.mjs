import { basename, join } from 'node:path';
import { ACTIVE_WINDOW_HOURS, LEDGER_CACHE_MAX_BYTES, OCC_JSON_CACHE_MAX_BYTES, RETENTION_DAYS,
  DETAIL_TEXT_BUDGET_BYTES, VERIFY_TAIL_MAX_BYTES } from './config.mjs';
import { CanonicalFact, QueryError, agyDetailId, boolean, commitOid, count, detailId, goalSummary, identifier, positiveCount,
  publicError, rate, signedInt, mergeHistoryFields, ObserverBranch, ObserverMerge, ObserverRun, ObserverReadTurn,
  projectObserverStatus } from './projection.mjs';
import { ByteBudgetLru, checkoutPaths, childPath, hash, inspect, isOid, names, probePid,
  decode, publishedHeads, read, readAncestors, readPool, resolveRepository, roots, systemPath,
  workspaceRoots } from './vault.mjs';
import { ingestLedger, ingestOcc } from './ingestors.mjs';
import { correlateFacts } from './correlator.mjs';
import { joinVerification, reduceTraceGraphs } from './reducer.mjs';
import { createTraceCaches, headerAt, indexCodexRolloutFiles, ingestAgySteps, reviewDetail,
  sliceAgyTrajectory, sliceCodexTrajectory } from './traces.mjs';

export { publicError };
export { readPool };

export function createReaderCaches() {
  return { ...createTraceCaches(), ledger: new ByteBudgetLru(LEDGER_CACHE_MAX_BYTES),
    occ: new ByteBudgetLru(OCC_JSON_CACHE_MAX_BYTES), ancestry: new Map() };
}
let shared = createReaderCaches();

// Used for retaining discovered repositories only. Detail grants require authenticated paths.
export function turnRepository(snapshots, turn) {
  const matches = path => !!path && (path === turn.repo || path === turn.workspace);
  const unique = rows => rows.length === 1 ? rows[0].ref.repo : null;
  const paths = snapshots.filter(({ ref, status }) => matches(ref.repo) ||
    status?.checkout_paths?.some(matches) || status?.branches?.some(b => matches(b.child_wt)));
  if (paths.length) return unique(paths);
  const leased = snapshots.filter(({ status }) => status?.leases?.some(lease =>
    turn.lease_id && lease.lease_id === turn.lease_id && lease.generation === turn.generation &&
    (!turn.run_id || turn.run_id === lease.run_id) && (!turn.slice_id || turn.slice_id === lease.slice_id)));
  if (leased.length) return unique(leased);
  if (turn.repo || !turn.repo_name) return null;
  return unique(snapshots.filter(({ ref, status }) => ref.repo_name === turn.repo_name ||
    status?.branches?.some(b => b.child_wt?.split('/').at(-1) === turn.repo_name)));
}
const invalid = () => new QueryError('INVALID_DETAIL');
const roundNumber = value => /^[1-9]\d{0,15}$/.test(value) && !!positiveCount(Number(value));

export function validDetail(key) {
  if (typeof key !== 'string' || key.length > 260) return false;
  const [kind, body, extra] = key.split(':');
  if (!body || extra !== undefined) return false;
  const parts = body.split('/');
  const [id, second, third] = parts;
  if (kind === 'agy') return parts.length === 1 && !!agyDetailId(id);
  if (!detailId(id)) return false;
  if (kind === 'codex') return parts.length === 1 || (parts.length === 2 && !!detailId(second));
  if (kind === 'review') return parts.length === 2 && roundNumber(second);
  return kind === 'slice' && !!detailId(second) && id.toLowerCase() !== 'children' &&
    [id, second].every(s => s.length <= 64 && !s.endsWith('.lock')) &&
    (parts.length === 2 || (parts.length === 3 && roundNumber(third)));
}

export function readJournal(now = Date.now()) {
  return ingestLedger(now, RETENTION_DAYS, shared.ledger);
}

const short = target => target.replace(/^refs\/heads\//, '');
const openLease = lease => ['ACTIVE', 'SUBMITTED', 'UNKNOWN'].includes(lease?.state);
const iso = value => new Date(value).toISOString();

export async function readRepos(now = Date.now(), journal) {
  journal ??= await readJournal(now);
  const latest = new Map();
  for (const { repo, ts } of journal.facts) {
    if (!latest.has(repo) || Date.parse(ts) > Date.parse(latest.get(repo))) latest.set(repo, ts);
  }
  const refs = new Map();
  for (const [repo, updated_at] of latest) {
    try {
      const { primary } = await resolveRepository(repo);
      if (!refs.has(primary) || Date.parse(updated_at) > Date.parse(refs.get(primary).updated_at)) {
        refs.set(primary, { repo: primary, repo_name: basename(primary), updated_at });
      }
    } catch (error) {
      if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES'].includes(error.code)) throw error;
    }
  }
  return [...refs.values()].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
}

// Fast OCC-only activity probe for default --verify selection (skips rollouts, AGY transcripts and Git object walks).
export async function probeRepoActivity(repo, journalFacts = [], activeCutoff = 0) {
  const recent = ts => Number.isFinite(Date.parse(ts)) && Date.parse(ts) >= activeCutoff;
  const checkout = await resolveRepository(repo);
  const paths = await checkoutPaths(checkout, repo, journalFacts);
  const checkout_paths = [...paths].sort();
  if (checkout.root === null) {
    return { active: false, status: { checkout_paths, branches: [], leases: [] } };
  }
  const { display: workspaces } = await workspaceRoots(checkout, paths);
  const occ = await ingestOcc(checkout, shared.occ);
  const leases = [];
  for (const lease of occ.leases) {
    const projected = projectedLease(lease);
    if (openLease(projected)) leases.push(projected);
  }
  const branches = [];
  let active = Object.values(occ.corrupt).some(c => c > 0) || leases.length > 0;
  for (const fact of occ.facts) {
    const p = fact.payload;
    if (recent(fact.ts)) active = true;
    if (fact.kind === 'occ_instance' || fact.kind === 'occ_merge') {
      const history = fact.kind === 'occ_merge' ? p.history : null;
      const cw = p.gate_evidence?.child_wt ?? history?.child_wt ?? childPath(workspaces[0], p.target_ref);
      if (cw) branches.push({ child_wt: cw });
      const reviewTimes = p.gate_evidence?.review_times ?? {};
      for (const rv of history?.reviews ?? p.reviews ?? []) {
        const timed = reviewTimes[rv.out_path];
        if (recent(rv.started_at) || recent(rv.ended_at) || recent(timed?.started_at) || recent(timed?.ended_at)) {
          active = true;
        }
      }
    } else if (fact.kind === 'occ_delegation') {
      if (p.state === 'ACTIVE' || p.open_child_leases > 0 || p.unknown_child_leases > 0 || recent(p.updated_at)) {
        active = true;
      }
    } else if (fact.kind === 'occ_run') {
      const pending = p.pending_f3_landing;
      const anchor = !p.pending_landing && pending?.mode === 'absorb_group' ? pending.anchor_lease : null;
      for (const [sid, item] of Object.entries(p.slices ?? {})) {
        if (!item?.lease) continue;
        const projected = projectedLease(item.lease, anchor, sid, p.run_id);
        if (openLease(projected)) {
          leases.push(projected);
          active = true;
        }
      }
      for (const pubLease of p.publication_leases ?? []) {
        const projected = projectedLease(pubLease);
        if (openLease(projected)) {
          leases.push(projected);
          active = true;
        }
      }
    }
  }
  return { active, status: { checkout_paths, branches, leases } };
}

function optionalSource(error) {
  return error instanceof QueryError || ['ENOENT', 'ENOTDIR', 'EACCES', 'EPERM', 'ELOOP', 'ENAMETOOLONG'].includes(error.code);
}

// A conversation pointer permits inspection. Only independent evidence identifies a tool result.
function conversationOwners(facts, paths, primary) {
  const owners = new Map(), receipts = new Map(), delegateEvents = new Map();
  const isDelegateAction = action => typeof action === 'string' &&
    /^delegate_(?:open|shrink|escalate|takeover|abort)$/.test(action);
  for (const { payload: p, repo, kind } of facts) {
    const owner = paths.has(repo) ? primary : repo;
    const local = owner === primary && p.target_known !== false;
    if (kind === 'ledger_occ_op' && p.component === 'worktree_occ' && isDelegateAction(p.action)) {
      for (const key of new Set([p.event_id, p.preflight_event_id])) {
        if (!identifier(key)) continue;
        if (!local || delegateEvents.has(key)) delegateEvents.set(key, false);
        else delegateEvents.set(key, {
          action: p.action, correlation_id: p.correlation_id ?? null, exit_code: p.exit_code ?? 0,
        });
      }
    }
    if (kind === 'ledger_turn' || kind === 'ledger_occ_op') {
      if (!(p.workspace_hash && local)) {
        for (const key of new Set([p.event_id, p.preflight_event_id])) {
          if (identifier(key)) receipts.set(key, local && !receipts.has(key));
        }
      }
    }
    if (p.provider !== 'agy' || !agyDetailId(p.conv_id)) continue;
    if (!owners.has(p.conv_id)) owners.set(p.conv_id, {
      stepRepos: new Map(), stepWorkspaces: new Map(), repos: new Set(),
      pointers: new Map(), anchored: false, hasLocalPointer: false,
    });
    const conversation = owners.get(p.conv_id);
    const { stepRepos, stepWorkspaces, repos, pointers } = conversation;
    repos.add(owner);
    if (p.component === 'runtime_hook' || p.workspace) repos.add(paths.has(p.workspace) ? primary : p.workspace);
    if (p.target_known === false) repos.add(null);
    if (p.action === 'post_tool_bbx') {
      if (local) {
        conversation.anchored = true;
        if (p.exit_code == null || p.exit_code === 0) conversation.hasLocalPointer = true;
      }
      const key = p.preflight_event_id;
      if (identifier(key)) pointers.set(key, local && !pointers.has(key));
    }
    if (kind !== 'ledger_agy_step' || count(p.step_index) == null) continue;
    const previous = stepRepos.get(p.step_index);
    stepRepos.set(p.step_index, previous === undefined || previous === owner ? owner : false);
    const physWs = typeof p.workspace === 'string' && p.workspace.startsWith('/') ? p.workspace
      : (typeof repo === 'string' && repo.startsWith('/') ? repo : null);
    const prevWs = stepWorkspaces.get(p.step_index);
    stepWorkspaces.set(p.step_index, prevWs === undefined || prevWs === physWs ? physWs : null);
  }
  return { owners, receipts, delegateEvents };
}

function localReceiptIds(linked, facts, paths, delegateEvents = new Map()) {
  const instances = new Set(linked.instances.keys());
  const runs = new Set([...linked.runs].filter(([, run]) => !run.corrupt).map(([id]) => id));
  const sessions = new Set(), leases = new Set(), delegations = new Map();
  const traceByInstance = new Map(), traceByRun = new Map(), traceByLease = new Map();
  const duplicateLeases = new Set();
  for (const [id, row] of linked.instances) traceByInstance.set(id, row.trace_id);
  for (const d of linked.delegations ?? []) {
    if (!identifier(d.delegation_id) || !d.parent || !d.child) continue;
    if (delegations.has(d.delegation_id)) delegations.set(d.delegation_id, null);
    else delegations.set(d.delegation_id, {
      delegation_id: d.delegation_id,
      parent_instance_id: d.parent.instance_id,
      child_instance_id: d.child.instance_id,
      parent_branch: short(d.parent.target_ref),
      child_branch: short(d.child.target_ref),
      generation: d.generation,
      trace_id: d.parent.trace_id,
    });
  }
  for (const [id, run] of linked.runs) {
    if (run.corrupt) continue;
    traceByRun.set(id, run.trace_id);
    const registerLease = lid => {
      if (!identifier(lid)) return;
      leases.add(lid);
      if (traceByLease.has(lid) && traceByLease.get(lid) !== run.trace_id) duplicateLeases.add(lid);
      else traceByLease.set(lid, run.trace_id);
    };
    for (const item of Object.values(run.slices ?? {})) {
      registerLease(item.lease?.lease_id);
      registerLease(item.recovery?.lease_id);
      for (const r of item.rounds ?? []) registerLease(r?.lease_id);
    }
    for (const t of run.publication_leases ?? []) registerLease(t?.lease_id);
  }
  for (const [id, grant] of linked.grants.codex) {
    if (grant.allowedTurnIds.size) sessions.add(id);
  }
  // An identifier observed in another repository cannot prove unique ownership here.
  for (const { kind, repo, payload: p } of facts) {
    if (!kind.startsWith('ledger_') || (paths.has(repo) && p.target_known !== false)) continue;
    instances.delete(p.instance_id);
    traceByInstance.delete(p.instance_id);
    runs.delete(p.run_id);
    traceByRun.delete(p.run_id);
    sessions.delete(p.session_id);
    leases.delete(p.lease_id);
    traceByLease.delete(p.lease_id);
    delegations.delete(p.delegation_id);
    delegations.delete(p.correlation_id);
  }
  for (const [did, info] of delegations) if (!info) delegations.delete(did);
  for (const lid of duplicateLeases) traceByLease.delete(lid);
  const refreshReviews = new Map();
  for (const [id, row] of linked.instances) {
    if (!instances.has(id)) continue;
    for (const r of row.reviews ?? []) {
      const sha = commitOid(r?.reviewed_sha);
      if ((r?.gate_only_refresh === true || r?.mode === 'gate_only_skip') && positiveCount(r.round) && sha) {
        refreshReviews.set(`${id}:${r.round}`, {
          reviewed_sha: sha,
          verdict: r.verdict ?? null,
          intent_aligned: r.intent_aligned ?? null,
          contract_version: r.contract_version ?? null,
          branch: short(row.target_ref),
        });
      }
    }
  }
  return { instances, runs, sessions, leases, delegations, delegateEvents, refreshReviews, traceByInstance, traceByRun, traceByLease };
}

function conversationReceipts(receipts, pointers) {
  if (!pointers?.size) return receipts;
  const result = new Map(receipts);
  for (const [key, local] of pointers) result.set(key, local && receipts.get(key) !== false);
  return result;
}

async function agySources(input, rollouts, paths, cache, corrupt, expectedCommon = null) {
  const { owners, receipts, delegateEvents } = conversationOwners(input.facts, paths, input.repo);
  const headers = [];
  for (const id of await names(roots().brain)) {
    if (!agyDetailId(id)) continue;
    try {
      const header = await headerAt(id, cache);
      if (header && (paths.has(header.payload.lock?.repo) || owners.get(id)?.repos.has(input.repo))) headers.push(header);
    } catch (error) {
      if (!optionalSource(error)) throw error;
      if (error.code !== 'ENOENT') corrupt.agy++;
    }
  }
  if (!headers.length) return [];
  // Authenticate the lock, generation and lifetime before scanning beyond the header.
  const preliminary = correlateFacts({ ...input,
    facts: [...input.facts, ...rollouts, ...headers] });
  const localIds = localReceiptIds(preliminary, input.facts, paths, delegateEvents);
  const localReadFiles = [];
  for (const row of preliminary.instances.values()) {
    if (typeof row.plan === 'string' && row.plan.startsWith('/')) localReadFiles.push(row.plan);
    for (const r of row.reviews ?? []) {
      if (typeof r.out_path === 'string' && r.out_path.startsWith('/')) localReadFiles.push(r.out_path);
    }
  }
  const pathMemo = new Map();
  const result = [];
  for (const header of headers) {
    const { conv_id, lock } = header.payload;
    const owner = owners.get(conv_id);
    const anchoredHint = header.payload.kind === 'coordinator' && owner?.anchored === true;
    const meteredLocal = header.payload.kind === 'coordinator' &&
      [...(owner?.stepRepos.values() ?? [])].includes(input.repo);
    if (!anchoredHint && !meteredLocal && !preliminary.grants.agy.has(conv_id)) continue;
    const repo = lock?.repo ?? input.repo;
    const stepRepos = new Map(), stepWorkspaces = new Map();
    for (const [index, path] of owner?.stepRepos ?? []) stepRepos.set(index, path === input.repo ? repo : path);
    for (const [index, ws] of owner?.stepWorkspaces ?? []) if (ws) stepWorkspaces.set(index, ws);
    try {
      const rows = await ingestAgySteps(conv_id, { repo, stepRepos, stepWorkspaces, paths, anchoredHint, localIds,
        localReadFiles, pathMemo, expectedCommon,
        hasLocalPointer: Boolean(owner?.hasLocalPointer),
        authenticatedLock: Boolean(lock && preliminary.grants.agy.has(conv_id)),
        receipts: conversationReceipts(receipts, owner?.pointers),
        singleRepo: !owner || (owner.repos.size === 1 && owner.repos.has(input.repo)) }, cache);
      result.push(...rows);
    } catch (error) {
      if (!optionalSource(error)) throw error;
      corrupt.agy++;
    }
  }
  return result;
}

const categories = { ledger_turn: 'ledger_turns', ledger_agy_step: 'agy_steps', ledger_hook: 'hooks',
  ledger_occ_op: 'occ_ops', occ_instance: 'instances', occ_merge: 'merges', occ_run: 'runs', occ_delegation: 'delegations' };

function ledgerCounts(facts) {
  const counts = { ledger_events: 0, ledger_turns: 0, agy_steps: 0, hooks: 0, occ_ops: 0 };
  for (const f of facts) {
    counts.ledger_events++;
    counts[categories[f.kind]]++;
  }
  return counts;
}

function accounted(traces, occ, local) {
  const nodes = traces.flatMap(g => g.nodes);
  const ids = new Set(nodes.flatMap(n => n.non_billing_ref ? [] : n.fact_ids ?? []));
  const reviews = new Set(traces.flatMap(g => g.reviews.map(r => `${r.instance_id}:${r.round}`)));
  const counts = { ...ledgerCounts(local.filter(f => ids.has(f.fact_id))), instances: 0, merges: 0,
    reviews: 0, history_reviews: 0, runs: 0, delegations: 0,
    slice_rounds: nodes.filter(n => n.kind === 'local_gate').length,
    started_attempts: traces.reduce((sum, g) => sum + g.attempts.length, 0) };
  for (const f of occ.facts) {
    if (!ids.has(f.fact_id)) continue;
    counts[categories[f.kind]]++;
    if (!['occ_instance', 'occ_merge'].includes(f.kind)) continue;
    const history = f.kind === 'occ_merge';
    const row = history ? f.payload.history : f.payload;
    for (const r of row?.reviews ?? []) {
      if (reviews.has(`${row.instance_id}:${r.round}`)) counts[history ? 'history_reviews' : 'reviews']++;
    }
  }
  return counts;
}

async function readPoolOverlay(options = {}) {
  if (options.pool) {
    if (options.pool.error) {
      return { pool: { running: false, live_turns: [] }, poolError: options.pool.error };
    }
    return { pool: options.pool, poolError: options.pool_error ?? null };
  }
  try {
    return { pool: await readPool(), poolError: options.pool_error ?? null };
  } catch (error) {
    if (!(error instanceof QueryError) && !optionalSource(error)) throw error;
    return { pool: { running: false, live_turns: [] }, poolError: publicError(error) };
  }
}

async function build(repo, now, options = {}) {
  if (options.cold && !options.caches) shared = createReaderCaches();
  const cache = options.caches ?? shared;
  if (options.caches && (options.cold || !cache.ledger)) Object.assign(cache, createReaderCaches());
  const start = performance.now(), timing_ms = {};
  let last = start;
  function mark(name) {
    const at = performance.now();
    timing_ms[name] = at - last;
    last = at;
  }
  const checkout = await resolveRepository(repo);
  const ledger = options.journal ?? await ingestLedger(now, RETENTION_DAYS, cache.ledger);
  mark('ledger');
  const occ = await ingestOcc(checkout, cache.occ);
  const paths = await checkoutPaths(checkout, repo, ledger.facts);
  const { authenticated: authWorkspaces, display: workspaces, relocatedFrom, conflict: workspaceConflict } =
    await workspaceRoots(checkout, paths);
  const checkouts = [...paths].sort();
  if (!workspaceConflict) {
    for (const oldPrimary of relocatedFrom) {
      paths.add(oldPrimary);
      if (process.platform === 'darwin') paths.add(oldPrimary.replace(/^\/private\/(tmp|var)\//, '/$1/'));
    }
    for (const f of occ.facts) {
      if (!['occ_instance', 'occ_merge'].includes(f.kind)) continue;
      for (const workspace of authWorkspaces) paths.add(childPath(workspace, f.payload.target_ref));
    }
  }
  const pathHashes = new Set([...paths].flatMap(p => [hash(p), hash(systemPath(p))]));
  const hashedDelegations = (ledger.unassigned ?? []).filter(f => f.kind === 'ledger_occ_op' &&
    typeof f.payload.workspace_hash === 'string');
  const hashedLocal = workspaceConflict ? [] : hashedDelegations.filter(f => pathHashes.has(f.payload.workspace_hash))
    .map(f => CanonicalFact({ ...f, repo: checkout.primary, payload: { ...f.payload, workspace: checkout.primary } }));
  const hashedForeign = workspaceConflict ? hashedDelegations
    : hashedDelegations.filter(f => !pathHashes.has(f.payload.workspace_hash));
  const local = [...ledger.facts.filter(f => paths.has(f.repo)), ...hashedLocal];
  const corrupt = { ...occ.corrupt, ...ledger.corrupt, agy: 0 };
  mark('occ');
  const input = { repo: checkout.primary, checkoutPaths: [...paths],
    facts: [...occ.facts.map(liveFact), ...ledger.facts, ...hashedLocal, ...hashedForeign] };
  occ.leases = occ.leases.map(lease => projectedLease(lease));
  const { facts: rollouts, files: rolloutFiles } = await indexCodexRolloutFiles(cache);
  mark('rollouts');
  const agy = workspaceConflict ? [] : await agySources(input, rollouts, paths, cache, corrupt, checkout.common);
  mark('agy');
  const { pool, poolError } = await readPoolOverlay(options);
  const linked = correlateFacts({ ...input, facts: [...input.facts, ...agy, ...rollouts],
    live_turns: !workspaceConflict && pool.running ? pool.live_turns : [] });
  if (workspaceConflict) {
    linked.grants.codex.clear();
    linked.grants.agy.clear();
  }
  mark('correlate');
  const represented = [...linked.runs.values()].filter(run => run.corrupt).length;
  const ancestors = options.ancestors ?? await reviewAncestors(checkout.common, linked, cache.ancestry);
  mark('ancestry');
  const traces = reduceTraceGraphs(linked, { ancestors, leases: occ.leases,
    corrupt_runs: Math.max(0, corrupt.runs - represented) });
  const alerts = { active: traces.flatMap(g => g.alerts.active), closed: traces.flatMap(g => g.alerts.closed) };
  const raw_counts = { ...occ.rawCounts, ...ledgerCounts(local) };
  const snapshot = { traces, alerts, raw_counts, accounted_counts: accounted(traces, occ, local),
    orphan_facts: linked.orphan_facts, corrupt, timing_ms,
    ...(poolError ? { pool_error: poolError } : {}),
    ...(workspaceConflict ? { workspace_conflict: true } : {}) };
  mark('reduce');
  timing_ms.total = last - start;
  return { snapshot, linked, occ, local, checkouts, workspaces, workspaceConflict, poolError,
    cache, agy, checkout, rollouts, rolloutFiles };
}

// Keep source evidence local to the verifier. It is never part of the HTTP snapshot.
export async function readTraceReplay(repo, now, options) {
  const { snapshot, occ, local, linked, rollouts } = await build(repo, now, options);
  return { snapshot, facts: [...occ.facts, ...local], linked, rollouts };
}

export async function readTraceSnapshot(repo, now = Date.now(), options = {}) {
  return (await build(repo, now, options)).snapshot;
}

function indexTurns(events) {
  const byId = new Map(), byAttempt = new Map();
  for (const event of events) {
    if (['turn_complete', 'turn_failed', 'budget_rejected'].includes(event.action)) {
      byId.set(event.event_id, event);
      if (event.preflight_event_id) byId.set(event.preflight_event_id, event);
      if (event.correlation_id) byAttempt.set(event.correlation_id, event);
    }
  }
  return { byId, byAttempt };
}

export async function reviewAncestors(common, { instances, runs, delegations }, cache) {
  const scopes = new Map();
  function scope(id) {
    if (!scopes.has(id)) scopes.set(id, { wanted: new Set(), forkBases: new Set(), mainBases: new Set() });
    return scopes.get(id);
  }
  function add(set, ...oids) {
    for (const oid of oids) if (isOid(oid)) set.add(oid);
  }
  for (const row of instances.values()) {
    const { wanted, forkBases, mainBases } = scope(row.instance_id);
    // Only pre-branch creation bases are valid boundaries across all reviews of the instance.
    // Mid-branch run.base_sha or delegation.base_sha may sit at or after earlier outputs/reviews.
    add(forkBases, row.base_sha, row.contract?.base_sha, row.merge?.history?.base_sha);
    add(mainBases, row.main_base_sha, row.merge?.history?.main_base_sha);
    add(wanted, row.merge?.verified_sha, row.merge?.main_after);
    if (row.parent_instance_id) {
      add(scope(row.parent_instance_id).wanted, row.merge?.verified_sha, row.merge?.main_after);
    }
  }
  for (const d of delegations) {
    add(scope(d.parent_instance_id).wanted, d.merged_oid, d.takeover_oid);
  }
  for (const run of runs.values()) {
    if (run.corrupt) continue;
    // A batch freezes the preceding tip, which can itself cover earlier publications.
    const { wanted } = scope(run.instance_id);
    add(wanted, run.landed_oid);
    for (const pub of run.publications ?? [run.landed, run.partial_landed]) {
      if (!pub) continue;
      add(wanted, pub.landed_oid);
      for (const oid of Object.values(pub.slice_heads ?? {})) add(wanted, oid);
      for (const commit of pub.commit_map ?? []) add(wanted, commit?.landed_oid);
    }
    for (const { row } of run.rounds) {
      add(wanted, row.group_landed_oid, row.landed_oid, row.head_sha, row.pinned_oid);
    }
  }
  const queries = [];
  let allArtifacts;
  for (const row of instances.values()) {
    for (const review of row.reviews) {
      const id = review.instance_id ?? row.instance_id;
      add(scope(id).wanted, review.reviewed_sha, review.prior_reviewed_sha);
    }
  }
  for (const row of instances.values()) {
    for (const review of row.reviews) {
      const id = review.instance_id ?? row.instance_id;
      const { wanted, forkBases, mainBases } = scope(id);
      const targetWanted = id ? wanted : (allArtifacts ??= new Set([...scopes.values()].flatMap(s => [...s.wanted])));
      const boundaries = new Set();
      for (const baseOid of forkBases) if (!targetWanted.has(baseOid)) boundaries.add(baseOid);
      if (isOid(review.base_sha) || isOid(review.main_base_sha)) {
        for (const oid of [review.base_sha, review.main_base_sha]) {
          if (isOid(oid) && !targetWanted.has(oid)) boundaries.add(oid);
        }
      } else {
        for (const oid of mainBases) if (!targetWanted.has(oid)) boundaries.add(oid);
      }
      queries.push({ tip: review.reviewed_sha, wanted: targetWanted, stops: boundaries });
    }
  }
  // Commit parents are immutable. Reachability depends on the current query's boundaries.
  try {
    return await readAncestors(common, queries, undefined, cache);
  } finally {
    if (cache.size > 8192) cache.clear();
  }
}

// Overlay process liveness without mutating the cached record or the verifier's raw evidence.
function liveFact(fact) {
  if (fact.kind !== 'occ_run') return fact;
  const run = fact.payload, pending = run.pending_f3_landing;
  const anchor = !run.pending_landing && pending?.mode === 'absorb_group' ? pending.anchor_lease : null;
  const slices = Object.fromEntries(Object.entries(run.slices).map(([id, item]) => {
    if (!item.lease) return [id, item];
    const lease = projectedLease(item.lease, anchor, id, run.run_id);
    return [id, { ...item, lease }];
  }));
  const payload = { ...run, slices };
  if (run.publication_leases) payload.publication_leases = run.publication_leases.map(l => projectedLease(l));
  return { ...fact, payload };
}

function projectedLease(lease, anchor, sliceId, runId) {
  if (lease.state === 'UNKNOWN' && anchor?.state === 'SUBMITTED' && anchor.slice_id === sliceId &&
      lease.slice_id === sliceId && anchor.run_id === runId && lease.run_id === runId &&
      positiveCount(anchor.generation) && anchor.generation === lease.generation &&
      anchor.lease_id && anchor.lease_id === lease.lease_id) return anchor;
  if (lease.state !== 'ACTIVE') return lease;
  if (Number.isSafeInteger(lease.job_pid) && lease.job_pid > 0 && lease.job_pid <= 0x7fffffff &&
      probePid(lease.job_pid)) return lease;
  return { ...lease, state: 'UNKNOWN' };
}

function committedVerification(lease, landing) {
  if (lease.state !== 'ABSORBED' || !landing?.landed_oid) return null;
  const head = landing.slice_heads?.[lease.slice_id];
  if (typeof head !== 'string' || !head) return null;
  if (landing.lease_ids === undefined) {
    return landing.lease_id === lease.lease_id && head === landing.landed_oid ? landing.verify : null;
  }
  // Only the last replayed commit is the group tip. Slice heads include earlier publications.
  if (!Array.isArray(landing.lease_ids) || !landing.lease_ids.includes(lease.lease_id)) return null;
  if (!Array.isArray(landing.commit_map) || !landing.commit_map.some(commit =>
    commit?.slice_id === lease.slice_id && commit.landed_oid === head)) return null;
  return landing.group_verifies?.[lease.slice_id] ?? null;
}

function verification(row, item, bound, landing) {
  const lease = item.lease;
  const generation = item.generation ?? lease?.generation;
  if (generation != null && row.generation != null && generation !== row.generation) return null;
  if (!bound) return lease && row.lease_id ? null : row.verify;
  if (lease.state === 'ESCALATED' && /^VERIFY_[A-Z0-9_]+$/.test(lease.detail)) {
    return { ok: false, reason: lease.detail };
  }
  const verified = committedVerification(lease, landing);
  return verified?.ok === true ? verified : row.verify;
}

function summarizeRun(run, updated, turns) {
  if (run.pending_landing != null && run.pending_f3_landing != null) throw new QueryError('INVALID_RUN');
  const slices = [], worker_rounds = [], leases = [];
  const landing = run.landed ?? run.partial_landed;
  const committed = new Set(Object.keys(landing?.slice_heads ?? {}));
  const planned = run.planned_slices ?? Object.keys(run.slices);
  const ready = planned.filter(id => run.slices[id]?.staged_oid || committed.has(id)).length;
  const parts = new Map(run.rounds.map(part => [part.row, part]));
  let staged = 0;
  for (const [slice_id, item] of Object.entries(run.slices)) {
    const lease = item.lease;
    if (openLease(lease)) leases.push(lease);
    if (item.staged_oid) staged++;
    const rounds = item.rounds.map((row, index) => {
      const turn = row.turn;
      const metrics = turn?.metrics ?? {};
      const bound = lease && row.lease_id && row.lease_id === lease.lease_id && row.generation > 0 &&
        row.generation === lease.generation && lease.run_id === run.run_id && lease.slice_id === slice_id;
      const blocked = row.state === 'finished' && row.ok === false && turn?.ok === true &&
        turn.exit_code !== 130 && row.fence_ok !== false &&
        (turn.worker_state === 'blocked' || row.worker_state === 'blocked');
      const verify = verification(row, item, bound, landing) ??
        (blocked ? { ok: false, reason: 'WORKER_NOT_COMPLETED' } : null);
      const session_id = turn?.session_id || row.session_id || (bound && lease.thread_id) || null;
      const attempt = metrics.authorized_attempt_ids?.at(-1) ?? row.budget?.attempt_id;
      const event = turns.byId.get(turn?.preflight_event_id) ?? turns.byAttempt.get(attempt);
      const part = parts.get(row);
      const audit_event_ids = part?.audit_event_ids ?? [];
      const audit = audit_event_ids.at(-1);
      const eventEnd = Number.isFinite(Date.parse(event?.ts)) ? Date.parse(event.ts) : null;
      const eventStart = eventEnd != null && Number.isSafeInteger(event?.duration_ms) && event.duration_ms >= 0
        ? iso(eventEnd - event.duration_ms) : null;
      const unknown = lease?.state === 'UNKNOWN';
      const started_at = row.started_at ?? eventStart;
      const ended_at = row.ended_at ?? (unknown ? null : event?.ts ?? null);
      const loop = [row.reason, turn?.reason, event?.anomaly_type].some(reason =>
        reason === 'turn_loop_breaker' || reason === 'TURN_LOOP_BREAKER');
      const result = {
        slice_id, round: index + 1, session_id, started_at, ended_at,
        exit_code: turn?.exit_code ?? null,
        fence_ok: turn?.exit_code === 130 && !row.pinned_oid ? null : row.fence_ok ?? null,
        verify_ok: verify?.ok ?? null, verify_reason: verify?.reason || null,
        event_id: event?.event_id ?? turn?.preflight_event_id ?? null, audit_event_ids,
        approval_red: metrics.approval_red ?? event?.approval_red ?? 0,
        denial_rules: metrics.denial_rules ?? event?.denial_rules ?? [], subagent_spawns: metrics.subagent_spawns ?? 0,
        has_assumptions: !!turn?.assumptions?.length, cache_hit_rate: metrics.cache_hit_rate ?? null,
        compaction_count: metrics.compaction_count ?? 0, tier_retries: part?.tier_retries ?? 0,
        anomaly_type: audit || row.reason === 'GIT_FENCE_DENY' ? 'GIT_FENCE_DENY' :
          loop ? 'TURN_LOOP_BREAKER' : null,
      };
      worker_rounds.push(result);
      return audit ? { ...result, event_id: audit } : result;
    });
    const latest = rounds.at(-1) ?? { slice_id, round: 0, session_id: lease?.thread_id || item.session_id || null };
    slices.push({ ...latest, absorbed: committed.has(slice_id) });
  }
  for (const lease of run.publication_leases ?? []) {
    if (openLease(lease)) leases.push(lease);
  }
  const summary = ObserverRun({
    ...run, instance_ref: run.instance_id, updated_at: run.ended_at ?? updated.toISOString(),
    goal: goalSummary(run.goal ?? ''), total_slices: planned.length, staged_slices: staged, ready_slices: ready,
    last_event: run.landed ? 'batch_landed' : run.partial_landed ? 'batch_partial_landed' : 'run_active', slices, worker_rounds,
  });
  if (!summary) throw new QueryError('INVALID_RUN');
  return { summary, leases };
}

function phases(branch, runs, children, row) {
  const rows = [];
  function add(kind, start, end) {
    if (start) rows.push({ kind, started_at: start, ended_at: end ?? null });
  }
  for (const run of runs) {
    const starts = run.slices.map(s => s.started_at).filter(Boolean);
    const ends = run.slices.map(s => s.ended_at).filter(Boolean);
    add('dispatch', starts.sort()[0], ends.length === starts.length ? ends.sort().at(-1) : null);
  }
  for (const child of children) add('wait_child', child.created_at, child.merged_at);
  for (const review of branch.reviews) add('review', review.started_at, review.ended_at);
  const last = row.reviews?.at(-1);
  if (last?.verdict === 'PASS' && last.intent_aligned &&
      (branch.merged_at || (Number.isSafeInteger(row.contract_version) && last.contract_version === row.contract_version))) {
    add('wait_user', branch.reviews.at(-1).ended_at, branch.merged_at);
  }
  add('merge', branch.merged_at, branch.merged_at);
  rows.sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at));
  if (branch.created_at) rows.unshift({ kind: 'plan', started_at: branch.created_at, ended_at: rows[0]?.started_at ?? null });
  return rows;
}

// Relay bindings supply a display identifier only. They never enter the grant table.
async function displayLead(primary, instance) {
  if (!instance || !positiveCount(instance.contract_version) || !identifier(instance.instance_id)) return null;
  const key = hash(primary + '\0' + instance.instance_id);
  try {
    const { bytes } = await read(join(roots().config, 'leads', key), { limit: 65536 });
    const binding = decode(bytes);
    if (binding?.contract_version !== instance.contract_version ||
        (Object.hasOwn(binding, 'primary_key') && binding.primary_key !== key)) return null;
    return agyDetailId(binding.recipient) ?? null;
  } catch (error) {
    if (!optionalSource(error)) throw error;
    return null;
  }
}

function isVisibleStatusInstance(row, heads, openInstances) {
  if (row.merge || openInstances.has(row.instance_id) || !heads) return true;
  return typeof row.target_ref === 'string' ? heads.has(row.target_ref) : true;
}

function attributeGateFailureInstance(event, branches, mergedIds) {
  if (event.action !== 'review_gate_failed' || event.instance_ref || !event.branch) return event;
  const eventMs = Date.parse(event.ts);
  if (!Number.isFinite(eventMs)) return event;
  const targetName = short(event.branch);
  const candidates = branches.filter(b => b.branch === targetName);
  if (!candidates.length) return event;
  const matches = [];
  for (const b of candidates) {
    const createdMs = Date.parse(b.created_at);
    const isMerged = b.merged_at != null || mergedIds.has(b.instance_ref);
    const mergedMs = Date.parse(b.merged_at);
    if (!Number.isFinite(createdMs) || (isMerged && !Number.isFinite(mergedMs))) {
      // Incomplete lifecycle evidence cannot prove attribution; if it did not provably end before event.ts, reject ambiguity.
      if (!isMerged || !Number.isFinite(mergedMs) || mergedMs >= eventMs) return event;
      continue;
    }
    if (createdMs <= eventMs && (!isMerged || eventMs <= mergedMs)) matches.push(b);
  }
  return matches.length === 1 ? { ...event, instance_ref: matches[0].instance_ref } : event;
}

async function statusView({ snapshot, linked, occ, local, checkouts, workspaces, checkout }, heads, now = Date.now()) {
  const { corrupt } = snapshot;
  const activeCutoff = now - ACTIVE_WINDOW_HOURS * 3600 * 1000;
  const withinActiveWindow = ts => {
    const at = Date.parse(ts);
    return Number.isFinite(at) && at >= activeCutoff;
  };
  const status = { checkout_paths: checkouts, branches: [], merges: [], runs: [], leases: [...occ.leases],
    delegations: [], events: [], read_turns: [], corrupt_branches: corrupt.branches, corrupt_merges: corrupt.merges,
    corrupt_runs: corrupt.runs, corrupt_delegations: corrupt.delegations, corrupt_events: corrupt.events };
  const events = local.map(({ repo: factRepo, payload: p, ts }) => {
    const rawSession = p.host_session_id ?? p.conv_id ?? (detailId(p.session_id) ? p.session_id : null);
    const session_ref = rawSession ? hash(rawSession) : null;
    return { ...p.metrics, ...p, repo: factRepo, ts, instance_ref: p.instance_id ?? null,
      session_id: detailId(p.session_id) ?? null, session_ref };
  });
  const turns = indexTurns(events);
  const byId = new Map(occ.facts.map(f => [f.fact_id, f]));
  const openInstances = new Set();
  for (const lease of occ.leases) {
    if (!openLease(lease)) continue;
    if (identifier(lease.instance_id)) openInstances.add(lease.instance_id);
    for (const [id, row] of linked.instances) {
      if (short(row.target_ref) === short(lease.branch)) openInstances.add(id);
    }
  }
  const scannedRuns = [];
  for (const run of linked.runs.values()) {
    if (run.corrupt) continue;
    try {
      const { summary, leases } = summarizeRun(run, new Date(byId.get(run.fact_id).ts), turns);
      if (leases.length && identifier(run.instance_id)) openInstances.add(run.instance_id);
      scannedRuns.push({ summary, leases });
    } catch (error) {
      if (!(error instanceof QueryError) && error.message !== 'INVALID_STATUS') throw error;
      status.corrupt_runs++;
    }
  }
  const versions = new Map(), deleted = new Set(), deletedBranches = new Set(), mergedIds = new Set();
  for (const row of linked.instances.values()) {
    const id = row.instance_id;
    const instance = row.facts.map(key => byId.get(key)).find(f => f.kind === 'occ_instance');
    const source = instance?.payload;
    if (!isVisibleStatusInstance(row, heads, openInstances)) {
      deleted.add(id);
      if (typeof row.target_ref === 'string') deletedBranches.add(short(row.target_ref));
      continue;
    }
    if (!row.merge && instance?.source.includes('delegation_branches/') && occ.invalidParents.some(d =>
      d.child_instance_id === id && d.child_branch === short(row.target_ref))) {
      status.corrupt_branches++;
      continue;
    }
    const history = row.merge?.history;
    const reviews = row.reviews.map(r => ({ ...r, detail_id: id }));
    const delegation = linked.delegations.find(d => d.child === row);
    const lead = await displayLead(checkout.primary, source) ??
      [...linked.grants.agy].find(([, grant]) => grant.instance_id === id)?.[0];
    const branch = ObserverBranch({ branch: short(row.target_ref), instance_ref: id,
      coordinator: source?.coordinator ?? 'agy', created_at: row.created_at, merged_at: row.merged_at ?? null,
      base_ref: source?.contract?.base_ref ?? history?.base_ref ?? row.merge?.dest_ref ?? 'refs/heads/main',
      child_wt: source?.gate_evidence?.child_wt ?? history?.child_wt ?? childPath(workspaces[0], row.target_ref),
      parent_branch: delegation?.parent_branch ?? null, delegation_id: delegation?.delegation_id ??
        source?.contract?.delegation_id ?? history?.delegation_id ?? null,
      merged_children: (source?.merged_children ?? []).map(child => child?.child_ref),
      ...(lead ? { agy_lead_session_id: lead } : {}), reviews });
    if (branch) status.branches.push(branch);
    else status.corrupt_branches++;
    versions.set(id, source?.contract_version);
    if (row.merge) {
      mergedIds.add(id);
      // The receipt owns publication fields. Only the history schema may supplement them.
      const merge = ObserverMerge({ ...row.merge, ...(history ? mergeHistoryFields(history) : {}),
        reviews: branch?.reviews ?? reviews, instance_ref: id, merged_at: row.merged_at,
        parent_instance_ref: row.parent_instance_id ?? null, run_ids: row.merge.run_ids ?? [] });
      if (merge) status.merges.push(merge);
      else status.corrupt_merges++;
    }
  }
  for (const receipt of occ.legacyReceipts) {
    const merge = ObserverMerge(receipt);
    if (!merge) {
      status.corrupt_merges++;
      continue;
    }
    status.merges.push(merge);
    mergedIds.add(receipt.instance_ref);
    if (linked.instances.has(receipt.instance_ref)) continue;
    const branch = ObserverBranch({ branch: short(receipt.target_ref), instance_ref: receipt.instance_ref,
      coordinator: 'agy', created_at: null, merged_at: receipt.merged_at, base_ref: 'refs/heads/main',
      child_wt: childPath(workspaces[0], receipt.target_ref), merged_children: [], reviews: [] });
    if (branch) status.branches.push(branch);
    else status.corrupt_branches++;
  }
  for (const { summary, leases } of scannedRuns) {
    if (summary.instance_ref && deleted.has(summary.instance_ref)) continue;
    status.runs.push(summary);
    status.leases.push(...leases);
  }
  for (const d of [...linked.delegations, ...occ.invalidParents]) {
    if (d.state !== 'ACTIVE' && (deleted.has(d.child_instance_id) || deleted.has(d.parent_instance_id))) continue;
    const leases = status.leases.filter(l => l.instance_id === d.child_instance_id ||
      linked.runs.get(l.run_id)?.instance_id === d.child_instance_id);
    status.delegations.push({ ...d, child_instance_ref: d.child_instance_id, parent_instance_ref: d.parent_instance_id,
      open_child_leases: leases.length, unknown_child_leases: leases.filter(l => l.state === 'UNKNOWN').length });
  }
  const visibleBranchNames = new Set(status.branches.map(b => b.branch));
  const deletedOnlyBranches = new Set([...deletedBranches].filter(name => !visibleBranchNames.has(name)));
  const hiddenDeletedPaths = new Set();
  for (const name of deletedOnlyBranches) {
    for (const ws of workspaces) {
      const p = childPath(ws, 'refs/heads/' + name);
      if (p) {
        hiddenDeletedPaths.add(p);
        if (process.platform === 'darwin') hiddenDeletedPaths.add(p.replace(/^\/private\/(tmp|var)\//, '/$1/'));
      }
    }
  }
  for (let event of events) {
    if (!withinActiveWindow(event.ts) || hiddenDeletedPaths.has(event.repo)) continue;
    if (event.instance_ref && deleted.has(event.instance_ref)) continue;
    if (!event.instance_ref && event.branch && deletedOnlyBranches.has(short(event.branch))) continue;
    event = attributeGateFailureInstance(event, status.branches, mergedIds);
    if (event.is_anomaly || ['review_gate_failed', 'turn_complete', 'turn_failed', 'tier_retry',
      'verify_failed', 'pre_tool_deny'].includes(event.action)) {
      status.events.push(event);
    }
    if (['turn_complete', 'turn_failed'].includes(event.action) && ObserverReadTurn(event)) status.read_turns.push(event);
  }
  for (const branch of status.branches) {
    const runs = status.runs.filter(run => run.instance_ref === branch.instance_ref);
    const children = status.branches.filter(child => short(child.base_ref) === branch.branch &&
      (!branch.created_at || Date.parse(child.created_at) >= Date.parse(branch.created_at)) &&
      (!branch.merged_at || Date.parse(child.created_at) <= Date.parse(branch.merged_at)));
    branch.phases = phases(branch, runs, children, { reviews: linked.instances.get(branch.instance_ref)?.reviews ?? [],
      contract_version: versions.get(branch.instance_ref) });
  }
  const projected = projectObserverStatus(status);
  return { ...projected, branches: projected.branches.map(branch => {
    if (branch.agy_lead_session_id != null) return branch;
    const { agy_lead_session_id, ...unbound } = branch;
    return unbound;
  }) };
}

export async function readStatus(repo, now = Date.now(), journal, options = {}) {
  const state = await build(repo, now, { ...options, ...(journal ? { journal } : {}) });
  const heads = state.checkout.root ? await publishedHeads(state.checkout.common) : null;
  return statusView(state, heads, now);
}

function boundedTail(text) {
  if (text == null) return null;
  if (typeof text !== 'string') throw invalid();
  // At most one UTF-16 code unit per UTF-8 byte. Keep the final complete code points.
  const bytes = Buffer.from(text.slice(-VERIFY_TAIL_MAX_BYTES));
  let start = Math.max(0, bytes.length - VERIFY_TAIL_MAX_BYTES);
  while ((bytes[start] & 0xc0) === 0x80) start++;
  return bytes.toString('utf8', start);
}

function verifyDetail(v) {
  if (v == null) return null;
  if (typeof v !== 'object' || Array.isArray(v)) throw invalid();
  const { output_tail } = v;
  return { ok: boolean(v.ok) ?? null, exit_code: signedInt(v.exit_code) ?? null,
    reason: identifier(v.reason) ?? null, vacuous: boolean(v.vacuous) ?? null,
    setup_ms: rate(v.setup_ms) ?? null, exec_ms: rate(v.exec_ms) ?? null,
    postcheck_ms: rate(v.postcheck_ms) ?? null, output_tail: boundedTail(output_tail) };
}

function detailDeliverables(items) {
  if (!Array.isArray(items)) throw invalid();
  return items.map(item => {
    if (typeof item === 'string') return item;
    if (!item || typeof item.path !== 'string' || !item.path ||
        !['add', 'modify', 'delete', 'rename'].includes(item.op) ||
        (item.op === 'rename' ? typeof item.from_path !== 'string' || !item.from_path : item.from_path != null)) {
      throw invalid();
    }
    return item.path;
  });
}

function parseReadPins(pins, { allowMultiVersion = false, lenient = false } = {}) {
  if (!pins || typeof pins !== 'object') {
    if (lenient) return new Map();
    throw invalid();
  }
  const pairs = [];
  if (Array.isArray(pins)) {
    for (const pin of pins) pairs.push([pin?.path, pin?.blob_oid]);
  } else {
    for (const [path, value] of Object.entries(pins)) {
      if (allowMultiVersion && Array.isArray(value)) {
        for (const oid of value) pairs.push([path, oid]);
      } else {
        pairs.push([path, value]);
      }
    }
  }
  const versions = new Map();
  for (const [path, oid] of pairs) {
    if (typeof path !== 'string' || !path || typeof oid !== 'string' || !oid) {
      if (lenient) continue;
      throw invalid();
    }
    const list = versions.get(path) ?? [];
    if (!list.includes(oid)) {
      if (!allowMultiVersion && list.length > 0) {
        if (lenient) continue;
        throw invalid();
      }
      list.push(oid);
      versions.set(path, list);
    }
  }
  return versions;
}

function detailReadPins(pins, { allowMultiVersion = false } = {}) {
  // Python persists an ordered list of {path, blob_oid} pins; rebasing a blocked
  // continuation can retain multiple ordered blob versions for the same path.
  const versions = parseReadPins(pins, { allowMultiVersion });
  return Object.fromEntries([...versions].map(([path, list]) => [path, list.length === 1 ? list[0] : list]));
}

function inheritedAncestors(run, item, slice_id, part) {
  const earlier = run.rounds.filter(p => p.slice_id === slice_id && p.round < part.round);
  const byRound = new Map(), queue = [{ part, excluded: new Set() }];
  const isReplay = p => Boolean(p?.row && (p.row.dispatch_kind === 'replay_tree' || p.row.replay_tree));
  const isWorker = p => Boolean(p?.row && !isReplay(p) && (p.row.dispatch_kind === 'worker' ||
    (!['reverify', 'edits', 'inline_edits'].includes(p.row.dispatch_kind) && !p.row.spec?.edits?.length)));
  const isCandidate = p => isWorker(p) || isReplay(p);
  const roundSession = p => p?.row?.turn?.session_id || p?.row?.session_id ||
    p?.subturns?.find(s => s.session_id)?.session_id || null;
  const enqueueAncestor = (node, excludedSet) => {
    if (!node || node === part) return;
    const prevEntry = byRound.get(node.round);
    if (prevEntry) {
      let widened = false;
      for (const path of prevEntry.excluded) {
        if (!excludedSet.has(path)) {
          prevEntry.excluded.delete(path);
          widened = true;
        }
      }
      if (widened) queue.push({ part: node, excluded: new Set(prevEntry.excluded) });
      return;
    }
    const copy = new Set(excludedSet);
    byRound.set(node.round, { part: node, excluded: copy });
    queue.push({ part: node, excluded: new Set(copy) });
  };
  const rebases = [...(Array.isArray(item?.rebases) ? item.rebases : []), item?.pending_f3_rebase]
    .filter(r => r && typeof r === 'object');
  while (queue.length) {
    const { part: cursor, excluded: baseExcluded } = queue.shift();
    const row = cursor?.row;
    if (!row) continue;
    const before = earlier.filter(p => p.round < cursor.round);
    const nextExcluded = new Set(baseExcluded);
    for (const conflict of Array.isArray(row.rebase_conflicts) ? row.rebase_conflicts : []) {
      if (typeof conflict?.path === 'string') nextExcluded.add(conflict.path);
    }
    const blockedState = row.worker_state === 'blocked' || row.turn?.worker_state === 'blocked';
    const reusedCandidate = row.dispatch_kind === 'reverify' ||
      Boolean(row.candidate_round_id && row.round_id && row.candidate_round_id !== row.round_id) ||
      Boolean(blockedState && row.pinned_oid);
    if (reusedCandidate) {
      const pin = row.pinned_oid, base = row.base_sha, cid = row.candidate_round_id;
      const source = before.findLast(p => isCandidate(p) && p.row?.fence_ok !== false &&
        (!pin || p.row?.pinned_oid === pin) && (!base || !p.row?.base_sha || p.row.base_sha === base) &&
        (!cid || !p.row?.candidate_round_id || p.row.candidate_round_id === cid));
      const exporter = cid ? before.find(p => p.row?.round_id === cid && isCandidate(p) &&
        (!pin || p.row?.pinned_oid === pin) && (!base || !p.row?.base_sha || p.row.base_sha === base)) : null;
      enqueueAncestor(source ?? exporter, baseExcluded);
      if (exporter && exporter !== source) enqueueAncestor(exporter, baseExcluded);
    }
    if (row.dispatch_kind !== 'reverify' && typeof row.session_id === 'string' && row.session_id.length > 0) {
      const prev = before.findLast(p => isWorker(p) && roundSession(p) === row.session_id);
      enqueueAncestor(prev, nextExcluded);
    }
    if (isReplay(cursor) || row.conflict_tree ||
        (Array.isArray(row.rebase_conflicts) && row.rebase_conflicts.length > 0)) {
      const rb = rebases.findLast(r => (!row.base_sha || r.target_tip === row.base_sha) &&
        (row.generation == null || r.generation == null || r.generation <= row.generation));
      if (rb?.old_head_sha) {
        const source = before.findLast(p => isCandidate(p) && p.row?.fence_ok !== false &&
          p.row?.pinned_oid === rb.old_head_sha &&
          (!rb.old_base_sha || !p.row?.base_sha || p.row.base_sha === rb.old_base_sha));
        const cid = source?.row?.candidate_round_id;
        const exporter = cid ? before.find(p => p.row?.round_id === cid && isCandidate(p)) : null;
        enqueueAncestor(source ?? exporter, nextExcluded);
        if (exporter && exporter !== source) enqueueAncestor(exporter, nextExcluded);
      }
    }
  }
  return [...byRound.values()].sort((a, b) => b.part.round - a.part.round);
}

async function sliceDetail({ linked, cache, rolloutFiles }, run_id, slice_id, requested) {
  const run = linked.runs.get(run_id);
  if (!run || run.corrupt || !Object.hasOwn(run.slices, slice_id)) throw invalid();
  const item = run.slices[slice_id];
  const round = requested ? Number(requested) : item.rounds.length;
  const part = run.rounds.find(p => p.slice_id === slice_id && p.round === round);
  if (round && !part) throw invalid();
  const row = part?.row;
  const intent = row?.spec?.intent ?? item.spec?.intent ?? '';
  const summary = row?.turn?.summary ?? '';
  const assumptions = row?.turn?.assumptions ?? [];
  if (!Array.isArray(assumptions) || typeof intent !== 'string' || typeof summary !== 'string' ||
      !assumptions.every(value => typeof value === 'string')) throw invalid();
  const deliverables = detailDeliverables(row?.deliverables ?? row?.turn?.deliverables ?? []);
  const read_pins = detailReadPins(part?.read_pins ?? []);
  const currentVersions = parseReadPins(row?.dynamic_read_pins ?? {}, { allowMultiVersion: true });
  const dynamic_read_pins = Object.fromEntries(
    [...currentVersions].map(([path, list]) => [path, list.length === 1 ? list[0] : list]),
  );
  const currentTurns = [], inheritedParts = [];
  const wantedBySession = new Map();
  const enqueue = (session_id, turn_id) => {
    const grant = linked.grants.codex.get(session_id);
    if (!grant?.allowedTurnIds.has(turn_id)) return false;
    if (!wantedBySession.has(session_id)) wantedBySession.set(session_id, new Set());
    wantedBySession.get(session_id).add(turn_id);
    return true;
  };
  for (const { session_id, turn_id } of part?.subturns ?? []) {
    if (enqueue(session_id, turn_id)) currentTurns.push(`${session_id}:${turn_id}`);
  }
  if (currentVersions.size > 0 && part) {
    for (const { part: priorPart, excluded } of inheritedAncestors(run, item, slice_id, part)) {
      const priorVersions = parseReadPins(priorPart.row?.dynamic_read_pins ?? {}, { allowMultiVersion: true, lenient: true });
      if (!priorVersions.size) continue;
      const allowedPaths = new Set();
      for (const [path, oids] of currentVersions) {
        if (excluded.has(path)) continue;
        const priorOids = priorVersions.get(path);
        if (priorOids?.some(oid => oids.includes(oid))) allowedPaths.add(path);
      }
      if (!allowedPaths.size) continue;
      const turns = [];
      for (const { session_id, turn_id } of priorPart.subturns ?? []) {
        if (enqueue(session_id, turn_id)) turns.push(`${session_id}:${turn_id}`);
      }
      if (turns.length) inheritedParts.push({ turns, allowedPaths });
    }
  }
  const readsByTurn = new Map();
  for (const [session_id, allowedTurnIds] of wantedBySession) {
    try {
      const trajectory = await sliceCodexTrajectory(session_id, null, { allowedTurnIds }, cache, rolloutFiles);
      for (const step of trajectory.steps) {
        if (step.kind === 'task_complete' && Array.isArray(step.reads) && step.reads.length) {
          const id = `${session_id}:${step.turn_id}`;
          if (!readsByTurn.has(id)) readsByTurn.set(id, []);
          readsByTurn.get(id).push(...step.reads);
        }
      }
    } catch (error) {
      if (!['TRACE_UNAVAILABLE', 'ENOENT'].includes(error.code)) throw error;
    }
  }
  const reads = [], seenRanges = new Set();
  const addRange = range => {
    const sig = `${range.path}\0${range.start_line}\0${range.end_line}`;
    if (seenRanges.has(sig)) return;
    seenRanges.add(sig);
    reads.push(range);
  };
  for (const { turns, allowedPaths } of [...inheritedParts].reverse()) {
    for (const id of turns) {
      for (const range of readsByTurn.get(id) ?? []) {
        if (allowedPaths.has(range.path)) addRange(range);
      }
    }
  }
  for (const id of currentTurns) {
    for (const range of readsByTurn.get(id) ?? []) {
      if (currentVersions.has(range.path)) addRange(range);
    }
  }
  const detail = { run_id, slice_id, round, intent, summary, assumptions, deliverables, read_pins, dynamic_read_pins,
    reads, ranges_unavailable: !reads.length, local_verify: verifyDetail(row?.local_verify ?? row?.verify),
    join_verify: verifyDetail(joinVerification(run, slice_id, row, item)) };
  if (Buffer.byteLength(JSON.stringify(detail)) > DETAIL_TEXT_BUDGET_BYTES) throw new QueryError('OUTPUT_LIMIT');
  return detail;
}

async function transcriptVersion(id) {
  const { dev, ino, size, mtimeMs, ctimeMs } = await inspect(join(roots().brain, id, '.system_generated/logs/transcript.jsonl'));
  return [dev, ino, size, mtimeMs, ctimeMs].join(':');
}

export async function readDetail(repo, key, options = {}) {
  if (!validDetail(key)) throw invalid();
  const [kind, body] = key.split(':');
  const [id, second, third] = body.split('/');
  const version = kind === 'agy' ? await transcriptVersion(id).catch(error => {
    if (optionalSource(error)) throw invalid();
    throw error;
  }) : null;
  const state = await build(repo, Date.now(), options);
  if (state.workspaceConflict) throw invalid();
  const { linked, cache } = state;
  if (kind === 'slice') return sliceDetail(state, id, second, third);
  if (kind === 'review') {
    const review = linked.instances.get(id)?.reviews.find(r => r.round === Number(second));
    if (!review) throw invalid();
    return reviewDetail(id, review);
  }
  if (kind === 'codex') {
    const grant = linked.grants.codex.get(id);
    if (!grant) throw invalid();
    return sliceCodexTrajectory(id, second, grant, cache, state.rolloutFiles);
  }
  const grant = linked.grants.agy.get(id);
  if (!grant) throw invalid();
  const header = state.agy.find(f => f.kind === 'agy_header' && f.payload.conv_id === id);
  const metadata = state.agy.filter(f => f.kind === 'agy_step_meta' && f.payload.conv_id === id);
  const boundarySteps = new Set(header?.payload.boundary_steps ?? []);
  for (const f of metadata) if (f.payload.boundary) boundarySteps.add(f.payload.step_index);
  for (const step of linked.steps) if (step.conv_id === id && step.boundary) boundarySteps.add(step.step_index);
  const allowedSteps = new Set(metadata.filter(f => !f.payload.boundary && !boundarySteps.has(f.payload.step_index) &&
    grant.allowedSteps.has(f.payload.step_index)).map(f => f.payload.step_index));
  const full = Boolean(!boundarySteps.size && grant.full && header?.payload.single_repo === true);
  const detail = await sliceAgyTrajectory(id, { allowedSteps, full, boundarySteps }, cache);
  if (version !== await transcriptVersion(id)) throw new QueryError('TRACE_UNAVAILABLE');
  return detail;
}
