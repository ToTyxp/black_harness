import { createHash } from 'node:crypto';
import { basename, dirname, join, resolve } from 'node:path';
import { HISTORY } from './public/timeline.mjs';
import { decode, inspect, names, QueryError, read, readPool, roots } from './source.mjs';
import {
  goalSummary, ObserverBranch, ObserverDelegation, ObserverMerge, ObserverRun, ObserverReadTurn, ObserverEvent,
  mergeHistoryFields, projectObserverStatus,
} from './projection.mjs';
import { bindLeads, traceDetail, reviewDetail } from './traces.mjs';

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

const hash = text => createHash('sha256').update(text).digest('hex');
const short = target => target.replace(/^refs\/heads\//, '');
const openLease = lease => ['ACTIVE', 'SUBMITTED', 'UNKNOWN'].includes(lease?.state);
const iso = value => new Date(value).toISOString();
const readPolicies = new Set(['guard:rpc_roles.exec.readonly', 'guard:rpc_roles.exec.cow']);

async function repository(repo) {
  if (typeof repo !== 'string' || !repo.startsWith('/') || repo !== resolve(repo) || repo.includes('\0')) {
    throw new QueryError('INVALID_REPO');
  }
  const root = join(repo, '.git/bbx');
  for (const path of [repo, dirname(root), root]) {
    if (!(await inspect(path)).isDirectory()) throw new QueryError('INVALID_REPO');
  }
  return root;
}

export async function readJournal(now = Date.now()) {
  const journal = { events: [], corrupt: 0 };
  for (const date of [now - 86400000, now]) {
    const path = resolve(roots().logs, 'events', iso(date).slice(0, 10) + '.jsonl');
    let bytes;
    try {
      ({ bytes } = await read(path, { limit: 64 * 1024 * 1024 }));
    } catch (error) {
      if (error.code === 'ENOENT') continue;
      throw error;
    }
    let offset = 0;
    for (let end; (end = bytes.indexOf(10, offset)) >= 0; offset = end + 1) {
      try {
        const event = decode(bytes.subarray(offset, end));
        if (typeof event?.event_id !== 'string' || !Number.isFinite(Date.parse(event.ts)) ||
            typeof event.action !== 'string') throw new QueryError('INVALID_EVENT');
        const local = event.local_only;
        const repo = local?.repo || local?.workspace;
        if (typeof repo !== 'string' || !repo.startsWith('/')) continue;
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
            ? 'GIT_FENCE_DENY' : event.anomaly_type,
          correlation_id: event.correlation_id, preflight_event_id: event.preflight_event_id,
          lease_id: metrics.lease_id ?? event.correlation_id,
          instance_ref: metrics.instance_id ?? local.instance_id ?? (gate ? event.correlation_id : null),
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
        journal.events.push(entry);
      } catch {
        journal.corrupt++;
      }
    }
  }
  return journal;
}

export async function readRepos(now = Date.now(), journal) {
  journal ??= await readJournal(now);
  const latest = new Map();
  for (const { repo, ts } of journal.events) {
    if (!latest.has(repo) || Date.parse(ts) > Date.parse(latest.get(repo))) latest.set(repo, ts);
  }
  const refs = [];
  for (const [repo, updated_at] of latest) {
    try {
      await repository(repo);
      refs.push({ repo, repo_name: basename(repo), updated_at });
    } catch (error) {
      if (!(error instanceof QueryError) && !['ENOENT', 'ENOTDIR', 'EACCES'].includes(error.code)) throw error;
    }
  }
  return refs.sort((a, b) => Date.parse(b.updated_at) - Date.parse(a.updated_at));
}

function childPath(repo, target) {
  const root = '.bbx-worktrees-' + hash(join(repo, '.git')).slice(0, 16);
  return join(dirname(repo), root, 'children', target.toLowerCase().includes('--dep-') ? 'delegations' : '',
    basename(target).slice(0, 48) + '-' + hash(target).slice(0, 16));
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

function projectedLease(lease, item) {
  // Before claim the PID belongs to the submitter.
  if (lease.state !== 'ACTIVE' || (item && 'reservation' in item && !item.claimed)) return lease;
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

function summarizeRun(run, updated, turns) {
  const slices = [], worker_rounds = [], leases = [];
  let staged = 0;
  for (const [slice_id, item] of Object.entries(run.slices)) {
    const lease = item.lease && projectedLease(item.lease, item);
    if (openLease(lease)) leases.push(lease);
    if (item.staged_oid) staged++;
    const rounds = item.rounds.map((row, index) => {
      const turn = row.turn;
      const metrics = turn?.metrics ?? {};
      const bound = lease && row.lease_id && row.lease_id === lease.lease_id && row.generation > 0 &&
        row.generation === lease.generation && lease.run_id === run.run_id && lease.slice_id === slice_id;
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
      const result = {
        slice_id, round: index + 1, session_id, started_at, ended_at,
        exit_code: turn?.exit_code ?? null, fence_ok: row.fence_ok ?? null,
        event_id: event?.event_id ?? turn?.preflight_event_id ?? null, audit_event_ids: audits.map(e => e.event_id),
        approval_red: metrics.approval_red ?? event?.approval_red ?? 0,
        denial_rules: metrics.denial_rules ?? event?.denial_rules ?? [], subagent_spawns: metrics.subagent_spawns ?? 0,
        has_assumptions: !!turn?.assumptions?.length, cache_hit_rate: metrics.cache_hit_rate ?? null,
        compaction_count: metrics.compaction_count ?? 0, tier_retries: Math.max(0, (metrics.authorized_attempt_ids?.length ?? 0) - 1),
        anomaly_type: audit || row.reason === 'GIT_FENCE_DENY' ? 'GIT_FENCE_DENY' : null,
      };
      worker_rounds.push(result);
      return audit ? { ...result, event_id: audit.event_id } : result;
    });
    slices.push(rounds.at(-1) ?? { slice_id, round: 0, session_id: lease?.thread_id || item.session_id || null });
  }
  for (const lease of run.publication_leases ?? []) {
    if (openLease(lease)) leases.push(projectedLease(lease));
  }
  const summary = ObserverRun({
    ...run, instance_ref: run.instance_id, updated_at: run.ended_at ?? updated.toISOString(),
    goal: goalSummary(run.goal ?? ''), total_slices: run.planned_slices.length, staged_slices: staged,
    last_event: run.landed ? 'batch_landed' : 'run_active', slices, worker_rounds,
  });
  if (!summary) throw new QueryError('INVALID_RUN');
  return { summary, leases };
}

function phases(branch, runs, children) {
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
  const last = branch.reviews.at(-1);
  if (last?.verdict === 'PASS' && last.intent_aligned) add('wait_user', last.ended_at, branch.merged_at);
  add('merge', branch.merged_at, branch.merged_at);
  rows.sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at));
  if (branch.created_at) rows.unshift({ kind: 'plan', started_at: branch.created_at, ended_at: rows[0]?.started_at ?? null });
  return rows;
}

async function gitRefs(repo) {
  try {
    await inspect(join(repo, '.git/HEAD'));
  } catch (error) {
    if (error.code === 'ENOENT') return null;
    throw error;
  }
  const packed = new Set();
  try {
    const text = (await read(join(repo, '.git/packed-refs'))).bytes.toString('utf8');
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
      return (await inspect(join(repo, '.git', targetRef))).isFile();
    } catch (error) {
      if (error.code === 'ENOENT') return false;
      throw error;
    }
  };
}

