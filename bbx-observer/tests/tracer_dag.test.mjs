import test from 'node:test';
import assert from 'node:assert/strict';
import { CanonicalFact, assertTopologicalDag } from '../projection.mjs';
import { correlateFacts } from '../correlator.mjs';
import { reduceTraceGraphs } from '../reducer.mjs';

const repo = '/repo';
const ts = n => new Date(Date.UTC(2026, 0, 1, 0, 0, n)).toISOString();
const fact = (kind, fact_id, payload, n = 1, path = repo) => CanonicalFact({ kind, fact_id, payload, ts: ts(n), repo: path, source: 'test' });
const instance = (id = 'i', extra = {}) => fact('occ_instance', id, { instance_id: id, target_ref: 'refs/heads/feat/' + id, created_at: ts(0), ...extra });
const run = (id, slices, extra = {}) => fact('occ_run', id, { run_id: id, instance_id: 'i', slices, ...extra });
const turn = (id, extra, n = 1, path = repo) => fact('ledger_turn', id, { event_id: id, action: 'turn_complete', provider: 'codex',
  policy_id: 'guard:rpc_roles.exec.readonly', session_id: 'session', turn_id: id, ...extra }, n, path);
const link = facts => correlateFacts({ repo, facts });
const graphs = facts => reduceTraceGraphs(link(facts));
const local = { rounds: [{ dispatch_kind: 'reverify', pinned_oid: 'pin', verify: { ok: true, exec_ms: 2 } }] };
const review = (round, n, sha, verdict = 'PASS') => ({ round, verdict, reviewed_sha: sha, intent_aligned: true,
  started_at: ts(n), ended_at: ts(n + 1), out_path: `/r${round}.json` });

test('review intervals isolate R2 waves and R1 stays inside the slice', () => {
  const facts = [instance('i', { reviews: [review(1, 10, 'one', 'ISSUES_FOUND'), review(2, 20, 'two')] }),
    run('a', { s: { rounds: [{ verify: { ok: false } }, ...local.rounds] } },
      { landed: { landed_oid: 'one', landed_at: ts(5), slice_heads: { s: 'one' } } }),
    run('b', { s: local }, { prior_review: '/r1.json', created_at: ts(12),
      landed: { landed_oid: 'two', landed_at: ts(15), slice_heads: { s: 'two' } } })];
  const [g] = graphs(facts);
  assert.equal(assertTopologicalDag(g).length, g.nodes.length);
  assert.deepEqual(g.edges.filter(e => e.kind === 'reduce_join').map(e => [e.from, e.to]), [
    ['join_gate:a:pub1', 'review_preflight:i:r1'], ['join_gate:b:pub1', 'review_preflight:i:r2']]);
  assert.ok(g.edges.some(e => e.kind === 'rework_r1'));
  assert.ok(g.edges.some(e => e.kind === 'rework_r2' && e.from === 'review_infer:i:r1' && e.to === 'wave_dispatch:b'));
  assert.deepEqual(graphs([...facts].reverse()), [g]);
  assert.equal(g.reviews[0].review_llm_ms, null);
  assert.equal(g.alerts.active.length, 0);
});

test('only proven ancestry enters review and one ledger event cannot settle overlapping reviews', () => {
  const facts = [instance('i', { reviews: [review(1, 10, 'abc'), review(2, 12, 'def'),
    { ...review(3, 22, 'ghi'), mode: 'gate_only_skip', review_llm_ms: 0 }] }),
    run('a', { s: local }, { landed: { landed_oid: 'oid', landed_at: ts(3), slice_heads: { s: 'oid' } } }),
    turn('e', { policy_id: 'guard:rpc_roles.review.readonly', branch: 'feat/i' }, 12)];
  const linked = link(facts);
  assert.equal(linked.orphan_facts[0].candidate_count, 2);
  assert.ok(!reduceTraceGraphs(linked)[0].edges.some(e => e.kind === 'reduce_join'));
  const [g] = reduceTraceGraphs(linked, { ancestors: new Map([['abc', new Set(['oid'])]]) });
  assert.equal(g.edges.filter(e => e.kind === 'reduce_join').length, 1);
  assert.equal(g.nodes.filter(n => n.kind === 'review_infer').length, 2);
  assert.equal(g.timing_coverage.review_llm_ms, 1);
});

