import test from 'node:test';
import assert from 'node:assert/strict';
import { projectObserverStatus } from '../projection.mjs';
import { diagnose } from '../public/diagnose.mjs';
import {
  HISTORY, MIN, WINDOW, jump, layout, pan, position, repositoryRows, sessions, turnRepository, viewport,
} from '../public/timeline.mjs';

const now = Date.parse('2026-01-01T00:03:00Z');
const iso = (age = 0) => new Date(now - age * MIN).toISOString();
const branch = { branch: 'feat/ui', instance_ref: 'current', child_wt: '/wt/ui', base_ref: 'refs/heads/main', coordinator: 'agy' };
const run = { run_id: 'batch', instance_ref: branch.instance_ref, target_ref: 'refs/heads/feat/ui', updated_at: iso(5),
  slices: [{ slice_id: 's', started_at: iso(20), ended_at: iso(6) }] };
function snapshot(status, age = 0) {
  return { ref: { repo: '/src', repo_name: 'src', updated_at: iso(age) },
    status: { branches: [branch], runs: [], events: [], merges: [], ...status } };
}

test('wall time, clamped edges, five-minute ticks and minimap', () => {
  const view = viewport(now);
  assert.equal(view.to - view.from, 30 * MIN);
  assert.equal(position(now - 40 * MIN, view, 210, 900), 210);
  assert.equal(position(now - 10 * MIN, view, 210, 900), 810);
  assert.equal(position(now + MIN, view, 210, 900), 1110);
  assert.equal(pan(now, -450, 900), now - WINDOW / 2);
  assert.equal(view.ticks.length, 6);
  assert.ok(view.ticks.every(t => t % (5 * MIN) === 0));
  assert.equal(viewport(now, jump(now, 0)).from, now - 360 * MIN);
  assert.equal(viewport(now, jump(now, .5)).to, now - HISTORY / 2 + WINDOW / 2);
  assert.equal(viewport(now, jump(now, 1)).follow, true);
  assert.equal(viewport(now, now - 1).follow, false);
});

test('greedy tracks reuse endpoints, cap collapsed rows and preserve real gaps', () => {
  const workers = [15, 14, 13, 12].map(age => ({ start: now - age * MIN, end: now - MIN }));
  workers.unshift({ start: now - MIN, end: null });
  const lead = { workers, phases: [{ start: now - 50 * MIN, end: now - 10 * MIN }] };
  const expanded = layout(lead, viewport(now), true);
  assert.deepEqual(expanded.workers.map(w => w.track), [0, 1, 2, 3, 0]);
  assert.deepEqual(layout(lead, viewport(now), false).workers.map(w => w.track), [0, 1, 2, 2, 0]);
  assert.equal(expanded.phases.length, 1);
  assert.equal(layout(lead, viewport(now, now - 60 * MIN), false).idle, true);
});

test('idle grouping follows the viewport without backfilling legacy slices or hiding merge endpoints', () => {
  const recent = { id: 'recent', phases: [{ start: now - MIN, end: null }], workers: [] };
  const past = { id: 'past', phases: [], workers: [{ start: now - WINDOW - MIN, end: now - WINDOW }] };
  const legacy = { id: 'legacy', phases: [], workers: [{ start: null, end: null }], last: now };
  const child = { id: 'child', phases: [], workers: [], merged: now - MIN, parentId: 'parent' };
  const parent = { id: 'parent', phases: [], workers: [] };
  const leads = [parent, child, past, legacy, recent];
  function rows(end) {
    const { active, idle } = repositoryRows(leads, viewport(now, end), new Set(['legacy']));
    return [active, idle].map(list => list.map(entry => entry.lead.id));
  }
  assert.deepEqual(rows(now), [['parent', 'child', 'past', 'recent'], ['legacy']]);
  assert.deepEqual(rows(now - WINDOW), [['past'], ['parent', 'child', 'legacy', 'recent']]);
  assert.deepEqual(rows(now - 2 * WINDOW), [[], leads.map(l => l.id)]);
});

