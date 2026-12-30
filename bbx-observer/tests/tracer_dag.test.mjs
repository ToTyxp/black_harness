import test from 'node:test';
import assert from 'node:assert/strict';
import { CanonicalFact, assertTopologicalDag } from '../projection.mjs';
import { correlateFacts } from '../correlator.mjs';
import { reduceTraceGraphs } from '../reducer.mjs';
import { appendFileSync, linkSync, mkdirSync } from 'node:fs';
import { join } from 'node:path';
import { ingestLedger, ingestOcc } from '../ingestors.mjs';
import { ByteBudgetLru } from '../vault.mjs';
import { fixture } from './fixture.mjs';
import { auditReplay } from '../cli.mjs';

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

test('isolation probes bill distinct execution trees and the raw audit detects missing probe time', () => {
  const primary = { ok: false, command: 'private-command', setup_ms: 1, exec_ms: 11, postcheck_ms: 2 };
  const probe = { ...primary, setup_ms: 3, exec_ms: 17, postcheck_ms: 5 };
  const build = (tree, verify, prefix) => {
    const failure_attribution = { tree_oid: 'group', contributing_slices: ['s'],
      probe_failure: { tree_oid: tree, verify } };
    const row = { ok: true, pinned_oid: 'pin', join_verify: primary, failure_attribution };
    const extra = prefix ? { partial_landed: { slice_heads: { good: 'head' }, landed_oid: 'head',
      first_failure: { slice_id: 's', failure_attribution } } } : {};
    const slices = { s: { rounds: [row] } };
    if (prefix) slices.good = { rounds: [{ ok: true, pinned_oid: 'good' }] };
    return replayOf([instance(), run('a', slices, extra)], { instances: 1, runs: 1, slice_rounds: prefix ? 2 : 1 });
  };
  for (const prefix of [false, true]) {
    const replay = build('isolated', probe, prefix);
    const [g] = replay.snapshot.traces;
    const failed = g.nodes.find(n => n.kind === 'join_gate' && n.status === 'failed');
    for (const [field, expected] of Object.entries({ setup_ms: 4, exec_ms: 28, postcheck_ms: 7 })) {
      assert.equal(failed.det_metrics[field], expected);
      assert.equal(g.bill.det[field], expected);
    }
    assert.doesNotMatch(JSON.stringify(g), /private-command|probe_failure/);
    assert.equal(auditReplay(replay).dual_bill_ok, true);
    const duplicate = build('group', primary, prefix);
    assert.equal(duplicate.snapshot.traces[0].bill.det.exec_ms, 11);
    assert.equal(auditReplay(duplicate).dual_bill_ok, true);
    assert.throws(() => auditReplay({ ...duplicate, facts: replay.facts }), /JOIN_BILL_MISMATCH/);
    assert.equal(build('group', { ...probe, command: 'different' }, prefix).snapshot.traces[0].bill.det.exec_ms, 28);
  }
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
      { session_id: 'child', turn_id: 'c', input_tokens: 12, duration_ms: 45 }] })];
  const linked = link(facts), [g] = reduceTraceGraphs(linked);
  assert.equal(g.bill.llm.input_tokens, 30);
  assert.equal(g.bill.llm.tier_retries, 1);
  assert.equal(g.attempts.length, 3);
  const m = g.nodes.find(n => n.kind === 'worker_infer').llm_metrics;
  assert.deepEqual(m.subturns.map(s => [s.turn_id, s.duration_ms]), [['first', 100], ['last', 100]]);
  assert.equal(m.child_turns[0].input_tokens, 12);
  assert.equal(m.child_turns[0].duration_ms, 45);
  assert.deepEqual([...linked.grants.codex.get('child').allowedTurnIds], ['c']);
});

