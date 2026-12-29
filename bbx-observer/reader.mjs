import { checkoutPaths, childPath, repository, workspaceRoots } from './repository.mjs';
import { readJournal, readPolicies } from './journal.mjs';
import { basename, join } from 'node:path';
import { HISTORY } from './public/timeline.mjs';
import { decode, inspect, names, QueryError, read, readPool } from './source.mjs';
import {
  goalSummary, ObserverBranch, ObserverDelegation, ObserverMerge, ObserverRun, ObserverLease,
  mergeHistoryFields, projectObserverStatus,
} from './projection.mjs';
import { bindLeads, traceDetail, reviewDetail } from './traces.mjs';

export { readJournal };
export { publicError, readPool } from './source.mjs';
export function validDetail(key) {
  if (typeof key !== 'string' || key.includes('..')) return false;
  if (/^(agy|codex):[A-Za-z0-9][A-Za-z0-9._-]{0,119}$/.test(key)) return true;
  if (/^review:[A-Za-z0-9][A-Za-z0-9._-]{0,119}\/[1-9]\d{0,15}$/.test(key)) {
    return Number.isSafeInteger(Number(key.split('/')[1]));
  }
  return /^slice:[A-Za-z0-9][A-Za-z0-9._-]{0,63}\/[A-Za-z0-9][A-Za-z0-9._-]{0,63}$/.test(key)
    && !/^slice:children\//i.test(key) && !/\.lock(\/|$)/.test(key);
}