async function collect(repo, now, journal, detail) {
  const root = await repository(repo);
  const refExists = await gitRefs(repo);
  const status = { branches: [], merges: [], runs: [], leases: [], delegations: [], events: [], read_turns: [],
    corrupt_branches: 0, corrupt_merges: 0, corrupt_runs: 0, corrupt_delegations: 0, corrupt_events: journal.corrupt };
  const instances = new Map(), receipts = new Map(), versions = new Map();
  async function scan(folder, field, visit) {
    const dir = join(root, folder);
    for (const name of await names(dir)) {
      if (!name.endsWith('.json')) continue;
      try {
        const { bytes, updated } = await read(join(dir, name));
        const row = decode(bytes);
        if (!row || typeof row !== 'object' || Array.isArray(row)) throw new QueryError('INVALID_RECORD');
        await visit(row, updated, name);
      } catch {
        status['corrupt_' + field]++;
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
  const livePaths = new Set([repo, ...[...instances.values()].map(row => childPath(repo, row.target_ref))]);
  const events = journal.events.filter(e => livePaths.has(e.repo) && Date.parse(e.ts) >= now - HISTORY);
  const turns = indexTurns(events);
  const scannedRuns = [];
  const openInstances = new Set();
  await scan('runs', 'runs', (run, updated, name) => {
    if (name !== run.run_id + '.json') throw new QueryError('INVALID_RUN');
    const { summary, leases } = summarizeRun(run, updated, turns);
    if (leases.length && typeof run.instance_id === 'string') openInstances.add(run.instance_id);
    scannedRuns.push({ run, summary, leases });
  });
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
    const branch = ObserverBranch({
      branch: short(row.target_ref), instance_ref: id, coordinator: row.coordinator ?? 'agy',
      base_ref: row.contract?.base_ref ?? receipt?.base_ref ?? receipt?.dest_ref ?? 'refs/heads/main',
      child_wt: row.gate_evidence?.child_wt ?? receipt?.child_wt ?? childPath(repo, row.target_ref),
      created_at: row.gate_evidence?.created_at ?? receipt?.created_at ?? null, merged_at: receipt?.merged_at ?? null,
      delegation_id: row.contract?.delegation_id ?? receipt?.delegation_id ?? null, reviews: reviews(row),
      merged_children: (row.merged_children ?? []).map(child => child.child_ref),
    });
    if (!branch) { status.corrupt_branches++; continue; }
    versions.set(id, row.contract_version);
    status.branches.push(branch);
    for (const review of row.reviews ?? []) {
      if (detail?.key === 'review:' + id + '/' + review.round) detail.review = review;
    }
  }
  // A persisted display path cannot grant access to another repository's journal.
  const paths = new Set([repo, ...status.branches.map(b => childPath(repo, 'refs/heads/' + b.branch))]);
  if (detail?.key.startsWith('codex:')) detail.paths = paths;
  for (const event of events) {
    if (!paths.has(event.repo) || (event.instance_ref && deleted.has(event.instance_ref))) continue;
    if (event.action === 'review_gate_failed' && !event.instance_ref && event.branch) {
      const matches = status.branches.filter(b => b.branch === short(event.branch) &&
        (!b.created_at || Date.parse(b.created_at) <= Date.parse(event.ts)) &&
        (!b.merged_at || Date.parse(b.merged_at) >= Date.parse(event.ts)));
      if (matches.length === 1) event.instance_ref = matches[0].instance_ref;
    }
    if (event.is_anomaly || ['review_gate_failed', 'turn_complete', 'turn_failed', 'verify_failed', 'pre_tool_deny'].includes(event.action)) {
      status.events.push(event);
    }
    if (readPolicies.has(event.policy_id) && ['turn_complete', 'turn_failed'].includes(event.action)) status.read_turns.push(event);
  }
  for (const { run, summary, leases } of scannedRuns) {
    if (deleted.has(summary.instance_ref)) continue;
    status.runs.push(summary);
    status.leases.push(...leases);
    if (detail?.key.startsWith('slice:' + run.run_id + '/')) {
      const slice_id = detail.key.split('/')[1];
      if (Object.hasOwn(run.slices, slice_id)) detail.slice = run.slices[slice_id];
    }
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
      branch.parent_branch = d.parent_branch;
      branch.delegation_id = d.delegation_id;
    }
  });
  for (const branch of status.branches) {
    const runs = status.runs.filter(run => run.instance_ref === branch.instance_ref);
    const children = status.branches.filter(child => short(child.base_ref) === branch.branch &&
      (!branch.created_at || Date.parse(child.created_at) >= Date.parse(branch.created_at)) &&
      (!branch.merged_at || Date.parse(child.created_at) <= Date.parse(branch.merged_at)));
    branch.phases = phases(branch, runs, children);
  }
  if (!detail || detail.key.startsWith('agy:')) await bindLeads(repo, status, versions, now, journal);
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
