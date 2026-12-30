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

import { repo, ts, fact, instance, run, turn, link, graphs, local, review, replayOf } from './tracer_dag_helpers.mjs';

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

