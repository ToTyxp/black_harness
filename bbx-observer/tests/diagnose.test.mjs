import test from 'node:test';
import assert from 'node:assert/strict';
import { SECURITY_DENY_THRESHOLD } from '../config.mjs';
import { projectObserverStatus, TURN_TIMEOUT_EXIT_CODE } from '../projection.mjs';
import { diagnose } from '../public/diagnose.mjs';
import { sessions } from '../public/timeline.mjs';

const worker = data => ({ data, kind: 'write', run: { run_id: 'r' } });
const lead = (workers, extra) => ({ workers, leases: [], delegations: [], runs: [], ...extra });
const report = (round, verdict = 'ISSUES_FOUND', intent_aligned = true) =>
  ({ kind: 'review', data: { round, verdict, intent_aligned } });
const check = (leads, events = []) => diagnose([{ leads, events }]);

test('security truth table counts a turn once across the summary and repeated ledger rows', () => {
  const rule = 'guard:rpc.escalation_denied';
  for (const [approval_red, exit_code, anomaly_type, expected] of [
    [0, 0, 'NONE', []],
    [1, 0, 'SUBAGENT_GUARD_DENY', []],
    [SECURITY_DENY_THRESHOLD - 1, 0, 'SUBAGENT_GUARD_DENY', []],
    [SECURITY_DENY_THRESHOLD, 0, 'SUBAGENT_GUARD_DENY', ['SECURITY_DENY']],
    [SECURITY_DENY_THRESHOLD + 1, 0, 'NONE', ['SECURITY_DENY']],
    [1, 1, 'SUBAGENT_GUARD_DENY', ['SECURITY_DENY']],
    [0, 1, 'GIT_FENCE_DENY', ['SECURITY_DENY']],
    [1, 124, 'TURN_TIMEOUT', ['HARD_EXEC_FAIL']],
    [0, 1, 'TURN_EXEC_ERROR', ['HARD_EXEC_FAIL']],
  ]) {
    const data = { event_id: 'id', approval_red, exit_code, denial_rules: approval_red ? [rule] : [] };
    const event = { ...data, action: exit_code ? 'turn_failed' : 'turn_complete', anomaly_type };
    const w = worker({ ...data, session_id: 'session', slice_id: 's' });
    for (const leads of [[], [lead([w])]]) {
      const { active } = check(leads, [event, event]);
      assert.deepEqual(active.map(a => a.code), expected, JSON.stringify(event));
      if (leads.length && active.length) assert.equal(active[0].worker, w);
    }
  }
  assert.deepEqual(check([], [{ action: 'pre_tool_deny', anomaly_type: 'SUBAGENT_GUARD_DENY', exit_code: 1 }]).active, []);
});

test('distinct turns reach the threshold only within one identified session and repo', () => {
  const read = (session_id, event_id, approval_red, end) =>
    ({ kind: 'read', end, data: { session_id, event_id, approval_red, exit_code: 0 } });
  const first = read('a', 'first', SECURITY_DENY_THRESHOLD - 1, 10);
  const last = read('a', 'last', 1, 20);
  const other = read('b', 'other', 1, 30);
  const events = [first, last, other].map(w => ({ ...w.data, action: 'turn_complete' }));
  const { active } = diagnose([
    { leads: [lead([last, first, other])], events },
    { leads: [lead([last, other])], events: [] },
  ]);
  assert.deepEqual(active.map(a => [a.code, a.worker]), [['SECURITY_DENY', last]]);
  assert.deepEqual(check([lead([read(null, 'x', SECURITY_DENY_THRESHOLD - 1), read(null, 'y', 1)])]).active, []);
  const writes = [worker({ slice_id: 's', round: 1, approval_red: SECURITY_DENY_THRESHOLD - 1 }),
    worker({ slice_id: 's', round: 2, approval_red: 1 })];
  assert.deepEqual(check([lead(writes)]).active, []);
  for (const w of writes) w.data.session_id = 'same';
  assert.deepEqual(check([lead(writes)]).active.map(a => a.code), ['SECURITY_DENY']);
});