test('group by normalized target_ref, exact workspace and parent, without mixing repositories', () => {
  const child = { ...branch, branch: 'feat/dep', instance_ref: 'dep', parent_branch: 'refs/heads/feat/ui',
    phases: [{ kind: 'plan', started_at: iso(10), ended_at: iso(7) }],
    child_wt: '/wt/dep', delegation_id: 'd', merged_at: iso(2) };
  const read = { ts: iso(4), duration_ms: MIN, policy_id: 'guard:rpc_roles.exec.cow', branch: 'feat/ui' };
  const data = snapshot({ branches: [child, branch], runs: [run], read_turns: [
    { ...read, workspace: '/wt/dep' }, { ...read, workspace: '/wt/dep/sub' },
  ] });
  const other = snapshot({ runs: [run] });
  other.ref.repo = '/other';
  const { repos } = sessions([data, other], null, now, now);
  const [parent, deputy, main] = repos[0].leads;
  assert.equal(parent.workers[0].kind, 'write');
  assert.equal(deputy.depth, 1);
  assert.equal(deputy.workers[0].start, now - 5 * MIN);
  assert.equal(deputy.merged, now - 2 * MIN);
  assert.equal(main.title, '主控 / 未归属');
  assert.equal(main.workers.length, 1);
  assert.notEqual(parent.id, repos[1].leads[0].id);
});

test('expire only after six hours, preserve open leases, active turns and recent ledger activity', () => {
  const old = { ...run, updated_at: iso(361), slices: [] };
  const stale = status => snapshot({ runs: [old], ...status }, 361);
  const list = (data, turns = []) => sessions([data], { live_turns: turns }, now, now);
  assert.deepEqual(list(stale()), { repos: [], hidden: 1 });
  assert.equal(list(snapshot({ runs: [{ ...old, updated_at: iso(360) }] }, 361)).hidden, 0);
  for (const state of ['ACTIVE', 'SUBMITTED', 'UNKNOWN']) {
    assert.equal(list(stale({ leases: [{ branch: branch.branch, state }] })).repos[0].leads[0].open, true);
  }
  assert.equal(list(stale({ events: [{ ts: iso(1) }] })).repos[0].last, now - MIN);
  const turn = { repo_name: 'src', branch: branch.branch, role: 'worker', slice_id: 's', elapsed_sec: 40000 };
  assert.equal(list(stale(), [turn]).repos[0].leads[0].live, true);
  const live = snapshot({ runs: [{ ...run, slices: [{ slice_id: 's', started_at: iso(5) }] }] });
  assert.equal(list(live, [turn]).repos[0].leads[0].workers.length, 1);
  const mixed = snapshot({ runs: [old], branches: [branch, { ...branch, branch: 'feat/other', instance_ref: 'other',
    phases: [{ kind: 'plan', started_at: iso(1) }] }] });
  assert.equal(list(mixed).hidden, 1);
});

test('another lead cannot revive an undated review after its batch expires', () => {
  const review = { mode: 'incremental', round: 1, verdict: 'ISSUES_FOUND', intent_aligned: true,
    reviewed_sha: 'old', started_at: null, ended_at: null };
  const legacy = { ...branch, branch: 'feat/old', instance_ref: 'old', child_wt: '/wt/old', reviews: [review] };
  const data = snapshot({ branches: [legacy, branch], runs: [run] });
  const { repos, hidden } = sessions([data], null, now, now);
  assert.deepEqual(repos[0].leads.map(lead => lead.instanceRef), [branch.instance_ref]);
  assert.equal(hidden, 1);
  assert.deepEqual(diagnose(repos).active, []);

  data.status.leases = [{ branch: legacy.branch, state: 'ACTIVE' }];
  const retained = sessions([data], null, now, now).repos;
  const [lead] = retained[0].leads;
  assert.equal(lead.instanceRef, legacy.instance_ref);
  assert.equal(lead.last, 0);
  assert.equal(layout(lead, viewport(now), false).idle, true);
  assert.deepEqual(diagnose(retained).active.map(alert => alert.code), ['UNRESOLVED_BLOCK']);
});

