import { INACTIVE_HIDE_HOURS, WINDOW_MIN } from '../config.mjs';

export const MIN = 60_000;
export const WINDOW = WINDOW_MIN * MIN;
export const HISTORY = INACTIVE_HIDE_HOURS * 60 * MIN;
const clamp = (value, min, max) => Math.max(min, Math.min(max, value));

export function viewport(now, end = now) {
  const to = clamp(end, now - HISTORY + WINDOW, now);
  const from = to - WINDOW;
  const ticks = [];
  const step = 5 * MIN;
  for (let t = Math.ceil(from / step) * step; t <= to; t += step) ticks.push(t);
  return { from, to, ticks, follow: to === now };
}

export const pan = (end, pixels, width) => end + pixels / width * WINDOW;
export const jump = (now, ratio) => now - HISTORY + ratio * HISTORY + WINDOW / 2;
export const position = (time, { from, to }, left, width) =>
  left + clamp((time - from) / (to - from), 0, 1) * width;

function overlaps(item, view) {
  return item.start != null && item.start <= view.to && (item.end ?? Infinity) >= view.from;
}

export function layout(lead, view, expanded) {
  const phases = lead.phases.filter(p => overlaps(p, view));
  const tracks = [];
  const workers = lead.workers.filter(w => overlaps(w, view)).sort((a, b) => a.start - b.start)
    .map(worker => {
      let track = tracks.findIndex(end => end <= worker.start);
      if (track < 0) track = tracks.length;
      tracks[track] = worker.end ?? Infinity;
      return { worker, track: expanded ? track : Math.min(2, track) };
    });
  const idle = !phases.length && !workers.length;
  return { phases, workers, idle, height: idle ? 27 : expanded ? 40 + tracks.length * 24 : 56 };
}

export function repositoryRows(leads, view, expanded) {
  const active = [], idle = [];
  // A merge receipt can outlive both checkouts. Keep both ends of its curve in view.
  const merging = new Set();
  for (const lead of leads) {
    if (lead.merged != null && lead.merged >= view.from && lead.merged <= view.to) {
      merging.add(lead.id);
      if (lead.parentId) merging.add(lead.parentId);
    }
  }
  leads.forEach((lead, index) => {
    const open = expanded.has(lead.id);
    const row = layout(lead, view, open);
    const group = row.idle && !merging.has(lead.id) ? idle : active;
    group.push({ lead, index, open, row });
  });
  return { active, idle };
}