test('later absorption closes a failed slice and its event without closing other runs or partial batches', () => {
  const past = worker({ slice_id: 's', round: 1, exit_code: 1, event_id: 'past' });
  const done = worker({ slice_id: 's', round: 2, exit_code: 0, fence_ok: true });
  const other = worker({ ...past.data, event_id: 'other' });
  other.run = { run_id: 'another', last_event: 'batch_partial_landed', staged_slices: 1, total_slices: 2 };
  const event = { event_id: 'past', action: 'turn_failed', anomaly_type: 'TURN_EXEC_ERROR' };
  for (const workers of [[past, done, other], [other, done, past]]) {
    assert.deepEqual(check([lead(workers)], [event]).active.map(a => a.worker), [other]);
  }
  other.run.last_event = 'batch_landed';
  assert.deepEqual(check([lead([other])]).active, []);
  assert.deepEqual(check([lead([past], { merged: 123 })], [event]).active, []);
});

test('only the latest review can block each unmerged lead, even with unordered reviews', () => {
  const { active, closed } = check([
    lead([report(3, 'PASS'), report(1), report(2, 'PASS', false), report(4)]),
    lead([report(1), report(2), report(3, 'PASS', false)]),
    lead([report(2, 'PASS'), report(1)]),
    lead([report(5)], { merged: 123 }),
  ]);
  assert.deepEqual(active.map(a => a.worker.data.round), [4, 3]);
  assert.deepEqual(closed.map(a => a.worker.data.round), [2, 1, 2, 1, 1, 5]);
  assert.ok(active.every(a => a.code === 'UNRESOLVED_BLOCK'));
});

test('unknown leases link to their slice, delegated unknowns do not double count', () => {
  const w = worker({ slice_id: 's', exit_code: 1, fence_ok: false, event_id: 'unknown' });
  for (const state of ['ESCALATED', 'ABORTED']) {
    const { active } = check([lead([w], {
      leases: [{ state: 'UNKNOWN', run_id: 'r', slice_id: 's' }, { state: 'ACTIVE' }],
      delegations: [{ state, unknown_child_leases: 1 }],
    })], [{ event_id: 'unknown', action: 'turn_failed', anomaly_type: 'TURN_EXEC_ERROR' }]);
    assert.deepEqual(active.map(a => a.code), ['LEASE_UNKNOWN', 'UNRESOLVED_BLOCK']);
    assert.equal(active[0].worker, w);
  }
});

test('merged or taken over delegations no longer block, open unknown leases remain visible', () => {
  const { active } = check([
    lead([], { delegations: [{ state: 'ESCALATED', takeover_oid: 'taken' },
      { state: 'ABORTED', merged_oid: 'merged' }, { state: 'ABSORBED' }] }),
    lead([], { merged: 123, delegations: [{ state: 'ABORTED', unknown_child_leases: 1 }] }),
  ]);
  assert.deepEqual(active.map(a => a.code), ['LEASE_UNKNOWN']);
});

test('failures and timeouts are loud, ordinary telemetry and isolated denials stay quiet', () => {
  const workers = [{ exit_code: 124 }, { exit_code: -1 }, { fence_ok: false }, { approval_red: 1 },
    { denial_rules: ['guard:rpc.escalation_denied'] }].map(worker);
  const events = ['TURN_LOOP_BREAKER', 'TURN_TIMEOUT', 'REVIEW_GATE_FAILED', 'TURN_EXEC_ERROR',
    'GIT_FENCE_DENY', 'SUBAGENT_GUARD_DENY'].map(anomaly_type => ({ anomaly_type }));
  const { active } = check([lead(workers)], events);
  assert.equal(active.filter(a => a.code === 'HARD_EXEC_FAIL').length, 7);
  assert.equal(active.filter(a => a.code === 'SECURITY_DENY').length, 0);
  assert.deepEqual(check([lead([worker({ round: 4, has_assumptions: true, compaction_count: 2, cache_hit_rate: .1,
    duration_ms: 500000, exit_code: 0 }), worker({ exit_code: 130 })])], [
    { action: 'turn_failed', exit_code: 130, anomaly_type: 'NONE', is_anomaly: false },
    { action: 'cli_rejected', exit_code: 1, is_anomaly: true },
  ]), { active: [], closed: [] });
});

