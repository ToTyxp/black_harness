import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFileSync, chmodSync, linkSync, mkdirSync, renameSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fixture } from './fixture.mjs';
import { createHash } from 'node:crypto';
import { deflateSync } from 'node:zlib';
import { readAncestors } from '../vault.mjs';
import { ingestLedger } from '../ingestors.mjs';
import { readDetail } from '../reader.mjs';
import { MAX_JSONL_LINE_BYTES, ACTIVE_WINDOW_HOURS, INACTIVE_HIDE_HOURS } from '../config.mjs';
import { CanonicalFact, FlowNode, FlowEdge, DualBill, HardAlert, OrphanFact, assertTopologicalDag,
  projectPoolLive, QueryError, publicError } from '../projection.mjs';
import { ByteBudgetLru, JsonlTailCursor, decode, probePid, read, resolveRepository } from '../vault.mjs';
import { authenticate, transcriptLines } from '../lock.mjs';
import { correlateFacts } from '../correlator.mjs';
import { createTraceCaches, headerAt, indexCodexRollouts, ingestAgySteps, reviewDetail,
  sliceAgyTrajectory, sliceCodexTrajectory } from '../traces.mjs';

const jsonl = rows => rows.map(row => JSON.stringify(row)).join('\n');
const msg = (type, turn_id, fields = {}) => ({ type: 'event_msg', payload: { type, turn_id, ...fields } });
const meta = (id, spawn) => ({ type: 'session_meta', payload: { id, cwd: '/repo', cli_version: '0.179.0',
  source: spawn ? { subagent: { thread_spawn: spawn } } : 'cli' } });
const rollout = (dir, id) => join(dir, 'codex-home/sessions/2026/01/01/rollout-2026-01-01T00-00-00-' + id + '.jsonl');


