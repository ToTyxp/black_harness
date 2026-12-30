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

test('gate_only_skip review refresh pairs its anonymous hook, keeps intermediate coordinator billing, and guards spoofs', () => {
  const sha = 'e'.repeat(40);
  const inst = fact('occ_instance', 'inst', {
    instance_id: 'i', target_ref: 'refs/heads/feat/i', contract_version: 1, created_at: ts(0),
    reviews: [
      { ...review(1, 1, 'a'.repeat(40)), contract_version: 1, gate_only_refresh: false, review_mode: 'trunk_final' },
      { ...review(2, 3, sha), contract_version: 1, gate_only_refresh: true, review_mode: 'gate_only_skip' },
    ],
  }, 0);
  const mergeFact = fact('occ_merge', 'merge', {
    instance_id: 'i', target_ref: 'refs/heads/feat/i', dest_ref: 'refs/heads/main',
    verified_sha: sha, main_after: sha, merged_at: ts(10),
  }, 10);
  const hdr = fact('agy_header', 'hdr', { conv_id: 'coord', kind: 'coordinator', single_repo: false }, 0);
  const refreshCall = (patch = {}, stepIndex = 1, n = 4) => fact('agy_step_meta', `refresh-${stepIndex}`,
    Object.fromEntries(Object.entries({
      conv_id: 'coord', step_index: stepIndex, created_at: ts(n), tool_name: 'bbx_review',
      instance_id: 'i', call_branch: 'feat/i', round: 2, contract_version: 1, reviewed_sha: sha,
      verdict: 'PASS', intent_aligned: true, gate_only_refresh: true, ok: true, ...patch,
    }).filter(([, v]) => v !== undefined)), n);
  const anonHook = (id, n) => fact('ledger_hook', id, {
    event_id: id, component: 'runtime_hook', provider: 'agy', action: 'post_tool_bbx',
    conv_id: 'coord', workspace: repo, exit_code: 0,
  }, n);
  const mergeOp = fact('ledger_occ_op', 'merge-op', {
    event_id: 'merge-evt', component: 'worktree_occ', action: 'merge_main',
    verified_sha: sha, branch: 'feat/i', exit_code: 0,
  }, 9);
  const mergeCall = fact('agy_step_meta', 'merge-call', {
    conv_id: 'coord', step_index: 3, created_at: ts(9), tool_name: 'bbx_merge_main',
    preflight_event_id: 'merge-evt', instance_id: 'i', call_branch: 'feat/i',
    target_ref: 'refs/heads/feat/i', dest_ref: 'refs/heads/main', verified_sha: sha, ok: true,
  }, 9);
  const agyStep = (idx, n, tokens) => fact('ledger_agy_step', `step-${idx}`, {
    event_id: `step-${idx}`, provider: 'agy', action: 'agy_response',
    conv_id: 'coord', step_index: idx, step_ts: ts(n), metrics: { input_tokens: tokens, output_tokens: 2 },
  }, n);

  const physicalFacts = [
    inst, mergeFact,
    anonHook('anon-refresh', 5),
    agyStep(1, 4, 11),
    agyStep(2, 7, 23),
    mergeOp, agyStep(3, 9, 19),
  ];
  const baseFacts = [...physicalFacts, hdr, refreshCall(), mergeCall];
  const linked = link(baseFacts);
  const counts = {
    instances: 1, merges: 1, reviews: 2, history_reviews: 0, runs: 0, delegations: 0,
    slice_rounds: 0, started_attempts: 0, ledger_events: 5, ledger_turns: 0, agy_steps: 3, hooks: 1, occ_ops: 1,
  };
  const replay = {
    facts: physicalFacts,
    linked,
    snapshot: {
      traces: reduceTraceGraphs(linked), raw_counts: counts, accounted_counts: counts,
      orphan_facts: linked.orphan_facts,
    },
  };
  assert.deepEqual(replay.linked.steps.map(s => [s.step_index, s.trace_id]), [
    [1, 'tree:i'], [2, 'tree:i'], [3, 'tree:i'],
  ]);
  assert.deepEqual(replay.linked.grants.agy.get('coord').allowedSteps, new Set([1, 3]));
  const tree = replay.snapshot.traces.find(g => g.trace_id === 'tree:i');
  assert.equal(tree.bill.llm.input_tokens, 11 + 23 + 19);
  assert.equal(replay.snapshot.traces.find(g => g.trace_id === 'unbound_stream')?.bill.llm.input_tokens ?? null, null);
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // Multi-hook ambiguity after a single refresh call breaks interval billing onto unbound_stream.
  const twoHooks = link([...baseFacts, anonHook('anon-extra', 6)]);
  assert.equal(twoHooks.steps.find(s => s.step_index === 2).trace_id, 'unbound_stream');

  // Every required refresh corroboration field and single-claim invariant must hold.
  for (const invalidPatch of [
    { instance_id: 'other' },
    { round: 1 },
    { round: 3 },
    { reviewed_sha: 'f'.repeat(40) },
    { gate_only_refresh: false },
    { gate_only_refresh: undefined },
    { verdict: 'ISSUES_FOUND' },
    { call_branch: 'feat/other' },
    { ok: false },
  ]) {
    const bad = link([
      inst, mergeFact, hdr, refreshCall(invalidPatch), anonHook('anon-refresh', 5),
      agyStep(1, 4, 11), agyStep(2, 7, 23), mergeOp, mergeCall, agyStep(3, 9, 19),
    ]);
    assert.equal(bad.grants.agy.get('coord').allowedSteps.has(1), false);
    assert.equal(bad.steps.find(s => s.step_index === 2).trace_id, 'unbound_stream');
  }
  const duplicateClaim = link([...baseFacts, refreshCall({}, 4, 8)]);
  assert.equal(duplicateClaim.grants.agy.get('coord').allowedSteps.has(1), false);
  assert.equal(duplicateClaim.grants.agy.get('coord').allowedSteps.has(4), false);
});