test('a gate failure refreshes only its idle lead for six hours without an archived review', () => {
  const idle = { ...branch, phases: [{ kind: 'plan', started_at: iso(400), ended_at: iso(390) }] };
  const gate = { action: 'review_gate_failed', event_id: 'gate', ts: iso(1), instance_ref: idle.instance_ref };
  const data = snapshot({ branches: [idle, { ...idle, branch: 'feat/other', instance_ref: 'other' }],
    events: [gate] }, 390);
  const failed = Date.parse(gate.ts);
  const repos = at => sessions([data], null, now, at).repos;
  for (const at of [now, failed + HISTORY]) {
    const rows = repos(at);
    assert.deepEqual(rows[0].leads.map(l => [l.instanceRef, l.last]), [[idle.instance_ref, failed]]);
    assert.equal(diagnose(rows).active[0].lead, rows[0].leads[0]);
  }
  assert.deepEqual(repos(failed + HISTORY + 1), []);
});

test('reopened deputies keep old blocks on the previous instance or the unassigned row', () => {
  const current = { ...branch, delegation_id: 'new' };
  const previous = { ...branch, instance_ref: 'previous', delegation_id: 'old' };
  const active = { child_branch: branch.branch, child_instance_ref: current.instance_ref,
    delegation_id: 'new', state: 'ACTIVE', updated_at: iso(3) };
  for (const state of ['ESCALATED', 'ABORTED']) {
    for (const retained of [true, false]) {
      const old = { ...active, state, delegation_id: 'old', child_instance_ref: previous.instance_ref,
        parent_branch: 'feat/parent', updated_at: iso(1) };
      const branches = retained ? [current, previous] : [current];
      const data = snapshot({ branches, delegations: [active, old] }, 5);
      const { repos } = sessions([data], null, now, now);
      const leads = repos[0].leads;
      assert.deepEqual(leads.find(l => l.instanceRef === current.instance_ref).delegations, [active]);
      const owner = leads.find(l => retained ? l.instanceRef === previous.instance_ref : !l.name);
      assert.deepEqual(owner.delegations, [old]);
      assert.equal(owner.parent ?? null, retained ? old.parent_branch : null);
      assert.deepEqual(diagnose(repos).active.map(a => [a.code, a.lead.id, a.at]),
        [['UNRESOLVED_BLOCK', owner.id, Date.parse(old.updated_at)]]);
    }
  }
});

test('only anonymous delegations can fall back to delegation ID or name', () => {
  const other = { ...branch, branch: 'feat/other', instance_ref: 'other' };
  const anonymous = { child_branch: branch.branch, delegation_id: 'legacy', state: 'ACTIVE' };
  const mismatch = { ...anonymous, child_instance_ref: other.instance_ref, delegation_id: 'wrong' };
  const missing = { ...anonymous, child_instance_ref: 'gone', delegation_id: 'reused' };
  const data = snapshot({ branches: [{ ...branch, delegation_id: 'reused' }, other],
    delegations: [anonymous, mismatch, missing] });
  const [repo] = sessions([data], null, now, now).repos;
  assert.deepEqual(repo.leads.find(l => l.name === branch.branch).delegations, [anonymous]);
  assert.deepEqual(repo.leads.find(l => !l.name).delegations, [mismatch, missing]);
});

test('escalation and abort refresh the idle deputy until six hours after the delegation update', () => {
  const deputy = { ...branch, branch: 'feat/ui--dep-docs', child_wt: '/wt/docs', parent_branch: branch.branch,
    instance_ref: 'child', delegation_id: 'docs', phases: [{ kind: 'plan', started_at: iso(400) }] };
  for (const state of ['ESCALATED', 'ABORTED']) {
    const delegation = { state, generation: 2, delegation_id: 'docs', child_branch: deputy.branch,
      parent_branch: branch.branch, child_instance_ref: deputy.instance_ref, parent_instance_ref: branch.instance_ref,
      open_child_leases: 0, unknown_child_leases: 0, write_scope: ['docs/**'], updated_at: iso(1) };
    const data = snapshot({ branches: [branch, deputy], delegations: [delegation] }, 400);
    data.status = projectObserverStatus(data.status);
    const alerts = at => diagnose(sessions([data], null, now, at).repos).active;
    const updated = Date.parse(delegation.updated_at);
    for (const at of [now, updated + HISTORY]) {
      const active = alerts(at);
      assert.deepEqual(active.map(a => [a.code, a.lead.name, a.at]), [['UNRESOLVED_BLOCK', deputy.branch, updated]]);
    }
    assert.deepEqual(alerts(updated + HISTORY + 1), []);
  }
});

