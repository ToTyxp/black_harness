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

test('pre-start CONTEXT_NOT_FOUND worker turn_failed binds to round, alerts once on local_gate, and closes on rework', () => {
  const ctxFailEvt = fact('ledger_turn', 'evt-ctx-miss', {
    event_id: 'evt-ctx-miss', provider: 'codex', component: 'codex_runner', action: 'turn_failed',
    correlation_id: 'att-ctx-miss', lease_id: 'att-ctx-miss', exit_code: 1, is_anomaly: true,
    anomaly_type: 'TURN_EXEC_ERROR', reason: 'CONTEXT_NOT_FOUND', start_unknown: false,
    metrics: { policy_id: 'guard:rpc_roles.worker.readonly', authorized_attempt_ids: [],
      started_attempt_ids: [], unknown_attempt_ids: [] },
  }, 2);
  const failedRound = {
    round_id: 'r1', lease_id: 'l1', generation: 1, dispatch_kind: 'worker', state: 'finished',
    ok: false, reason: 'CONTEXT_NOT_FOUND', budget: { attempt_id: 'att-ctx-miss' }, attempt_states: {},
    turn: {
      ok: false, exit_code: 1, phase: 'context', reason: 'CONTEXT_NOT_FOUND', start_unknown: false,
      started_attempt_ids: [], preflight_event_id: 'evt-ctx-miss',
      metrics: { authorized_attempt_ids: [], started_attempt_ids: [], unknown_attempt_ids: [] },
    },
  };
  const reworkEvt = turn('evt-r2-ok', {
    policy_id: 'guard:rpc_roles.worker.readonly', correlation_id: 'att-r2',
    session_id: 'sess-r2', turn_id: 't-r2', input_tokens: 31, output_tokens: 8, reasoning_tokens: 3,
  }, 5);
  const reworkRound = {
    round_id: 'r2', lease_id: 'l2', generation: 2, dispatch_kind: 'worker', state: 'finished',
    ok: true, fence_ok: true, pinned_oid: 'b'.repeat(40),
    budget: { attempt_id: 'att-r2' }, attempt_states: { 'att-r2': 'started' },
    turn: {
      ok: true, exit_code: 0, worker_state: 'completed', session_id: 'sess-r2', turn_id: 't-r2',
      started_attempt_ids: ['att-r2'], preflight_event_id: 'evt-r2-ok',
      metrics: { authorized_attempt_ids: ['att-r2'], started_attempt_ids: ['att-r2'], unknown_attempt_ids: [] },
    },
    verify: { ok: true, exec_ms: 4 },
  };

  // 1. Before rework: bound to r1 on delivery tree, zero air worker_infer node, single HARD_EXEC_FAIL on local_gate
  const before = replayOf([instance(), run('ctx-run', { s: { generation: 1, rounds: [failedRound] } }), ctxFailEvt], {
    instances: 1, runs: 1, slice_rounds: 1, started_attempts: 0, ledger_events: 1, ledger_turns: 1,
  });
  assert.deepEqual(before.linked.events[0].bound_round, { run_id: 'ctx-run', slice_id: 's', round_id: 'r1' });
  assert.deepEqual(before.linked.runs.get('ctx-run').rounds[0].failure_event_ids, ['evt-ctx-miss']);
  assert.deepEqual(before.linked.runs.get('ctx-run').rounds[0].audit_event_ids, []);
  const beforeTree = before.snapshot.traces.find(g => g.trace_id === 'tree:i');
  assert.equal(beforeTree.nodes.some(n => n.id === 'worker_infer:ctx-run:s:r1'), false);
  assert.ok(beforeTree.nodes.some(n => n.id === 'event:evt-ctx-miss' && n.exec_kind === 'det'));
  assert.deepEqual(before.snapshot.traces.flatMap(g => g.alerts.active.map(a => [a.code, a.node_id])),
    [['HARD_EXEC_FAIL', 'local_gate:ctx-run:s:r1']]);
  assert.equal(auditReplay(before).dual_bill_ok, true);

  // 2. After rework: active alerts clear completely and r1's local_gate alert moves to closed
  const after = replayOf([
    instance(),
    run('ctx-run', { s: { generation: 2, rounds: [failedRound, reworkRound] } }),
    ctxFailEvt,
    reworkEvt,
  ], {
    instances: 1, runs: 1, slice_rounds: 2, started_attempts: 1, ledger_events: 2, ledger_turns: 2,
  });
  assert.deepEqual(after.snapshot.traces.flatMap(g => g.alerts.active), []);
  assert.deepEqual(after.snapshot.traces.flatMap(g => g.alerts.closed.map(a => [a.code, a.node_id])),
    [['HARD_EXEC_FAIL', 'local_gate:ctx-run:s:r1']]);
  assert.equal(after.snapshot.traces.find(g => g.trace_id === 'tree:i').bill.llm.input_tokens, 31);
  assert.equal(auditReplay(after).dual_bill_ok, true);

  // 3. Ambiguity guard: two rounds claiming the same preflight_event_id fail closed without binding
  const ambig = link([
    instance(),
    run('ctx-run', { s: { rounds: [failedRound, { ...failedRound, round_id: 'r2' }] } }),
    ctxFailEvt,
  ]);
  assert.equal(ambig.events[0].bound_round, undefined);
});