test('bound tier retries keep prior authorization without inventing a second started attempt', () => {
  for (const state of ['ACTIVE', 'UNKNOWN']) {
    const lease = { run_id: 'a', instance_id: 'i', slice_id: 's', generation: 1, lease_id: 'l', state,
      pool_instance_id: 'pool', thread_id: 'thread', turn_id: 'second' };
    const row = { lease_id: 'l', generation: 1, session_id: 'thread', pool_instance_id: 'pool',
      budget: { attempt_id: 'base' }, prior_turn_ids: { base: 'first' },
      attempt_states: { 'base:2': 'authorized', base: 'started' }, context_attempt_states: { 'base:ctx1': 'unused' } };
    const build = (ticket, round = row) => link([instance(), run('a', { s: { lease: ticket, rounds: [round] } }),
      turn('first', { session_id: 'thread', correlation_id: 'base', policy_id: 'guard:rpc_roles.worker.readonly',
        duration_ms: 31, input_tokens: 7 })]);
    for (const ticket of [lease, { ...lease, attempt_id: 'base:2' }, { ...lease, attempt_id: 'base' }]) {
      const linked = build(ticket), [g] = reduceTraceGraphs(linked);
      const node = g.nodes.find(n => n.kind === 'worker_infer');
      assert.equal(node.turn_id, 'second');
      assert.equal(node.status, state === 'UNKNOWN' ? 'unknown' : 'in_flight');
      assert.equal(node.ended_at, null);
      assert.deepEqual(node.llm_metrics.subturns.map(p => [p.context_index, p.turn_id, p.duration_ms]), [[0, 'second', 31]]);
      assert.deepEqual(linked.grants.codex.get('thread').allowedTurnIds, new Set(['first', 'second']));
      assert.deepEqual(g.attempts.map(a => a.attempt_id), ['base']);
      assert.equal(g.bill.llm.input_tokens, 7);
      assert.equal(g.bill.llm.tier_retries, 1);
      assert.equal(g.alerts.active.some(a => a.code === 'LEASE_UNKNOWN'), state === 'UNKNOWN');
    }
    const context = build({ ...lease, attempt_id: 'base' }, { ...row, context_rounds: 1,
      attempt_states: { base: 'started' }, context_attempt_states: { 'base:ctx1': 'authorized' } });
    const [graph] = reduceTraceGraphs(context);
    const worker = graph.nodes.find(n => n.kind === 'worker_infer');
    assert.deepEqual(worker.llm_metrics.subturns.map(p => [p.context_index, p.turn_id, p.duration_ms]),
      [[0, 'first', 31], [1, 'second', null]]);
    assert.equal(graph.bill.llm.input_tokens, 7);
    assert.equal(graph.bill.llm.tier_retries, 0);
    assert.deepEqual(context.grants.codex.get('thread').allowedTurnIds, new Set(['first', 'second']));
    for (const mismatch of [{ generation: 2 }, { pool_instance_id: 'wrong' }, { attempt_id: 'base:ctx1' }]) {
      assert.deepEqual(build({ ...lease, ...mismatch }).grants.codex.get('thread').allowedTurnIds, new Set(['first']));
    }
  }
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

test('providerless runtime receipts restrict coordinator access and preserve plan handoff', () => {
  const plan = '/brain/author/implementation_plan.md';
  const linked = link([instance('i', { created_at: ts(5), contract: { plan } }),
    fact('agy_header', 'header', { conv_id: 'author', kind: 'coordinator', single_repo: true }),
    fact('ledger_agy_step', 'step', { conv_id: 'author', step_index: 1, event_id: 'step', input_tokens: 7 }),
    fact('ledger_occ_op', 'pointer', { event_id: 'pointer', component: 'runtime_hook', action: 'stop_check',
      conv_id: 'author', plan, exit_code: 0 }, 2),
    fact('ledger_hook', 'foreign', { component: 'runtime_hook', action: 'post_tool_bbx', workspace: repo,
      conversation_id: 'author', event_id: 'foreign', preflight_event_id: 'other' }, 3, '/other'),
    fact('agy_step_meta', 'tool', { conv_id: 'author', step_index: 1, tool_name: 'bbx_exec', preflight_event_id: 'other' }),
    fact('agy_step_meta', 'open', { conv_id: 'successor', step_index: 2, tool_name: 'bbx_branch', instance_id: 'i', plan }, 5)]);
  assert.deepEqual(linked.grants.agy.get('author'), { full: false, allowedSteps: new Set() });
  const result = reduceTraceGraphs(linked);
  assert.equal(result.find(g => g.trace_id === 'unbound_stream').bill.llm.input_tokens, 7);
  const tree = result.find(g => g.trace_id === 'tree:i');
  assert.equal(tree.bill.llm.input_tokens, null);
  assert.deepEqual(tree.nodes.filter(n => n.non_billing_ref).map(n => n.session_id), ['author']);
});

test('unnumbered requests bind uniquely by interval and review children inherit only the matched turn', () => {
  const request = (id, n, extra = {}) => turn(id, { turn_id: null, duration_ms: 1500, workspace: repo,
    policy_id: 'guard:rpc_roles.exec.cow', ...extra }, n);
  const span = (id, n) => fact('codex_turn_span', id, { session_id: 'session', turn_id: id,
    started_at: ts(n - 1), ended_at: ts(n), child_turns: [{ session_id: 'child', turn_id: id }] });
  const facts = [instance('i', { reviews: [review(1, 9, 'sha')] }),
    fact('codex_session_meta', 'meta', { session_id: 'session', cwd: '/isolated' }),
    request('a', 3), request('b', 10, { policy_id: 'guard:rpc_roles.review.readonly', branch: 'feat/i' }),
    span('first', 3), span('last', 10)];
  const linked = link(facts);
  assert.deepEqual(linked.grants.codex.get('session').allowedTurnIds, new Set(['first', 'last']));
  const reviewNode = reduceTraceGraphs(linked).flatMap(g => g.nodes).find(n => n.kind === 'review_infer');
  assert.equal(reviewNode.turn_id, 'last');
  assert.deepEqual(reviewNode.llm_metrics.child_turns.map(c => c.turn_id), ['last']);
  for (const extra of [request('overlap', 3), span('duplicate', 3)]) {
    assert.deepEqual(link([...facts, extra]).grants.codex.get('session').allowedTurnIds, new Set(['last']));
  }
});

test('failed metered inference is billed without granting a body and verification rejects a lost charge', () => {
  const facts = [turn('failed', { action: 'turn_failed', metrics: { input_tokens: 9, output_tokens: 2 } })];
  const linked = link(facts), traces = reduceTraceGraphs(linked);
  assert.equal(linked.grants.codex.size, 0);
  assert.equal(traces[0].bill.llm.input_tokens, 9);
  const counts = { ledger_events: 1, ledger_turns: 1 };
  const snapshot = { traces, raw_counts: counts, accounted_counts: counts, orphan_facts: [] };
  assert.equal(auditReplay({ facts, linked, snapshot }).dual_bill_ok, true);
  const changed = [turn('failed', { action: 'turn_failed', metrics: { input_tokens: 10, output_tokens: 2 } })];
  assert.throws(() => auditReplay({ facts: changed, linked, snapshot }), /BILL_MISMATCH/);
});

test('two physical tier attempts share ctx0 and retain the terminal turn and bound pins', () => {
  const lease = { run_id: 'a', slice_id: 's', lease_id: 'l', generation: 2, state: 'ABSORBED', read_pins: [{ path: 'a' }] };
  const row = { lease_id: 'l', generation: 2, attempt_states: { base: 'started', retry: 'started' },
    prior_turn_ids: { base: 'first' }, turn: { session_id: 'session', turn_id: 'last',
      deliverables: [{ op: 'modify', path: 'result' }], metrics: { input_tokens: 4 } } };
  const linked = link([instance(), run('a', { s: { rounds: [row], lease } })]);
  assert.deepEqual(linked.grants.codex.get('session').allowedTurnIds, new Set(['first', 'last']));
  const [g] = reduceTraceGraphs(linked);
  assert.deepEqual(g.nodes.find(n => n.kind === 'worker_infer').llm_metrics.subturns.map(t => t.turn_id), ['last']);
  assert.equal(g.bill.llm.tier_retries, 1);
  const gate = g.nodes.find(n => n.kind === 'local_gate').det_metrics;
  assert.equal(gate.read_pins_count, 1);
  assert.deepEqual(gate.deliverables, ['result']);
});

test('cumulative commits retain separate settlements, grouped charges and settled failure attribution', () => {
  const item = (sid, n, ms, group = false) => ({ rounds: [{ ended_at: ts(n), lease_id: sid,
    ...(group ? { group_lease_ids: ['c', 'd'], group_landed_oid: 'd' } : {}),
    join_verify: { ok: true, exec_ms: ms, command: 'hidden' } }] });
  const failed = { rounds: [{ ended_at: ts(8), join_verify: { ok: false, exec_ms: 13 },
    failure_attribution: { failure_class: 'interaction_failure', contributing_slices: ['a', 'e'], failed_cmd: 'hidden' } }] };
  const heads = { a: 'a', b: 'b', c: 'c', d: 'd' };
  const facts = [instance('i', { reviews: [review(1, 10, 'd')] }), run('a', {
    a: item('a', 2, 3), b: item('b', 4, 5), c: item('c', 5, 7, true), d: item('d', 6, 7, true), e: failed,
  }, { partial_landed: { slice_heads: heads, landed_oid: 'd',
    commit_map: Object.keys(heads).map(slice_id => ({ slice_id, landed_oid: slice_id })) } })];
  const linked = link(facts), traces = reduceTraceGraphs(linked, { ancestors: new Map([['d', new Set(['a', 'b'])]]) });
  const [g] = traces;
  const joins = g.nodes.filter(n => n.kind === 'join_gate');
  assert.deepEqual(joins.map(n => n.det_metrics.exec_ms), [3, 5, 7, 13]);
  assert.deepEqual(g.edges.filter(e => e.kind === 'reduce_join').map(e => e.from), joins.slice(0, 3).map(n => n.id));
  assert.deepEqual(g.edges.find(e => e.failure_attribution).failure_attribution, ['a', 'e']);
  assert.equal(joins.at(-1).det_metrics.failure_class, 'interaction_failure');
  assert.deepEqual(g.alerts.active.map(a => [a.code, a.node_id]), [['HARD_EXEC_FAIL', 'join_gate:a:pub4']]);
  assert.doesNotMatch(JSON.stringify(g), /hidden/);
  const counts = { instances: 1, reviews: 1, runs: 1, slice_rounds: 5, started_attempts: 0 };
  assert.equal(auditReplay({ facts, linked, snapshot: { traces, raw_counts: counts, accounted_counts: counts,
    orphan_facts: [] } }).dual_bill_ok, true);
  const [onlyFailure] = graphs([instance(), run('f', { e: failed })]);
  assert.deepEqual(onlyFailure.nodes.filter(n => n.kind === 'join_gate').map(n => n.status), ['failed']);
  assert.equal(onlyFailure.bill.det.exec_ms, 13);
});

test('manual recovery keeps fixed pins separate from each round’s dynamic pins', () => {
  const pins = [{ path: 'fixed', blob_oid: 'blob' }];
  const recovery = { run_id: 'a', instance_id: 'i', slice_id: 's', lease_id: 'original', generation: 1,
    state: 'ESCALATED', read_pins: pins };
  const rounds = [{ lease_id: 'original', generation: 1, dynamic_read_pins: [{ path: 'extra' }] },
    { lease_id: 'manual', generation: 2, dynamic_read_pins: [] }];
  const build = (ticket, extra = {}) => link([instance(), run('a', { s: { recovery: ticket, rounds, ...extra } })]);
  const linked = build(recovery), batch = linked.runs.get('a');
  assert.equal(batch.slices.s.lease, undefined);
  for (const [i, part] of batch.rounds.entries()) {
    assert.equal(part.row, batch.slices.s.rounds[i]);
    assert.deepEqual(part.read_pins, pins);
    assert.equal(part.lease, null);
  }
  assert.deepEqual(reduceTraceGraphs(linked)[0].nodes.filter(n => n.kind === 'local_gate')
    .map(n => [n.det_metrics.read_pins_count, n.det_metrics.dynamic_read_pins_count]), [[1, 1], [1, 0]]);
  for (const mismatch of [{ instance_id: 'j' }, { run_id: 'b' }, { slice_id: 'wrong' }, { lease_id: 'old' }, { generation: 3 }]) {
    assert.deepEqual(build({ ...recovery, ...mismatch }).runs.get('a').rounds.map(p => p.read_pins), [[], []]);
  }
  const replacement = { ...recovery, lease_id: 'manual', generation: 2, read_pins: [{ path: 'new' }] };
  assert.deepEqual(build(recovery, { lease: replacement }).runs.get('a').rounds[1].read_pins, replacement.read_pins);
  assert.deepEqual(build(recovery, { request: { receipt: replacement } }).runs.get('a').rounds[1].read_pins, replacement.read_pins);
});

test('a bound but unconfirmed context attempt cannot overwrite the charged prior turn', () => {
  for (const state of ['ACTIVE', 'UNKNOWN']) {
    const lease = { run_id: 'a', instance_id: 'i', slice_id: 's', lease_id: 'l', generation: 1, state,
      thread_id: 'session', turn_id: 'next', pool_instance_id: 'pool', attempt_id: 'base' };
    const row = { lease_id: 'l', generation: 1, state: 'started', budget: { attempt_id: 'base' }, context_rounds: 1,
      attempt_states: { base: 'started' }, context_attempt_states: { 'base:ctx1': 'authorized', 'base:ctx2': 'unused' },
      prior_turn_ids: { base: 'prior' } };
    const linked = link([instance(), run('a', { s: { lease, rounds: [row] } }),
      turn('charge', { policy_id: 'guard:rpc_roles.worker.readonly', correlation_id: 'base', turn_id: null,
        input_tokens: 17, output_tokens: 3, duration_ms: 41 })]);
    const [g] = reduceTraceGraphs(linked), worker = g.nodes.find(n => n.kind === 'worker_infer');
    assert.deepEqual(worker.llm_metrics.subturns.map(t => [t.context_index, t.turn_id, t.input_tokens, t.duration_ms]),
      [[0, 'prior', 17, 41], [1, 'next', null, null]]);
    assert.deepEqual(linked.grants.codex.get('session').allowedTurnIds, new Set(['prior', 'next']));
    assert.deepEqual(g.attempts.map(a => a.attempt_id), ['base']);
    assert.equal(g.bill.llm.input_tokens, 17);
    assert.equal(worker.status, state === 'UNKNOWN' ? 'unknown' : 'in_flight');
    assert.equal(g.alerts.active.length, Number(state === 'UNKNOWN'));
  }
});

test('unnumbered execution survives foreign resume echoes but overlapping executions deny only the contested turn', () => {
  const request = (id, n, path, extra = {}) => fact('ledger_turn', id, { provider: 'codex', event_id: id,
    action: 'turn_complete', policy_id: 'guard:rpc_roles.exec.readonly', session_id: 'shared', duration_ms: 1200, ...extra }, n, path);
  const span = (id, n) => fact('codex_turn_span', id, { session_id: 'shared', turn_id: id, started_at: ts(n - 1), ended_at: ts(n) });
  const facts = [fact('codex_session_meta', 'meta', { session_id: 'shared', cwd: repo }),
    span('first', 5), span('last', 15), request('home', 5, repo), request('next', 15, repo)];
  for (const reason of ['session_busy', 'POOL_BINDING_MISMATCH', 'BUDGET_REJECTED', 'POOL_UNAVAILABLE', 'PROXY_PREFLIGHT_FAIL']) {
    const echo = request('echo', 5, '/other', { action: 'turn_failed', reason, input_tokens: 0, output_tokens: 0, step_count: 0 });
    assert.deepEqual(link([...facts, echo]).grants.codex.get('shared').allowedTurnIds, new Set(['first', 'last']));
    assert.equal(correlateFacts({ repo: '/other', facts: [...facts, echo] }).grants.codex.size, 0);
  }
  assert.deepEqual(link([...facts, request('other', 5, '/other')]).grants.codex.get('shared').allowedTurnIds, new Set(['last']));
  assert.deepEqual(link([...facts, request('other', 30, '/other')]).grants.codex.get('shared').allowedTurnIds,
    new Set(['first', 'last']));
});

function replayOf(facts, counts) {
  const linked = link(facts);
  return { facts, linked, snapshot: { traces: reduceTraceGraphs(linked), raw_counts: counts, accounted_counts: counts,
    orphan_facts: linked.orphan_facts } };
}

test('sequential manual handoffs retain separate inputs, coverage and null check timings', () => {
  const item = (pinned_oid, n) => ({ rounds: [{ pinned_oid, ok: true, ended_at: ts(n) }] });
  const slices = { ready: item('sa', 3), later: item('sb', 13), together: item('sc', 14) };
  const landed = { mode: 'handoff', current_tip: 'la', landed_oid: 'lc', landed_at: ts(15),
    slice_heads: { ready: 'la', later: 'lb', together: 'lc' }, staged_checks: [['refb', 'sb'], ['refc', 'sc']],
    commit_map: [{ slice_id: 'ready', source_oid: 'sa', landed_oid: 'la' },
      { slice_id: 'later', source_oid: 'sb', landed_oid: 'lb' }, { slice_id: 'together', source_oid: 'sc', landed_oid: 'lc' }] };
  const owner = instance('i', { reviews: [review(1, 5, 'la'), review(2, 20, 'lc')] });
  const replay = replayOf([owner, run('a', slices, { landed })], { instances: 1, runs: 1, reviews: 2, slice_rounds: 3 });
  const [g] = replay.snapshot.traces;
  assert.deepEqual(g.nodes.filter(n => n.kind === 'join_gate').map(n => [n.det_metrics.contributing_slices, n.det_metrics.exec_ms]),
    [[['ready'], null], [['later', 'together'], null]]);
  assert.deepEqual(g.edges.filter(e => e.kind === 'reduce_join').map(e => [e.from, e.to, e.artifact_id]), [
    ['join_gate:a:pub1', 'review_preflight:i:r1', 'la'], ['join_gate:a:pub2', 'review_preflight:i:r2', 'lc']]);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  const changed = { ...landed, staged_checks: [['refc', 'sc']] };
  assert.throws(() => auditReplay({ ...replay, facts: [owner, run('a', slices, { landed: changed })] }), /JOIN_COUNT_MISMATCH/);
  const wrong = { ...g, edges: g.edges.map(e => e.kind === 'candidate' && e.artifact_id === 'sa' ? { ...e, to: 'join_gate:a:pub2' } : e) };
  assert.throws(() => auditReplay({ ...replay, snapshot: { ...replay.snapshot, traces: [wrong] } }), /JOIN_CANDIDATE_MISMATCH/);
});

test('a settled replay conflict survives removal of first_failure and retires only on absorption', () => {
  const lease = { instance_id: 'i', run_id: 'a', slice_id: 'bad', generation: 1, lease_id: 'ticket',
    candidate_oid: 'source', state: 'ESCALATED', detail: 'BATCH_CONFLICT' };
  const row = { lease_id: 'ticket', generation: 1, ok: true, pinned_oid: 'source', local_verify: { ok: true, exec_ms: 7 } };
  const prefix = { slice_heads: { good: 'head' }, landed_oid: 'head' };
  const build = (item, landing = prefix) => replayOf([instance(), run('a', { good: local, bad: item },
    { partial_landed: landing })], { instances: 1, runs: 1, slice_rounds: 1 + item.rounds.length });
  const replay = build({ rounds: [row], lease }), [g] = replay.snapshot.traces;
  const joins = g.nodes.filter(n => n.kind === 'join_gate');
  assert.deepEqual(joins.map(n => n.status), ['absorbed', 'failed']);
  const failure = joins[1];
  assert.equal(failure.det_metrics.failure_class, 'BATCH_CONFLICT');
  assert.equal(failure.det_metrics.verify_reason, 'BATCH_CONFLICT');
  for (const field of ['setup_ms', 'exec_ms', 'postcheck_ms']) assert.equal(failure.det_metrics[field], null);
  assert.ok(g.edges.some(e => e.kind === 'candidate' && e.from === 'local_gate:a:bad:r1' && e.to === failure.id && e.artifact_id === 'source'));
  assert.deepEqual(g.alerts.active.map(a => [a.code, a.node_id]), [['HARD_EXEC_FAIL', failure.id]]);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  const expired = build({ rounds: [row], lease: { ...lease, generation: 2 } });
  assert.throws(() => auditReplay({ ...replay, facts: expired.facts }), /JOIN_COUNT_MISMATCH/);
  for (const mismatch of [{ generation: 2 }, { slice_id: 'other' }, { candidate_oid: 'wrong' }, { detail: 'DEPENDENCY_WAIT' }]) {
    assert.equal(build({ rounds: [row], lease: { ...lease, ...mismatch } }).snapshot.traces[0].alerts.active.length, 0);
  }
  const resumed = { recovery: lease, rounds: [row, { lease_id: 'manual', generation: 2, ok: true, pinned_oid: 'new' }] };
  assert.equal(build(resumed).snapshot.traces[0].alerts.active.length, 1);
  const done = build(resumed, { slice_heads: { good: 'head', bad: 'fixed' }, landed_oid: 'fixed' });
  assert.equal(done.snapshot.traces[0].alerts.active.length, 0);
  assert.deepEqual(done.snapshot.traces[0].alerts.closed.map(a => a.code), ['HARD_EXEC_FAIL']);
  assert.equal(auditReplay(done).dual_bill_ok, true);
});

test('manual continuation inherits fixed pins from a proven zero-round escalation', () => {
  const original = { instance_id: 'i', run_id: 'a', slice_id: 's', lease_id: 'opening', generation: 1 };
  const recovery = { ...original, state: 'ESCALATED', detail: 'JOB_HOST_START_FAILED',
    read_pins: [{ path: 'fixed.txt', oid: 'fixed' }], pool_instance_id: null, thread_id: null,
    turn_id: null, candidate_oid: null, manifest_sha256: null };
  const manual = { lease_id: 'manual', generation: 2, ok: true, state: 'finished', dispatch_kind: 'edits' };
  const build = (receipt, ticket = recovery, row = manual) => link([instance(),
    run('a', { s: { recovery: ticket, rounds: [row] } }, { request: { receipt } })]);
  const linked = build({ run_id: 'a', leases: [original, { ...original, slice_id: 'other', lease_id: 'other' }] });
  assert.deepEqual(linked.runs.get('a').rounds[0].read_pins, recovery.read_pins);
  assert.equal(linked.grants.codex.size, 0);
  assert.equal(reduceTraceGraphs(linked)[0].nodes.find(n => n.kind === 'local_gate').det_metrics.read_pins_count, 1);
  const other = build(original, { ...recovery, detail: 'POOL_UNAVAILABLE' });
  assert.deepEqual(other.runs.get('a').rounds[0].read_pins, recovery.read_pins);
  for (const field of ['pool_instance_id', 'thread_id', 'turn_id', 'candidate_oid', 'manifest_sha256']) {
    const bound = build(original, { ...recovery, [field]: 'bound' });
    assert.deepEqual(bound.runs.get('a').rounds[0].read_pins, []);
    assert.equal(bound.grants.codex.size, 0);
  }
  for (const invalid of [build(null), build([original, original]), build({ ...original, generation: 2 }),
    build({ ...original, slice_id: 'other' }), build({ ...original, run_id: 'other' }),
    build(original, { ...recovery, detail: null }), build(original, { ...recovery, state: 'UNKNOWN' }),
    build(original, { ...recovery, instance_id: 'other' }), build(original, recovery, { ...manual, generation: 1 })]) {
    assert.deepEqual(invalid.runs.get('a').rounds[0].read_pins, []);
  }
});

test('a settled blocked worker remains unresolved until successful rework', () => {
  const row = { state: 'finished', ok: false, worker_state: 'blocked', ended_at: ts(2),
    attempt_states: { base: 'started' }, turn: { ok: true, session_id: 'thread', turn_id: 'first' } };
  const build = rounds => graphs([instance(), run('a', { s: { rounds } })])[0];
  const first = build([row]);
  const id = 'local_gate:a:s:r1';
  assert.equal(first.nodes.find(n => n.id === id).status, 'blocked');
  assert.equal(first.nodes.find(n => n.kind === 'worker_infer').status, 'blocked');
  assert.deepEqual(first.alerts.active.map(a => [a.code, a.node_id]), [['UNRESOLVED_BLOCK', id]]);
  for (const next of [{ state: 'running' }, { state: 'finished', ok: false, turn: { exit_code: 130 } }]) {
    assert.equal(build([row, next]).alerts.active.length, 1);
  }
  const done = build([row, { state: 'finished', ok: true, fence_ok: true }]);
  assert.deepEqual(done.alerts.active, []);
  assert.deepEqual(done.alerts.closed.map(a => [a.code, a.node_id]), [['UNRESOLVED_BLOCK', id]]);
  const failed = build([{ ...row, worker_state: 'failed' }]);
  assert.deepEqual(failed.alerts.active.map(a => a.code), ['HARD_EXEC_FAIL']);
  assert.equal(build([{ ...row, state: 'running', ended_at: null }]).alerts.active.length, 0);
});

test('UNKNOWN is attached once to the bound round or to its wave before the first round', () => {
  const lease = { instance_id: 'i', run_id: 'a', slice_id: 's', lease_id: 'lost', generation: 1, state: 'UNKNOWN' };
  const alerts = (ticket, rounds, extra = {}) => graphs([instance(), run('a', { s: { lease: ticket, rounds } }, extra)])[0]
    .alerts.active.map(a => [a.code, a.node_id]);
  assert.deepEqual(alerts(lease, [], { publication_leases: [lease] }), [['LEASE_UNKNOWN', 'wave_dispatch:a']]);
  assert.deepEqual(alerts(lease, [{ lease_id: 'lost', generation: 1 }], { publication_leases: [lease] }),
    [['LEASE_UNKNOWN', 'local_gate:a:s:r1']]);
  assert.deepEqual(alerts({ ...lease, detail: 'DEPENDENCY_WAIT' }, []), []);
  assert.deepEqual(alerts({ ...lease, run_id: 'b' }, []), []);
  assert.deepEqual(alerts(lease, [], { pending_f3_landing: { anchor_lease: { ...lease, state: 'SUBMITTED' } } }), []);
  assert.deepEqual(alerts(lease, [], { pending_f3_landing: { anchor_lease: { ...lease, state: 'SUBMITTED', generation: 2 } } }),
    [['LEASE_UNKNOWN', 'wave_dispatch:a']]);
});

test('host denials aggregate distinct events across traces without granting transcript access', () => {
  for (const provider of ['agy', 'codex']) {
    const denied = (id, session, n, extra = {}, path = repo) => fact('ledger_hook', id, { event_id: id, provider,
      host_session_id: session, action: 'pre_tool_deny', anomaly_type: 'SUBAGENT_GUARD_DENY', ...extra }, n, path);
    const base = [instance(), denied('a', 'host', 1), denied('b', 'other', 2), denied('foreign', 'host', 3, {}, '/other')];
    const alerts = facts => graphs(facts).flatMap(g => g.alerts.active);
    assert.deepEqual(alerts(base), []);
    const two = [...base, denied('d', 'host', 4, { instance_id: 'i' }), denied('duplicate', 'host', 5, { event_id: 'd' })];
    assert.deepEqual(alerts(two), []);
    const all = [...two, denied('e', 'host', 6), denied('f', 'host', 7)];
    const linked = link(all);
    assert.equal(linked.events.find(e => e.event_id === 'a').session_ref, 'host');
    assert.equal(linked.grants.codex.size + linked.grants.agy.size, 0);
    assert.deepEqual(alerts(all).map(a => [a.code, a.node_id]), [['SECURITY_DENY', 'event:e']]);
  }
});

test('fence audit preserves its physical fact and shares the local gate alert lifecycle', () => {
  const audit = fact('ledger_occ_op', 'physical', { event_id: 'deny', component: 'worktree_occ',
    action: 'verify_failed', anomaly_type: 'GIT_FENCE_DENY', lease_id: 'l' });
  const failed = { round_id: 'r1', lease_id: 'l', generation: 1, fence_ok: false, ok: false };
  const build = rounds => replayOf([instance(), run('a', { s: { rounds } }), audit],
    { instances: 1, runs: 1, slice_rounds: rounds.length, ledger_events: 1, occ_ops: 1 });
  const first = build([failed]);
  assert.deepEqual(first.linked.events[0].bound_round, { run_id: 'a', slice_id: 's', round_id: 'r1' });
  assert.deepEqual(first.linked.runs.get('a').rounds[0].audit_event_ids, ['deny']);
  assert.deepEqual(first.snapshot.traces.flatMap(g => g.alerts.active.map(a => a.node_id)), ['local_gate:a:s:r1']);
  const pending = build([failed, { lease_id: 'new', generation: 2 }]);
  assert.equal(pending.snapshot.traces.flatMap(g => g.alerts.active).length, 1);
  const done = build([failed, { lease_id: 'new', generation: 2, ok: true, fence_ok: true }]);
  assert.deepEqual(done.snapshot.traces.flatMap(g => g.alerts.active), []);
  assert.deepEqual(done.snapshot.traces.flatMap(g => g.alerts.closed.map(a => a.node_id)), ['local_gate:a:s:r1']);
  assert.equal(done.snapshot.traces.flatMap(g => g.nodes.flatMap(n => n.fact_ids ?? [])).filter(id => id === 'physical').length, 1);
  assert.equal(auditReplay(done).dual_bill_ok, true);
  assert.equal(build([failed, { ...failed, round_id: 'r2' }]).linked.events[0].bound_round, undefined);
});

test('review branch spellings preserve lifecycle and reverse uniqueness after reset', () => {
  const policy_id = 'guard:rpc_roles.review.readonly';
  const current = instance('ui', { created_at: ts(10), reviews: [review(1, 11, 'current')] });
  for (const branch of ['ui', 'feat/ui', 'refs/heads/feat/ui']) {
    const event = turn('reviewed', { policy_id, branch, input_tokens: 8 }, 11);
    const linked = link([current, event]);
    assert.deepEqual(linked.orphan_facts, []);
    assert.equal(linked.instances.get('ui').reviews[0].event.event_id, 'reviewed');
    assert.equal(reduceTraceGraphs(linked)[0].bill.llm.input_tokens, 8);
    const early = link([current, turn('before-reset', { policy_id, branch }, 9)]);
    assert.equal(early.orphan_facts[0].reason_code, 'REVIEW_NOT_FOUND');
    const ambiguous = link([current, event, turn('another', { policy_id, branch: 'ui' }, 12)]);
    assert.deepEqual(ambiguous.orphan_facts.map(f => f.reason_code), ['AMBIGUOUS_REVIEW', 'AMBIGUOUS_REVIEW']);
  }
  assert.equal(link([current, turn('other', { policy_id, branch: 'refs/heads/ui' }, 11)])
    .orphan_facts[0].reason_code, 'REVIEW_NOT_FOUND');
});

test('shared coordinator grants only proven transcript steps for deduplicated target hooks', () => {
  const conv_id = 'shared';
  const header = fact('agy_header', 'header', { conv_id, kind: 'coordinator', single_repo: true });
  const pointer = fact('ledger_hook', 'pointer', { event_id: 'pointer', component: 'runtime_hook',
    provider: 'agy', action: 'post_tool_bbx', conv_id, workspace: '/other', step_index: 99 });
  const call = (step_index, extra) => fact('agy_step_meta', `call${step_index}`, { conv_id, step_index, ...extra });
  const branch = call(1, { tool_name: 'bbx_branch', instance_id: 'i', branch: 'i' });
  const exec = call(2, { tool_name: 'bbx_exec', preflight_event_id: 'original', session_id: 'session' });
  const base = [instance(), header, pointer, branch, exec,
    call(3, { tool_name: 'bbx_exec', preflight_event_id: 'missing' }),
    call(4, { tool_name: 'bbx_branch', instance_id: 'missing' }),
    call(5, { tool_name: 'bbx_exec', preflight_event_id: 'original', session_id: 'wrong' }),
    call(6, { tool_name: 'bbx_consult', preflight_event_id: 'original' })];
  const auth = more => link([...base, ...more]).grants.agy.get(conv_id);
  const original = turn('original', {});
  assert.equal(auth([original]).full, false);
  assert.deepEqual(auth([original]).allowedSteps, new Set([1, 2]));
  const repeated = call(7, { tool_name: 'bbx_exec', preflight_event_id: 'original', session_id: 'session' });
  assert.deepEqual(auth([original, repeated]).allowedSteps, new Set([1]));
  const alias = call(8, { tool_name: 'bbx_exec', preflight_event_id: 'alias', session_id: 'session' });
  assert.deepEqual(auth([turn('original', { preflight_event_id: 'alias' }), alias]).allowedSteps, new Set([1]));
  assert.deepEqual(auth([]).allowedSteps, new Set([1]));
  assert.deepEqual(auth([turn('original', {}, 1, '/other')]).allowedSteps, new Set([1]));
  assert.deepEqual(auth([original, turn('duplicate', { preflight_event_id: 'original' })]).allowedSteps, new Set([1]));
  const unrelated = fact('ledger_hook', 'different', { event_id: 'different', component: 'runtime_hook',
    provider: 'agy', action: 'post_tool_bbx', conv_id: 'different', workspace: '/other' });
  const isolated = link([header, unrelated, original, exec]);
  assert.ok(!isolated.grants.agy.get(conv_id)?.allowedSteps.has(2));
});

test('cleaned instance links the author only through consistent frozen contracts and branch evidence', () => {
  const plan = '/brain/author/implementation_plan.md';
  const receipt = { instance_id: 'i', target_ref: 'refs/heads/feat/i', verified_sha: 'sha' };
  const frozen = { contract_version: 1, branch_contract: { plan } };
  const base = [fact('occ_merge', 'merge', { ...receipt, history: { ...receipt, created_at: ts(5), merged_at: ts(30), reviews: [] } }),
    run('a', {}, frozen), fact('ledger_agy_step', 'step', { conv_id: 'author', event_id: 'step', step_index: 1, input_tokens: 7 }),
    fact('ledger_occ_op', 'stop', { event_id: 'stop', component: 'runtime_hook', action: 'stop_check', conv_id: 'author',
      plan, exit_code: 0 }, 2)];
  const opening = (extra = {}) => fact('agy_step_meta', 'open', { conv_id: 'successor', step_index: 2,
    tool_name: 'bbx_branch', instance_id: 'i', plan, contract_version: 1, ...extra }, 5);
  const linked = link([...base, opening()]);
  assert.equal(linked.instances.get('i').plan, plan);
  assert.equal(linked.instances.get('i').contract_version, 1);
  const result = reduceTraceGraphs(linked), tree = result.find(g => g.trace_id === 'tree:i');
  assert.deepEqual(tree.nodes.filter(n => n.non_billing_ref).map(n => n.session_id), ['author']);
  assert.equal(tree.bill.llm.input_tokens, null);
  assert.equal(result.find(g => g.trace_id === 'unbound_stream').bill.llm.input_tokens, 7);
  for (const more of [[], [opening({ plan: '/different' })], [opening({ contract_version: 2 })],
    [opening(), run('b', {}, { ...frozen, contract_version: 2 })],
    [opening(), run('b', {}, { ...frozen, branch_contract: { plan: '/other' } })]]) {
    assert.equal(link([...base, ...more]).steps[0].refs.length, 0);
  }
});

test('daily ingestion isolates providers, unassigned failures and incomplete writes', async t => {
  const { repo, journal, save, ts: now, event } = fixture(t);
  const cache = new ByteBudgetLru(1024 * 1024);
  const read = () => ingestLedger(Date.parse(now), 1, cache);
  const step = { event_id: 'step', ts: now, provider: 'agy', action: 'agy_response',
    idempotency_key: 'agy:main:7', local_only: { repo, conversation_id: 'main' },
    metrics: { created_at: ts(2), input_tokens: 6 } };
  const hook = { event_id: 'hook', ts: now, provider: 'codex', component: 'codex_hook',
    action: 'post_tool_bbx', local_only: { repo, conversation_id: 'foreign' } };
  const failed = { ...hook, event_id: 'denied', anomaly_type: 'HOOK_FAIL_CLOSED', local_only: { workspace: repo } };
  const busy = { ...event, event_id: 'busy', action: 'turn_failed', local_only: { repo, raw_diag: 'session_busy' },
    metrics: { ...event.metrics, turn_started: true, turn_id: 'foreign' } };
  save(journal, [step, hook, failed, busy].map(row => JSON.stringify(row)).join('\n'));
  appendFileSync(journal, '{bad}\n' + JSON.stringify({ ...event, metrics: { ...event.metrics, turn_id: 'ok' } }));
  const first = await read();
  assert.equal(first.corrupt.events, 1);
  assert.equal(first.rawCounts.ledger_lines, 5);
  assert.equal(first.unassigned[0].repo, null);
  assert.equal(first.unassigned[0].payload.anomaly_type, 'HOOK_FAIL_CLOSED');
  assert.equal(first.facts.find(f => f.kind === 'ledger_hook').payload.conv_id, undefined);
  appendFileSync(journal, '\n');
  const warm = await read();
  assert.deepEqual(warm, await ingestLedger(Date.parse(now), 1));
  assert.equal(warm.rawCounts.ledger_events, 4);
  assert.equal(first.facts.length, 3);
  assert.doesNotMatch(JSON.stringify(warm), /secret|raw_diag/);
  const linked = correlateFacts({ repo, facts: warm.facts });
  assert.deepEqual([...linked.grants.codex.get('thread').allowedTurnIds], ['ok']);
  assert.deepEqual(linked.steps.map(s => [s.conv_id, s.step_index, s.ts, s.trace_id]), [['main', 7, ts(2), 'unbound_stream']]);
  save(journal, step);
  assert.equal((await read()).rawCounts.ledger_events, 1);
  assert.deepEqual((await ingestOcc({ primary: repo, root: null })).facts, []);
});

test('OCC and ledger correlate archived worker attempts and paired deputy snapshots once', async t => {
  const { root, repo, save, branch, event, journal, ts: now } = fixture(t);
  const child = { ...branch, instance_id: 'child', target_ref: 'refs/heads/feat/ui--dep-d',
    gate_evidence: { instance_id: 'child', created_at: ts(0) } };
  const path = join(root, 'delegation_branches/d.json');
  save(path, child);
  mkdirSync(join(root, 'archive/delegation_branches'), { recursive: true });
  linkSync(path, join(root, 'archive/delegation_branches/d.json'));
  save(join(root, 'archive/delegations/d.json'), { delegation_id: 'd', generation: 2, state: 'ESCALATED',
    parent_instance_id: 'current', child_instance_id: 'child', parent_branch: 'feat/ui', child_branch: 'feat/ui--dep-d',
    created_ts: Date.parse(ts(1)) / 1000, updated_ts: Date.parse(ts(8)) / 1000 });
  save(join(root, 'archive/runs/a.json'), { run_id: 'a', instance_id: 'child', target_ref: child.target_ref,
    slices: { s: { rounds: [{ attempt_states: { base: 'started' }, context_attempt_states: { 'base:ctx1': 'unused' },
      turn: { session_id: 'thread', turn_id: 'worker', metrics: { started_attempt_ids: ['base'] } } }] } } });
  save(journal, { ...event, provider: 'codex', correlation_id: 'base', metrics: { session_id: 'thread',
    turn_id: 'worker', policy_id: 'guard:rpc_roles.worker.readonly', input_tokens: 12 } });
  const cache = new ByteBudgetLru(1024 * 1024);
  const read = () => ingestOcc({ primary: repo, root }, cache);
  const occ = await read();
  assert.deepEqual(occ, await read());
  assert.equal(occ.rawCounts.files, 5);
  assert.equal(occ.rawCounts.instances, 2);
  assert.equal(occ.rawCounts.started_attempts, 1);
  assert.equal(occ.rawCounts.slice_rounds, 1);
  const ledger = await ingestLedger(Date.parse(now), 1);
  const linked = correlateFacts({ repo, facts: [...occ.facts, ...ledger.facts] });
  assert.deepEqual(linked.orphan_facts, []);
  assert.equal(linked.delegations[0].ended_at, ts(8));
  assert.equal(linked.runs.get('a').trace_id, 'tree:current');
  assert.equal(linked.runs.get('a').rounds[0].subturns[0].event.input_tokens, 12);
  assert.deepEqual([...linked.grants.codex.get('thread').allowedTurnIds], ['worker']);
});

test('OCC prior turn dictionaries bind by attempt context and authorize only executed turns', async t => {
  const { root, repo, save, branch } = fixture(t);
  const path = join(root, 'archive/runs/prior.json');
  const round = {
    attempt_states: { base: 'started' },
    context_attempt_states: { 'base:ctx1': 'started', 'base:ctx2': 'started', 'base:ctx3': 'unused' },
    prior_turn_ids: { 'base:ctx1': 'second', 'base:ctx3': 'unused', base: 'first' },
    turn: { session_id: 'thread', turn_id: 'last' },
  };
  const write = prior_turn_ids => save(path, { run_id: 'prior', instance_id: branch.instance_id,
    target_ref: branch.target_ref, slices: { s: { rounds: [{ ...round, prior_turn_ids }] } } });
  write(round.prior_turn_ids);
  const cache = new ByteBudgetLru(1024 * 1024);
  const read = () => ingestOcc({ primary: repo, root }, cache);
  const occ = await read();
  assert.deepEqual(await read(), occ);
  assert.equal(occ.corrupt.runs, 0);
  assert.equal(occ.rawCounts.runs, 1);
  assert.equal(occ.rawCounts.slice_rounds, 1);
  assert.equal(occ.rawCounts.started_attempts, 3);
  const linked = correlateFacts({ repo, facts: occ.facts });
  const [worker] = linked.runs.get('prior').rounds;
  assert.deepEqual(worker.subturns.map(s => [s.context_index, s.turn_id]),
    [[0, 'first'], [1, 'second'], [2, 'last']]);
  assert.deepEqual(linked.grants.codex.get('thread').allowedTurnIds, new Set(['first', 'second', 'last']));
  for (const invalid of [{ base: 42 }, { '': 'first' }, 'first']) {
    write(invalid);
    const damaged = await read();
    assert.equal(damaged.corrupt.runs, 1);
    assert.equal(damaged.rawCounts.runs, 0);
    assert.equal(correlateFacts({ repo, facts: damaged.facts }).grants.codex.size, 0);
  }
});

test('sparse prior turn dictionaries preserve context indices across lease recovery', () => {
  const lease = { run_id: 'a', slice_id: 's', lease_id: 'l', generation: 1, state: 'UNKNOWN',
    thread_id: 'thread', turn_id: 'live', pool_instance_id: 'pool' };
  const linked = link([instance(), run('a', { s: { lease, rounds: [{ lease_id: 'l', generation: 1,
    prior_turn_ids: { 'base:ctx2': 'prior' } }] } })]);
  const [worker] = linked.runs.get('a').rounds;
  assert.deepEqual(worker.subturns.map(s => [s.context_index, s.turn_id]), [[2, 'prior'], [3, 'live']]);
  assert.deepEqual(linked.grants.codex.get('thread').allowedTurnIds, new Set(['prior', 'live']));
});

test('confirmed manual, async and context disconnects keep the UNKNOWN ticket and its final turn', () => {
  for (const mode of ['manual', 'async', 'context']) {
    const context = mode === 'context';
    const lease = { run_id: 'disconnect', instance_id: 'i', slice_id: 's', lease_id: 'ticket', generation: 2,
      state: 'UNKNOWN', pool_instance_id: 'pool', thread_id: 'thread', turn_id: 'last', attempt_id: 'base' };
    const ids = context ? ['base', 'base:ctx1'] : ['base'];
    const round = { lease_id: 'ticket', generation: 2, budget: { attempt_id: 'base' },
      context_rounds: context ? 1 : 0, attempt_states: { base: 'consumed' },
      ...(context ? { prior_turn_ids: { base: 'first' },
        context_attempt_states: { 'base:ctx1': 'started', 'base:ctx2': 'unused' } } : {}),
      turn: { reason: 'pool_unavailable', start_unknown: false,
        ...(mode === 'async' ? { metrics: { started_attempt_ids: ids } } : { started_attempt_ids: ids }) } };
    const bind = (ticket, row) => link([instance(), run('disconnect', { s: {
      generation: 2, lease: ticket, rounds: [row] } }, { mode })]);
    const linked = bind(lease, round), [worker] = linked.runs.get('disconnect').rounds;
    assert.equal(worker.unknown, true);
    assert.equal(worker.infer, true);
    assert.deepEqual(worker.subturns.map(s => [s.context_index, s.session_id, s.turn_id]), context ?
      [[0, 'thread', 'first'], [1, 'thread', 'last']] : [[0, 'thread', 'last']]);
    assert.deepEqual(linked.grants.codex.get('thread').allowedTurnIds, new Set(context ? ['first', 'last'] : ['last']));
    assert.equal(worker.lease.state, 'UNKNOWN');
    for (const patch of [{ generation: 3 }, { lease_id: 'other' }, { run_id: 'other' },
      { slice_id: 'other' }, { instance_id: 'other' }, { attempt_id: 'other' }, { pool_instance_id: null }]) {
      assert.equal(bind({ ...lease, ...patch }, round).grants.codex.get('thread')?.allowedTurnIds.has('last') ?? false, false);
    }
    for (const patch of [{ reason: 'session_busy' }, { reason: 'POOL_BINDING_MISMATCH' },
      { turn_started: false }, { start_unknown: true }, { pool_instance_id: 'other' },
      { session_id: 'other' }, { turn_id: 'other' }]) {
      const denied = bind(lease, { ...round, turn: { ...round.turn, ...patch } });
      assert.equal(denied.grants.codex.get('thread')?.allowedTurnIds.has('last') ?? false, false);
      assert.equal(denied.grants.codex.has('other'), false);
    }
    if (context) {
      const repeated = bind({ ...lease, turn_id: 'first' }, round);
      assert.equal(repeated.runs.get('disconnect').rounds[0].subturns[1].turn_id, undefined);
      assert.deepEqual(repeated.grants.codex.get('thread').allowedTurnIds, new Set(['first']));
    } else {
      const unstarted = bind(lease, { ...round, attempt_states: { base: 'authorized' },
        turn: { reason: 'pool_unavailable', started_attempt_ids: [], session_id: 'thread', turn_id: 'last' } });
      assert.equal(unstarted.grants.codex.size, 0);
      assert.equal(unstarted.runs.get('disconnect').rounds[0].infer, false);
    }
  }
});

test('branch hook and session pointer do not split a single tree billing interval', () => {
  const meta = (step_index, tool_name, n, extra = {}) => fact('agy_step_meta', `meta${step_index}`,
    { conv_id: 'c', step_index, created_at: ts(n), tool_name, ...extra }, n);
  const hook = (id, n, extra = {}) => fact('ledger_hook', id, { event_id: id, component: 'runtime_hook',
    provider: 'agy', action: 'post_tool_bbx', conv_id: 'c', workspace: repo, exit_code: 0, ...extra }, n);
  const meter = fact('ledger_agy_step', 'meter', { event_id: 'meter', conv_id: 'c', step_index: 2,
    step_ts: ts(5), metrics: { input_tokens: 17, cached_input_tokens: 3, output_tokens: 4 } }, 8);
  const model = fact('agy_step_meta', 'model', { conv_id: 'c', step_index: 2, created_at: ts(5),
    model: 'planner-model', input_tokens: 999, cached_input_tokens: 900 }, 5);
  const facts = [instance(), meta(1, 'bbx_branch', 1, { instance_id: 'i', branch: 'i',
    target_ref: 'refs/heads/feat/i' }), hook('post', 2), hook('pointer', 3, { session_pointer: true }),
    meter, model, meta(3, 'bbx_submit', 7, { instance_id: 'i' })];
  const [step] = link(facts).steps;
  assert.equal(step.trace_id, 'tree:i');
  assert.equal(step.model, 'planner-model');
  assert.deepEqual(step.metrics, { input_tokens: 17, cached_input_tokens: 3, output_tokens: 4, model: 'planner-model' });
  assert.equal(step.input_tokens, 17);
  assert.equal(link([...facts, hook('ambiguous', 4)]).steps[0].trace_id, 'unbound_stream');
  const duplicate = fact('agy_step_meta', 'duplicate', { conv_id: 'c', step_index: 2,
    created_at: ts(5), model: 'other-model' }, 5);
  assert.equal(link([...facts, duplicate]).steps[0].metrics.model, undefined);
  const foreign = fact('agy_step_meta', 'foreign', duplicate.payload, 5, '/other');
  assert.equal(link([...facts, foreign]).steps[0].metrics.model, 'planner-model');
});

test('shared AGY wait summaries require a unique original OCC event in the target repository', () => {
  const original = (id, path = repo, extra = {}) => fact('ledger_occ_op', id, {
    event_id: 'wait-event', component: 'worktree_occ', action: 'wait', ...extra }, 2, path);
  const call = (index, tool = 'bbx_wait') => fact('agy_step_meta', `call${index}`, {
    conv_id: 'shared', step_index: index, tool_name: tool, created_at: ts(1), preflight_event_id: 'wait-event' });
  const pointer = (id, path) => fact('ledger_hook', id, { event_id: id, component: 'runtime_hook',
    action: 'post_tool_bbx', provider: 'agy', conv_id: 'shared', workspace: path,
    session_pointer: true, target_known: true, exit_code: 0 }, 3, path);
  const shared = [fact('agy_header', 'header', { conv_id: 'shared', kind: 'coordinator', single_repo: false }),
    pointer('local-pointer', repo), pointer('foreign-pointer', '/other')];
  const grant = (...facts) => link([...shared, ...facts]).grants.agy.get('shared');
  assert.equal(grant(call(1), original('event')).full, false);
  assert.deepEqual(grant(call(1), original('event')).allowedSteps, new Set([1]));
  assert.deepEqual(grant(call(1), call(2, 'bbx_exec'), original('event')).allowedSteps, new Set([1]));
  for (const candidates of [[call(1)], [call(1), original('foreign', '/other')],
    [call(1), original('event'), original('duplicate')], [call(1), original('event'), original('foreign', '/other')],
    [call(1), original('event', repo, { component: 'runtime_hook' })],
    [call(1), original('event', repo, { action: 'submit' })], [call(1, 'bbx_exec'), original('event')],
    [call(1), call(2), original('event')]]) {
    assert.deepEqual(grant(...candidates).allowedSteps, new Set());
  }
});

import { handoffRound as stagedHandoff } from '../projection.mjs';
import { joinVerification as stagedVerification, reduceTraceGraphs as materializeEvidence } from '../reducer.mjs';

test('handoff uses the staged reverify identity and retains an unattributable failure at publication level', () => {
  const rounds = ['r1', 'r2'].map(round_id => ({ round_id, pinned_oid: 'pin', ok: true, ended_at: ts(2) }));
  const item = { rounds, staged_round_id: 'r2', staged_oid: 'pin' };
  const pub = { mode: 'handoff', conflicted_slices: ['s'], conflict_diagnostics: {
    s: { ok: false, phase: 'land', code: 'API_PIN_DRIFT', error: 'pin changed' } } };
  assert.equal(stagedHandoff(pub, 's', rounds), undefined);
  assert.equal(stagedHandoff(pub, 's', item), rounds[1]);
  assert.deepEqual(stagedVerification({ publications: [pub] }, 's', rounds[1], item),
    { ok: false, reason: 'API_PIN_DRIFT' });
  assert.equal(stagedVerification({ publications: [pub] }, 's', rounds[0], item), null);
  const repo = '/repo';
  const facts = [
    { kind: 'occ_instance', source: 'occ', fact_id: 'instance', repo, payload: {
      instance_id: 'i', target_ref: 'refs/heads/feat/ui', created_at: ts(0), reviews: [] } },
    { kind: 'occ_run', source: 'occ', fact_id: 'run', repo, payload: {
      instance_id: 'i', run_id: 'run', created_at: ts(1), slices: { s: { rounds } }, publications: [pub] } },
  ];
  for (const diagnostic of [pub.conflict_diagnostics.s, { ok: false, code: 'BATCH_CONFLICT', phase: 'land' },
    { verify: { ok: false, reason: 'FAILED', exec_ms: 17 } }]) {
    const input = structuredClone(facts);
    input[1].payload.publications[0].conflict_diagnostics.s = diagnostic;
    const graph = materializeEvidence(correlateFacts({ repo, facts: input })).find(g => g.nodes.some(n => n.run_id === 'run'));
    const join = graph.nodes.find(n => n.kind === 'join_gate');
    assert.equal(join.status, 'failed');
    assert.equal(join.det_metrics.exec_ms, diagnostic.verify?.exec_ms ?? null);
    assert.ok(graph.edges.some(e => e.from === 'wave_dispatch:run' && e.to === join.id));
    assert.ok(graph.alerts.active.some(a => a.code === 'HARD_EXEC_FAIL' && a.node_id === join.id));
  }
});

test('wait tickets corroborate extra receipt fields and mixed AGY steps break adjacency', () => {
  const repo = '/repo', facts = [];
  function add(kind, payload, at, target = repo) {
    facts.push({ kind, payload, repo: target, source: 'fixture', fact_id: `f${facts.length}`, ts: ts(at) });
  }
  add('occ_instance', { instance_id: 'i', created_at: ts(0), target_ref: 'refs/heads/feat/ui', reviews: [] }, 0);
  const ticket = { run_id: 'run', instance_id: 'i', slice_id: 's', lease_id: 'lease', generation: 1 };
  add('occ_run', { instance_id: 'i', run_id: 'run', created_at: ts(1), slices: { s: {
    generation: 1, lease: { ...ticket, state: 'ABORTED' }, rounds: [] } } }, 1);
  add('agy_header', { conv_id: 'c', kind: 'coordinator', single_repo: false, boundary_steps: [3] }, 0);
  for (const index of [2, 4]) {
    const event_id = `wait${index}`;
    add('ledger_occ_op', { component: 'worktree_occ', action: 'wait', event_id, lease_id: 'lease' }, index);
    add('agy_step_meta', { conv_id: 'c', step_index: index, created_at: ts(index), tool_name: 'bbx_wait',
      preflight_event_id: event_id, ...ticket }, index);
  }
  for (const index of [2, 3, 4]) add('ledger_agy_step', { provider: 'agy', conv_id: 'c', step_index: index,
    step_ts: ts(index), event_id: `step${index}`, action: 'agy_response', metrics: { input_tokens: 5, output_tokens: 1 } }, index);
  const linked = correlateFacts({ repo, facts });
  assert.deepEqual(linked.grants.agy.get('c'), { full: false, allowedSteps: new Set([2, 4]) });
  const mixed = linked.steps.find(s => s.step_index === 3);
  assert.equal(mixed.trace_id, 'unbound_stream');
  assert.deepEqual(mixed.refs, []);
  const graphs = materializeEvidence(linked);
  assert.equal(graphs.reduce((sum, g) => sum + (g.bill.llm.input_tokens ?? 0), 0), 15);
  assert.equal(graphs.flatMap(g => g.nodes).find(n => n.id === 'plan:c:3').detail_key, null);
  const synthetic = structuredClone(facts).filter(f => f.kind !== 'agy_header');
  synthetic.push({ kind: 'agy_step_meta', source: 'fixture', fact_id: 'boundary', repo,
    payload: { conv_id: 'c', step_index: 3, created_at: ts(3), boundary: true } });
  assert.equal(correlateFacts({ repo, facts: synthetic }).steps.find(s => s.step_index === 3).trace_id, 'unbound_stream');
});

test('UNKNOWN to ABORTED stops both nodes without losing prior context usage or granting the stopped turn', () => {
  const repo = '/repo';
  const facts = [
    { kind: 'occ_instance', source: 'occ', fact_id: 'instance', repo, payload: {
      instance_id: 'i', target_ref: 'refs/heads/feat/ui', created_at: ts(0), reviews: [] } },
    { kind: 'occ_run', source: 'occ', fact_id: 'run', repo, payload: {
      instance_id: 'i', run_id: 'run', created_at: ts(1), slices: { s: { rounds: [
        { round_id: 'r1', lease_id: 'ticket', generation: 1, started_at: ts(1) }] } } } },
  ];
  const linked = correlateFacts({ repo, facts });
  const part = linked.runs.get('run').rounds[0];
  const ticket = { lease_id: 'ticket', generation: 1, run_id: 'run', slice_id: 's', instance_id: 'i',
    thread_id: 'thread', turn_id: 'stopped', pool_instance_id: 'pool' };
  Object.assign(part, { infer: true, startedIds: ['attempt'], tier_retries: 0,
    subturns: [{ context_index: 0, session_id: 'thread', turn_id: 'prior', metrics: {
      input_tokens: 7, output_tokens: 2, reasoning_tokens: 1 } }] });
  for (const [state, status] of [['UNKNOWN', 'unknown'], ['ABORTED', 'cancelled']]) {
    part.lease = { ...ticket, state };
    part.unknown = state === 'UNKNOWN';
    part.row = { ...part.row, ended_at: part.unknown ? null : ts(3) };
    const graphs = materializeEvidence(linked);
    const nodes = graphs.flatMap(g => g.nodes).filter(n => n.run_id === 'run');
    assert.equal(nodes.find(n => n.kind === 'worker_infer').status, status);
    assert.equal(nodes.find(n => n.kind === 'local_gate').status, status);
    assert.equal(nodes.find(n => n.kind === 'worker_infer').llm_metrics.input_tokens, 7);
    assert.equal(linked.grants.codex.get('thread')?.allowedTurnIds.has('stopped') ?? false, false);
  }
});

test('ordinary and delegated settlements preserve the child merge gate on the artifact path', () => {
  const repo = '/repo';
  for (const delegated of [false, true]) {
    const facts = ['root', 'middle', 'leaf'].map(instance_id => ({ kind: 'occ_instance', source: 'occ',
      repo, fact_id: `instance-${instance_id}`, payload: { instance_id, target_ref: `refs/heads/feat/${instance_id}`,
        created_at: ts(0), reviews: instance_id === 'root' ? [review(1, 10, 'top')] : [] } }));
    facts.push({ kind: 'occ_run', source: 'occ', fact_id: 'leaf-run', repo, payload: {
      instance_id: 'leaf', run_id: 'run', created_at: ts(1), slices: { s: { rounds: [
        { round_id: 'r1', pinned_oid: 'pin', ok: true, ended_at: ts(2) }] } },
      landed: { landed_oid: 'published', slice_heads: { s: 'published' } } } });
    const linked = correlateFacts({ repo, facts });
    const root = linked.instances.get('root'), middle = linked.instances.get('middle'), leaf = linked.instances.get('leaf');
    for (const [row, parent, oid, at] of [[middle, root, 'top', 7], [leaf, middle, 'mid', 5]]) {
      row.trace_id = root.trace_id;
      row.parent_instance_id = parent.instance_id;
      row.merged_at = ts(at);
      row.merge = { instance_id: row.instance_id, target_ref: row.target_ref, main_after: oid,
        fact_id: `merge-${row.instance_id}`, verified_sha: 'published', timing: { child_gate_ms: 11 } };
      row.merge_fact_id = row.merge.fact_id;
    }
    linked.runs.get('run').trace_id = root.trace_id;
    if (delegated) linked.delegations.push({ delegation_id: 'd', parent: middle, child: leaf, fact_id: 'delegation',
      generation: 1, state: 'MERGED', merged_oid: 'mid', ended_at: ts(5), frozen_draft_sha: 'published' });
    const graph = materializeEvidence(linked).find(g => g.nodes.some(n => n.id === 'join_gate:run:pub1'));
    const find = (kind, instance) => graph.nodes.find(n => n.kind === kind && n.instance_id === instance).id;
    const path = ['join_gate:run:pub1', find('merge_commit', 'leaf'),
      ...(delegated ? ['join_gate:delegation:d'] : []), find('merge_commit', 'middle'), find('review_preflight', 'root')];
    for (let i = 1; i < path.length; i++) assert.ok(graph.edges.some(e =>
      e.kind === 'reduce_join' && e.from === path[i - 1] && e.to === path[i]), `${path[i - 1]} -> ${path[i]}`);
    assert.equal(graph.bill.det.child_gate_ms, 22);
  }
});

test('authorized root reasoning fills a missing ledger measurement exactly once', () => {
  const repo = '/repo';
  const facts = [
    { kind: 'ledger_turn', source: 'ledger', fact_id: 'exec', repo, ts: ts(2), payload: {
      event_id: 'exec', provider: 'codex', action: 'turn_complete', policy_id: 'guard:rpc_roles.exec',
      session_id: 'thread', turn_id: 't', turn_started: true, exit_code: 0, metrics: { input_tokens: 13, output_tokens: 7 } } },
    { kind: 'codex_session_meta', source: 'rollout', fact_id: 'session', payload: { session_id: 'thread', cwd: repo } },
    { kind: 'codex_turn_span', source: 'rollout', fact_id: 'span', payload: {
      session_id: 'thread', turn_id: 't', started_at: ts(1), ended_at: ts(2), reasoning_tokens: 3, child_turns: [] } },
  ];
  for (const [value, expected] of [[undefined, 3], [0, 0], [2, 2]]) {
    const input = structuredClone(facts);
    if (value != null) input[0].payload.metrics.reasoning_tokens = value;
    const graph = materializeEvidence(correlateFacts({ repo, facts: input })).find(g => g.nodes.some(n => n.kind === 'exec_infer'));
    assert.equal(graph.bill.llm.reasoning_tokens, expected);
    assert.equal(graph.nodes.find(n => n.kind === 'exec_infer').llm_metrics.completeness, 'complete');
  }
  const missing = materializeEvidence(correlateFacts({ repo, facts: facts.slice(0, 1) }));
  assert.equal(missing.flatMap(g => g.nodes).find(n => n.kind === 'exec_infer').llm_metrics.completeness, 'partial');
});

test('only authenticated merge history contributes reviews and damaged lease indexes grant no turns', async t => {
  const { root, repo, save } = fixture(t);
  const receipt = { instance_id: 'past', target_ref: 'refs/heads/feat/past', verified_sha: 'sha' };
  const history = { ...receipt, created_at: ts(0), merged_at: ts(12), reviews: [review(1, 5, 'sha')] };
  save(join(root, 'merges/past.json'), receipt);
  save(join(root, 'merges/past.history'), history);
  save(join(root, 'runs/broken.json'), '{');
  save(join(root, 'leases/broken+s.json'), { lease_id: 'l', generation: 1, branch: 'feat/ui', run_id: 'broken',
    slice_id: 's', state: 'UNKNOWN', thread_id: 'thread', turn_id: 'unverified' });
  const cache = new ByteBudgetLru(1024 * 1024);
  const read = () => ingestOcc({ primary: repo, root }, cache);
  const valid = await read();
  assert.equal(valid.rawCounts.history_reviews, 1);
  assert.equal(valid.corrupt.runs, 1);
  assert.equal(valid.leases[0].state, 'UNKNOWN');
  const linked = correlateFacts({ repo, facts: valid.facts });
  assert.equal(linked.instances.get('past').reviews[0].review_llm_ms, null);
  assert.equal(linked.grants.codex.size, 0);
  for (const field of ['instance_id', 'target_ref', 'verified_sha']) {
    save(join(root, 'merges/past.history'), { ...history, [field]: 'unrelated' });
    const invalid = await read();
    assert.equal(invalid.corrupt.merges, 1);
    assert.equal(invalid.rawCounts.history_reviews, 0);
    assert.deepEqual(correlateFacts({ repo, facts: invalid.facts }).instances.get('past').reviews, []);
  }
});

test('recast, rebase and re-stage after partial handoff keep old conflict on retired round', () => {
  const base = '0'.repeat(40), landed1 = '1'.repeat(40), pin1 = 'a'.repeat(40), pin2 = 'b'.repeat(40);
  const writerPin = 'c'.repeat(40);
  const r1 = { round_id: 'r1', generation: 1, base_sha: base, expected_head_sha: base,
    pinned_oid: pin1, head_sha: pin1, ok: true, fence_ok: true, state: 'finished', ended_at: ts(2) };
  const r2 = { round_id: 'r2', generation: 3, base_sha: landed1, expected_head_sha: landed1,
    pinned_oid: pin2, head_sha: pin2, ok: true, fence_ok: true, state: 'finished', ended_at: ts(6) };
  const partial_landed = {
    mode: 'handoff', current_tip: base, landed_oid: landed1, partial: true, advanced: true,
    slice_heads: { writer: landed1 }, conflicted_slices: ['reader'],
    commit_map: [{ slice_id: 'writer', source_oid: writerPin, landed_oid: landed1 }],
    staged_checks: [['refs/bbx/staged/batch/writer', writerPin]],
    conflict_diagnostics: { reader: { ok: false, phase: 'land', code: 'API_PIN_DRIFT', error: 'src/writer.txt' } },
  };
  const readerItem = {
    generation: 3, base_sha: landed1, head_sha: pin2, staged_oid: pin2, staged_round_id: 'r2',
    rounds: [r1, r2],
    recasts: [{ previous_head_sha: pin1, old_staged_oid: pin1, old_staged_round_id: 'r1', reason: 'recast' }],
    rebases: [{ old_base_sha: base, old_head_sha: base, target_tip: landed1, old_staged_oid: null, generation: 3 }],
  };
  const writerItem = { rounds: [{ round_id: 'r1', generation: 1, base_sha: base, pinned_oid: writerPin, ok: true, fence_ok: true }] };
  const rawRun = { run_id: 'batch', instance_id: 'i', base_sha: base, slices: { writer: writerItem, reader: readerItem }, partial_landed };
  assert.equal(stagedHandoff(partial_landed, 'reader', readerItem), r1);
  assert.deepEqual(stagedVerification(rawRun, 'reader', r1, readerItem),
    { ok: false, reason: 'API_PIN_DRIFT' });
  assert.equal(stagedVerification(rawRun, 'reader', r2, readerItem), null);
  const replay = replayOf([instance(), fact('occ_run', 'batch', rawRun)], { instances: 1, runs: 1, slice_rounds: 3, started_attempts: 0 });
  const [g] = replay.snapshot.traces;
  const failedJoin = g.nodes.find(n => n.kind === 'join_gate' && n.status === 'failed');
  assert.ok(g.edges.some(e => e.kind === 'candidate' && e.from === 'local_gate:batch:reader:r1' &&
    e.to === failedJoin.id && e.artifact_id === pin1));
  assert.ok(!g.edges.some(e => e.from === 'local_gate:batch:reader:r2' && e.to === failedJoin.id));
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  // Tampering the candidate edge onto post-publication r2 must be caught independently by CLI audit.
  const tampered = structuredClone(g);
  for (const edge of tampered.edges) {
    if (edge.to === failedJoin.id && edge.from === 'local_gate:batch:reader:r1') {
      edge.from = 'local_gate:batch:reader:r2';
      edge.artifact_id = pin2;
    }
  }
  assert.throws(() => auditReplay({ ...replay, snapshot: { ...replay.snapshot, traces: [tampered] } }),
    /JOIN_CANDIDATE_MISMATCH/);
});

test('confirmed-stopped synchronous worker remains cancelled across start, interrupt, abort and recast', () => {
  const ticket = { instance_id: 'i', run_id: 'sync', slice_id: 's', lease_id: 'lease1', generation: 1,
    pool_instance_id: 'pool', thread_id: 'thread', turn_id: 'unconfirmed-ctx1', attempt_id: 'base' };
  const meteredCtx0 = turn('ctx0-event', { policy_id: 'guard:rpc_roles.worker.readonly',
    correlation_id: 'base', session_id: 'thread', turn_id: 'ctx0', input_tokens: 19, output_tokens: 5,
    reasoning_tokens: 3, duration_ms: 80 }, 2);
  const startedRow = { round_id: 'r1', lease_id: 'lease1', generation: 1, state: 'started',
    started_at: ts(1), owner_pid: 4242, budget: { attempt_id: 'base' }, context_rounds: 1,
    attempt_states: { base: 'started' }, context_attempt_states: { 'base:ctx1': 'authorized' },
    prior_turn_ids: { base: 'ctx0' } };
  const inspectStage = (item, expectedStatus, expectedAlerts, canReadUnconfirmed) => {
    const replay = replayOf([instance(), run('sync', { s: item }), meteredCtx0],
      { instances: 1, runs: 1, slice_rounds: item.rounds.length, started_attempts: 1, ledger_events: 1, ledger_turns: 1 });
    const [g] = replay.snapshot.traces;
    const worker = g.nodes.find(n => n.id === 'worker_infer:sync:s:r1');
    const gate = g.nodes.find(n => n.id === 'local_gate:sync:s:r1');
    assert.equal(worker.status, expectedStatus);
    assert.equal(gate.status, expectedStatus === 'in_flight' ? 'pending' : expectedStatus);
    assert.equal(g.bill.llm.input_tokens, 19);
    assert.deepEqual(g.alerts.active.map(a => a.code), expectedAlerts);
    assert.equal(replay.linked.grants.codex.get('thread').allowedTurnIds.has('ctx0'), true);
    assert.equal(replay.linked.grants.codex.get('thread').allowedTurnIds.has('unconfirmed-ctx1'), canReadUnconfirmed);
    assert.equal(auditReplay(replay).dual_bill_ok, true);
  };
  // 1. Active confirmed start -> in_flight
  inspectStage({ generation: 1, lease: { ...ticket, state: 'ACTIVE' }, rounds: [startedRow] }, 'in_flight', [], true);
  // 2. Interrupted before pool stop proof -> unknown
  const interruptedRow = { ...startedRow };
  delete interruptedRow.owner_pid;
  inspectStage({ generation: 1, lease: { ...ticket, state: 'UNKNOWN' }, rounds: [interruptedRow] },
    'unknown', ['LEASE_UNKNOWN'], true);
  // 3. Confirmed stopped via _finish_abort -> cancelled, historical ctx0 charge kept, unconfirmed ctx1 revoked
  const abortedRow = { ...interruptedRow, ended_at: ts(4) };
  inspectStage({ generation: 1, lease: { ...ticket, state: 'ABORTED' }, rounds: [abortedRow] },
    'cancelled', [], false);
  // 4. Recast advances generation and marks SLICE_RECAST -> stays cancelled (never flips back to in_flight)
  const recastRow = { ...abortedRow, state: 'finished', ok: false, reason: 'SLICE_RECAST' };
  inspectStage({ generation: 2, recast_after_round_id: 'r1',
    recasts: [{ reason: 'clean reset', previous_head_sha: '0'.repeat(40), previous_head_source: 'ledger' }],
    rounds: [recastRow, { round_id: 'r2', generation: 2, dispatch_kind: 'edits', ok: true, state: 'finished' }] },
  'cancelled', [], false);
});

test('pre-start vs post-start budget_rejected worker turns separate start proof, billing and body authorization', async t => {
  const { repo, root, journal, save, branch, ts: now } = fixture(t);
  save(join(root, 'instances/ui.json'), branch);
  save(join(root, 'runs/budget.json'), {
    run_id: 'budget', instance_id: branch.instance_id, target_ref: branch.target_ref,
    slices: {
      pre: { rounds: [{ round_id: 'r1', state: 'failed', ok: false, reason: 'budget_rejected',
        budget: { attempt_id: 'pre-att' }, attempt_states: { 'pre-att': 'unused' },
        turn: { ok: false, reason: 'budget_rejected', started_attempt_ids: [],
          session_id: 'unauth-pre', turn_id: 'unauth-turn-pre', metrics: { started_attempt_ids: [] } } }] },
      post: { rounds: [{ round_id: 'r1', state: 'failed', ok: false, reason: 'budget_rejected',
        budget: { attempt_id: 'post-att' }, attempt_states: { 'post-att': 'started' },
        turn: { ok: false, reason: 'budget_rejected', started_attempt_ids: ['post-att'],
          session_id: 'unauth-post', turn_id: 'unauth-turn-post',
          metrics: { started_attempt_ids: ['post-att'], input_tokens: 48, cached_input_tokens: 12,
            output_tokens: 9, reasoning_tokens: 4, duration_ms: 150 } } }] },
    },
  });
  save(journal, [
    { event_id: 'evt-pre', ts: now, component: 'codex_runner', provider: 'codex',
      correlation_id: 'pre-att', action: 'budget_rejected', exit_code: 1,
      is_anomaly: true, anomaly_type: 'BUDGET_REJECTED',
      local_only: { repo, workspace: repo, raw_diag: 'effort exceeds ceiling' },
      metrics: { policy_id: 'guard:rpc_roles.worker.readonly', started_attempt_ids: [],
        session_id: 'unauth-pre', turn_id: 'unauth-turn-pre' } },
    { event_id: 'evt-post', ts: now, component: 'codex_runner', provider: 'codex',
      correlation_id: 'post-att', action: 'budget_rejected', exit_code: 1,
      is_anomaly: true, anomaly_type: 'BUDGET_REJECTED', duration_ms: 150,
      local_only: { repo, workspace: repo, raw_diag: 'thread model drifted after start' },
      metrics: { policy_id: 'guard:rpc_roles.worker.readonly', started_attempt_ids: ['post-att'],
        session_id: 'unauth-post', turn_id: 'unauth-turn-post',
        input_tokens: 48, cached_input_tokens: 12, output_tokens: 9, reasoning_tokens: 4 } },
    { event_id: 'evt-cli-reject', ts: now, component: 'bbx_cli',
      action: 'budget_rejected', exit_code: 2, is_anomaly: true, anomaly_type: 'BUDGET_REJECTED',
      local_only: { repo, raw_diag: 'MAX_ATTEMPTS_EXCEEDED' }, metrics: {} },
  ].map(r => JSON.stringify(r)).join('\n'));
  const occ = await ingestOcc({ primary: repo, root });
  const ledger = await ingestLedger(Date.parse(now), 1);
  assert.equal(ledger.corrupt.events, 0);
  assert.equal(ledger.rawCounts.ledger_turns, 2);
  assert.equal(ledger.rawCounts.occ_ops, 1);
  const makeReplay = facts => {
    const linked = correlateFacts({ repo, facts });
    const counts = { ...occ.rawCounts, ledger_events: facts.filter(f => f.kind.startsWith('ledger_')).length,
      ledger_turns: facts.filter(f => f.kind === 'ledger_turn').length, agy_steps: 0, hooks: 0,
      occ_ops: facts.filter(f => f.kind === 'ledger_occ_op').length };
    return { facts, linked, snapshot: { traces: reduceTraceGraphs(linked), raw_counts: counts,
      accounted_counts: counts, orphan_facts: linked.orphan_facts } };
  };
  const replay = makeReplay([...occ.facts, ...ledger.facts]);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  assert.ok(replay.snapshot.traces.flatMap(g => g.nodes).some(n => n.id === 'event:evt-cli-reject' && n.exec_kind === 'det'));
  // Pre-start rejection has no worker_infer air node and no body grant; post-start bills 48/9/4 without body grant
  const tree = replay.snapshot.traces.find(g => g.trace_id === `tree:${branch.instance_id}`);
  assert.equal(tree.nodes.some(n => n.id === 'worker_infer:budget:pre:r1'), false);
  const postInfer = tree.nodes.find(n => n.id === 'worker_infer:budget:post:r1');
  assert.ok(postInfer);
  assert.equal(postInfer.llm_metrics.input_tokens, 48);
  assert.equal(postInfer.llm_metrics.output_tokens, 9);
  assert.equal(postInfer.llm_metrics.reasoning_tokens, 4);
  assert.equal(tree.bill.llm.input_tokens, 48);
  assert.equal(replay.linked.grants.codex.size, 0);
  // Independent CLI audit catches missing post-start budget_rejected charge
  const dropped = structuredClone(replay.snapshot);
  const tamperedTree = dropped.traces.find(g => g.trace_id === `tree:${branch.instance_id}`);
  tamperedTree.nodes = tamperedTree.nodes.filter(n => n.id !== 'worker_infer:budget:post:r1');
  tamperedTree.edges = tamperedTree.edges.filter(e => e.from !== 'worker_infer:budget:post:r1' && e.to !== 'worker_infer:budget:post:r1');
  tamperedTree.bill.llm.input_tokens = null;
  tamperedTree.bill.llm.cached_input_tokens = null;
  tamperedTree.bill.llm.output_tokens = null;
  tamperedTree.bill.llm.reasoning_tokens = null;
  assert.throws(() => auditReplay({ ...replay, snapshot: dropped }), /MISSING_METERED_TURN/);
  // OCC-only post-start budget_rejected (without ledger event) also bills round.turn.metrics
  const occOnlyReplay = makeReplay(occ.facts);
  assert.equal(auditReplay(occOnlyReplay).dual_bill_ok, true);
  assert.equal(occOnlyReplay.snapshot.traces[0].bill.llm.input_tokens, 48);
  assert.equal(occOnlyReplay.linked.grants.codex.size, 0);

  // Historical (>14d ledger expired) successful OCC worker round + retained native rollout reasoning_tokens passes auditReplay
  const histOccFacts = [
    instance('hist-inst'),
    fact('occ_run', 'hist-run', {
      run_id: 'hist-run', instance_id: 'hist-inst',
      slices: {
        s: {
          rounds: [{
            round_id: 'r1', state: 'finished', ok: true, fence_ok: true,
            attempt_states: { h1: 'started' },
            turn: { ok: true, exit_code: 0, session_id: 'hist-sess', turn_id: 'hist-turn',
              metrics: { started_attempt_ids: ['h1'], input_tokens: 60, cached_input_tokens: 20, output_tokens: 15 } },
            verify: { ok: true, exec_ms: 10 },
          }],
        },
      },
    }),
  ];
  const histRollouts = [
    fact('codex_session_meta', 'hist-sess', { session_id: 'hist-sess', cwd: '/repo', parent_thread_id: null }),
    fact('codex_turn_span', 'hist-sess:hist-turn', {
      session_id: 'hist-sess', turn_id: 'hist-turn', ambiguous: false, reasoning_tokens: 11, child_turns: [],
    }),
  ];
  const histLinked = correlateFacts({ repo: '/repo', facts: [...histOccFacts, ...histRollouts] });
  const histTraces = reduceTraceGraphs(histLinked);
  const histReplay = {
    facts: histOccFacts, rollouts: histRollouts, linked: histLinked,
    snapshot: {
      traces: histTraces,
      raw_counts: { instances: 1, runs: 1, slice_rounds: 1, started_attempts: 1, ledger_events: 0, ledger_turns: 0, agy_steps: 0, hooks: 0, occ_ops: 0 },
      accounted_counts: { instances: 1, runs: 1, slice_rounds: 1, started_attempts: 1, ledger_events: 0, ledger_turns: 0, agy_steps: 0, hooks: 0, occ_ops: 0 },
      orphan_facts: histLinked.orphan_facts,
    },
  };
  assert.equal(auditReplay(histReplay).dual_bill_ok, true);
  assert.equal(histTraces[0].bill.llm.input_tokens, 60);
  assert.equal(histTraces[0].bill.llm.reasoning_tokens, 11);
});

test('interrupted tier-retry reservation with cleared lease turn_id recovers thread grant only for executed prior turns', () => {
  const baseLease = {
    instance_id: 'i', run_id: 'retry-int', slice_id: 'worker', lease_id: 'lease-r1', generation: 1,
    pool_instance_id: 'pool-a', thread_id: 'thread-a', turn_id: null, attempt_id: 'att1',
  };
  const abortedRow = {
    round_id: 'r1', lease_id: 'lease-r1', generation: 1, state: 'started',
    started_at: ts(1), ended_at: ts(3), budget: { attempt_id: 'att1' },
    attempt_states: { att1: 'started', 'att1:2': 'unused' },
    prior_turn_ids: { att1: 'executed-turn-1', 'att1:2': 'unused-turn-2' },
  };
  for (const state of ['UNKNOWN', 'ABORTED']) {
    const linked = link([instance(), run('retry-int', {
      worker: { generation: 1, lease: { ...baseLease, state }, rounds: [abortedRow] },
    })]);
    const [worker] = linked.runs.get('retry-int').rounds;
    assert.equal(worker.infer, true);
    assert.deepEqual(worker.subturns.map(s => [s.context_index, s.session_id, s.turn_id]),
      [[0, 'thread-a', 'executed-turn-1']]);
    assert.deepEqual(linked.grants.codex.get('thread-a')?.allowedTurnIds, new Set(['executed-turn-1']));
  }
  // Mismatched run, slice, lease, generation, pool or attempt identity revokes historical thread recovery
  for (const bad of [
    { run_id: 'other-run' },
    { slice_id: 'other-slice' },
    { lease_id: 'other-lease' },
    { generation: 2 },
    { pool_instance_id: null },
    { attempt_id: 'foreign-attempt' },
  ]) {
    const denied = link([instance(), run('retry-int', {
      worker: { generation: 1, lease: { ...baseLease, state: 'ABORTED', ...bad }, rounds: [abortedRow] },
    })]);
    assert.equal(denied.grants.codex.size, 0);
  }
});

test('ledger-less auditReplay handles confirmed-start disconnect and unused context tail tickets', () => {
  // 1. Confirmed-start disconnect without ledger (UNKNOWN -> ABORTED, turn lacks turn_id, lease retains live-turn)
  const disconnectTicket = {
    instance_id: 'i', run_id: 'disc-run', slice_id: 's', lease_id: 'lease-disc', generation: 1,
    pool_instance_id: 'pool', thread_id: 'thread-disc', turn_id: 'live-turn', attempt_id: 'base',
  };
  const disconnectRow = {
    round_id: 'r1', lease_id: 'lease-disc', generation: 1, dispatch_kind: 'worker', state: 'finished',
    ok: false, attempt_state: 'consumed', budget: { attempt_id: 'base' },
    attempt_states: { base: 'started' },
    turn: {
      ok: false, exit_code: 75, reason: 'pool_unavailable', started_attempt_ids: ['base'],
      start_unknown: false, metrics: { started_attempt_ids: ['base'], input_tokens: 34, output_tokens: 7 },
    },
  };
  const disconnectRollouts = [
    fact('codex_session_meta', 'thread-disc', { session_id: 'thread-disc', cwd: repo, parent_thread_id: null }),
    fact('codex_turn_span', 'thread-disc:live-turn', {
      session_id: 'thread-disc', turn_id: 'live-turn', ambiguous: false, reasoning_tokens: 5, child_turns: [],
    }),
  ];
  for (const [state, grantExpected, reasoningExpected] of [['UNKNOWN', true, 5], ['ABORTED', false, null]]) {
    const occFacts = [instance(), run('disc-run', {
      s: { generation: 1, lease: { ...disconnectTicket, state }, rounds: [disconnectRow] },
    })];
    const linked = correlateFacts({ repo, facts: [...occFacts, ...disconnectRollouts] });
    const traces = reduceTraceGraphs(linked);
    const replay = {
      facts: occFacts, rollouts: disconnectRollouts, linked,
      snapshot: {
        traces,
        raw_counts: { instances: 1, runs: 1, slice_rounds: 1, started_attempts: 1,
          ledger_events: 0, ledger_turns: 0, agy_steps: 0, hooks: 0, occ_ops: 0 },
        accounted_counts: { instances: 1, runs: 1, slice_rounds: 1, started_attempts: 1,
          ledger_events: 0, ledger_turns: 0, agy_steps: 0, hooks: 0, occ_ops: 0 },
        orphan_facts: linked.orphan_facts,
      },
    };
    assert.equal(auditReplay(replay).dual_bill_ok, true);
    assert.equal(traces[0].bill.llm.input_tokens, 34);
    assert.equal(traces[0].bill.llm.output_tokens, 7);
    assert.equal(traces[0].bill.llm.reasoning_tokens, reasoningExpected);
    assert.equal(linked.grants.codex.get('thread-disc')?.allowedTurnIds.has('live-turn') ?? false, grantExpected);
  }

  // 2. Queued context read withdrawn with unused tail ticket without ledger never pollutes executed ctx0
  const unusedTailTicket = {
    instance_id: 'i', run_id: 'unused-ctx', slice_id: 's', lease_id: 'lease-ctx', generation: 1,
    pool_instance_id: 'pool', thread_id: 'thread-ctx', turn_id: null, attempt_id: 'base',
  };
  const unusedTailRow = {
    round_id: 'r1', lease_id: 'lease-ctx', generation: 1, dispatch_kind: 'worker', state: 'finished',
    ok: false, attempt_state: 'consumed', budget: { attempt_id: 'base' }, context_rounds: 1,
    attempt_states: { base: 'started' }, context_attempt_states: { 'base:ctx1': 'unused' },
    prior_turn_ids: { base: 'ctx0' },
    turn: {
      ok: false, exit_code: 75, reason: 'pool_unavailable', started_attempt_ids: ['base'],
      start_unknown: false, metrics: { started_attempt_ids: ['base'], input_tokens: 99, output_tokens: 11 },
    },
  };
  const unusedReplay = replayOf([instance(), run('unused-ctx', {
    s: { generation: 1, lease: { ...unusedTailTicket, state: 'ABORTED' }, rounds: [unusedTailRow] },
  })], { instances: 1, runs: 1, slice_rounds: 1, started_attempts: 1 });
  assert.equal(auditReplay(unusedReplay).dual_bill_ok, true);
  assert.equal(unusedReplay.snapshot.traces[0].bill.llm.input_tokens, null);
  assert.equal(unusedReplay.snapshot.traces[0].bill.llm.output_tokens, null);
  assert.deepEqual(unusedReplay.linked.grants.codex.get('thread-ctx')?.allowedTurnIds, new Set(['ctx0']));

  // 3. Shared hot-pool exit (pool_exited=true, start_unknown=true) after confirmed start vs unconfirmed start
  const confirmedPoolExitLease = {
    instance_id: 'i', run_id: 'pool-exit', slice_id: 'idle', lease_id: 'lease-idle', generation: 1,
    pool_instance_id: 'pool-shared', thread_id: 'thread-idle', turn_id: 'turn-idle', attempt_id: 'one', state: 'UNKNOWN',
  };
  const confirmedPoolExitRow = {
    round_id: 'r1', lease_id: 'lease-idle', generation: 1, dispatch_kind: 'worker', state: 'finished',
    ok: false, attempt_state: 'consumed', budget: { attempt_id: 'one' },
    attempt_states: { one: 'started' },
    turn: {
      ok: false, exit_code: 75, reason: 'app_server_error', pool_instance_id: 'pool-shared',
      session_id: 'thread-idle', turn_id: 'turn-idle', started_attempt_ids: ['one'],
      pool_exited: true, start_unknown: true,
      metrics: {
        authorized_attempt_ids: ['one'], started_attempt_ids: ['one'], unknown_attempt_ids: [],
        queue_wait_ms: 42.5, input_tokens: 30, output_tokens: 5,
      },
    },
  };
  const unconfirmedPoolExitLease = {
    instance_id: 'i', run_id: 'pool-exit', slice_id: 'closed', lease_id: 'lease-closed', generation: 1,
    pool_instance_id: 'pool-shared', thread_id: 'thread-closed', turn_id: 'turn-closed', attempt_id: 'two', state: 'UNKNOWN',
  };
  const unconfirmedPoolExitRow = {
    round_id: 'r1', lease_id: 'lease-closed', generation: 1, dispatch_kind: 'worker', state: 'finished',
    ok: false, attempt_state: 'consumed', budget: { attempt_id: 'two' },
    attempt_states: { two: 'unknown' },
    turn: {
      ok: false, exit_code: 75, reason: 'app_server_error', pool_instance_id: 'pool-shared',
      session_id: 'thread-closed', turn_id: 'turn-closed', started_attempt_ids: [],
      pool_exited: true, start_unknown: true,
      metrics: {
        authorized_attempt_ids: ['two'], started_attempt_ids: [], unknown_attempt_ids: ['two'],
        queue_wait_ms: 15.25,
      },
    },
  };
  const poolExitReplay = replayOf([instance(), run('pool-exit', {
    idle: { generation: 1, lease: confirmedPoolExitLease, rounds: [confirmedPoolExitRow] },
    closed: { generation: 1, lease: unconfirmedPoolExitLease, rounds: [unconfirmedPoolExitRow] },
  })], { instances: 1, runs: 1, slice_rounds: 2, started_attempts: 1 });
  assert.equal(auditReplay(poolExitReplay).dual_bill_ok, true);
  const [poolGraph] = poolExitReplay.snapshot.traces;
  const idleWorker = poolGraph.nodes.find(n => n.id === 'worker_infer:pool-exit:idle:r1');
  assert.ok(idleWorker);
  assert.equal(idleWorker.status, 'unknown');
  assert.equal(idleWorker.llm_metrics.queue_wait_ms, 42.5);
  assert.equal(idleWorker.llm_metrics.input_tokens, 30);
  assert.equal(idleWorker.llm_metrics.output_tokens, 5);
  // Counterexample: unconfirmed start emits no worker_infer air node, bills 0, and stays UNKNOWN on local_gate
  assert.equal(poolGraph.nodes.some(n => n.id === 'worker_infer:pool-exit:closed:r1'), false);
  assert.equal(poolGraph.nodes.find(n => n.id === 'local_gate:pool-exit:closed:r1').status, 'unknown');
  assert.equal(poolGraph.bill.llm.queue_wait_ms, 42.5);
  assert.equal(poolGraph.bill.llm.input_tokens, 30);
  assert.equal(poolExitReplay.linked.grants.codex.size, 0);

  // CLI audit catches lost queue_wait_ms or token charge on confirmed-start pool_exited round
  const tamperedQueue = structuredClone(poolExitReplay);
  const tamperedIdle = tamperedQueue.snapshot.traces[0].nodes.find(n => n.id === 'worker_infer:pool-exit:idle:r1');
  tamperedIdle.llm_metrics.queue_wait_ms = null;
  tamperedQueue.snapshot.traces[0].bill.llm.queue_wait_ms = null;
  assert.throws(() => auditReplay(tamperedQueue), /BILL_MISMATCH/);
});

test('positive queue_wait_ms on withdrawn queue requests, unused tail tickets and session_busy never creates LLM nodes', () => {
  // 1. Withdrawn queued worker request (unused ticket + positive queue_wait_ms + terminal preflight_event_id)
  // 2. Unstarted context tail ticket (ctx0 completed + ctx1 unused with positive queue_wait_ms)
  // 3. session_busy on exec with positive queue_wait_ms
  const evtQueueCancel = fact('ledger_turn', 'evt-q-cancel', {
    event_id: 'evt-q-cancel', provider: 'codex', component: 'codex_runner', action: 'turn_failed',
    correlation_id: 'att-q', exit_code: 130, reason: 'turn_cancelled', start_unknown: false,
    started_attempt_ids: [],
    metrics: { policy_id: 'guard:rpc_roles.worker.readonly', authorized_attempt_ids: ['att-q'],
      started_attempt_ids: [], unknown_attempt_ids: [], queue_wait_ms: 28.5 },
  }, 2);
  const evtCtx0Ok = turn('evt-ctx0-ok', {
    policy_id: 'guard:rpc_roles.worker.readonly', correlation_id: 'att-base',
    session_id: 'sess-tail', turn_id: 't-ctx0', input_tokens: 22, output_tokens: 6, reasoning_tokens: 2,
  }, 2);
  const evtCtx1Cancel = fact('ledger_turn', 'evt-ctx1-cancel', {
    event_id: 'evt-ctx1-cancel', provider: 'codex', component: 'codex_runner', action: 'turn_failed',
    correlation_id: 'att-base:ctx1', exit_code: 75, reason: 'pool_draining', start_unknown: false,
    started_attempt_ids: [],
    metrics: { policy_id: 'guard:rpc_roles.worker.readonly', authorized_attempt_ids: ['att-base:ctx1'],
      started_attempt_ids: [], unknown_attempt_ids: [], queue_wait_ms: 19.25 },
  }, 3);
  const evtSessionBusy = fact('ledger_turn', 'evt-busy', {
    event_id: 'evt-busy', provider: 'codex', component: 'codex_runner', action: 'turn_failed',
    exit_code: 74, reason: 'session_busy', anomaly_type: 'SESSION_BUSY', is_anomaly: true, start_unknown: false,
    metrics: { policy_id: 'guard:rpc_roles.exec.readonly', session_id: 'sess-busy', queue_wait_ms: 14.0 },
  }, 4);

  const rawRun = run('q-run', {
    withdrawn: {
      generation: 1,
      rounds: [{
        round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: false,
        attempt_state: 'rejected', budget: { attempt_id: 'att-q' }, attempt_states: { 'att-q': 'unused' },
        turn: { ok: false, exit_code: 130, reason: 'turn_cancelled', start_unknown: false,
          started_attempt_ids: [], preflight_event_id: 'evt-q-cancel',
          metrics: { authorized_attempt_ids: ['att-q'], started_attempt_ids: [], unknown_attempt_ids: [], queue_wait_ms: 28.5 } },
      }],
    },
    tail_unused: {
      generation: 1,
      rounds: [{
        round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: false,
        attempt_state: 'consumed', budget: { attempt_id: 'att-base' }, context_rounds: 1,
        attempt_states: { 'att-base': 'started' }, context_attempt_states: { 'att-base:ctx1': 'unused' },
        prior_turn_ids: { 'att-base': 't-ctx0' },
        turn: { ok: false, exit_code: 75, reason: 'pool_draining', start_unknown: false,
          started_attempt_ids: ['att-base'], preflight_event_id: 'evt-ctx1-cancel',
          metrics: { authorized_attempt_ids: ['att-base', 'att-base:ctx1'], started_attempt_ids: ['att-base'],
            unknown_attempt_ids: [], queue_wait_ms: 19.25 } },
      }],
    },
  });

  const replay = replayOf([instance(), rawRun, evtQueueCancel, evtCtx0Ok, evtCtx1Cancel, evtSessionBusy], {
    instances: 1, runs: 1, slice_rounds: 2, started_attempts: 1, ledger_events: 4, ledger_turns: 4,
  });
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  const allNodes = replay.snapshot.traces.flatMap(g => g.nodes);
  assert.equal(allNodes.some(n => n.id === 'worker_infer:q-run:withdrawn:r1'), false);
  const tailWorker = allNodes.find(n => n.id === 'worker_infer:q-run:tail_unused:r1');
  assert.ok(tailWorker);
  assert.equal(tailWorker.llm_metrics.input_tokens, 22);
  assert.equal(tailWorker.llm_metrics.queue_wait_ms, null);
  for (const detId of ['event:evt-q-cancel', 'event:evt-ctx1-cancel', 'event:evt-busy']) {
    const detNode = allNodes.find(n => n.id === detId);
    assert.ok(detNode, detId);
    assert.equal(detNode.exec_kind, 'det');
  }
  assert.equal(allNodes.some(n => n.kind === 'exec_infer'), false);

  // Independent CLI air-node check rejects unstarted session_busy if forged into exec_infer
  const forgedAir = structuredClone(replay);
  const unbound = forgedAir.snapshot.traces.find(g => g.trace_id === 'unbound_stream');
  const idx = unbound.nodes.findIndex(n => n.id === 'event:evt-busy');
  const { det_metrics: _removedDet, ...baseNode } = unbound.nodes[idx];
  unbound.nodes[idx] = {
    ...baseNode,
    kind: 'exec_infer', exec_kind: 'llm',
    llm_metrics: {
      ...tailWorker.llm_metrics,
      input_tokens: null, cached_input_tokens: null, output_tokens: null, reasoning_tokens: null,
      queue_wait_ms: 14.0, subturns: [], child_turns: [],
    },
  };
  unbound.bill.llm.queue_wait_ms = (unbound.bill.llm.queue_wait_ms ?? 0) + 14.0;
  assert.throws(() => auditReplay(forgedAir), /AIR_LLM_NODE/);
});

test('real production bbx_consult receipt with exec.readonly policy and branch=consult binds uniquely to bbx_consult', () => {
  const conv_id = 'shared-consult';
  const header = fact('agy_header', 'hdr', { conv_id, kind: 'coordinator', single_repo: false });
  const localPointer = fact('ledger_hook', 'ptr-local', {
    event_id: 'ptr-local', component: 'runtime_hook', provider: 'agy',
    action: 'post_tool_bbx', conv_id, workspace: repo, session_pointer: true, target_known: true, exit_code: 0,
  }, 1);
  const foreignPointer = fact('ledger_hook', 'ptr-foreign', {
    event_id: 'ptr-foreign', component: 'runtime_hook', provider: 'agy',
    action: 'post_tool_bbx', conv_id, workspace: '/other', session_pointer: true, target_known: true, exit_code: 0,
  }, 1, '/other');
  const consultLedger = turn('evt-consult', {
    policy_id: 'guard:rpc_roles.exec.readonly', branch: 'consult',
    session_id: 'consult-sess', turn_id: 'consult-turn', input_tokens: 40, output_tokens: 10,
  }, 2);
  const call = (step_index, tool_name, extra = {}) => fact('agy_step_meta', `c${step_index}`, {
    conv_id, step_index, created_at: ts(step_index), tool_name, ...extra,
  }, step_index);

  // Positive: bbx_consult step matches real production policy_id=guard:rpc_roles.exec.readonly + branch='consult'
  const okGrant = link([
    header, localPointer, foreignPointer, consultLedger,
    call(1, 'bbx_consult', { preflight_event_id: 'evt-consult', session_id: 'consult-sess' }),
  ]).grants.agy.get(conv_id);
  assert.equal(okGrant.full, false);
  assert.deepEqual(okGrant.allowedSteps, new Set([1]));

  // Negative 1: wrong tool_name bbx_exec claiming a branch='consult' receipt is rejected
  const wrongToolGrant = link([
    header, localPointer, foreignPointer, consultLedger,
    call(1, 'bbx_exec', { preflight_event_id: 'evt-consult', session_id: 'consult-sess' }),
  ]).grants.agy.get(conv_id);
  assert.deepEqual(wrongToolGrant.allowedSteps, new Set());

  // Negative 2: mismatched session_id is rejected
  const wrongSessGrant = link([
    header, localPointer, foreignPointer, consultLedger,
    call(1, 'bbx_consult', { preflight_event_id: 'evt-consult', session_id: 'other-sess' }),
  ]).grants.agy.get(conv_id);
  assert.deepEqual(wrongSessGrant.allowedSteps, new Set());
});

test('ordinary plan sub-branches join trunk tree before and after bbx_merge_branch while guarding reset ambiguity', () => {
  const replayFor = (allFacts, rawCounts, extraOpts = {}) => {
    const linked = link(allFacts);
    const traces = reduceTraceGraphs(linked, extraOpts);
    const facts = allFacts.filter(f => f.kind.startsWith('occ_') || f.kind.startsWith('ledger_'));
    return {
      snapshot: { traces, raw_counts: rawCounts, accounted_counts: { ...rawCounts }, orphan_facts: linked.orphan_facts },
      linked, facts, rollouts: [],
    };
  };
  const trunk = instance('inst-trunk', {
    target_ref: 'refs/heads/feat/tree', created_at: ts(1),
    contract: { base_ref: 'refs/heads/main' },
  });
  const left = instance('inst-left', {
    target_ref: 'refs/heads/feat/tree--left', created_at: ts(3),
    contract: { base_ref: 'refs/heads/feat/tree' },
  });
  const right = instance('inst-right', {
    target_ref: 'refs/heads/feat/tree--right', created_at: ts(3),
    contract: { base_ref: 'refs/heads/feat/tree' },
  });
  const leftRun = fact('occ_run', 'run-left', {
    run_id: 'run-left', instance_id: 'inst-left', slices: { sl: local },
    landed: { landed_oid: 'sha-left', landed_at: ts(9), slice_heads: { sl: 'sha-left' } },
  }, 9);
  const rightRun = fact('occ_run', 'run-right', {
    run_id: 'run-right', instance_id: 'inst-right', slices: { sr: local },
    landed: { landed_oid: 'sha-right', landed_at: ts(11), slice_heads: { sr: 'sha-right' } },
  }, 11);

  const coord = 'coord-tree';
  const hdr = fact('agy_header', 'hdr-tree', { conv_id: coord, kind: 'coordinator', single_repo: true }, 0);
  const hook = (id, n) => fact('ledger_hook', id, {
    event_id: id, component: 'runtime_hook', provider: 'agy', action: 'post_tool_bbx',
    conv_id: coord, workspace: repo, exit_code: 0,
  }, n);
  const meter = (step_index, n, tok = 10) => fact('ledger_agy_step', `m${step_index}`, {
    event_id: `m${step_index}`, action: 'agy_response', provider: 'agy',
    conv_id: coord, step_index, step_ts: ts(n),
    metrics: { input_tokens: tok, cached_input_tokens: 0, output_tokens: 5 },
  }, n);
  const meta = (step_index, n, payload) => fact('agy_step_meta', `s${step_index}`, {
    conv_id: coord, step_index, created_at: ts(n), ...payload,
  }, n);

  // 1. Pre-merge: no occ_merge or parent_instance_id yet; same-step dual sub-branch creation + reasoning between sub-branches
  const preMergeFacts = [
    trunk, left, right, leftRun, rightRun, hdr,
    meta(1, 1, { tool_name: 'bbx_branch', instance_id: 'inst-trunk', branch: 'feat/tree', target_ref: 'refs/heads/feat/tree' }),
    hook('hk-trunk', 2),
    meta(2, 3, {
      bbx_calls: [
        { server_name: 'bbx', tool_name: 'bbx_branch', instance_id: 'inst-left', branch: 'feat/tree--left', target_ref: 'refs/heads/feat/tree--left' },
        { server_name: 'bbx', tool_name: 'bbx_branch', instance_id: 'inst-right', branch: 'feat/tree--right', target_ref: 'refs/heads/feat/tree--right' },
      ],
    }),
    hook('hk-left', 4),
    hook('hk-right', 4),
    meta(3, 5, { tools: [] }),
    meta(4, 6, { tool_name: 'bbx_submit', instance_id: 'inst-left', run_id: 'run-left' }),
    meta(5, 7, { tools: [] }),
    meta(6, 8, { tool_name: 'bbx_submit', instance_id: 'inst-right', run_id: 'run-right' }),
    meter(1, 1, 11), meter(2, 3, 12), meter(3, 5, 13), meter(4, 6, 14), meter(5, 7, 15), meter(6, 8, 16),
  ];
  const preReplay = replayFor(preMergeFacts, {
    instances: 3, runs: 2, slice_rounds: 2, started_attempts: 0, ledger_events: 9, hooks: 3, agy_steps: 6,
  });
  assert.equal(auditReplay(preReplay).dual_bill_ok, true);
  assert.deepEqual(preReplay.snapshot.traces.filter(g => g.trace_id !== 'unbound_stream').map(g => g.trace_id), ['tree:inst-trunk']);
  const [preTree] = preReplay.snapshot.traces.filter(g => g.trace_id === 'tree:inst-trunk');
  const preUnbound = preReplay.snapshot.traces.find(g => g.trace_id === 'unbound_stream');
  assert.deepEqual(preUnbound?.nodes.filter(n => n.kind === 'agy_step') ?? [], []);
  assert.ok(preTree.edges.some(e => e.from === 'branch_open:inst-trunk' && e.to === 'branch_open:inst-left' && e.kind === 'subbranch'));
  assert.ok(preTree.edges.some(e => e.from === 'branch_open:inst-trunk' && e.to === 'branch_open:inst-right' && e.kind === 'subbranch'));
  assert.equal(preReplay.linked.steps.length, 6);
  assert.ok(preReplay.linked.steps.every(s => s.trace_id === 'tree:inst-trunk' && !s.boundary));

  // 2. Post-merge: left merges via bbx_merge_branch, coordinator reasons at step 8 before right merges, then trunk reviews PASS
  const leftMerge = fact('occ_merge', 'm-left', {
    instance_id: 'inst-left', parent_instance_id: 'inst-trunk', target_ref: 'refs/heads/feat/tree--left',
    dest_ref: 'refs/heads/feat/tree', verified_sha: 'sha-left', main_after: 'sha-tree-1',
    run_ids: ['run-left'], timing: { child_gate_ms: 41 },
    history: {
      instance_id: 'inst-left', target_ref: 'refs/heads/feat/tree--left', verified_sha: 'sha-left',
      base_ref: 'refs/heads/feat/tree', created_at: ts(3), merged_at: ts(12), reviews: [],
    },
  }, 12);
  const rightMerge = fact('occ_merge', 'm-right', {
    instance_id: 'inst-right', parent_instance_id: 'inst-trunk', target_ref: 'refs/heads/feat/tree--right',
    dest_ref: 'refs/heads/feat/tree', verified_sha: 'sha-right', main_after: 'sha-tree-2',
    run_ids: ['run-right'], timing: { child_gate_ms: 53 },
    history: {
      instance_id: 'inst-right', target_ref: 'refs/heads/feat/tree--right', verified_sha: 'sha-right',
      base_ref: 'refs/heads/feat/tree', created_at: ts(3), merged_at: ts(16), reviews: [],
    },
  }, 16);
  const reviewedTrunk = instance('inst-trunk', {
    target_ref: 'refs/heads/feat/tree', created_at: ts(1),
    contract: { base_ref: 'refs/heads/main' },
    reviews: [{ ...review(1, 20, 'sha-tree-2', 'PASS'), preflight_gate_ms: 77 }],
  });
  const postMergeFacts = [
    reviewedTrunk, left, right, leftRun, rightRun, leftMerge, rightMerge,
    ...preMergeFacts.slice(5),
    meta(7, 12, { tool_name: 'bbx_merge_branch', instance_id: 'inst-left' }),
    hook('hk-merge-left', 13),
    meta(8, 14, { tools: [] }),
    meta(9, 16, { tool_name: 'bbx_merge_branch', instance_id: 'inst-right' }),
    hook('hk-merge-right', 17),
    meter(7, 12, 17), meter(8, 14, 18), meter(9, 16, 19),
  ];
  const ancestors = new Map([['sha-tree-2', new Set(['sha-tree-1', 'sha-tree-2'])]]);
  const postCounts = {
    instances: 3, merges: 2, reviews: 1, runs: 2, slice_rounds: 2, started_attempts: 0,
    ledger_events: 14, hooks: 5, agy_steps: 9,
  };
  const postReplay = replayFor(postMergeFacts, postCounts, { ancestors });
  const postTraces = postReplay.snapshot.traces;
  const postLinked = postReplay.linked;
  assert.equal(auditReplay(postReplay).dual_bill_ok, true);
  assert.deepEqual(postTraces.filter(g => g.trace_id !== 'unbound_stream').map(g => g.trace_id), ['tree:inst-trunk']);
  const [postTree] = postTraces.filter(g => g.trace_id === 'tree:inst-trunk');
  const postUnbound = postTraces.find(g => g.trace_id === 'unbound_stream');
  assert.deepEqual(postUnbound?.nodes.filter(n => n.kind === 'agy_step') ?? [], []);
  assert.equal(postTree.bill.det.child_gate_ms, 94);
  assert.ok(postTree.edges.some(e => e.from === 'merge_commit:inst-left' && e.to === 'review_preflight:inst-trunk:r1' && e.kind === 'reduce_join'));
  assert.ok(postTree.edges.some(e => e.from === 'merge_commit:inst-right' && e.to === 'review_preflight:inst-trunk:r1' && e.kind === 'reduce_join'));
  assert.equal(postLinked.steps.length, 9);
  assert.ok(postLinked.steps.every(s => s.trace_id === 'tree:inst-trunk' && !s.boundary));

  // 3. Reset ambiguity protection: two overlapping/undated reset parents never guess a parent
  const ambigA = fact('occ_instance', 'trunk-a', { instance_id: 'trunk-a', target_ref: 'refs/heads/feat/tree', created_at: null });
  const ambigB = fact('occ_instance', 'trunk-b', { instance_id: 'trunk-b', target_ref: 'refs/heads/feat/tree', created_at: ts(1) });
  const ambigLinked = link([ambigA, ambigB, left]);
  assert.equal(ambigLinked.instances.get('inst-left').parent_instance_id, undefined);
  assert.equal(ambigLinked.instances.get('inst-left').trace_id, 'tree:inst-left');
});

test('started tier #1 with unused tier-retry tail ticket preserves shared queue_wait_ms while unused ctx1 tail stays unbilled and gate timings audit raw OCC', () => {
  const replayOf = (allFacts, rawCounts) => {
    const linked = link(allFacts);
    const traces = reduceTraceGraphs(linked);
    const facts = allFacts.filter(f => f.kind.startsWith('occ_') || f.kind.startsWith('ledger_'));
    const rollouts = allFacts.filter(f => f.kind.startsWith('codex_'));
    return {
      snapshot: { traces, raw_counts: rawCounts, accounted_counts: { ...rawCounts }, orphan_facts: linked.orphan_facts },
      linked, facts, rollouts,
    };
  };
  const tier1Span = fact('codex_turn_span', 'sess-tier:tier1-turn', {
    session_id: 'sess-tier', turn_id: 'tier1-turn', start_ordinal: 2, end_ordinal: 5,
    started_at: ts(2), ended_at: ts(3), reasoning_tokens: null, child_turns: [],
  }, 2);
  const tier2Span = fact('codex_turn_span', 'sess-tier:tier2-ungranted', {
    session_id: 'sess-tier', turn_id: 'tier2-ungranted', start_ordinal: 6, end_ordinal: 8,
    started_at: ts(4), ended_at: ts(5), reasoning_tokens: null, child_turns: [],
  }, 4);
  const tierRetryEvt = fact('ledger_turn', 'evt-att1-retry', {
    event_id: 'evt-att1-retry', action: 'tier_retry', reason: 'tier_retry', provider: 'codex',
    policy_id: 'guard:rpc_roles.worker', instance_id: 'i', run_id: 'tier-run', slice_id: 'budget_tail',
    correlation_id: 'att1', session_id: 'sess-tier', exit_code: 1, metrics: {},
  }, 3);
  const tierTailEvt = fact('ledger_turn', 'evt-att1-tail', {
    event_id: 'evt-att1-tail', preflight_event_id: 'evt-att1-tail', action: 'budget_rejected', reason: 'budget_rejected',
    provider: 'codex', policy_id: 'guard:rpc_roles.worker', instance_id: 'i', run_id: 'tier-run', slice_id: 'budget_tail',
    correlation_id: 'att1:2', session_id: 'sess-tier', turn_id: 'tier1-turn', exit_code: 64,
    start_unknown: false, started_attempt_ids: ['att1'],
    metrics: {
      queue_wait_ms: 33.5, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0,
      authorized_attempt_ids: ['att1', 'att1:2'], started_attempt_ids: ['att1'], unknown_attempt_ids: [],
    },
  }, 4);
  const ctx0OkEvt = fact('ledger_turn', 'evt-ctx0-started', {
    event_id: 'evt-ctx0-started', action: 'turn_complete', provider: 'codex',
    policy_id: 'guard:rpc_roles.worker', instance_id: 'i', run_id: 'tier-run', slice_id: 'ctx_tail',
    correlation_id: 'att-ctx', session_id: 'sess-ctx', turn_id: 'ctx0-turn', turn_started: true, exit_code: 0,
    metrics: { input_tokens: 18, cached_input_tokens: 0, output_tokens: 6 },
  }, 3);
  const ctx1UnusedEvt = fact('ledger_turn', 'evt-ctx1-unused', {
    event_id: 'evt-ctx1-unused', preflight_event_id: 'evt-ctx1-unused', action: 'turn_failed', provider: 'codex',
    policy_id: 'guard:rpc_roles.worker', instance_id: 'i', run_id: 'tier-run', slice_id: 'ctx_tail',
    correlation_id: 'att-ctx:ctx1', session_id: 'sess-ctx', exit_code: 75,
    start_unknown: false, started_attempt_ids: ['att-ctx'],
    metrics: {
      queue_wait_ms: 21.75, authorized_attempt_ids: ['att-ctx', 'att-ctx:ctx1'],
      started_attempt_ids: ['att-ctx'], unknown_attempt_ids: [],
    },
  }, 5);

  const rawRun = run('tier-run', {
    budget_tail: {
      rounds: [{
        round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: false,
        budget: { attempt_id: 'att1' }, attempt_states: { att1: 'started', 'att1:2': 'unused' },
        prior_turn_ids: { att1: 'tier1-turn' },
        turn: {
          ok: false, exit_code: 64, reason: 'budget_rejected', session_id: 'sess-tier', turn_id: 'tier1-turn',
          start_unknown: false, started_attempt_ids: ['att1'], preflight_event_id: 'evt-att1-tail',
          metrics: {
            queue_wait_ms: 33.5, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0,
            authorized_attempt_ids: ['att1', 'att1:2'], started_attempt_ids: ['att1'], unknown_attempt_ids: [],
          },
        },
        verify: { ok: false, setup_ms: 3, exec_ms: 9, postcheck_ms: 2 },
      }],
    },
    timeout_occ_only: {
      rounds: [{
        round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: false,
        budget: { attempt_id: 'att-to' }, attempt_states: { 'att-to': 'started', 'att-to:2': 'unused' },
        prior_turn_ids: { 'att-to': 'tier1-to-turn' },
        turn: {
          ok: false, exit_code: 124, reason: 'turn_timeout', session_id: 'sess-tier-to', turn_id: 'tier1-to-turn',
          start_unknown: false, started_attempt_ids: ['att-to'], preflight_event_id: 'evt-aged-out',
          metrics: {
            queue_wait_ms: 48.25, input_tokens: 0, cached_input_tokens: 0, output_tokens: 0,
            authorized_attempt_ids: ['att-to', 'att-to:2'], started_attempt_ids: ['att-to'], unknown_attempt_ids: [],
          },
        },
        verify: { ok: true, setup_ms: 1, exec_ms: 5, postcheck_ms: 1 },
      }],
    },
    ctx_tail: {
      rounds: [{
        round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: false,
        budget: { attempt_id: 'att-ctx' }, context_rounds: 1,
        attempt_states: { 'att-ctx': 'started' }, context_attempt_states: { 'att-ctx:ctx1': 'unused' },
        prior_turn_ids: { 'att-ctx': 'ctx0-turn' },
        turn: {
          ok: false, exit_code: 75, reason: 'pool_draining', session_id: 'sess-ctx',
          start_unknown: false, started_attempt_ids: ['att-ctx'], preflight_event_id: 'evt-ctx1-unused',
          metrics: {
            queue_wait_ms: 21.75, authorized_attempt_ids: ['att-ctx', 'att-ctx:ctx1'],
            started_attempt_ids: ['att-ctx'], unknown_attempt_ids: [],
          },
        },
      }],
    },
  });
  const instWithReview = instance('i', {
    reviews: [{ ...review(1, 10, 'pin', 'ISSUES_FOUND'), preflight_gate_ms: 65 }],
  });

  const replay = replayOf([instWithReview, rawRun, tier1Span, tier2Span, tierRetryEvt, tierTailEvt, ctx0OkEvt, ctx1UnusedEvt], {
    instances: 1, reviews: 1, runs: 1, slice_rounds: 3, started_attempts: 3, ledger_events: 4, ledger_turns: 4,
  });
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  const nodes = replay.snapshot.traces.flatMap(g => g.nodes);
  const budgetWorker = nodes.find(n => n.id === 'worker_infer:tier-run:budget_tail:r1');
  const timeoutWorker = nodes.find(n => n.id === 'worker_infer:tier-run:timeout_occ_only:r1');
  const ctxWorker = nodes.find(n => n.id === 'worker_infer:tier-run:ctx_tail:r1');
  assert.equal(budgetWorker.llm_metrics.queue_wait_ms, 33.5);
  assert.equal(budgetWorker.llm_metrics.subturns.length, 1);
  assert.equal(timeoutWorker.llm_metrics.queue_wait_ms, 48.25);
  assert.equal(timeoutWorker.llm_metrics.subturns.length, 1);
  assert.equal(ctxWorker.llm_metrics.queue_wait_ms, null);
  assert.equal(ctxWorker.llm_metrics.subturns.length, 1);
  assert.deepEqual(replay.linked.grants.codex.get('sess-tier').allowedTurnIds, new Set(['tier1-turn']));

  // Independent CLI audit catches missing tier-retry queue_wait_ms even when node & graph bill are reduced together
  for (const [workerId, lostWait] of [
    ['worker_infer:tier-run:budget_tail:r1', 33.5],
    ['worker_infer:tier-run:timeout_occ_only:r1', 48.25],
  ]) {
    const missingWait = structuredClone(replay);
    const g = missingWait.snapshot.traces.find(tr => tr.trace_id === 'tree:i');
    const w = g.nodes.find(n => n.id === workerId);
    w.llm_metrics.queue_wait_ms = null;
    g.bill.llm.queue_wait_ms = Number((g.bill.llm.queue_wait_ms - lostWait).toFixed(3));
    assert.throws(() => auditReplay(missingWait), /BILL_MISMATCH|MISSING_METERED_TURN/);
  }

  // Raw OCC timing audit catches local_gate and review_preflight tampering even when graph.bill.det is adjusted in lockstep
  const tamperedLocalGate = structuredClone(replay);
  const g1 = tamperedLocalGate.snapshot.traces.find(tr => tr.trace_id === 'tree:i');
  const lg = g1.nodes.find(n => n.id === 'local_gate:tier-run:budget_tail:r1');
  lg.det_metrics.exec_ms += 10;
  g1.bill.det.exec_ms += 10;
  assert.throws(() => auditReplay(tamperedLocalGate), /LOCAL_GATE_TIMING_MISMATCH/);

  const tamperedReviewGate = structuredClone(replay);
  const g2 = tamperedReviewGate.snapshot.traces.find(tr => tr.trace_id === 'tree:i');
  const rg = g2.nodes.find(n => n.id === 'review_preflight:i:r1');
  rg.det_metrics.exec_ms += 10;
  g2.bill.det.exec_ms += 10;
  assert.throws(() => auditReplay(tamperedReviewGate), /REVIEW_PREFLIGHT_TIMING_MISMATCH/);
});

test('bbx_delegate joint 5-way correlation binds real hashed receipts to tree while rejecting hash-only or forged receipts', () => {
  const parent = instance('inst-parent', { target_ref: 'refs/heads/feat/ui', created_at: ts(0) });
  const child = instance('cinst-dep', {
    target_ref: 'refs/heads/feat/ui--dep-search', created_at: ts(1),
    contract: { base_ref: 'refs/heads/feat/ui', delegation_id: 'del-1' },
  });
  const occDel = fact('occ_delegation', 'occ:del-1', {
    delegation_id: 'del-1', generation: 2, state: 'ACTIVE',
    parent_branch: 'feat/ui', parent_instance_id: 'inst-parent',
    child_branch: 'feat/ui--dep-search', child_instance_id: 'cinst-dep',
    created_at: ts(1), updated_at: ts(2),
  }, 1);
  const hashedOpen = fact('ledger_occ_op', 'evt-del-open', {
    event_id: 'evt-del-open', component: 'worktree_occ', action: 'delegate_open',
    correlation_id: 'del-1', exit_code: 0, workspace_hash: 'f'.repeat(64),
  }, 2);
  const sessionPtr = fact('ledger_hook', 'ptr-coord', {
    event_id: 'ptr-coord', component: 'runtime_hook', provider: 'agy', action: 'post_tool_bbx',
    conv_id: 'c-del', workspace: repo, session_pointer: true, target_known: true, exit_code: 0,
  }, 2);
  const header = fact('agy_header', 'hdr-del', { conv_id: 'c-del', kind: 'coordinator', single_repo: false }, 0);
  const meter = fact('ledger_agy_step', 'm-del', {
    event_id: 'm-del', action: 'agy_response', provider: 'agy',
    conv_id: 'c-del', step_index: 1, step_ts: ts(2), metrics: { input_tokens: 15, output_tokens: 5 },
  }, 2);
  const validStep = (overrides = {}) => fact('agy_step_meta', 'step-del', {
    conv_id: 'c-del', step_index: 1, created_at: ts(2), tool_name: 'bbx_delegate',
    repo, delegate_action: 'open', call_branch: 'feat/ui', preflight_event_id: 'evt-del-open',
    delegation_id: 'del-1', parent_instance_id: 'inst-parent', child_instance_id: 'cinst-dep',
    parent_branch: 'feat/ui', child_branch: 'feat/ui--dep-search', delegation_generation: 1,
    ...overrides,
  }, 2);

  // Positive: all 5 evidence sources agree -> step binds to tree:inst-parent and step 1 summary is granted
  const okLinked = link([parent, child, occDel, hashedOpen, sessionPtr, header, meter, validStep()]);
  assert.equal(okLinked.steps[0].trace_id, 'tree:inst-parent');
  assert.deepEqual(okLinked.grants.agy.get('c-del').allowedSteps, new Set([1]));

  const stepWithoutRepo = (() => {
    const { repo: _omitted, ...noRepoPayload } = validStep().payload;
    return fact('agy_step_meta', 'step-del-norepo', noRepoPayload, 2);
  })();
  // Negative matrix: dropping any required leg (repo, action, OCC delegation, party IDs, generation, session pointer) revokes grant
  for (const [badStep, includeOcc = true, includePtr = true] of [
    [stepWithoutRepo],
    [validStep({ delegate_action: 'shrink' })],
    [validStep({ parent_instance_id: 'forged-parent' })],
    [validStep({ child_instance_id: 'forged-child' })],
    [validStep({ delegation_generation: 3 })],
    [validStep({ call_branch: 'feat/other' })],
    [validStep(), false, true],
    [validStep(), true, false],
  ]) {
    const facts = [
      parent, child, ...(includeOcc ? [occDel] : []), hashedOpen,
      ...(includePtr ? [sessionPtr] : []), header, meter, badStep,
    ];
    const denied = link(facts);
    assert.equal(denied.steps[0].trace_id, 'unbound_stream');
    assert.deepEqual(denied.grants.agy.get('c-del')?.allowedSteps ?? new Set(), new Set());
  }
});

test('production ledger_turn top-level duration_ms and ts populate subturn intervals on review_infer and exec_infer', () => {
  const endTs = ts(10);
  const expectedStart = new Date(Date.parse(endTs) - 1500).toISOString();
  const inst = instance('inst-time', {
    target_ref: 'refs/heads/feat/time', created_at: ts(0),
    gate_evidence: {
      instance_id: 'inst-time', created_at: ts(0),
      review_times: { '/r1.json': { started_at: ts(8), ended_at: endTs, preflight_gate_ms: 120, review_llm_ms: 1500 } },
    },
    reviews: [{
      round: 1, contract_version: 1, out_path: '/r1.json', reviewed_sha: 'a'.repeat(40), main_base_sha: 'b'.repeat(40),
      verdict: 'PASS', intent_aligned: true,
    }],
  });
  // Production fact_ledger shape: duration_ms and ts live at top-level payload, not inside metrics
  const revTurn = fact('ledger_turn', 'evt-rev-time', {
    event_id: 'evt-rev-time', action: 'turn_complete', provider: 'codex', exit_code: 0,
    duration_ms: 1500,
    metrics: {
      policy_id: 'guard:rpc_roles.review.cow', branch: 'feat/time',
      session_id: 'sess-rev-time', turn_id: 'turn-rev-1',
      input_tokens: 100, cached_input_tokens: 40, output_tokens: 20, reasoning_tokens: 10,
      model: 'gpt-6.3-astra', effort: 'high',
    },
  }, 10);
  const execTurn = fact('ledger_turn', 'evt-exec-time', {
    event_id: 'evt-exec-time', action: 'turn_complete', provider: 'codex', exit_code: 0,
    duration_ms: 1500,
    metrics: {
      policy_id: 'guard:rpc_roles.exec.readonly',
      session_id: 'sess-exec-time', turn_id: 'turn-exec-1',
      input_tokens: 80, cached_input_tokens: 20, output_tokens: 15, reasoning_tokens: 5,
      model: 'gpt-6.3-astra', effort: 'medium',
    },
  }, 10);
  const traces = reduceTraceGraphs(link([inst, revTurn, execTurn]));
  const treeGraph = traces.find(g => g.trace_id === 'tree:inst-time');
  const revNode = treeGraph.nodes.find(n => n.id === 'review_infer:inst-time:r1');
  assert.equal(revNode.started_at, ts(8));
  assert.equal(revNode.ended_at, endTs);
  assert.equal(revNode.llm_metrics.subturns.length, 1);
  assert.equal(revNode.llm_metrics.subturns[0].duration_ms, 1500);
  assert.equal(revNode.llm_metrics.subturns[0].started_at, expectedStart);
  assert.equal(revNode.llm_metrics.subturns[0].ended_at, endTs);

  const unboundGraph = traces.find(g => g.trace_id === 'unbound_stream');
  const execNode = unboundGraph.nodes.find(n => n.kind === 'exec_infer');
  assert.equal(execNode.started_at, expectedStart);
  assert.equal(execNode.ended_at, endTs);
  assert.equal(execNode.llm_metrics.subturns.length, 1);
  assert.equal(execNode.llm_metrics.subturns[0].duration_ms, 1500);
  assert.equal(execNode.llm_metrics.subturns[0].started_at, expectedStart);
  assert.equal(execNode.llm_metrics.subturns[0].ended_at, endTs);
});

test('metered timed-out review turn keeps billing and HARD_EXEC_FAIL without colliding with an immediate <2s retry review', () => {
  const replayFor = (allFacts, rawCounts) => {
    const linked = link(allFacts);
    const traces = reduceTraceGraphs(linked);
    const alerts = { active: traces.flatMap(g => g.alerts.active), closed: traces.flatMap(g => g.alerts.closed) };
    const facts = allFacts.filter(f => f.kind.startsWith('occ_') || f.kind.startsWith('ledger_'));
    const rollouts = allFacts.filter(f => f.kind.startsWith('codex_'));
    return {
      snapshot: { traces, alerts, raw_counts: rawCounts, accounted_counts: { ...rawCounts }, orphan_facts: linked.orphan_facts },
      linked, facts, rollouts,
    };
  };
  const rawCounts = {
    files: 1, instances: 1, reviews: 1, merges: 0, history_files: 0, history_reviews: 0,
    runs: 0, slice_rounds: 0, started_attempts: 0, delegations: 0, leases: 0,
    ledger_events: 2, ledger_turns: 2, agy_steps: 0, hooks: 0, occ_ops: 0,
  };
  const timeoutTurn = fact('ledger_turn', 'evt-rev-timeout', {
    event_id: 'evt-rev-timeout', action: 'turn_failed', provider: 'codex',
    exit_code: 124, is_anomaly: true, anomaly_type: 'TURN_TIMEOUT', turn_started: true,
    duration_ms: 4000,
    metrics: {
      policy_id: 'guard:rpc_roles.review.cow', branch: 'feat/rev',
      session_id: 'sess-rev-timeout', turn_id: 'turn-rev-timeout',
      input_tokens: 300, cached_input_tokens: 100, output_tokens: 40, reasoning_tokens: 20,
      model: 'gpt-6.3-astra', effort: 'high',
    },
  }, 5);

  // 1. Standalone timed-out review without any archived review record
  const unreviewedInst = instance('inst-rev', {
    target_ref: 'refs/heads/feat/rev', created_at: ts(0), reviews: [],
  });
  const soloCounts = { ...rawCounts, reviews: 0, ledger_events: 1, ledger_turns: 1 };
  const soloReplay = replayFor([unreviewedInst, timeoutTurn], soloCounts);
  assert.equal(soloReplay.snapshot.orphan_facts.length, 0);
  const soloAudit = auditReplay(soloReplay);
  assert.equal(soloAudit.dual_bill_ok, true);
  assert.equal(soloAudit.codex_root_turns, 1);
  const soloTree = soloReplay.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev');
  assert.equal(soloTree.bill.llm.input_tokens, 300);
  const soloFailNode = soloTree.nodes.find(n => n.id === 'event:evt-rev-timeout');
  assert.equal(soloFailNode.kind, 'review_infer');
  assert.equal(soloFailNode.status, 'failed');
  assert.equal(soloFailNode.detail_key, 'codex:sess-rev-timeout/turn-rev-timeout');
  assert.ok(soloTree.alerts.active.some(a => a.code === 'HARD_EXEC_FAIL' && a.node_id === 'event:evt-rev-timeout'));

  // 2. Immediate retry 1s later (within the 2s started_at tolerance window) succeeds and archives r1
  const archivedInst = instance('inst-rev', {
    target_ref: 'refs/heads/feat/rev', created_at: ts(0),
    gate_evidence: {
      instance_id: 'inst-rev', created_at: ts(0),
      review_times: { '/r1.json': { started_at: ts(6), ended_at: ts(9), preflight_gate_ms: 80, review_llm_ms: 2500 } },
    },
    reviews: [{
      round: 1, contract_version: 1, out_path: '/r1.json',
      reviewed_sha: 'a'.repeat(40), main_base_sha: 'b'.repeat(40),
      verdict: 'PASS', intent_aligned: true,
    }],
  });
  const okTurn = fact('ledger_turn', 'evt-rev-ok', {
    event_id: 'evt-rev-ok', action: 'turn_complete', provider: 'codex',
    exit_code: 0, is_anomaly: false, turn_started: true, duration_ms: 2500,
    metrics: {
      policy_id: 'guard:rpc_roles.review.cow', branch: 'feat/rev',
      session_id: 'sess-rev-ok', turn_id: 'turn-rev-ok',
      input_tokens: 450, cached_input_tokens: 200, output_tokens: 60, reasoning_tokens: 30,
      model: 'gpt-6.3-astra', effort: 'high',
    },
  }, 9);
  const retryReplay = replayFor([archivedInst, timeoutTurn, okTurn], rawCounts);
  assert.equal(retryReplay.snapshot.orphan_facts.length, 0);
  const retryAudit = auditReplay(retryReplay);
  assert.equal(retryAudit.dual_bill_ok, true);
  assert.equal(retryAudit.codex_root_turns, 2);
  const retryTree = retryReplay.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev');
  assert.equal(retryTree.bill.llm.input_tokens, 750);
  assert.equal(retryTree.bill.llm.output_tokens, 100);
  assert.ok(retryTree.alerts.active.some(a => a.code === 'HARD_EXEC_FAIL' && a.node_id === 'event:evt-rev-timeout'));
  const archivedNode = retryTree.nodes.find(n => n.id === 'review_infer:inst-rev:r1');
  assert.equal(archivedNode.status, 'passed');
  assert.equal(archivedNode.llm_metrics.input_tokens, 450);

  // 3. Independent auditMetering rejects forged orphaning of a metered failed review turn
  const tampered = structuredClone(soloReplay);
  tampered.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev').nodes =
    tampered.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev').nodes.filter(n => n.id !== 'event:evt-rev-timeout');
  tampered.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev').edges = [];
  tampered.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev').alerts.active = [];
  tampered.snapshot.traces.find(g => g.trace_id === 'tree:inst-rev').bill.llm = {
    input_tokens: null, cached_input_tokens: null, output_tokens: null, reasoning_tokens: null,
    queue_wait_ms: null, ttft_ms: null, decode_ms: null,
    step_count: 0, compaction_count: 0, subagent_spawns: 0, approval_green: 0, approval_red: 0, tier_retries: 0,
  };
  tampered.snapshot.accounted_counts.ledger_events = 0;
  tampered.snapshot.accounted_counts.ledger_turns = 0;
  tampered.snapshot.orphan_facts.push({
    fact_id: timeoutTurn.fact_id, source: timeoutTurn.source, reason_code: 'REVIEW_NOT_FOUND', candidate_count: 0,
  });
  assert.throws(() => auditReplay(tampered), /ORPHANED_METERED_TURN/);
});

test('same-step multi-tree parallel calls bill once in unbound_stream, emit non_billing_ref in both trees, and break neighbor adjacency', () => {
  const replayFor = (allFacts, counts) => {
    const rawCounts = {
      files: 0, instances: 0, reviews: 0, merges: 0, history_files: 0, history_reviews: 0,
      runs: 0, slice_rounds: 0, started_attempts: 0, delegations: 0, leases: 0,
      ledger_events: 0, ledger_turns: 0, agy_steps: 0, hooks: 0, occ_ops: 0,
      ...counts,
    };
    const linked = link(allFacts);
    const traces = reduceTraceGraphs(linked);
    const alerts = { active: traces.flatMap(g => g.alerts.active), closed: traces.flatMap(g => g.alerts.closed) };
    const facts = allFacts.filter(f => f.kind.startsWith('occ_') || f.kind.startsWith('ledger_'));
    const rollouts = allFacts.filter(f => f.kind.startsWith('codex_'));
    return {
      snapshot: { traces, alerts, raw_counts: rawCounts, accounted_counts: { ...rawCounts }, orphan_facts: linked.orphan_facts },
      linked, facts, rollouts,
    };
  };
  const treeA = instance('inst-alpha', { target_ref: 'refs/heads/feat/alpha', created_at: ts(0), contract: { base_ref: 'refs/heads/main' } });
  const treeB = instance('inst-beta', { target_ref: 'refs/heads/feat/beta', created_at: ts(0), contract: { base_ref: 'refs/heads/main' } });
  const ticketA = { instance_id: 'inst-alpha', run_id: 'run-alpha', slice_id: 'sa', lease_id: 'lease-alpha', generation: 1, state: 'ACTIVE' };
  const ticketB = { instance_id: 'inst-beta', run_id: 'run-beta', slice_id: 'sb', lease_id: 'lease-beta', generation: 1, state: 'ACTIVE' };
  const runA = fact('occ_run', 'run-alpha', {
    run_id: 'run-alpha', instance_id: 'inst-alpha', created_at: ts(1),
    slices: { sa: { generation: 1, lease: ticketA, rounds: [] } },
  }, 1);
  const runB = fact('occ_run', 'run-beta', {
    run_id: 'run-beta', instance_id: 'inst-beta', created_at: ts(1),
    slices: { sb: { generation: 1, lease: ticketB, rounds: [] } },
  }, 1);
  const coord = 'coord-dual-trees';
  const hdr = fact('agy_header', 'hdr-dual', { conv_id: coord, kind: 'coordinator', single_repo: true }, 0);
  const waitOp = (id, n) => fact('ledger_occ_op', id, { event_id: id, component: 'worktree_occ', action: 'wait' }, n);
  const meter = (step_index, n, tok) => fact('ledger_agy_step', `dm${step_index}`, {
    event_id: `dm${step_index}`, action: 'agy_response', provider: 'agy',
    conv_id: coord, step_index, step_ts: ts(n),
    metrics: { input_tokens: tok, cached_input_tokens: 0, output_tokens: 3 },
  }, n);
  const meta = (step_index, n, payload) => fact('agy_step_meta', `ds${step_index}`, {
    conv_id: coord, step_index, created_at: ts(n), ...payload,
  }, n);

  // Step 1: pure reasoning before parallel dual-tree wait
  // Step 2: parallel bbx_wait on both active trees (beta first, alpha second to catch order-dependent bugs!)
  // Step 3: pure reasoning between dual-tree wait and single-tree wait on alpha
  // Step 4: direct single-tree bbx_wait on alpha
  const facts = [
    treeA, treeB, runA, runB, hdr,
    waitOp('wait-beta', 2), waitOp('wait-alpha', 2), waitOp('wait-alpha-2', 4),
    meta(1, 1, { tools: [] }),
    meta(2, 2, {
      bbx_calls: [
        { server_name: 'bbx', tool_name: 'bbx_wait', ...ticketB, preflight_event_id: 'wait-beta', timed_out: false },
        { server_name: 'bbx', tool_name: 'bbx_wait', ...ticketA, preflight_event_id: 'wait-alpha', timed_out: false },
      ],
    }),
    meta(3, 3, { tools: [] }),
    meta(4, 4, { tool_name: 'bbx_wait', ...ticketA, preflight_event_id: 'wait-alpha-2', timed_out: false }),
    meter(1, 1, 10),
    meter(2, 2, 20),
    meter(3, 3, 30),
    meter(4, 4, 40),
  ];

  const replay = replayFor(facts, {
    instances: 2, runs: 2, slice_rounds: 0, started_attempts: 0,
    ledger_events: 7, occ_ops: 3, agy_steps: 4,
  });
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  assert.deepEqual(replay.linked.steps.map(s => [s.step_index, s.trace_id]), [
    [1, 'unbound_stream'],
    [2, 'unbound_stream'],
    [3, 'unbound_stream'],
    [4, 'tree:inst-alpha'],
  ]);

  const unbound = replay.snapshot.traces.find(g => g.trace_id === 'unbound_stream');
  const alphaGraph = replay.snapshot.traces.find(g => g.trace_id === 'tree:inst-alpha');
  const betaGraph = replay.snapshot.traces.find(g => g.trace_id === 'tree:inst-beta');
  assert.equal(unbound.bill.llm.input_tokens, 60);
  assert.equal(alphaGraph.bill.llm.input_tokens, 40);
  assert.equal(betaGraph.bill.llm.input_tokens, null);
  assert.equal(replay.snapshot.traces.reduce((sum, g) => sum + (g.bill.llm.input_tokens ?? 0), 0), 100);

  // Step 2 produces a non_billing_ref node + contract edge in BOTH delivery trees
  const step2FactId = 'dm2';
  const alphaRefs = alphaGraph.nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(step2FactId));
  const betaRefs = betaGraph.nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(step2FactId));
  assert.equal(alphaRefs.length, 1);
  assert.equal(betaRefs.length, 1);
  assert.ok(alphaGraph.edges.some(e => e.from === alphaRefs[0].id && e.to === 'branch_open:inst-alpha' && e.non_billing_ref));
  assert.ok(betaGraph.edges.some(e => e.from === betaRefs[0].id && e.to === 'branch_open:inst-beta' && e.non_billing_ref));

  // Direct-commit sub-branch without batches or reviews keeps traceable branch_open -> merge_commit artifact edge
  const directSubMerge = fact('occ_merge', 'm-direct-sub', {
    instance_id: 'inst-alpha--direct', parent_instance_id: 'inst-alpha',
    target_ref: 'refs/heads/feat/alpha--direct', dest_ref: 'refs/heads/feat/alpha',
    verified_sha: 'sha-direct-sub', main_after: 'sha-alpha-joined', run_ids: [],
    history: {
      instance_id: 'inst-alpha--direct', target_ref: 'refs/heads/feat/alpha--direct',
      verified_sha: 'sha-direct-sub', base_ref: 'refs/heads/feat/alpha',
      created_at: ts(1), merged_at: ts(5), reviews: [],
    },
  }, 5);
  const directSubReplay = replayFor([treeA, directSubMerge], { instances: 1, merges: 1, history_files: 1 });
  const directGraph = directSubReplay.snapshot.traces.find(g => g.trace_id === 'tree:inst-alpha');
  assert.ok(directGraph.edges.some(e =>
    e.from === 'branch_open:inst-alpha' && e.to === 'branch_open:inst-alpha--direct' && e.kind === 'subbranch'));
  assert.ok(directGraph.edges.some(e =>
    e.from === 'branch_open:inst-alpha--direct' && e.to === 'merge_commit:inst-alpha--direct' &&
    e.kind === 'reduce_join' && e.artifact_id === 'sha-direct-sub'));
});