test('gate failures use public evidence, retries and recovered approvals stay quiet', () => {
  const { active } = check([lead([worker({ anomaly_type: 'GIT_FENCE_DENY' }),
    worker({ tier_retries: 2, exit_code: 0 })])], [
    { action: 'tier_retry', exit_code: 1, anomaly_type: 'TURN_EXEC_ERROR', is_anomaly: true },
    { action: 'review_gate_failed', anomaly_type: 'NONE' },
    { action: 'turn_complete', approval_red: SECURITY_DENY_THRESHOLD - 1 },
    { action: 'turn_complete', denial_rules: ['guard:rpc.escalation_denied'] },
    { action: 'turn_failed', anomaly_type: 'TURN_EXEC_ERROR', exit_code: 1 },
  ]);
  assert.deepEqual(active.map(a => a.reason), ['REVIEW_GATE_FAILED', 'TURN_EXEC_ERROR']);
});

test('one timeout per repo preserves the clickable read turn despite an incidental denial', () => {
  const read = { kind: 'read', data: { event_id: 'evt', exit_code: 124 }, end: 42 };
  const timeout = { event_id: 'evt', action: 'turn_failed', anomaly_type: 'TURN_TIMEOUT', exit_code: 124, approval_red: 1 };
  const { active } = diagnose([{ leads: [lead([read])], events: [timeout, timeout] },
    { leads: [], events: [timeout] }]);
  assert.deepEqual(active.map(a => a.code), ['HARD_EXEC_FAIL', 'HARD_EXEC_FAIL']);
  assert.equal(active[0].worker, read);
  assert.equal(active[1].event, timeout);
  const sparse = projectObserverStatus({ runs: [], merges: [],
    events: [{ exit_code: TURN_TIMEOUT_EXIT_CODE }, { exit_code: TURN_TIMEOUT_EXIT_CODE }] });
  assert.deepEqual(check([], sparse.events).active, []);
});

test('a ledger loop breaker explains the failed fence on the same write turn', () => {
  const slice = worker({ slice_id: 's', event_id: 'loop', exit_code: 1, fence_ok: false });
  slice.end = 42;
  const owner = lead([slice]);
  const event = { event_id: 'loop', action: 'turn_failed', is_anomaly: true, anomaly_type: 'TURN_LOOP_BREAKER',
    exit_code: 1, ts: '2026-01-01T00:00:00Z' };
  const { active } = check([owner], [event, event]);
  assert.deepEqual(active.map(a => [a.code, a.reason]), [['HARD_EXEC_FAIL', 'TURN_LOOP_BREAKER']]);
  assert.equal(active[0].worker, slice);
  assert.equal(active[0].lead, owner);
  assert.equal(active[0].at, slice.end);
  assert.equal(active[0].event, undefined);
});

test('turn and audit events linked to one slice share a denial only within that run', () => {
  const turn = worker({ slice_id: 's', session_id: 'session', event_id: 'turn', exit_code: 0, fence_ok: false,
    anomaly_type: 'GIT_FENCE_DENY' });
  const audit = worker({ slice_id: 's', event_id: 'audit' });
  const other = worker({ slice_id: 's', event_id: 'other' });
  other.run.run_id = 'r2';
  const denied = { action: 'verify_failed', anomaly_type: 'GIT_FENCE_DENY', is_anomaly: true };
  const { active } = check([lead([turn, audit, other])], [
    { ...denied, event_id: 'audit' }, { event_id: 'turn', action: 'turn_complete', exit_code: 0 },
    { ...denied, event_id: 'other' },
  ]);
  assert.deepEqual(active.map(a => a.code), ['SECURITY_DENY', 'SECURITY_DENY']);
  assert.equal(active[0].worker, turn);
  assert.equal(active[1].worker, other);
});

