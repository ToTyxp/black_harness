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