const short = target => target.replace(/^refs\/heads\//, '');
const openLease = lease => ['ACTIVE', 'SUBMITTED', 'UNKNOWN'].includes(lease?.state);
const iso = value => new Date(value).toISOString();

export async function readRepos(now = Date.now(), journal) {
  journal ??= await readJournal(now);
  const latest = new Map();
  for (const { repo, ts } of journal.events) {
    if (!latest.has(repo) || Date.parse(ts) > Date.parse(latest.get(repo))) latest.set(repo, ts);
  }
  const refs = new Map();
  for (const [repo, updated_at] of latest) {
    try {
      const { primary } = await repository(repo);
      if (!refs.has(primary) || Date.parse(updated_at) > Date.parse(refs.get(primary).updated_at)) {
        refs.set(primary, { repo: primary, repo_name: basename(primary), updated_at });
      }
    } catch (error) {
      if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES'].includes(error.code)) throw error;
    }
  }
  return [...refs.values()].sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
}

function reviews(row) {
  return (row.reviews ?? []).map(review => {
    const interval = row.contract ? row.gate_evidence?.review_times?.[review.out_path] : review;
    const evidence = row.review_evidence?.[review.round];
    const bound = evidence && ['reviewed_sha', 'main_base_sha', 'contract_version']
      .every(field => evidence[field] === review[field]) ? evidence : {};
    return {
      ...review, detail_id: row.instance_id,
      started_at: interval?.started_at ?? null, ended_at: interval?.ended_at ?? null,
      preflight_gate_ms: interval?.preflight_gate_ms ?? null,
      review_llm_ms: interval?.review_llm_ms ?? null,
      mode: review.review_mode ?? bound.review_mode ??
        (review.gate_only_refresh || bound.gate_only_refresh ? 'gate_only_skip' : 'trunk_final'),
    };
  });
}

function indexTurns(events) {
  const byId = new Map(), byAttempt = new Map(), audits = new Map();
  for (const event of events) {
    if (event.action === 'turn_complete' || event.action === 'turn_failed') {
      byId.set(event.event_id, event);
      if (event.preflight_event_id) byId.set(event.preflight_event_id, event);
      if (event.correlation_id) byAttempt.set(event.correlation_id, event);
    } else if (event.action === 'verify_failed' && event.lease_id && event.anomaly_type === 'GIT_FENCE_DENY') {
      if (!audits.has(event.lease_id)) audits.set(event.lease_id, []);
      audits.get(event.lease_id).push(event);
    }
  }
  return { byId, byAttempt, audits };
}

function projectedLease(lease, anchor, sliceId) {
  if (lease.state === 'UNKNOWN' && anchor?.state === 'SUBMITTED' && anchor.slice_id === sliceId &&
      anchor.lease_id && anchor.lease_id === lease.lease_id) return anchor;
  if (lease.state !== 'ACTIVE') return lease;
  if (Number.isInteger(lease.job_pid) && lease.job_pid > 0 && lease.job_pid <= 0x7fffffff) {
    try {
      process.kill(lease.job_pid, 0);
      return lease;
    } catch (error) {
      if (error.code === 'EPERM') return lease;
      if (error.code !== 'ESRCH') throw error;
    }
  }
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
  const pending = run.pending_f3_landing;
  const anchor = pending?.mode === 'absorb_group' ? pending.anchor_lease : null;
  const committed = new Set(Object.keys(landing?.slice_heads ?? {}));
  const ready = run.planned_slices.filter(id => run.slices[id]?.staged_oid || committed.has(id)).length;
  let staged = 0;
  for (const [slice_id, item] of Object.entries(run.slices)) {
    const lease = item.lease && projectedLease(item.lease, anchor, slice_id);
    if (openLease(lease)) leases.push(lease);
    if (item.staged_oid) staged++;
    const rounds = item.rounds.map((row, index) => {
      const turn = row.turn;
      const metrics = turn?.metrics ?? {};
      const bound = lease && row.lease_id && row.lease_id === lease.lease_id && row.generation > 0 &&
        row.generation === lease.generation && lease.run_id === run.run_id && lease.slice_id === slice_id;
      const verify = verification(row, item, bound, landing);
      const session_id = turn?.session_id || row.session_id || (bound && lease.thread_id) || null;
      const attempt = metrics.authorized_attempt_ids?.at(-1) ?? row.budget?.attempt_id;
      const event = turns.byId.get(turn?.preflight_event_id) ?? turns.byAttempt.get(attempt);
      const audits = turns.audits.get(row.lease_id) ?? [];
      const audit = audits.at(-1);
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
        event_id: event?.event_id ?? turn?.preflight_event_id ?? null, audit_event_ids: audits.map(e => e.event_id),
        approval_red: metrics.approval_red ?? event?.approval_red ?? 0,
        denial_rules: metrics.denial_rules ?? event?.denial_rules ?? [], subagent_spawns: metrics.subagent_spawns ?? 0,
        has_assumptions: !!turn?.assumptions?.length, cache_hit_rate: metrics.cache_hit_rate ?? null,
        compaction_count: metrics.compaction_count ?? 0, tier_retries: Math.max(0, (metrics.authorized_attempt_ids?.length ?? 0) - 1),
        anomaly_type: audit || row.reason === 'GIT_FENCE_DENY' ? 'GIT_FENCE_DENY' :
          loop ? 'TURN_LOOP_BREAKER' : null,
      };
      worker_rounds.push(result);
      return audit ? { ...result, event_id: audit.event_id } : result;
    });
    const latest = rounds.at(-1) ?? { slice_id, round: 0, session_id: lease?.thread_id || item.session_id || null };
    slices.push({ ...latest, absorbed: committed.has(slice_id) });
  }
  for (const lease of run.publication_leases ?? []) {
    if (openLease(lease)) leases.push(projectedLease(lease));
  }
  const summary = ObserverRun({
    ...run, instance_ref: run.instance_id, updated_at: run.ended_at ?? updated.toISOString(),
    goal: goalSummary(run.goal ?? ''), total_slices: run.planned_slices.length, staged_slices: staged, ready_slices: ready,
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

async function gitRefs(common) {
  try {
    await inspect(join(common, 'HEAD'));
  } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
  const packed = new Set();
  try {
    const text = (await read(join(common, 'packed-refs'))).bytes.toString('utf8');
    for (const line of text.split('\n')) {
      if (!line || line.startsWith('#') || line.startsWith('^')) continue;
      const [, ref] = line.split(' ');
      if (ref) packed.add(ref);
    }
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
  }
  return async targetRef => {
    if (typeof targetRef !== 'string' || !targetRef.startsWith('refs/') || targetRef.includes('..')) return false;
    if (packed.has(targetRef)) return true;
    try {
      return (await inspect(join(common, targetRef))).isFile();
    } catch (error) {
      if (error.code === 'ENOENT') return false;
      throw error;
    }
  };
}

async function collect(repo, now, journal, detail) {
  const checkout = await repository(repo);
  const { root, common } = checkout;
  const checkouts = await checkoutPaths(checkout, repo, journal.events);
  const workspaces = await workspaceRoots(checkout, checkouts);
  const refExists = await gitRefs(common);
  function eventPaths(targets) {
    const paths = new Set(checkouts);
    for (const target of targets) {
      for (const workspace of workspaces) paths.add(childPath(workspace, target));
    }
    return paths;
  }
  const status = { checkout_paths: [...checkouts].sort(),
    branches: [], merges: [], runs: [], leases: [], delegations: [], events: [], read_turns: [],
    corrupt_branches: 0, corrupt_merges: 0, corrupt_runs: 0, corrupt_delegations: 0, corrupt_events: journal.corrupt };
  const instances = new Map(), receipts = new Map(), versions = new Map();
  const damaged = new Set();
  async function scan(folder, field, visit) {
    const files = new Map();
    const folders = ['runs', 'delegations'].includes(folder) ? [folder, 'archive/' + folder] : [folder];
    for (const source of folders) {
      const dir = join(root, source);
      for (const name of await names(dir)) {
        if (!name.endsWith('.json') || files.has(name)) continue;
        if (folder === 'leases' && !damaged.has(name.split('+', 1)[0])) continue;
        files.set(name, join(dir, name));
      }
    }
    for (const [name, path] of files) {
      try {
        const { bytes, updated } = await read(path, folder === 'runs' ? { limit: 64 * 1024 * 1024 } : {});
        const row = decode(bytes);
        if (!row || typeof row !== 'object' || Array.isArray(row)) throw new QueryError('INVALID_RECORD');
        await visit(row, updated, name);
      } catch {
        status['corrupt_' + field]++;
        if (folder === 'runs') damaged.add(name.slice(0, -5));
      }
    }
  }
  for (const folder of ['instances', 'delegation_branches']) {
    await scan(folder, 'branches', row => {
      if (typeof row.instance_id !== 'string' || typeof row.target_ref !== 'string' || !row.contract ||
          !Array.isArray(row.reviews ?? []) || !Array.isArray(row.merged_children ?? []) ||
          row.reviews?.some(review => !review) || row.merged_children?.some(child => !child)) throw new QueryError('INVALID_BRANCH');
      if (row.gate_evidence?.instance_id !== row.instance_id) delete row.gate_evidence;
      instances.set(row.instance_id, row);
    });
  }
  await scan('merges', 'merges', async (record, updated, name) => {
    const row = { ...record, reviews: [], merged_at: updated.toISOString() };
    // Only a published receipt with the same OCC owner authenticates its history.
    try {
      const path = join(root, 'merges', name.replace(/\.json$/, '.history'));
      const history = decode((await read(path)).bytes);
      if (!['target_ref', 'instance_id', 'verified_sha'].every(key =>
        typeof record[key] === 'string' && history[key] === record[key])) throw new QueryError('INVALID_MERGE');
      Object.assign(row, mergeHistoryFields(history));
    } catch (error) {
      if (error.code !== 'ENOENT') status.corrupt_merges++;
    }
    const merge = ObserverMerge({ ...row, instance_ref: row.instance_id, parent_instance_ref: row.parent_instance_id ?? null,
      reviews: reviews(row) });
    if (!merge || !merge.instance_ref || !merge.target_ref) throw new QueryError('INVALID_MERGE');
    receipts.set(row.instance_id, row);
    status.merges.push(merge);
    if (!instances.has(row.instance_id)) instances.set(row.instance_id, row);
  });
  const livePaths = eventPaths([...instances.values()].map(row => row.target_ref));
  const events = journal.events.filter(e => livePaths.has(e.repo) && Date.parse(e.ts) >= now - HISTORY);
  const turns = indexTurns(events);
  const scannedRuns = [];
  const openInstances = new Set();
  await scan('runs', 'runs', (run, updated, name) => {
    if (name !== run.run_id + '.json') throw new QueryError('INVALID_RUN');
    const { summary, leases } = summarizeRun(run, updated, turns);
    if (leases.length && typeof run.instance_id === 'string') openInstances.add(run.instance_id);
    const slice_id = detail?.key.startsWith('slice:' + run.run_id + '/') ? detail.key.split('/')[1] : null;
    const slice = slice_id && Object.hasOwn(run.slices, slice_id) ? run.slices[slice_id] : null;
    scannedRuns.push({ summary, leases, slice });
  });
  if (damaged.size) {
    await scan('leases', 'runs', (row, updated, name) => {
      const lease = ObserverLease(row);
      if (!lease?.lease_id || !lease.generation || !lease.branch || !lease.slice_id || !damaged.has(lease.run_id) ||
          !openLease(lease) ||
          name !== lease.run_id + '+' + lease.slice_id + '.json') throw new QueryError('INVALID_LEASE');
      status.leases.push(lease);
      for (const [id, instance] of instances) {
        if (short(instance.target_ref) === short(lease.branch)) openInstances.add(id);
      }
    });
  }
  const deleted = new Set();
  if (refExists) {
    for (const [id, row] of instances) {
      if (!receipts.has(id) && !openInstances.has(id) && !(await refExists(row.target_ref))) {
        deleted.add(id);
        instances.delete(id);
      }
    }
  }
  for (const [id, row] of instances) {
    const receipt = receipts.get(id);
    status.branches.push({
      branch: short(row.target_ref), instance_ref: id, coordinator: row.coordinator ?? 'agy',
      base_ref: row.contract?.base_ref ?? receipt?.base_ref ?? receipt?.dest_ref ?? 'refs/heads/main',
      child_wt: row.gate_evidence?.child_wt ?? receipt?.child_wt ?? childPath(workspaces[0], row.target_ref),
      created_at: row.gate_evidence?.created_at ?? receipt?.created_at ?? null, merged_at: receipt?.merged_at ?? null,
      delegation_id: row.contract?.delegation_id ?? receipt?.delegation_id ?? null, reviews: reviews(row),
      merged_children: (row.merged_children ?? []).map(child => child.child_ref),
    });
    versions.set(id, row.contract_version);
  }
  for (const { summary, leases, slice } of scannedRuns) {
    if (deleted.has(summary.instance_ref)) continue;
    status.runs.push(summary);
    status.leases.push(...leases);
    if (slice) detail.slice = slice;
  }
  await scan('delegations', 'delegations', (row, updated) => {
    if (row.state !== 'ACTIVE' && (deleted.has(row.child_instance_id) || deleted.has(row.parent_instance_id))) return;
    const leases = status.leases.filter(l => l.instance_id === row.child_instance_id);
    const updated_at = row.updated_ts ? iso(row.updated_ts * 1000) : updated.toISOString();
    const d = ObserverDelegation({ ...row, child_instance_ref: row.child_instance_id, parent_instance_ref: row.parent_instance_id,
      open_child_leases: leases.length, unknown_child_leases: leases.filter(l => l.state === 'UNKNOWN').length,
      created_at: row.created_ts ? iso(row.created_ts * 1000) : null,
      ended_at: row.state === 'ACTIVE' ? null : updated_at, updated_at });
    if (!d?.delegation_id || !d.child_branch || !d.state) throw new QueryError('INVALID_DELEGATION');
    status.delegations.push(d);
    const branch = status.branches.find(b => b.instance_ref === d.child_instance_ref);
    if (branch) {
      branch.parent_branch = row.parent_branch;
      branch.delegation_id = d.delegation_id;
    }
  });
  status.branches = status.branches.map(ObserverBranch).filter(branch => {
    if (!branch) status.corrupt_branches++;
    return branch;
  });
  // A persisted display path cannot grant access to another repository's journal.
  const paths = eventPaths(status.branches.map(b => 'refs/heads/' + b.branch));
  if (detail?.key.startsWith('codex:')) detail.paths = paths;
  for (let event of events) {
    if (!paths.has(event.repo) || (event.instance_ref && deleted.has(event.instance_ref))) continue;
    if (event.action === 'review_gate_failed' && !event.instance_ref && event.branch) {
      const matches = status.branches.filter(b => b.branch === short(event.branch) &&
        (!b.created_at || Date.parse(b.created_at) <= Date.parse(event.ts)) &&
        (!b.merged_at || Date.parse(b.merged_at) >= Date.parse(event.ts)));
      if (matches.length === 1) event = { ...event, instance_ref: matches[0].instance_ref };
    }
    if (event.is_anomaly || ['review_gate_failed', 'turn_complete', 'turn_failed', 'verify_failed', 'pre_tool_deny'].includes(event.action)) {
      status.events.push(event);
    }
    if (readPolicies.has(event.policy_id) && ['turn_complete', 'turn_failed'].includes(event.action)) status.read_turns.push(event);
  }
  for (const branch of status.branches) {
    const runs = status.runs.filter(run => run.instance_ref === branch.instance_ref);
    const children = status.branches.filter(child => short(child.base_ref) === branch.branch &&
      (!branch.created_at || Date.parse(child.created_at) >= Date.parse(branch.created_at)) &&
      (!branch.merged_at || Date.parse(child.created_at) <= Date.parse(branch.merged_at)));
    const row = instances.get(branch.instance_ref);
    branch.phases = phases(branch, runs, children, row);
    for (const review of row.reviews ?? []) {
      if (detail?.key === 'review:' + branch.instance_ref + '/' + review.round) detail.review = review;
    }
  }
  if (!detail || detail.key.startsWith('agy:')) await bindLeads(checkouts, status, versions, now, journal);
  return projectObserverStatus(status);
}

export async function readStatus(repo, now = Date.now(), journal) {
  return collect(repo, now, journal ?? await readJournal(now));
}

async function liveSession(paths, id) {
  const pool = await readPool();
  return pool.running && pool.live_turns.some(turn => turn.session_id === id && paths.has(turn.repo));
}

export async function readDetail(repo, key) {
  if (!validDetail(key)) throw new QueryError('INVALID_DETAIL');
  const detail = { key };
  const now = Date.now();
  const status = await collect(repo, now, await readJournal(now), detail);
  const [kind, id] = key.split(':');
  const [first, second] = id.split('/');
  if (detail.slice) {
    const row = detail.slice.rounds.at(-1);
    const intent = row?.spec?.intent ?? detail.slice.spec?.intent ?? '';
    const summary = row?.turn?.summary ?? '';
    const assumptions = row?.turn?.assumptions ?? [];
    if (!Array.isArray(assumptions) || ![intent, summary, ...assumptions].every(value => typeof value === 'string')) {
      throw new QueryError('INVALID_DETAIL');
    }
    return { run_id: first, slice_id: second, intent, summary, assumptions };
  }
  if (detail.review) return reviewDetail(first, detail.review);
  if (kind === 'agy' && status.branches.some(b => b.agy_lead_session_id === id)) return traceDetail(kind, id);
  if (kind === 'codex' && (status.events.some(e => e.session_id === id) ||
      status.runs.some(run => [...run.slices, ...run.worker_rounds].some(row => row.session_id === id)) ||
      await liveSession(detail.paths, id))) {
    return traceDetail(kind, id);
  }
  throw new QueryError('INVALID_DETAIL');
}