test('forked Codex 0.179.0 subagent rollouts skip inherited pre-fork history and link SubAgentActivity', async t => {
  const { dir, save, repo } = fixture(t), caches = createTraceCaches();
  save(rollout(dir, 'root0179'), jsonl([
    { ordinal: 0, timestamp: '2026-01-01T00:00:00.000Z', ...meta('root0179') },
    { ordinal: 1, timestamp: '2026-01-01T00:00:01.000Z',
      ...msg('task_started', 'parent-turn', { root_turn_id: 'parent-turn',
        turn_attribution: { turn_id: 'parent-turn', parent_turn_id: null, root_turn_id: 'parent-turn' } }) },
    { ordinal: 2, timestamp: '2026-01-01T00:00:02.000Z', ...msg('item_completed', 'parent-turn', {
      item: { type: 'SubAgentActivity', id: 'call_spawn_1', kind: 'started',
        agent_thread_id: 'child0179', agent_path: '/root/dag' } }) },
    { ordinal: 3, timestamp: '2026-01-01T00:00:05.000Z', ...msg('item_completed', 'parent-turn', {
      item: { type: 'SubAgentActivity', id: 'subagent-completed-child-turn', kind: 'completed',
        agent_thread_id: 'child0179', agent_path: '/root/dag' } }) },
    { ordinal: 4, timestamp: '2026-01-01T00:00:06.000Z', ...msg('task_complete', 'parent-turn') },
  ]));
  save(rollout(dir, 'child0179'), jsonl([
    { ordinal: 0, timestamp: '2026-01-01T00:00:02.000Z', type: 'session_meta', payload: {
      id: 'child0179', session_id: 'root0179', forked_from_id: 'root0179', parent_thread_id: 'root0179',
      cwd: '/repo', cli_version: '0.179.0', subagent_history_start_ordinal: 4,
      source: { subagent: { thread_spawn: { parent_thread_id: 'root0179', depth: 1, agent_path: '/root/dag' } } } } },
    { ordinal: 1, timestamp: '2026-01-01T00:00:00.000Z', ...meta('root0179') },
    { ordinal: 2, timestamp: '2026-01-01T00:00:01.000Z', ...msg('task_started', 'parent-turn', { root_turn_id: 'parent-turn' }) },
    { ordinal: 3, timestamp: '2026-01-01T00:00:02.000Z', ...msg('turn_aborted', 'parent-turn', { reason: 'interrupted' }) },
    { ordinal: 4, timestamp: '2026-01-01T00:00:02.100Z', ...msg('task_started', 'child-turn', {
      root_turn_id: 'parent-turn',
      turn_attribution: { turn_id: 'child-turn', parent_turn_id: 'parent-turn', root_turn_id: 'parent-turn' } }) },
    { ordinal: 5, timestamp: '2026-01-01T00:00:03.000Z', type: 'token_usage_record', payload: {
      thread_id: 'child0179', turn_id: 'child-turn', root_turn_id: 'parent-turn', response_id: 'resp_1',
      usage: { input_tokens: 120, cached_input_tokens: 80, output_tokens: 15, reasoning_output_tokens: 6 } } },
    { ordinal: 6, timestamp: '2026-01-01T00:00:03.200Z', type: 'token_usage_record', payload: {
      thread_id: 'child0179', turn_id: 'child-turn', root_turn_id: 'parent-turn', response_id: 'resp_1',
      usage: { input_tokens: 120, cached_input_tokens: 80, output_tokens: 15, reasoning_output_tokens: 6 } } },
    { ordinal: 7, timestamp: '2026-01-01T00:00:04.600Z', ...msg('task_complete', 'child-turn', {
      root_turn_id: 'parent-turn', last_agent_message: 'done' }) },
  ]));
  const cold = await indexCodexRollouts(caches);
  const warm = await indexCodexRollouts(caches);
  assert.deepEqual(warm, cold);
  const parentSpan = cold.find(f => f.kind === 'codex_turn_span' && f.payload.session_id === 'root0179');
  assert.deepEqual(parentSpan.payload.child_turns, [{
    session_id: 'child0179', turn_id: 'child-turn',
    input_tokens: 120, cached_input_tokens: 80, output_tokens: 15, reasoning_tokens: 6, duration_ms: 2500,
  }]);
  const childSpans = cold.filter(f => f.kind === 'codex_turn_span' && f.payload.session_id === 'child0179');
  assert.deepEqual(childSpans.map(f => f.payload.turn_id), ['child-turn']);
  const linked = correlateFacts({ repo, facts: cold, live_turns: [{ repo, session_id: 'root0179', turn_id: 'parent-turn' }] });
  assert.deepEqual([...linked.grants.codex.get('child0179').allowedTurnIds], ['child-turn']);
  const sliced = await sliceCodexTrajectory('child0179', null, linked.grants.codex.get('child0179'), caches);
  assert.equal(sliced.unattributed_steps, 0);
  assert.deepEqual(sliced.steps.map(s => [s.kind, s.turn_id]), [
    ['task_started', 'child-turn'], ['token_usage_record', 'child-turn'],
    ['token_usage_record', 'child-turn'], ['task_complete', 'child-turn'],
  ]);

  // Growing distinct child response_ids must be accounted in ByteBudgetLru weight and evict under tight budgets
  const baseBytes = caches.rollouts.bytes;
  assert.ok(baseBytes > 0);
  const manyResponses = Array.from({ length: 18 }, (_, i) => ({
    ordinal: 8 + i, timestamp: '2026-01-01T00:00:05.000Z', type: 'token_usage_record',
    payload: {
      thread_id: 'child0179', turn_id: 'child-turn', root_turn_id: 'parent-turn',
      response_id: `resp_extra_${String(i).padStart(3, '0')}_${'x'.repeat(24)}`,
      usage: { input_tokens: 1, cached_input_tokens: 0, output_tokens: 1, reasoning_output_tokens: 1 },
    },
  }));
  appendFileSync(rollout(dir, 'child0179'), '\n' + jsonl(manyResponses));
  const afterMany = await indexCodexRollouts(caches);
  assert.ok(caches.rollouts.bytes > baseBytes + 400);
  const afterManyCold = await indexCodexRollouts(createTraceCaches());
  assert.deepEqual(afterMany, afterManyCold);
  const fullSize = caches.rollouts.size;
  const tightLimit = caches.rollouts.bytes - 120;
  const tightRollouts = new ByteBudgetLru(tightLimit);
  await indexCodexRollouts({ ...createTraceCaches(), rollouts: tightRollouts });
  assert.ok(tightRollouts.bytes <= tightLimit);
  assert.ok(tightRollouts.size < fullSize);
});