test('cleanup preserves the merge instant and both rows throughout the history window', () => {
  const parent = { ...branch, merged_children: ['feat/child'], phases: [{ kind: 'plan', started_at: iso(400) }] };
  const child = { ...run, instance_ref: null, target_ref: 'refs/heads/feat/child', updated_at: iso(380), slices: [] };
  const receipt = { target_ref: child.target_ref, dest_ref: 'refs/heads/feat/ui', merged_at: iso(350), run_ids: [child.run_id] };
  for (const branches of [[parent], []]) {
    const data = snapshot({ branches, runs: [child], merges: [receipt, { ...receipt, merged_at: iso(370) }] }, 390);
    const [trunk, merged] = sessions([data], null, now, now).repos[0].leads;
    assert.equal(trunk.name, 'feat/ui');
    assert.equal(trunk.last, now - 350 * MIN);
    assert.equal(merged.parent, trunk.name);
    assert.equal(merged.depth, 1);
    assert.equal(merged.merged, trunk.last);
    assert.deepEqual(merged.runs, [child]);
  }
  const data = snapshot({ branches: [parent], runs: [child], merges: [{ ...receipt, dest_ref: null }] });
  assert.equal(sessions([data], null, now, now).repos[0].leads[1].parent, 'feat/ui');
});

test('reusing a branch keeps receipts, runs and delegation parents on their own instances', () => {
  const current = { ...branch, instance_ref: 'current', delegation_id: 'new',
    parent_branch: 'feat/new', phases: [{ kind: 'plan', started_at: iso(3) }] };
  const parent = { ...branch, branch: 'feat/old', instance_ref: 'p1', child_wt: '/wt/old', merged_children: [branch.branch] };
  const next = { ...branch, branch: 'feat/new', instance_ref: 'p2', child_wt: '/wt/new' };
  const previous = { ...run, instance_ref: 'previous' };
  const receipt = { target_ref: run.target_ref, instance_ref: 'previous', dest_ref: parent.branch,
    merged_at: iso(5), run_ids: [run.run_id], main_after: 'commit', delegation_id: 'old' };
  const active = { ...run, run_id: 'active', updated_at: iso(1), slices: [] };
  const delegation = { child_branch: branch.branch, parent_branch: next.branch, delegation_id: 'new', state: 'ACTIVE' };
  const old = { ...delegation, parent_branch: parent.branch, delegation_id: 'old', state: 'ABSORBED', merged_oid: 'commit' };
  const data = snapshot({ branches: [current, parent, next], runs: [previous, active], delegations: [delegation, old],
    merges: [receipt, { ...receipt, merged_at: iso(8) }, { ...receipt, instance_ref: 'earlier',
      merged_at: iso(30), run_ids: [], main_after: 'first', delegation_id: 'first' }] });
  const list = () => sessions([data], null, now, now).repos[0].leads.filter(l => l.name === branch.branch);
  const rows = list();
  assert.equal(new Set(rows.map(l => l.id)).size, 3);
  const live = rows.find(l => l.branch === current);
  assert.equal(live.merged, null);
  assert.equal(live.parent, next.branch);
  assert.deepEqual(live.runs, [active]);
  assert.deepEqual(live.delegations, [delegation]);
  assert.equal(live.open, true);
  const history = rows.find(l => l.merged === now - 5 * MIN);
  assert.equal(history.parent, parent.branch);
  assert.equal(history.depth, 1);
  assert.deepEqual(history.runs, [previous]);
  assert.deepEqual(history.delegations, [old]);
  assert.equal(history.open, false);
  data.status.merges.reverse();
  data.status.branches.push({ ...branch, instance_ref: receipt.instance_ref, delegation_id: 'old' });
  const refreshed = list();
  assert.equal(refreshed.length, 3);
  assert.equal(refreshed.find(l => l.merged === history.merged).id, history.id);
  assert.equal(refreshed.find(l => l.branch === current).id, live.id);
});