const branchName = ref => ref?.replace(/^refs\/heads\//, '') || '';
const time = value => value ? Date.parse(value) : null;
const labels = {
  plan: '拆片', dispatch: '派工', wait_child: '等待子支', wait_user: '等待用户', merge: '合流', review: '审查',
};

function orderLeads(leads) {
  const children = new Map();
  for (const lead of leads.values()) {
    if (!leads.has(lead.parentId)) continue;
    if (!children.has(lead.parentId)) children.set(lead.parentId, []);
    children.get(lead.parentId).push(lead);
  }
  const ordered = [];
  const seen = new Set();
  function visit(lead, depth) {
    if (seen.has(lead)) return;
    seen.add(lead);
    ordered.push({ ...lead, depth });
    for (const child of children.get(lead.id) ?? []) visit(child, depth + 1);
  }
  for (const lead of leads.values()) if (!leads.has(lead.parentId)) visit(lead, 0);
  for (const lead of leads.values()) visit(lead, 0);
  return ordered;
}

function matchesLease(lease, turn) {
  return turn.lease_id && lease.lease_id === turn.lease_id && lease.generation === turn.generation &&
    (!turn.run_id || turn.run_id === lease.run_id) && (!turn.slice_id || turn.slice_id === lease.slice_id);
}

export function turnRepository(snapshots, turn) {
  const matches = path => path === turn.repo || path === turn.workspace;
  const paths = snapshots.filter(({ ref, status }) =>
    matches(ref.repo) || status?.checkout_paths?.some(matches) ||
    status?.branches?.some(branch => matches(branch.child_wt)));
  if (paths.length) return paths.length === 1 ? paths[0].ref.repo : null;
  const leased = snapshots.filter(s => s.status?.leases?.some(lease => matchesLease(lease, turn)));
  if (leased.length) return leased.length === 1 ? leased[0].ref.repo : null;
  if (turn.repo || !turn.repo_name) return null;
  const names = snapshots.filter(s => s.ref.repo_name === turn.repo_name ||
    s.status?.branches?.some(branch => branch.child_wt?.split('/').at(-1) === turn.repo_name));
  return names.length === 1 ? names[0].ref.repo : null;
}

function group({ ref, status }, turns, at, now) {
  const leads = new Map();
  const byName = new Map();
  const byInstance = new Map();
  function instance(name, instanceRef, source) {
    // Anonymous receipts cannot prove that a same-named checkout is their source.
    const id = JSON.stringify([ref.repo, name, instanceRef ?? null, instanceRef == null ? source : null]);
    if (leads.has(id)) return leads.get(id);
    const lead = {
      id, name, instanceRef, title: name || '主控 / 未归属',
      phases: [], workers: [], runs: [], leases: [], delegations: [], last: 0,
    };
    leads.set(id, lead);
    if (instanceRef) byInstance.set(instanceRef, lead);
    if (!byName.has(name)) byName.set(name, []);
    byName.get(name).push(lead);
    return lead;
  }

  function currentOwner(name) {
    const rows = byName.get(name);
    if (!rows) return null;
    if (rows.length === 1) return rows[0];
    const current = rows.filter(row => row.branch && !row.merged);
    return current.length === 1 ? current[0] : null;
  }

  function owner(branch) {
    const name = branchName(branch);
    return currentOwner(name) ?? instance(byName.has(name) ? '' : name, null, 'branch');
  }

  const workspaces = new Map();
  const byDelegation = new Map();
  for (const branch of status.branches ?? []) {
    const lead = instance(branchName(branch.branch), branch.instance_ref, 'branch');
    if (branch.delegation_id) byDelegation.set(branch.delegation_id, lead);
    if (!workspaces.has(branch.child_wt)) workspaces.set(branch.child_wt, []);
    workspaces.get(branch.child_wt).push(lead);
    lead.branch = branch;
    lead.parent = branchName(branch.parent_branch ?? (branchName(branch.base_ref) === 'main' ? null : branch.base_ref)) || null;
    lead.merged = time(branch.merged_at);
    lead.last = lead.merged ?? 0;
    for (const phase of branch.phases ?? []) {
      lead.phases.push({ label: labels[phase.kind], kind: phase.kind,
        start: time(phase.started_at), end: time(phase.ended_at) });
    }
    for (const review of branch.reviews ?? []) {
      const end = time(review.ended_at ?? review.started_at);
      lead.workers.push({ kind: 'review', title: `r${review.round} ${review.mode}`,
        start: time(review.started_at) ?? end, end, data: review });
    }
  }

  function workspaceOwner(path, start, end) {
    const candidates = workspaces.get(path);
    if (!candidates) return null;
    // The plan starts at instance creation. A reused path alone cannot date a read.
    const matches = start == null ? candidates : candidates.filter(lead => {
      const created = time(lead.branch.created_at) ?? lead.phases.find(phase => phase.kind === 'plan')?.start;
      return created != null && created <= start && (lead.merged == null || end <= lead.merged);
    });
    return matches.length === 1 ? matches[0] : null;
  }

  // Receipts survive checkout cleanup and identify the runs included in each merge.
  const runOwners = new Map();
  for (const merge of status.merges) {
    const target = branchName(merge.target_ref);
    const merged = time(merge.merged_at);
    if (!target || target === 'main' || !merged) continue;
    const child = instance(target, merge.instance_ref, merge.delegation_id ? ['merge', merge.delegation_id] : 'merge');
    for (const id of merge.run_ids ?? []) runOwners.set(id, child);
    if (merge.delegation_id) byDelegation.set(merge.delegation_id, child);
    if (merged < child.merged) continue;
    const parent = branchName(merge.dest_ref);
    if (parent && parent !== 'main') child.parent = parent;
    child.parentInstanceRef = merge.parent_instance_ref;
    child.merged = merged;
  }
  for (const child of leads.values()) {
    if (!child.parentInstanceRef) continue;
    const parent = byInstance.get(child.parentInstanceRef);
    if (parent) child.parent = parent.name;
    else if (child.parent) instance(child.parent, child.parentInstanceRef, 'merge');
  }
  const pending = [];
  const unknownSlices = new Set((status.leases ?? []).filter(lease => lease.state === 'UNKNOWN')
    .map(lease => lease.run_id + '/' + lease.slice_id));
  for (const run of status.runs) {
    const bound = run.instance_ref ? byInstance.get(run.instance_ref) : runOwners.get(run.run_id);
    const lead = bound && (!run.target_ref || bound.name === branchName(run.target_ref)) ? bound : owner(null);
    runOwners.set(run.run_id, lead);
    lead.runs.push(run);
    lead.last = Math.max(lead.last, time(run.updated_at));
    const history = new Map();
    for (const row of run.worker_rounds ?? []) {
      if (!history.has(row.slice_id)) history.set(row.slice_id, []);
      history.get(row.slice_id).push(row);
    }
    for (const slice of run.slices ?? []) {
      const start = time(slice.started_at ?? slice.ended_at);
      // A lost reply can carry both a failure code and a failed fence before stop confirmation.
      const finished = !unknownSlices.has(run.run_id + '/' + slice.slice_id) &&
        (slice.exit_code != null || slice.fence_ok != null);
      const worker = { kind: 'write', title: slice.slice_id, run, data: slice, start,
        rounds: history.get(slice.slice_id),
        end: time(slice.ended_at) ?? (finished ? start : null) };
      lead.workers.push(worker);
      if (!finished && worker.end == null) pending.push(worker);
    }
  }
  for (const read of status.read_turns ?? []) {
    const end = time(read.ts);
    const start = end - read.duration_ms;
    const lead = workspaceOwner(read.workspace, start, end) ?? owner(null);
    lead.workers.push({ kind: 'read', title: 'exec:' + read.policy_id.split('.').at(-1),
      start, end, data: read });
  }
  for (const lease of status.leases ?? []) (runOwners.get(lease.run_id) ?? owner(lease.branch)).leases.push(lease);
  function delegationOwner(delegation) {
    const name = branchName(delegation.child_branch);
    const ref = delegation.child_instance_ref;
    const bound = ref ? byInstance.get(ref) : byDelegation.get(delegation.delegation_id);
    if (bound?.name === name) return bound;
    return ref ? owner(null) : owner(name);
  }
  for (const delegation of status.delegations ?? []) {
    const lead = delegationOwner(delegation);
    if (lead.name) lead.parent ??= branchName(delegation.parent_branch) || null;
    lead.delegations.push(delegation);
    lead.last = Math.max(lead.last, time(delegation.updated_at) ?? 0);
  }
  // A pool sample can predate lease release and carry no run ID.
  function alreadyFinished(turn, runId, sliceId, branch, start) {
    if (at == null || turn.elapsed_sec == null || !sliceId || !turn.session_id) return false;
    const target = branchName(branch);
    const candidates = runId ? [runOwners.get(runId)] : leads.values();
    for (const lead of candidates) {
      for (const worker of lead?.workers ?? []) {
        if (worker.kind !== 'write' || !worker.run) continue;
        if (runId && worker.run.run_id !== runId) continue;
        if (target && worker.run.target_ref && branchName(worker.run.target_ref) !== target) continue;
        if (worker.data.slice_id !== sliceId || worker.data.session_id !== turn.session_id) continue;
        if (!worker.data.started_at || !worker.data.ended_at) continue;
        if (!(worker.start <= start && at < worker.end)) continue;
        const conflict = status.leases?.some(lease =>
          lease.run_id === worker.run.run_id && lease.slice_id === sliceId &&
          (lease.state === 'UNKNOWN' || !matchesLease(lease, turn)));
        if (!conflict) return true;
      }
    }
    return false;
  }
  for (const turn of turns) {
    const kind = turn.role === 'review' ? 'review' : turn.is_worker || turn.role === 'worker' ? 'write' : 'read';
    const lease = status.leases?.find(l => matchesLease(l, turn));
    const runId = lease?.run_id ?? turn.run_id;
    const sliceId = lease?.slice_id ?? turn.slice_id;
    const start = at - (turn.elapsed_sec ?? 0) * 1000;
    const branch = lease?.branch ?? turn.branch;
    if (kind === 'write' && alreadyFinished(turn, runId, sliceId, branch, start)) continue;
    let path = workspaces.has(turn.workspace) ? turn.workspace : turn.repo;
    if (!path && !turn.workspace && turn.repo_name && turn.repo_name !== ref.repo_name) {
      const named = [...workspaces.keys()].filter(key => key?.split('/').at(-1) === turn.repo_name);
      if (named.length === 1) path = named[0];
    }
    let lead;
    if (kind === 'read') {
      if (turn.elapsed_sec != null) lead = workspaceOwner(path, start, at);
    } else {
      if (kind === 'write' && runId) lead = runOwners.get(runId);
      if (!lead && workspaces.has(path)) {
        if (turn.elapsed_sec != null) lead = workspaceOwner(path, start, at);
        if (!lead) {
          const current = workspaces.get(path).filter(row => !row.merged);
          if (current.length === 1) lead = current[0];
        }
      }
      lead ??= branch ? owner(branch) : null;
    }
    const matches = kind !== 'write' || (turn.lease_id && !lease) ? [] : pending.filter(worker => {
      if (worker.live || (lead && runOwners.get(worker.run.run_id) !== lead)) return false;
      if (runId && worker.run.run_id !== runId) return false;
      if (sliceId && worker.data.slice_id !== sliceId) return false;
      if (turn.session_id && worker.data.session_id) return turn.session_id === worker.data.session_id;
      return !!sliceId;
    });
    if (matches.length === 1) {
      const [match] = matches;
      match.start ??= start;
      match.live = turn;
    } else {
      (lead ?? owner(null)).workers.push({ kind, title: sliceId || [turn.role, turn.sandbox].filter(Boolean).join(':') || '回合',
        start, end: null, live: turn, data: turn });
    }
  }

  for (const lead of leads.values()) {
    for (const child of lead.branch?.merged_children ?? []) {
      const merged = byName.get(branchName(child))?.filter(row => row.merged);
      if (merged?.length === 1) merged[0].parent ??= lead.name;
    }
  }
  for (const lead of leads.values()) {
    if (lead.merged) lead.last = Math.max(lead.last, lead.merged);
    if (!lead.parent) continue;
    if (!lead.parentInstanceRef && lead.merged && byName.get(lead.parent)?.length > 1) continue;
    const parent = lead.parentInstanceRef ? byInstance.get(lead.parentInstanceRef)
      : lead.merged ? owner(lead.parent) : currentOwner(lead.parent);
    if (!parent) continue;
    lead.parentId = parent.id;
    if (lead.merged) parent.last = Math.max(parent.last, lead.merged);
  }

  let last = time(ref.updated_at);
  for (const event of status.events) {
    const ts = time(event.ts);
    last = Math.max(last, ts);
    const lead = byInstance.get(event.instance_ref);
    if (lead) lead.last = Math.max(lead.last, ts);
  }
  for (const merge of status.merges) last = Math.max(last, time(merge.merged_at));
  const repoActivity = last;
  if (!leads.size) owner(null);
  for (const lead of leads.values()) {
    lead.open = lead.leases.length > 0 || lead.delegations.some(d =>
      d.state === 'ACTIVE' || d.open_child_leases > 0 || d.unknown_child_leases > 0);
    lead.live = lead.workers.some(w => w.start != null && w.end == null);
    for (const item of [...lead.phases, ...lead.workers]) {
      lead.last = Math.max(lead.last, item.end ?? item.start);
    }
    if (!lead.name) lead.last = Math.max(lead.last, repoActivity);
    const occurrences = new Map();
    for (const worker of lead.workers) {
      const key = JSON.stringify([lead.id, worker.kind, worker.run?.run_id, worker.data.slice_id,
        worker.data.round, worker.data.detail_id, worker.data.event_id,
        worker.data.session_id ?? worker.live?.session_id, worker.data.ts, worker.live?.turn_id]);
      const index = occurrences.get(key) ?? 0;
      worker.id = key + ':' + index;
      occurrences.set(key, index + 1);
    }
    last = Math.max(last, lead.last);
  }
  const visible = new Map([...leads].filter(([, lead]) =>
    lead.open || lead.live || (lead.last > 0 && now - lead.last <= HISTORY)));
  if (!visible.size && (status.corrupt_runs || now - last <= HISTORY)) {
    const main = owner(null);
    main.last = last;
    visible.set(main.id, main);
  }
  return { ref, leads: orderLeads(visible), events: status.events, corrupt_runs: status.corrupt_runs, last, hidden: leads.size - visible.size };
}

export function sessions(snapshots, pool, at, now) {
  const repos = [];
  let hidden = 0;
  const turns = new Map(snapshots.map(s => [s.ref.repo, []]));
  for (const turn of pool?.live_turns ?? []) turns.get(turnRepository(snapshots, turn))?.push(turn);
  for (const snapshot of snapshots) {
    if (!snapshot.status) continue;
    const repo = group(snapshot, turns.get(snapshot.ref.repo), at, now);
    if (repo.leads.length) {
      hidden += repo.hidden;
      repos.push(repo);
    } else hidden++;
  }
  return { repos, hidden };
}
