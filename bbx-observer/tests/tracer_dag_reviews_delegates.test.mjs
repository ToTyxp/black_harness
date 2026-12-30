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

  // Direct-commit trunk entering review without batches keeps traceable branch_open -> review_preflight:r1
  // and direct-commit / base-refresh follow-up review r2 chains review_infer:r1 -> review_preflight:r2
  // (including when prior_reviewed_sha lives in complete validated review_evidence; incomplete indexes are ignored)
  const directReviewedTrunk = instance('inst-direct-trunk', {
    target_ref: 'refs/heads/feat/direct-trunk', created_at: ts(0), contract: { base_ref: 'refs/heads/main' },
    reviews: [
      { ...review(1, 6, 'sha-direct-trunk-1', 'ISSUES_FOUND'), main_base_sha: 'main-0', contract_version: 1 },
      { ...review(2, 9, 'sha-direct-trunk-2', 'PASS'), main_base_sha: 'main-0', contract_version: 1 },
    ],
    review_evidence: {
      1: {
        reviewed_sha: 'sha-direct-trunk-1', main_base_sha: 'main-0', contract_version: 1,
        review_mode: 'trunk_final',
      },
      2: {
        reviewed_sha: 'sha-direct-trunk-2', main_base_sha: 'main-0', contract_version: 1,
        prior_reviewed_sha: 'sha-direct-trunk-1', review_mode: 'trunk_final',
      },
    },
  });
  const directTrunkReplay = replayFor([directReviewedTrunk], { instances: 1, reviews: 2 });
  const directTrunkGraph = directTrunkReplay.snapshot.traces.find(g => g.trace_id === 'tree:inst-direct-trunk');
  assert.ok(directTrunkGraph.edges.some(e =>
    e.from === 'branch_open:inst-direct-trunk' && e.to === 'review_preflight:inst-direct-trunk:r1' &&
    e.kind === 'reduce_join' && e.artifact_id === 'sha-direct-trunk-1'));
  assert.ok(directTrunkGraph.edges.some(e =>
    e.from === 'review_infer:inst-direct-trunk:r1' && e.to === 'review_preflight:inst-direct-trunk:r2' &&
    e.kind === 'reduce_join' && e.artifact_id === 'sha-direct-trunk-2'));

  const partialEvidenceTrunk = instance('inst-partial-evidence', {
    target_ref: 'refs/heads/feat/partial-evidence', created_at: ts(0), contract: { base_ref: 'refs/heads/main' },
    reviews: [
      { ...review(1, 6, 'sha-pe-1', 'ISSUES_FOUND'), main_base_sha: 'main-0', contract_version: 1 },
      { ...review(2, 9, 'sha-pe-2', 'PASS'), main_base_sha: 'main-0', contract_version: 1 },
    ],
    review_evidence: {
      2: {
        reviewed_sha: 'sha-pe-2', main_base_sha: 'main-0', contract_version: 1,
        prior_reviewed_sha: 'sha-pe-1', review_mode: 'trunk_final',
      },
    },
  });
  const partialGraph = replayFor([partialEvidenceTrunk], { instances: 1, reviews: 2 })
    .snapshot.traces.find(g => g.trace_id === 'tree:inst-partial-evidence');
  assert.ok(!partialGraph.edges.some(e => e.to === 'review_preflight:inst-partial-evidence:r2' && e.kind === 'reduce_join'));
});