test('a missing instance reference never authorizes linking a receipt to a named snapshot', () => {
  const parent = { ...branch, branch: 'feat/old', instance_ref: 'p1', child_wt: '/wt/old', merged_children: [branch.branch] };
  for (const [instance_ref, receipt] of [['new', null], [null, 'old'], [null, null]]) {
    const current = { ...branch, instance_ref, phases: [{ kind: 'plan', started_at: iso(1) }] };
    const data = snapshot({ branches: [parent, current], merges: [
      { target_ref: run.target_ref, instance_ref: receipt, merged_at: iso(2) },
    ] });
    const rows = sessions([data], null, now, now).repos[0].leads;
    const live = rows.find(l => l.branch === current);
    assert.equal(live.merged, null);
    assert.equal(live.parent, null);
    assert.equal(rows.find(l => l.merged).parent, parent.branch);
  }
});

test('reopened trunks and repeated no-op delegations use receipt identities in either order', () => {
  const parent = { target_ref: run.target_ref, instance_ref: 'archived', dest_ref: 'main', merged_at: iso(15) };
  const merges = ['archived', 'current'].map((parent_instance_ref, index) => ({
    target_ref: 'refs/heads/feat/dep', instance_ref: 'child' + index, dest_ref: run.target_ref,
    parent_instance_ref, delegation_id: 'd' + index, merged_at: iso(index ? 2 : 20), main_after: 'same',
  }));
  const delegations = merges.map(({ delegation_id }) => ({ delegation_id, child_branch: 'feat/dep',
    parent_branch: branch.branch, state: 'ABSORBED', merged_oid: 'same' }));
  for (const receipts of [[parent, ...merges], [...merges].reverse().concat(parent), merges]) {
    const data = snapshot({ merges: receipts, delegations });
    const rows = sessions([data], null, now, now).repos[0].leads;
    const current = rows.find(row => row.branch === branch);
    const archived = rows.find(row => row.name === branch.branch && row !== current);
    assert.equal(rows.length, 4);
    for (const [index, trunk] of [archived, current].entries()) {
      const child = rows.find(row => row.parentId === trunk.id);
      assert.equal(child.depth, 1);
      assert.equal(child.merged, Date.parse(merges[index].merged_at));
      assert.deepEqual(child.delegations, [delegations[index]]);
      assert.ok(trunk.last >= child.merged);
    }
  }
});

test('unlanded runs follow their instance and unconfirmed runs stay with the controller', () => {
  const old = { ...run, run_id: 'old', instance_ref: 'previous' };
  const missing = { ...run, run_id: 'missing', instance_ref: null };
  const orphan = { ...run, run_id: 'orphan', instance_ref: 'absent' };
  const lease = { run_id: orphan.run_id, slice_id: 's', state: 'UNKNOWN', branch: branch.branch };
  const data = snapshot({ runs: [old, missing, orphan, run], leases: [lease],
    merges: [{ target_ref: run.target_ref, instance_ref: 'previous', merged_at: iso(4), run_ids: [] }] });
  const [current, previous, main] = sessions([data], null, now, now).repos[0].leads;
  assert.deepEqual(current.runs, [run]);
  assert.deepEqual(previous.runs, [old]);
  assert.equal(main.name, '');
  assert.deepEqual(main.runs, [missing, orphan]);
  assert.deepEqual(main.leases, [lease]);
});

test('reads require one matching checkout for the whole interval, including live reads', () => {
  const current = { ...branch, phases: [{ kind: 'plan', started_at: iso(10), ended_at: iso(9) }] };
  const old = { ...branch, instance_ref: 'old', merged_at: iso(12), phases: [{ kind: 'plan', started_at: iso(30) }] };
  const read = age => ({ workspace: branch.child_wt, ts: iso(age), duration_ms: MIN, policy_id: 'guard:rpc_roles.exec.cow' });
  const reads = [read(20), read(11.5), read(9.5), read(5)];
  const turn = { role: 'exec', repo: '/src', workspace: branch.child_wt, branch: branch.branch, elapsed_sec: 900 };
  const list = branches => sessions([snapshot({ branches, read_turns: reads })], { live_turns: [turn] }, now, now)
    .repos[0].leads.map(lead => lead.workers.map(worker => worker.data));
  assert.deepEqual(list([current, old]), [[reads[3]], [reads[0]], [reads[1], reads[2], turn]]);
  assert.deepEqual(list([current]), [[reads[3]], [...reads.slice(0, 3), turn]]);
  assert.deepEqual(list([branch]), [[...reads, turn]]);
  assert.deepEqual(list([current, { ...current, instance_ref: 'duplicate' }]), [[], [], [...reads, turn]]);
});