test('group prefix, prior publication and failure have distinct nodes, shared verification bills once', () => {
  const v = { ok: true, execution_id: 'shared', exec_ms: 11, output_tail: 'private', command: 'private' };
  const [g] = graphs([instance(), run('a', { a: local, b: local, c: local, d: local }, { partial_landed: {
    landed_oid: 'c', slice_heads: { a: 'a', b: 'b', c: 'c' }, commit_map: [{ slice_id: 'b', landed_oid: 'b' },
      { slice_id: 'c', landed_oid: 'c' }], group_verifies: { b: v, c: v }, first_failure: { slice_id: 'd' } } })]);
  assert.equal(g.nodes.filter(n => n.kind === 'join_gate').length, 3);
  assert.equal(g.bill.det.exec_ms, 19);
  assert.deepEqual(g.edges.find(e => e.failure_attribution).failure_attribution, ['d']);
  assert.doesNotMatch(JSON.stringify(g), /private|command|output_tail/);
});

test('pending anchor and context packing failure do not imply absorption or inference', () => {
  const pending_f3_landing = { anchor_lease: { state: 'SUBMITTED' }, landed_oid: 'future' };
  for (const pending_landing of [null, {}]) {
    const [g] = graphs([instance(), run('a', { s: { rounds: [{ dispatch_kind: 'worker', turn: { ok: false,
      metrics: { started_attempt_ids: [] } } }, { dispatch_kind: 'replay_tree' }, { dispatch_kind: 'edits' }] } },
    { pending_f3_landing, pending_landing })]);
    assert.ok(g.nodes.every(n => n.exec_kind === 'det' && n.kind !== 'join_gate'));
    assert.equal(g.corrupt_runs, Number(!!pending_landing));
    assert.equal(g.alerts.active.some(a => a.code === 'CONTROL_STATE_INCOMPLETE'), !!pending_landing);
  }
});

test('context continuations and tier retries use separate dimensions, children are attribution only', () => {
  const worker = { policy_id: 'guard:rpc_roles.worker.readonly', duration_ms: 100 };
  const facts = [instance(), run('a', { s: { rounds: [{ attempt_states: { base: 'started', retry: 'started' },
    context_attempt_states: { 'base:ctx1': 'started', 'base:ctx2': 'unused' }, prior_turn_ids: ['first'],
    turn: { session_id: 'session', turn_id: 'last' } }] } }),
    turn('tier', { ...worker, correlation_id: 'base', action: 'tier_retry', input_tokens: 100 }),
    turn('first', { ...worker, correlation_id: 'retry', input_tokens: 10 }),
    turn('last', { ...worker, correlation_id: 'base:ctx1', input_tokens: 20 }),
    fact('codex_turn_span', 'span', { session_id: 'session', turn_id: 'first', child_turns: [
      { session_id: 'child', turn_id: 'c', input_tokens: 12 }] })];
  const linked = link(facts), [g] = reduceTraceGraphs(linked);
  assert.equal(g.bill.llm.input_tokens, 30);
  assert.equal(g.bill.llm.tier_retries, 1);
  assert.equal(g.attempts.length, 3);
  const m = g.nodes.find(n => n.kind === 'worker_infer').llm_metrics;
  assert.deepEqual(m.subturns.map(s => [s.turn_id, s.duration_ms]), [['first', 100], ['last', 100]]);
  assert.equal(m.child_turns[0].input_tokens, 12);
  assert.deepEqual([...linked.grants.codex.get('child').allowedTurnIds], ['c']);
});