test('locked squad lead keeps lock billing after compound host commands and unverified BBX shell lines', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const path = join(dir, '.gemini/antigravity/brain/lead/.system_generated/logs/transcript.jsonl');
  const lockRow = { type: 'USER_INPUT', created_at: ts, content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=${repo}]` };
  const cmd = (step_index, line) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: at(step_index),
    content: 'lead note', tool_calls: [{ name: 'run_command', args: { CommandLine: line } }] });
  const planStep = step_index => ({ type: 'PLANNER_RESPONSE', step_index, created_at: at(step_index),
    content: 'lead follow-up', tool_calls: [] });
  const baseFacts = (...indices) => [
    { kind: 'occ_instance', source: 'occ', fact_id: 'inst', repo, ts, payload: {
      instance_id: 'i', created_at: ts, target_ref: 'refs/heads/feat/ui', reviews: [] } },
    ...indices.map(index => ({ kind: 'ledger_agy_step', source: 'ledger', fact_id: `s${index}`, repo, ts: at(index),
      payload: { event_id: `e${index}`, provider: 'agy', action: 'agy_response', conv_id: 'lead',
        step_index: index, step_ts: at(index), metrics: { input_tokens: 10 } } })),
  ];
  // 1. Ordinary compound host command allowed by security_guard (cd inside && cat ../local.txt)
  save(path, jsonl([lockRow, cmd(1, 'cd inside && cat ../local.txt'), planStep(2)]));
  const ordinary = await ingestAgySteps('lead', { repo, singleRepo: true,
    stepRepos: new Map([[1, repo], [2, repo]]) }, caches);
  assert.equal(ordinary[0].payload.single_repo, true);
  assert.equal(ordinary[0].payload.boundary_steps, undefined);
  const linkedOrdinary = correlateFacts({ repo, facts: [...ordinary, ...baseFacts(1, 2)] });
  assert.equal(linkedOrdinary.grants.agy.get('lead').full, true);
  assert.deepEqual(linkedOrdinary.steps.map(s => [s.step_index, s.trace_id, s.lead]), [
    [1, 'tree:i', true], [2, 'tree:i', true],
  ]);
  // 2. Insufficient body auth (bbx status without literal repo) withholds prose, keeps lock for step 2
  save(path, jsonl([lockRow, cmd(1, 'bbx status'), planStep(2)]));
  const unverified = await ingestAgySteps('lead', { repo, singleRepo: true,
    stepRepos: new Map([[1, repo], [2, repo]]) }, caches);
  assert.equal(unverified[0].payload.single_repo, false);
  assert.deepEqual(unverified[0].payload.boundary_steps, [1]);
  assert.equal(unverified[0].payload.conflict_steps, undefined);
  const linkedUnverified = correlateFacts({ repo, facts: [...unverified, ...baseFacts(1, 2)] });
  assert.equal(linkedUnverified.grants.agy.get('lead').full, false);
  assert.deepEqual(linkedUnverified.steps.map(s => [s.step_index, s.trace_id, s.lead]), [
    [1, 'unbound_stream', false], [2, 'tree:i', true],
  ]);
  // 3. Proven cross-repo conflict revokes the lock from that step onward
  save(path, jsonl([lockRow, cmd(1, 'bbx status /foreign'), planStep(2)]));
  const conflicted = await ingestAgySteps('lead', { repo, singleRepo: true,
    stepRepos: new Map([[1, repo], [2, repo]]) }, caches);
  assert.deepEqual(conflicted[0].payload.conflict_steps, [1]);
  const linkedConflict = correlateFacts({ repo, facts: [...conflicted, ...baseFacts(1, 2)] });
  assert.deepEqual(linkedConflict.steps.map(s => [s.step_index, s.trace_id, s.lead]), [
    [1, 'unbound_stream', false], [2, 'unbound_stream', false],
  ]);
});

test('review detail validates both roots, pending links and verdict identity', async t => {
  const { dir, save } = fixture(t);
  const report = { verdict: 'PASS', intent_aligned: true };
  for (const base of [dir, join(dir, '.gemini/antigravity/brain/c/scratch')]) {
    const folder = join(base, 'bbx-reviews/i'), out_path = join(folder, 'r1.json');
    save(out_path, report);
    chmodSync(out_path, 0o400);
    linkSync(out_path, join(folder, '.r1.json.pending'));
    const review = { ...report, round: 1, out_path };
    assert.deepEqual(JSON.parse((await reviewDetail('i', review)).report), report);
    await assert.rejects(reviewDetail('i', { ...review, intent_aligned: false }), /INVALID_REPORT/);
    await assert.rejects(reviewDetail('i', { ...review, out_path: join(dir, 'r1.json') }), /INVALID_DETAIL/);
  }
});

test('real successful bbx_review receipt with empty reason and MCP error receipt both keep delivery-tree billing and summaries', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const sha = 'd'.repeat(40);
  const path = join(dir, '.gemini/antigravity/brain/rev-ok/.system_generated/logs/transcript.jsonl');
  const reviewCall = (step_index, id) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: at(step_index),
    content: 'private review prose', tool_calls: [{ id, name: 'call_mcp_tool', arguments: JSON.stringify({
      ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_review', Arguments: JSON.stringify({ repo, branch: 'feat/ui' }) }) }] });
  const gateErrorPayload = JSON.stringify({
    repo_head_sha: sha, instance_id: 'i', ok: false, preflight_gate_ms: 1200,
    exit_code: 124, reason: 'REVIEW_GATE_FAILED', preflight_event_id: 'evt_gate_1',
  });
  const okPayload = JSON.stringify({
    repo_head_sha: sha, instance_id: 'i', ok: true, exit_code: 0, session_id: 'rev-sess-1',
    review_llm_ms: 8500, summary: 'private review summary', reason: '', detail: '',
    preflight_event_id: 'evt_rev_1', round: 1, contract_version: 1, reviewed_sha: sha,
    verdict: 'ISSUES_FOUND', intent_aligned: false, gate_only_refresh: false,
  });
  save(path, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'run review' },
    reviewCall(1, 'c1'),
    { type: 'GENERIC', tool_call_id: 'c1', status: 'ERROR', error: gateErrorPayload,
      content: gateErrorPayload.slice(0, 40) + '\n<truncated 120 bytes>\n', truncated_fields: ['content'] },
    reviewCall(2, 'c2'),
    { type: 'GENERIC', tool_call_id: 'c2', content: okPayload },
  ]));
  const agyFacts = await ingestAgySteps('rev-ok', {
    repo, singleRepo: false, stepRepos: new Map([[1, repo], [2, repo]]),
    receipts: new Map([['evt_gate_1', true], ['evt_rev_1', true]]),
  }, caches);
  assert.equal(agyFacts[0].payload.boundary_steps, undefined);
  assert.equal(agyFacts.length, 3);
  const facts = [
    ...agyFacts,
    { kind: 'occ_instance', source: 'occ', fact_id: 'inst-i', repo, ts, payload: {
      instance_id: 'i', contract_version: 1, created_at: ts, target_ref: 'refs/heads/feat/ui',
      reviews: [{ round: 1, contract_version: 1, reviewed_sha: sha, verdict: 'ISSUES_FOUND',
        intent_aligned: false, gate_only_refresh: false, review_mode: 'trunk_final',
        started_at: at(1), ended_at: at(3) }] } },
    { kind: 'ledger_occ_op', source: 'ledger', fact_id: 'op-gate', repo, ts: at(1), payload: {
      event_id: 'evt_gate_1', action: 'review_gate_failed', component: 'bbx_cli', instance_id: 'i', exit_code: 124 } },
    { kind: 'ledger_turn', source: 'ledger', fact_id: 'turn-rev', repo, ts: at(2), payload: {
      event_id: 'evt_rev_1', preflight_event_id: 'evt_rev_1', provider: 'codex', action: 'turn_complete',
      turn_started: true, session_id: 'rev-sess-1', turn_id: 'rev-turn-1', instance_id: 'i', branch: 'feat/ui',
      metrics: { policy_id: 'guard:rpc_roles.review.cow', input_tokens: 40, output_tokens: 10, reasoning_tokens: 5 } } },
    { kind: 'ledger_agy_step', source: 'ledger', fact_id: 's1', repo, ts: at(1), payload: {
      event_id: 'e1', provider: 'agy', action: 'agy_response', conv_id: 'rev-ok', step_index: 1, step_ts: at(1),
      metrics: { input_tokens: 15 } } },
    { kind: 'ledger_agy_step', source: 'ledger', fact_id: 's2', repo, ts: at(2), payload: {
      event_id: 'e2', provider: 'agy', action: 'agy_response', conv_id: 'rev-ok', step_index: 2, step_ts: at(2),
      metrics: { input_tokens: 25 } } },
  ];
  const linked = correlateFacts({ repo, facts });
  assert.deepEqual(linked.steps.map(s => [s.step_index, s.trace_id]), [[1, 'tree:i'], [2, 'tree:i']]);
  const grant = linked.grants.agy.get('rev-ok');
  assert.deepEqual(grant.allowedSteps, new Set([1, 2]));
  const detail = await sliceAgyTrajectory('rev-ok', grant, caches);
  assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_review'], [2, 'bbx_review']]);
  assert.doesNotMatch(JSON.stringify(detail), /private review/);
});

test('multi-dispatch from one parent turn to one child thread links all child turns without inflating parent bill', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const parentPath = rollout(dir, 'p-multi'), childPath = rollout(dir, 'c-multi');
  save(parentPath, jsonl([
    meta('p-multi'),
    msg('task_started', 'pt1', { started_at_ms: 1000 }),
    msg('token_usage_record', 'pt1', { response_id: 'pr1', usage: { input_tokens: 80, output_tokens: 20, reasoning_output_tokens: 10 } }),
    msg('item_completed', 'pt1', { item: { type: 'collabAgentToolCall', tool: 'spawnAgent', receiver_thread_ids: ['c-multi'] } }),
  ]));
  save(childPath, jsonl([
    meta('c-multi', { parent_thread_id: 'p-multi', depth: 1, agent_role: 'explorer' }),
    { ...msg('task_started', 'ct1', { turn_attribution: { parent_turn_id: 'pt1', root_turn_id: 'pt1' } }), timestamp: '2026-01-01T00:00:01.000Z' },
    msg('token_usage_record', 'ct1', { usage: { input_tokens: 30, output_tokens: 7, reasoning_output_tokens: 3 } }),
    { ...msg('task_complete', 'ct1', { last_agent_message: 'first child turn' }), timestamp: '2026-01-01T00:00:02.000Z' },
  ]));
  // Before second round: ct1 is linked and authorized
  const beforeCold = await indexCodexRollouts(caches);
  assert.deepEqual(await indexCodexRollouts(caches), beforeCold);
  const beforeSpan = beforeCold.find(f => f.kind === 'codex_turn_span' && f.payload.session_id === 'p-multi');
  assert.deepEqual(beforeSpan.payload.child_turns.map(c => c.turn_id), ['ct1']);
  const beforeLinked = correlateFacts({ repo, facts: beforeCold, live_turns: [{ repo, session_id: 'p-multi', turn_id: 'pt1' }] });
  assert.deepEqual([...beforeLinked.grants.codex.get('c-multi').allowedTurnIds], ['ct1']);
  // Append sendInput + second child turn ct2 on the same parent turn pt1
  appendFileSync(parentPath, '\n' + jsonl([
    msg('item_completed', 'pt1', { item: { type: 'collabAgentToolCall', tool: 'sendInput', receiver_thread_ids: ['c-multi'] } }),
    msg('task_complete', 'pt1', { completed_at_ms: 5000 }),
  ]) + '\n');
  appendFileSync(childPath, '\n' + jsonl([
    { ...msg('task_started', 'ct2', { turn_attribution: { parent_turn_id: 'pt1', root_turn_id: 'pt1' } }), timestamp: '2026-01-01T00:00:03.000Z' },
    msg('token_usage_record', 'ct2', { usage: { input_tokens: 45, output_tokens: 9, reasoning_output_tokens: 4 } }),
    { ...msg('task_complete', 'ct2', { last_agent_message: 'second child turn' }), timestamp: '2026-01-01T00:00:04.500Z' },
  ]) + '\n');
  const afterWarm = await indexCodexRollouts(caches);
  const afterCold = await indexCodexRollouts();
  assert.deepEqual(afterWarm, afterCold);
  const afterSpan = afterWarm.find(f => f.kind === 'codex_turn_span' && f.payload.session_id === 'p-multi');
  assert.deepEqual(afterSpan.payload.child_turns, [
    { session_id: 'c-multi', turn_id: 'ct1', input_tokens: 30, output_tokens: 7, reasoning_tokens: 3, duration_ms: 1000 },
    { session_id: 'c-multi', turn_id: 'ct2', input_tokens: 45, output_tokens: 9, reasoning_tokens: 4, duration_ms: 1500 },
  ]);
  const execFact = { kind: 'ledger_turn', source: 'ledger', fact_id: 'exec-pt1', repo, ts, payload: {
    event_id: 'exec-pt1', provider: 'codex', action: 'turn_complete', turn_started: true,
    session_id: 'p-multi', turn_id: 'pt1', duration_ms: 4000,
    metrics: { policy_id: 'guard:rpc_roles.exec.readonly', input_tokens: 80, output_tokens: 20, reasoning_tokens: 10 } } };
  const afterLinked = correlateFacts({ repo, facts: [...afterWarm, execFact] });
  assert.deepEqual([...afterLinked.grants.codex.get('c-multi').allowedTurnIds], ['ct1', 'ct2']);
  const { reduceTraceGraphs } = await import('../reducer.mjs');
  const [graph] = reduceTraceGraphs(afterLinked);
  // Parent DualBill.llm reflects only the root turn (80/20/10), never double-billing ct1/ct2
  assert.equal(graph.bill.llm.input_tokens, 80);
  assert.equal(graph.bill.llm.output_tokens, 20);
  assert.equal(graph.bill.llm.reasoning_tokens, 10);
  const execNode = graph.nodes.find(n => n.kind === 'exec_infer');
  assert.deepEqual(execNode.llm_metrics.child_turns.map(c => [c.turn_id, c.input_tokens]), [['ct1', 30], ['ct2', 45]]);
  // Extra unsolicited third child turn without a third parent call withholds ambiguous unkeyed turns
  appendFileSync(childPath, jsonl([
    { ...msg('task_started', 'ct3', { turn_attribution: { parent_turn_id: 'pt1', root_turn_id: 'pt1' } }), timestamp: '2026-01-01T00:00:05.000Z' },
    { ...msg('task_complete', 'ct3'), timestamp: '2026-01-01T00:00:05.500Z' },
  ]) + '\n');
  const over = await indexCodexRollouts(caches);
  assert.deepEqual(over.find(f => f.kind === 'codex_turn_span' && f.payload.session_id === 'p-multi').payload.child_turns, []);
});

test('detail buffer preserves chronological step order across head-to-tail boundary and cliTool accepts quoted JSON arrays', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  // 1. Mixed-length consecutive steps crossing 128 KiB headLimit never invert request/receipt order
  //    (both < 1 MiB without truncation and > 1 MiB with elision)
  const orderPath = join(dir, '.gemini/antigravity/brain/order-check/.system_generated/logs/transcript.jsonl');
  const lockRow = { type: 'USER_INPUT', created_at: ts, content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=${repo}]` };
  const medium = 'm'.repeat(3900);
  const rows = [lockRow];
  // 32 medium steps (~127.7 KiB of 131,072B headLimit), then a 4000B request crossing 128 KiB, then a short 40B follow-up
  for (let i = 1; i <= 32; i++) {
    rows.push({ type: 'PLANNER_RESPONSE', step_index: i, created_at: at(i), content: `seq-${String(i).padStart(4, '0')}-${medium}` });
  }
  rows.push({ type: 'PLANNER_RESPONSE', step_index: 33, created_at: at(33), content: `seq-0033-request-${'q'.repeat(3950)}` });
  rows.push({ type: 'USER_INPUT', created_at: at(34), content: 'seq-0034-short-receipt' });
  save(orderPath, jsonl(rows));
  const nonTruncated = await sliceAgyTrajectory('order-check', { full: true, allowedSteps: new Set() }, caches);
  assert.equal(nonTruncated.truncated, false);
  const nonTruncSeqs = nonTruncated.steps.slice(1).map(s => Number(/seq-(\d{4})/.exec(s.summary)[1]));
  assert.deepEqual(nonTruncSeqs, [...nonTruncSeqs].sort((a, b) => a - b));
  assert.equal(nonTruncSeqs.at(-2), 33);
  assert.equal(nonTruncSeqs.at(-1), 34);

  // Append more mixed-length steps to exceed 1 MiB and confirm head + elided + tail remain strictly ordered
  const extra = [];
  for (let i = 35; i <= 580; i++) {
    const body = i % 2 === 0 ? 'r'.repeat(3900) : 's';
    extra.push({ type: 'PLANNER_RESPONSE', step_index: i, created_at: at(i), content: `seq-${String(i).padStart(4, '0')}-${body}` });
  }
  appendFileSync(orderPath, '\n' + jsonl(extra) + '\n');
  const truncated = await sliceAgyTrajectory('order-check', { full: true, allowedSteps: new Set() }, caches);
  assert.equal(truncated.truncated, true);
  const elidedIdx = truncated.steps.findIndex(s => s.kind === 'elided');
  assert.ok(elidedIdx > 1);
  // Step 33 crossed headLimit into tail and was evicted; step 34 must NOT have leaked backward into head!
  const headSeqs = truncated.steps.slice(1, elidedIdx).map(s => Number(/seq-(\d{4})/.exec(s.summary)[1]));
  const tailSeqs = truncated.steps.slice(elidedIdx + 1).map(s => Number(/seq-(\d{4})/.exec(s.summary)[1]));
  assert.deepEqual(headSeqs, Array.from({ length: 32 }, (_, i) => i + 1));
  assert.ok(tailSeqs[0] > 34);
  assert.equal(tailSeqs.at(-1), 580);
  assert.deepEqual(tailSeqs, [...tailSeqs].sort((a, b) => a - b));

  // Same head->tail boundary ordering check on Codex rollout trajectory
  const codexOrderPath = rollout(dir, 'codex-order');
  const codexRows = [meta('codex-order'), msg('task_started', 't-ord')];
  for (let i = 1; i <= 750; i++) {
    codexRows.push(msg('item_completed', 't-ord', { item: { type: 'tool_' + String(i).padStart(4, '0'),
      tool: 'n_' + 'x'.repeat(i === 710 ? 110 : 90), started_at_ms: i * 10, completed_at_ms: i * 10 + 5 } }));
  }
  codexRows.push(msg('task_complete', 't-ord', { last_agent_message: 'done' }));
  save(codexOrderPath, jsonl(codexRows));
  await indexCodexRollouts(caches);
  const codexSliced = await sliceCodexTrajectory('codex-order', 't-ord', { allowedTurnIds: new Set(['t-ord']) }, caches);
  const ordinals = codexSliced.steps.filter(s => s.ordinal != null).map(s => s.ordinal);
  assert.deepEqual(ordinals, [...ordinals].sort((a, b) => a - b));

  // 2. cliTool supports single/double-quoted JSON array literals (--slices / --lease-ids) while rejecting unquoted brackets
  const cliPath = join(dir, '.gemini/antigravity/brain/cli-json/.system_generated/logs/transcript.jsonl');
  const cliRows = [
    lockRow,
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), tool_calls: [{ name: 'run_command',
      args: { CommandLine: `bbx submit "${repo}" --branch feat/ui --request-id req1 --verify-cmd "npm test" --slices '[{"slice_id":"s1","scope":{"allowed":["src/**"]}}]'` } }] },
    { type: 'GENERIC', content: JSON.stringify({ run_id: 'r1' }) },
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), tool_calls: [{ name: 'run_command',
      args: { CommandLine: `bbx wait "${repo}" --branch feat/ui --lease-ids '["l1"]'` } }] },
    { type: 'GENERIC', content: JSON.stringify({ timed_out: true, pending: ['l1'] }) },
    { type: 'PLANNER_RESPONSE', step_index: 3, created_at: at(3), tool_calls: [{ name: 'run_command',
      args: { CommandLine: `bbx status "${repo}"` } }] },
  ];
  async function ingestCli(suffix) {
    const rows = cliRows.map(row => row.type !== 'PLANNER_RESPONSE' ? row : {
      ...row, tool_calls: row.tool_calls.map(call => ({
        ...call, args: { ...call.args, CommandLine: call.args.CommandLine + suffix },
      })),
    });
    save(cliPath, jsonl(rows));
    return ingestAgySteps('cli-json', {
      repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo], [3, repo]]),
      localIds: { runs: new Set(['r1']), leases: new Set(['l1']) },
    }, createTraceCaches());
  }
  const cliFacts = await ingestCli('');
  assert.equal(cliFacts[0].payload.single_repo, true);
  assert.equal(cliFacts[0].payload.boundary_steps, undefined);
  assert.deepEqual(cliFacts.slice(1).map(f => f.payload.tool_name), ['bbx_submit', 'bbx_wait', 'bbx_status']);
  const newlineFacts = await ingestCli('\n');
  assert.equal(newlineFacts[0].payload.single_repo, true);
  assert.equal(newlineFacts[0].payload.boundary_steps, undefined);
  assert.deepEqual(newlineFacts.slice(1).map(f => f.payload), cliFacts.slice(1).map(f => f.payload));
});