test('only the UNKNOWN run and slice stay open after a lost reply until a proven end', () => {
  const lost = { slice_id: 's', started_at: iso(400), exit_code: 1, fence_ok: false, ended_at: null };
  const lease = { branch: branch.branch, run_id: run.run_id, slice_id: 's', state: 'UNKNOWN' };
  const data = snapshot({ leases: [lease], runs: [
    { ...run, slices: [lost, { ...lost, slice_id: 'other' }] }, { ...run, run_id: 'other', slices: [lost] },
  ] });
  const list = () => sessions([data], null, now, now).repos[0].leads[0];
  const pending = list();
  assert.equal(pending.live, true);
  assert.deepEqual(pending.workers.map(w => w.end), [null, now - 400 * MIN, now - 400 * MIN]);
  assert.deepEqual(layout(pending, viewport(now), true).workers.map(row => row.worker), [pending.workers[0]]);
  data.status.leases = [];
  data.status.runs[0].slices[0] = { ...lost, ended_at: iso(3) };
  const stopped = list();
  assert.equal(stopped.live, false);
  assert.equal(stopped.workers[0].end, now - 3 * MIN);
});

test('a completed worker never borrows the batch update as its end time', () => {
  const data = snapshot({ runs: [{ ...run, slices: [{ slice_id: 's', started_at: iso(40), exit_code: 0 }] }] });
  const [lead] = sessions([data], null, now, now).repos[0].leads;
  assert.equal(lead.live, false);
  assert.equal(layout(lead, viewport(now), true).idle, true);
});

test('live child worktrees take precedence over directory names and ambiguous repository names', () => {
  const live = { ...branch, phases: [{ kind: 'plan', started_at: iso(5) }] };
  const a = snapshot({ branches: [live] });
  const b = snapshot({ branches: [{ ...live, child_wt: '/wt/other' }] });
  b.ref.repo = '/other/src';
  const turns = [
    { role: 'review', repo: '/wt/ui', repo_name: 'ui' },
    { role: 'exec', workspace: '/wt/ui', repo_name: 'ui', elapsed_sec: 1 },
    { role: 'exec', repo: '/other/src', workspace: '/wt/other', repo_name: 'src', elapsed_sec: 1 },
    { role: 'worker', repo_name: 'src' },
  ];
  const [first, second] = sessions([a, b], { live_turns: turns }, now, now).repos;
  assert.equal(first.leads.length, 1);
  assert.deepEqual(first.leads[0].workers.map(w => w.kind), ['review', 'read']);
  assert.deepEqual(second.leads[0].workers.map(w => w.live), [turns[2]]);
  const foreign = { role: 'review', repo: '/foreign/src', repo_name: 'src' };
  assert.equal(sessions([a], { live_turns: [foreign] }, now, now).repos[0].leads[0].workers.length, 0);
});

test('live reads require a unique exact checkout path across repositories', () => {
  const a = snapshot({ checkout_paths: ['/src', '/external/topic'] });
  const b = snapshot({ checkout_paths: ['/other', '/other/topic'], branches: [] });
  b.ref.repo = '/other';
  const turn = { role: 'exec', sandbox: 'readonly', repo_name: 'topic' };
  assert.equal(turnRepository([a, b], { ...turn, repo: '/external/topic' }), '/src');
  assert.equal(turnRepository([a, b], { ...turn, workspace: '/other/topic' }), '/other');
  assert.equal(turnRepository([a, b], { ...turn, repo: '/external/topic/sub' }), null);
  assert.equal(turnRepository([a, b], { ...turn, repo: '/external/topic', workspace: '/other' }), null);
});