test('one fence denial keeps its write slice link and independent failure evidence', () => {
  const denial = { event_id: 'fence', anomaly_type: 'GIT_FENCE_DENY' };
  const ts = '2026-01-01T00:00:00Z';
  const ref = { repo: '/src', repo_name: 'src', updated_at: ts };
  const event = { ...denial, action: 'turn_failed', is_anomaly: true };
  const other = { ...event, event_id: 'other', action: 'verify_failed' };
  const status = projectObserverStatus({
    branches: [{ branch: 'ui', base_ref: 'main', child_wt: '/wt', coordinator: 'agy', instance_ref: 'current' }],
    runs: [{ run_id: 'r', target_ref: 'ui', instance_ref: 'current', updated_at: ts, goal: '', staged_slices: 0,
      total_slices: 1, last_event: 'run_active', slices: [{ ...denial, slice_id: 's', round: 1, ended_at: ts,
        fence_ok: false, denial_rules: ['guard:rpc.escalation_denied'] }] }],
    merges: [], events: [event, other, event],
  });
  const { repos } = sessions([{ ref, status }], null, Date.parse(ts), Date.parse(ts));
  const [slice] = repos[0].leads[0].workers;
  const { active } = diagnose(repos);
  assert.deepEqual(active.map(a => a.code), ['SECURITY_DENY', 'SECURITY_DENY']);
  assert.equal(active[0].reason, 'GIT_FENCE_DENY');
  assert.equal(active[0].worker, slice);
  assert.equal(active[1].event, status.events[1]);
  const unlinked = worker({ anomaly_type: 'GIT_FENCE_DENY' });
  assert.deepEqual(check([lead([unlinked])], [other]).active.map(a => a.event), [other]);
});

const stamp = '2026-01-01T00:05:00Z';
const branch = { branch: 'ui', base_ref: 'main', child_wt: '/wt', coordinator: 'agy', instance_ref: 'current' };
const batch = { run_id: 'r', target_ref: branch.branch, instance_ref: branch.instance_ref, updated_at: stamp,
  goal: '', staged_slices: 0, total_slices: 1, last_event: 'run_active' };
const round = (number, event_id, approval_red, audit_event_ids = []) => ({
  slice_id: 's', round: number, event_id, audit_event_ids, session_id: 'session', approval_red,
});
function snapshotAlerts(input) {
  const ref = { repo: '/src', repo_name: 'src', updated_at: stamp };
  const status = projectObserverStatus({ branches: [branch], runs: [], merges: [], events: [], ...input });
  const { repos } = sessions([{ ref, status }], null, Date.parse(stamp), Date.parse(stamp));
  return diagnose(repos).active;
}

test('failed review alerts carry the projected Codex session, never the host reference', () => {
  const event = { event_id: 'review', component: 'codex_runner', action: 'turn_failed', ts: stamp,
    anomaly_type: 'TURN_LOOP_BREAKER', approval_red: 3, session_id: 'review-1' };
  const alerts = snapshotAlerts({ events: [event] });
  assert.deepEqual(alerts.map(a => [a.code, a.session_id]), [['SECURITY_DENY', 'review-1']]);
  const host = { action: 'pre_tool_deny', session_ref: 'a'.repeat(64), approval_red: 3, ts: stamp };
  assert.ok(!snapshotAlerts({ events: [host] })[0].session_id);
  assert.throws(() => snapshotAlerts({ events: [{ ...event, session_id: '../bad' }] }), /INVALID_STATUS/);
});

test('one landed summary retires historical timeouts and audits only for its own slice', () => {
  const run = { ...batch, last_event: 'batch_landed', staged_slices: 1,
    slices: [{ slice_id: 's', round: 3, event_id: 'success', exit_code: 0, fence_ok: true, ended_at: stamp }],
    worker_rounds: [round(1, 'timeout', 0), round(2, 'turn', 0, ['audit']), round(3, 'success', 0)] };
  const timeout = { action: 'turn_failed', event_id: 'timeout', exit_code: TURN_TIMEOUT_EXIT_CODE };
  const audit = { action: 'verify_failed', event_id: 'audit', anomaly_type: 'GIT_FENCE_DENY' };
  const events = [timeout, audit, timeout, { ...timeout, event_id: 'other' }];
  assert.deepEqual(snapshotAlerts({ runs: [run], events }).map(a => a.event.event_id), ['other']);
});