test('only a matching active generation recovers an interrupted continuation, UNKNOWN stays open', () => {
  for (const generation of [1, 2]) {
    const lease = { run_id: 'a', slice_id: 's', lease_id: 'l', generation, state: 'UNKNOWN', thread_id: 'thread',
      turn_id: 'live', pool_instance_id: 'pool' };
    const linked = link([instance(), run('a', { s: { lease, rounds: [{ lease_id: 'l', generation: 2,
      prior_turn_ids: ['prior'], session_id: 'thread', context_attempt_states: { 'x:ctx1': 'started' } }] } })]);
    assert.equal(linked.grants.codex.get('thread').allowedTurnIds.has('live'), generation === 2);
    const [g] = reduceTraceGraphs(linked);
    assert.equal(g.alerts.active.some(a => a.code === 'LEASE_UNKNOWN'), generation === 2);
    assert.equal(g.nodes.find(n => n.kind === 'worker_infer').ended_at, null);
  }
});

test('failure echoes and thread metadata grant no turns, including child turns of a foreign parent', () => {
  const facts = [turn('ok', { input_tokens: 4 }), turn('foreign', {}, 2, '/elsewhere'),
    ...['session_busy', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED'].map(reason =>
      turn(reason, { action: 'turn_failed', reason, turn_id: 'foreign' })),
    fact('codex_turn_span', 'span', { session_id: 'session', turn_id: 'foreign', child_turns: [{ session_id: 'child', turn_id: 'x' }] })];
  const linked = link(facts);
  assert.deepEqual([...linked.grants.codex.get('session').allowedTurnIds], ['ok']);
  assert.ok(!linked.grants.codex.has('child'));
  const [g] = reduceTraceGraphs(linked);
  assert.equal(g.trace_id, 'unbound_stream');
  assert.equal(g.bill.llm.input_tokens, 4);
});

test('shared coordinator bills each physical step once and only exposes local tool summaries', () => {
  const step = (i, path = repo) => fact('ledger_agy_step', 's' + i, { event_id: 'e' + i, conv_id: 'main', step_index: i,
    input_tokens: 5, step_ts: ts(i) }, 30, path);
  const call = (i, id) => fact('agy_step_meta', 'm' + i, { conv_id: 'main', step_index: i, tool_name: 'bbx_work', instance_id: id }, i);
  const linked = link([instance(), instance('j'), fact('agy_header', 'header', { conv_id: 'main', kind: 'coordinator', single_repo: true }),
    call(1, 'i'), step(2), call(3, 'i'), step(4), call(5, 'j'), step(6, '/elsewhere')]);
  const auth = linked.grants.agy.get('main');
  assert.equal(auth.full, false);
  assert.deepEqual([...auth.allowedSteps], [1, 3, 5]);
  const result = reduceTraceGraphs(linked);
  assert.equal(result.reduce((sum, g) => sum + g.bill.llm.input_tokens, 0), 10);
  assert.equal(result.find(g => g.trace_id === 'unbound_stream').bill.llm.input_tokens, 5);
  assert.equal(result.flatMap(g => g.nodes).filter(n => n.non_billing_ref).length, 2);
});

test('historical deputy generation remains linked after takeover', () => {
  const child = 'i--dep-d';
  const lock = { role: 'deputy', repo, branch: 'feat/' + child, parent_branch: 'feat/i', delegation_id: 'd', generation: 1 };
  const linked = link([instance(), instance(child), fact('occ_delegation', 'd', { ...lock, generation: 2,
    child_branch: lock.branch, parent_instance_id: 'i', child_instance_id: child, created_at: ts(1), ended_at: ts(8),
    frozen_draft_sha: 'draft', takeover_oid: 'taken', state: 'ESCALATED' }),
    fact('agy_header', 'header', { conv_id: 'deputy', lock, headerAt: ts(3) })]);
  assert.equal(linked.grants.agy.get('deputy').instance_id, child);
  const [g] = reduceTraceGraphs(linked);
  assert.ok(g.edges.some(e => e.to === 'takeover:d' && e.artifact_id === 'draft'));
  assert.equal(g.alerts.closed[0].code, 'UNRESOLVED_BLOCK');
});