test('live workers join by exact lease generation or run and slice, keeping ambiguous turns separate', () => {
  const lease = { branch: 'feat/ui', lease_id: 'L', generation: 2, run_id: 'batch', slice_id: 's', state: 'ACTIVE' };
  const active = { ...run, slices: [{ slice_id: 's', round: 1 }] };
  const other = { ...active, run_id: 'second', target_ref: 'feat/other', instance_ref: 'other' };
  const data = snapshot({ runs: [other, active], leases: [lease], branches: [branch,
    { ...branch, branch: other.target_ref, instance_ref: other.instance_ref, child_wt: '/wt/other' }] });
  const live = { is_worker: true, sandbox: 'readonly', lease_id: 'L', generation: 2, elapsed_sec: 30 };
  const second = { role: 'worker', repo: '/src', slice_id: 's', run_id: 'second' };
  const list = (...live_turns) => sessions([data], { live_turns }, now, now).repos[0].leads;
  const leads = list(live, second);
  assert.equal(leads.length, 2);
  assert.deepEqual(leads.map(l => l.workers.map(w => w.live)), [[live], [second]]);
  assert.equal(leads[0].workers[0].start, now - 30000);
  for (const turn of [{ ...live, generation: 1, slice_id: 's' }, { role: 'worker', slice_id: 's' }]) {
    const [a, b, unbound] = list({ ...turn, repo: '/src' });
    assert.ok(!a.workers[0].live && !b.workers[0].live);
    assert.equal(unbound.name, '');
  }
});

test('a completed worker supersedes only fully covered pool samples with matching identity', () => {
  const slice = { ...run.slices[0], session_id: 'session', exit_code: 0 };
  const turn = { role: 'worker', is_worker: true, repo: '/src', branch: branch.branch,
    lease_id: 'L', generation: 1, session_id: slice.session_id, slice_id: slice.slice_id, elapsed_sec: 600 };
  const lease = { lease_id: 'L', generation: 1, run_id: run.run_id, slice_id: slice.slice_id,
    branch: branch.branch, state: 'ACTIVE' };
  const sample = now - 10 * MIN;
  function group({ change, record, leases = [], at = sample } = {}) {
    const data = snapshot({ runs: [{ ...run, slices: [{ ...slice, ...record }] }], leases });
    const live = { ...turn, ...change };
    return sessions([data], { live_turns: [live] }, at, now).repos[0].leads;
  }

  for (const options of [{}, { change: { run_id: run.run_id, lease_id: null } },
    { leases: [lease] }, { leases: [{ ...lease, slice_id: 's2' }] }]) {
    const [lead, ...others] = group(options);
    assert.equal(others.length, 0);
    assert.equal(lead.live, false);
    assert.equal(lead.workers.length, 1);
    assert.equal(lead.workers[0].end, Date.parse(slice.ended_at));
  }

  for (const options of [
    { at: Date.parse(slice.ended_at) },
    { at: now, change: { elapsed_sec: 30 } },
    { change: { elapsed_sec: 601 } },
    { at: null }, { change: { elapsed_sec: null } },
    { change: { slice_id: 's2' } }, { change: { slice_id: null } },
    { change: { session_id: null } }, { change: { session_id: 'other', run_id: run.run_id } },
    { change: { run_id: 'other' } }, { change: { branch: 'feat/other' } },
    { record: { started_at: null } }, { record: { ended_at: null, exit_code: null } },
    { leases: [{ ...lease, state: 'UNKNOWN' }] },
    { leases: [{ ...lease, generation: 2 }] },
    { leases: [lease], change: { lease_id: null } },
  ]) {
    const leads = group(options);
    const live = leads.flatMap(lead => lead.workers).filter(worker => worker.live);
    assert.equal(live.length, 1, JSON.stringify(options));
    assert.deepEqual(live[0].live, { ...turn, ...options.change });
  }
});

test('a live review follows the reopened instance sharing the same worktree', () => {
  const current = { ...branch, phases: [{ kind: 'plan', started_at: iso(10) }] };
  const old = { ...branch, instance_ref: 'old', merged_at: iso(12), phases: [{ kind: 'plan', started_at: iso(30) }] };
  for (const turn of [
    { role: 'review', repo: branch.child_wt, elapsed_sec: 60 },
    { role: 'review', repo: branch.child_wt },
    { role: 'review', repo_name: 'ui', elapsed_sec: 60 },
    { role: 'review', repo: branch.child_wt, workspace: '/sandbox', elapsed_sec: 60 },
  ]) {
    const { repos } = sessions([snapshot({ branches: [old, current] })], { live_turns: [turn] }, now, now);
    assert.deepEqual(repos[0].leads.filter(l => l.workers.length).map(l => l.instanceRef), ['current']);
  }
});