test('resumed approvals accumulate once per session and share one alert with a final audit denial', () => {
  const earlier = round(1, 'first', SECURITY_DENY_THRESHOLD - 1);
  const latest = round(2, 'second', 1);
  const slice = { slice_id: 's', round: 2, event_id: 'second', session_id: 'session', approval_red: 1,
    exit_code: 0, fence_ok: true, ended_at: stamp };
  const turn = { event_id: 'second', action: 'turn_complete', approval_red: 1 };
  const events = [turn, turn, { ...turn, event_id: 'first', approval_red: earlier.approval_red }];
  const run = { ...batch, slices: [slice], worker_rounds: [earlier, latest] };
  const alerts = snapshotAlerts({ runs: [run], events });
  assert.deepEqual(alerts.map(a => [a.code, a.reason, a.worker.data.slice_id]),
    [['SECURITY_DENY', '审批拒绝 × ' + SECURITY_DENY_THRESHOLD, 's']]);
  for (const session_id of ['different', null]) {
    const separate = { ...run, worker_rounds: [{ ...earlier, session_id }, latest] };
    assert.deepEqual(snapshotAlerts({ runs: [separate], events }), []);
  }
  const audited = { ...run, slices: [{ ...slice, event_id: 'audit', anomaly_type: 'GIT_FENCE_DENY', fence_ok: false }],
    worker_rounds: [earlier, { ...latest, audit_event_ids: ['audit'] }] };
  const audit = { action: 'verify_failed', event_id: 'audit', anomaly_type: 'GIT_FENCE_DENY' };
  const active = snapshotAlerts({ runs: [audited], events: [...events, audit, audit] });
  assert.deepEqual(active.map(a => [a.code, a.worker.data.event_id]), [['SECURITY_DENY', 'audit']]);
  const denied = { ...turn, approval_red: SECURITY_DENY_THRESHOLD };
  const repeated = { ...audited, slices: [{ ...audited.slices[0], approval_red: denied.approval_red }],
    worker_rounds: [earlier, { ...audited.worker_rounds[1], approval_red: denied.approval_red }] };
  assert.deepEqual(snapshotAlerts({ runs: [repeated], events: [denied, audit] }).map(a => a.code), ['SECURITY_DENY']);
});

test('later PASS or merge closes only gates for that instance, preserving independent worker timeouts', () => {
  const ts = '2026-01-01T00:01:00Z';
  const review = { mode: 'trunk_final', round: 1, verdict: 'PASS', intent_aligned: true,
    reviewed_sha: 'sha', ended_at: '2026-01-01T00:03:00Z' };
  const gate = { action: 'review_gate_failed', event_id: 'before', ts, instance_ref: 'current' };
  const events = [gate, { ...gate, event_id: 'after', ts: stamp },
    { ...gate, event_id: 'other', instance_ref: 'other' }, { ...gate, event_id: 'merged', instance_ref: 'old' }];
  const merges = [{ target_ref: branch.branch, instance_ref: 'old', merged_at: stamp }];
  const runs = [{ ...batch, slices: [{ slice_id: 's', round: 1, exit_code: TURN_TIMEOUT_EXIT_CODE, ended_at: ts }] }];
  const active = snapshotAlerts({ branches: [{ ...branch, reviews: [review] }], runs, events, merges });
  assert.deepEqual(active.map(a => a.event?.event_id ?? a.reason),
    ['after', `TURN_TIMEOUT (${TURN_TIMEOUT_EXIT_CODE})`, 'other']);
  assert.ok(active.every(a => a.code === 'HARD_EXEC_FAIL'));
});