test('AGY invoke_subagent locks and explicit command Cwd/git -C targets enforce cross-repo prose revocation', async t => {
  const { dir, repo, save, ts } = fixture(t), caches = createTraceCaches();
  const foreign = join(dir, 'foreign-repo');
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const transcriptPath = join(dir, '.gemini/antigravity/brain/multi-ws/.system_generated/logs/transcript.jsonl');
  const localBranchStep = {
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'PRIVATE_LOCAL_PROSE',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  };
  const localBranchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-local', contract_version: 1,
    }),
  };

  // 1. Local invoke_subagent squad_lead + local subdirectory Cwd preserves single_repo and leaks no host paths
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'PRIVATE_USER_GOAL' },
    localBranchStep, localBranchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'PRIVATE_SPAWN_LOCAL',
      tool_calls: [{ id: 'sub2', name: 'invoke_subagent', arguments: {
        TypeName: 'bbx-squad-lead', Role: 'Squad Lead',
        Prompt: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=${repo} protect=AGENTS.md]`,
      } }] },
    { type: 'PLANNER_RESPONSE', step_index: 3, created_at: at(3), content: 'PRIVATE_CMD_LOCAL',
      tool_calls: [{ id: 'cmd3', name: 'run_command', arguments: {
        CommandLine: `git -C "${join(repo, 'sub')}" status`, Cwd: join(repo, 'sub'),
      } }] },
  ]));
  const localFacts = await ingestAgySteps('multi-ws', {
    repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo], [3, repo]]),
    localIds: { instances: new Set(['inst-local']) },
  }, caches);
  assert.equal(localFacts[0].payload.single_repo, true);
  assert.equal(localFacts[0].payload.boundary_steps, undefined);
  assert.equal(localFacts[0].payload.conflict_steps, undefined);
  assert.doesNotMatch(JSON.stringify(localFacts.slice(1)), /host_repos|host_cwds|\/sub/);

  // 2. Foreign invoke_subagent SUBAGENT_LOCK, batch Subagents, malformed lock, foreign Cwd, and foreign git -C revoke single_repo
  for (const [foreignCall, expectConflict] of [
    [{ name: 'invoke_subagent', arguments: {
      TypeName: 'bbx-squad-lead', Role: 'Foreign Lead',
      Prompt: `[SUBAGENT_LOCK role=squad_lead branch=feat/other repo=${foreign} protect=AGENTS.md]`,
    } }, true],
    [{ name: 'invoke_subagent', arguments: {
      Subagents: [{ TypeName: 'bbx-squad-lead', Role: 'Batch Foreign',
        Prompt: `[SUBAGENT_LOCK role=squad_lead branch=feat/other repo=${foreign} protect=AGENTS.md]` }],
    } }, true],
    [{ name: 'invoke_subagent', arguments: {
      TypeName: 'bbx-squad-lead', Role: 'Malformed Lead', Prompt: 'no lock header here',
    } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'npm test', Cwd: foreign } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `git -C "${foreign}" status` } }, true],
  ]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'PRIVATE_USER_GOAL' },
      localBranchStep, localBranchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'PRIVATE_FOREIGN_PROSE',
        tool_calls: [{ id: 'f2', ...foreignCall }] },
    ]));
    const mixedFacts = await ingestAgySteps('multi-ws', {
      repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
      localIds: { instances: new Set(['inst-local']) },
    }, createTraceCaches());
    assert.equal(mixedFacts[0].payload.single_repo, false);
    assert.deepEqual(mixedFacts[0].payload.boundary_steps, [2]);
    assert.deepEqual(mixedFacts[0].payload.conflict_steps, expectConflict ? [2] : undefined);
  }
});