test('standalone tool denials count distinct events only within a repository and host session', () => {
  const events = ['a', 'b', 'c'].map((event_id, i) => ({ action: 'pre_tool_deny', event_id,
    session_ref: 'a'.repeat(64), ts: new Date(Date.parse(stamp) - i * 1000).toISOString() }));
  const [first, second, third] = events;
  const mixed = [first, first, second, { ...third, session_ref: 'b'.repeat(64) }];
  assert.deepEqual(diagnose([{ leads: [], events: mixed }, { leads: [], events: [third] }]).active, []);
  assert.deepEqual(check([], events.map(e => ({ ...e, session_ref: null }))).active, []);
  const active = snapshotAlerts({ events: [...events, second] });
  assert.deepEqual(active.map(a => [a.code, a.reason, a.event.event_id]), [['SECURITY_DENY', '审批拒绝 × 3', 'a']]);
});

test('historical denial points to the last denied turn before a fresh session succeeds', () => {
  const run = { ...batch, slices: [{ slice_id: 's', round: 4, session_id: 'fresh', event_id: 'final',
    exit_code: 0, ended_at: stamp }], worker_rounds: [
    { ...round(1, 'timeout', 2), session_id: 'first' }, { ...round(2, 'retry', 1), session_id: 'first' },
    { ...round(4, 'final', 0), session_id: 'fresh' },
  ] };
  const ts = '2026-01-01T00:04:00Z';
  const events = [{ event_id: 'retry', ts }, { event_id: 'timeout', ts: '2026-01-01T00:03:00Z' }];
  const active = snapshotAlerts({ runs: [run], events });
  assert.deepEqual(active.map(a => [a.session_id, a.event.event_id, a.event.ts, a.at]),
    [['first', 'retry', ts, Date.parse(ts)]]);
});

test('an archived issues verdict closes the prior gate failure for that instance', () => {
  const review = { mode: 'trunk_final', round: 1, verdict: 'ISSUES_FOUND', intent_aligned: true,
    reviewed_sha: 'sha', ended_at: stamp };
  const gate = { action: 'review_gate_failed', event_id: 'gate', ts: '2026-01-01T00:00:01Z', instance_ref: branch.instance_ref };
  const active = snapshotAlerts({ branches: [{ ...branch, reviews: [review] }], events: [gate] });
  assert.deepEqual(active.map(a => [a.code, a.reason]), [['UNRESOLVED_BLOCK', 'REVIEW_ISSUES_FOUND']]);
});

test('staging is progress, absorption resolves only the committed slice', () => {
  const run = { ...batch, total_slices: 2, ready_slices: 2, staged_slices: 2, slices: [
    { slice_id: 'a', round: 1, exit_code: 1, absorbed: true },
    { slice_id: 'b', round: 1, exit_code: 0, verify_ok: false, verify_reason: 'VERIFY_TIMEOUT' },
  ] };
  const alerts = snapshotAlerts({ runs: [run] });
  assert.deepEqual(alerts.map(a => [a.code, a.reason, a.worker.title]), [['HARD_EXEC_FAIL', 'VERIFY_TIMEOUT', 'b']]);
  run.last_event = 'batch_landed';
  assert.deepEqual(snapshotAlerts({ runs: [run] }), []);
});

test('dependency waits and unrelated exit codes do not imply lost hosts or timed out turns', () => {
  const leases = [{ run_id: 'r', slice_id: 's', state: 'UNKNOWN', detail: 'DEPENDENCY_WAIT' }];
  assert.deepEqual(snapshotAlerts({ leases }), []);
  const events = ['verify_failed', 'cli_rejected', 'turn_complete', 'turn_failed'].map(action => ({
    action, event_id: action, exit_code: TURN_TIMEOUT_EXIT_CODE, ts: stamp,
  }));
  events.push({ ...events.at(-1), event_id: 'loop', anomaly_type: 'TURN_LOOP_BREAKER' });
  assert.deepEqual(snapshotAlerts({ events }).map(a => a.reason), ['TURN_TIMEOUT (124)', 'TURN_LOOP_BREAKER']);
});
