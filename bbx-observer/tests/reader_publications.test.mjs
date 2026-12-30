import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, cpSync, mkdirSync, renameSync, statSync, symlinkSync, unlinkSync, utimesSync } from 'node:fs';
import { Duplex } from 'node:stream';
import fs from 'node:fs/promises';
import net from 'node:net';
import { syncBuiltinESMExports } from 'node:module';
import { authenticate } from '../lock.mjs';
import { QueryError, assertTopologicalDag } from '../projection.mjs';
import { childPath, requestStatus, resolveRepository } from '../vault.mjs';
import { RETENTION_DAYS, VERIFY_TAIL_MAX_BYTES } from '../config.mjs';
import { basename, join } from 'node:path';
import { createHash } from 'node:crypto';
import { readJournal, readDetail, readPool, readRepos, readStatus, readTraceReplay, readTraceSnapshot,
  turnRepository, validDetail } from '../reader.mjs';
import { auditReplay } from '../cli.mjs';
import { fixture } from './fixture.mjs';
import { diagnose } from '../public/diagnose.mjs';
import { sessions } from '../public/timeline.mjs';

import { jsonl, saveLead, diagnostics, assertDiagnostics, assertGraphAlerts, secondRepo, rollout,
  agyResponse, toolReceipt, agyCall, savePlanRelay, mockEndpoint } from './reader_helpers.mjs';

test('review ledger branch spellings resolve to one active instance and never cross a reset', async t => {
  const { repo, root, save, ts, event, branch, journal } = fixture(t);
  const now = Date.parse(ts);
  const started_at = new Date(now - 1000).toISOString();
  const created_at = new Date(now - 10000).toISOString();
  const review = { round: 1, verdict: 'PASS', intent_aligned: true, reviewed_sha: 'a'.repeat(40),
    contract_version: 1, out_path: 'r1.json' };
  const path = join(root, 'instances/ui.json');
  save(path, { ...branch, created_at, reviews: [review], gate_evidence: { ...branch.gate_evidence,
    review_times: { 'r1.json': { started_at, ended_at: ts } } } });
  for (const spelling of ['ui', 'feat/ui', 'refs/heads/feat/ui']) {
    save(journal, { ...event, event_id: 'review-call', ts, duration_ms: 1000, exit_code: 0, turn_started: true,
      metrics: { ...event.metrics, policy_id: 'guard:rpc_roles.review.readonly', branch: spelling,
        turn_id: 'review-turn', input_tokens: 17, output_tokens: 3 } });
    const snapshot = await readTraceSnapshot(repo, now);
    assert.equal(snapshot.raw_counts.ledger_turns, 1, spelling);
    assert.equal(snapshot.accounted_counts.ledger_turns, 1, spelling);
    const reviews = snapshot.traces.flatMap(g => g.nodes).filter(n => n.kind === 'review_infer');
    assert.equal(reviews.length, 1, spelling);
    assert.equal(reviews[0].llm_metrics.input_tokens, 17, spelling);
  }
  save(path, { ...branch, instance_id: 'replacement', created_at: new Date(now + 1000).toISOString(), reviews: [] });
  const reset = await readTraceSnapshot(repo, now + 2000);
  assert.equal(reset.accounted_counts.ledger_turns, 0);
  assert.ok(reset.orphan_facts.some(row => row.reason_code === 'REVIEW_NOT_FOUND'));
});

test('review detail only accepts trusted archives and the read-only pending publication link', async t => {
  const { repo, root, dir, save, branch } = fixture(t);
  const report = { verdict: 'PASS', intent_aligned: true };
  function reference(out_path) {
    save(out_path, report);
    save(join(root, 'instances/ui.json'), { ...branch, reviews: [{ ...report, round: 1, reviewed_sha: 'abc', out_path }] });
    return () => readDetail(repo, 'review:current/1');
  }
  const suffix = 'bbx-reviews/current/r1.json';
  await assert.rejects(reference(join(dir, 'foreign', suffix))(), /INVALID_DETAIL/);
  const base = join(dir, '.gemini/antigravity/brain/session/scratch');
  const path = join(base, suffix);
  const get = reference(path);
  const pending = join(base, 'bbx-reviews/current/.r1.json.pending');
  await fs.link(path, pending);
  await assert.rejects(get(), /UNSAFE_PATH/);
  chmodSync(path, 0o400);
  assert.deepEqual(JSON.parse((await get()).report), report);
  await fs.rename(pending, pending + '.other');
  save(pending, report);
  chmodSync(pending, 0o400);
  await assert.rejects(get(), /UNSAFE_PATH/);
});

test('a committed verification belongs only to the absorbed lease and its current generation', async t => {
  const { repo, root, save } = fixture(t);
  const lease = { run_id: 'r', slice_id: 's', lease_id: 'l', generation: 2, state: 'ABSORBED' };
  const row = { lease_id: 'l', generation: 2, pinned_oid: 'source', turn: { exit_code: 0 } };
  const item = { generation: 2, lease, rounds: [row] };
  const receipt = { lease_id: 'l', landed_oid: 'merged', slice_heads: { s: 'merged' },
    verify: { ok: true, reason: '', output_tail: 'private-output' } };
  async function latest(landed) {
    save(join(root, 'runs/r.json'), { instance_id: 'current', run_id: 'r', planned_slices: ['s'],
      slices: { s: item }, landed });
    const [run] = (await readStatus(repo)).runs;
    assert.doesNotMatch(JSON.stringify(run), /private-output/);
    const [slice] = run.slices;
    return [slice.verify_ok, slice.verify_reason];
  }
  assert.deepEqual(await latest(receipt), [true, null]);
  assert.deepEqual(await latest({ ...receipt, lease_id: 'other' }), [null, null]);
  assert.deepEqual(await latest({ ...receipt, slice_heads: {} }), [null, null]);
  assert.deepEqual(await latest({ ...receipt, landed_oid: 'other' }), [null, null]);
  assert.deepEqual(await latest({ ...receipt, verify: undefined }), [null, null]);
  lease.state = 'SUBMITTED';
  assert.deepEqual(await latest(receipt), [null, null]);
  lease.state = 'ABSORBED';
  item.generation++;
  assert.deepEqual(await latest(receipt), [null, null]);
  lease.generation++;
  assert.deepEqual(await latest(receipt), [null, null]);
});

test('partial and final receipts carry one verification despite cumulative slice heads', async t => {
  const { repo, root, save } = fixture(t);
  function slice(slice_id) {
    const row = { lease_id: 'lease-' + slice_id, generation: 1 };
    return { generation: 1, lease: { ...row, run_id: 'r', slice_id, state: 'ABSORBED' }, rounds: [row] };
  }
  const slices = { a: slice('a'), b: slice('b') };
  const partial = { lease_id: 'lease-a', landed_oid: 'first', slice_heads: { a: 'first' }, verify: { ok: true } };
  const final = { lease_id: 'lease-b', landed_oid: 'second', slice_heads: { a: 'first', b: 'second' }, verify: { ok: true } };
  async function snapshot(receipts) {
    save(join(root, 'runs/r.json'), { instance_id: 'current', run_id: 'r', planned_slices: ['a', 'b'], slices, ...receipts });
    const [run] = (await readStatus(repo)).runs;
    return run.slices.map(s => [s.absorbed, s.verify_ok]);
  }
  slices.b.lease.state = 'SUBMITTED';
  assert.deepEqual(await snapshot({ partial_landed: partial, pending_landing: final }), [[true, true], [false, null]]);
  slices.b.lease.state = 'ABSORBED';
  assert.deepEqual(await snapshot({ pending_landing: final }), [[false, null], [false, null]]);
  assert.deepEqual(await snapshot({ landed: final }), [[true, null], [true, true]]);
});

test('pending group publication projects only its matching UNKNOWN sentinel as the submitted anchor', async t => {
  const { repo, root, save } = fixture(t);
  const anchor = { run_id: 'r', instance_id: 'current', slice_id: 'a', lease_id: 'lease-a',
    generation: 1, state: 'SUBMITTED', thread_id: 'anchor-thread' };
  const peer = { ...anchor, slice_id: 'b', lease_id: 'lease-b', thread_id: 'peer-thread' };
  const sentinel = { ...anchor, state: 'UNKNOWN', thread_id: null };
  const group = { mode: 'absorb_group', lease_ids: ['lease-a', 'lease-b'], anchor_lease: anchor };
  async function snapshot(pending) {
    save(join(root, 'runs/r.json'), { instance_id: 'current', run_id: 'r', planned_slices: ['a', 'b'],
      slices: { a: { lease: sentinel, rounds: [] }, b: { rounds: [] } },
      pending_f3_landing: pending, publication_leases: [peer] });
    const { leases, runs } = await readStatus(repo);
    return [leases.map(lease => [lease.slice_id, lease.state]), runs[0].slices[0].session_id];
  }
  assert.deepEqual(await snapshot(group), [[['a', 'SUBMITTED'], ['b', 'SUBMITTED']], 'anchor-thread']);
  const unknown = [[['a', 'UNKNOWN'], ['b', 'SUBMITTED']], null];
  assert.deepEqual(await snapshot({ ...group, anchor_lease: { ...anchor, lease_id: 'other' } }), unknown);
  assert.deepEqual(await snapshot({ ...group, anchor_lease: { ...anchor, slice_id: 'b' } }), unknown);
  assert.deepEqual(await snapshot({ ...group, anchor_lease: undefined }), unknown);
  assert.deepEqual(await snapshot({ ...group, mode: 'other' }), unknown);
  assert.deepEqual(await snapshot(null), unknown);
});

test('atomic publication binds each merged-tree check to its absorbed group member', async t => {
  const { repo, root, save } = fixture(t);
  const slices = {};
  for (const slice_id of ['prior', 'a', 'b']) {
    const row = { lease_id: 'lease-' + slice_id, generation: 2 };
    slices[slice_id] = { generation: 2, rounds: [row],
      lease: { ...row, run_id: 'r', slice_id, state: 'ABSORBED' } };
  }
  const group = { mode: 'absorb_group', lease_ids: ['lease-a', 'lease-b'], landed_oid: 'merged-b',
    slice_heads: { prior: 'first', a: 'merged-a', b: 'merged-b' },
    commit_map: [
      { slice_id: 'a', source_oid: 'source-a', landed_oid: 'merged-a' },
      { slice_id: 'b', source_oid: 'source-b', landed_oid: 'merged-b' },
    ],
    group_verifies: { a: { ok: true, output_tail: 'private-output' }, b: { ok: true } } };
  async function snapshot(receipts) {
    save(join(root, 'runs/r.json'), { instance_id: 'current', run_id: 'r',
      planned_slices: Object.keys(slices), slices, ...receipts });
    const [run] = (await readStatus(repo)).runs;
    assert.doesNotMatch(JSON.stringify(run), /private-output/);
    return run.slices.map(slice => slice.verify_ok);
  }
  assert.deepEqual(await snapshot({ pending_f3_landing: group }), [null, null, null]);
  assert.deepEqual(await snapshot({ partial_landed: group }), [null, true, true]);
  assert.deepEqual(await snapshot({ landed: group }), [null, true, true]);
  assert.deepEqual(await snapshot({ landed: { ...group, lease_ids: ['lease-a', 'other'] } }), [null, true, null]);
  assert.deepEqual(await snapshot({ landed: { ...group, group_verifies: { b: { ok: true } } } }), [null, null, true]);
  assert.deepEqual(await snapshot({ landed: { ...group, slice_heads: { a: 'merged-b', b: 'merged-b' } } }), [null, null, true]);
  assert.deepEqual(await snapshot({ landed: { ...group, commit_map: [group.commit_map[1]] } }), [null, null, true]);
  assert.deepEqual(await snapshot({ landed: { ...group, commit_map: undefined } }), [null, null, null]);
  slices.a.rounds[0].verify = { ok: false, reason: 'VERIFY_NONZERO_EXIT' };
  assert.deepEqual(await snapshot({ pending_f3_landing: group }), [null, false, null]);
  assert.deepEqual(await snapshot({ partial_landed: group }), [null, true, true]);
  assert.deepEqual(await snapshot({ landed: group }), [null, true, true]);
  assert.deepEqual(await snapshot({ landed: { ...group, lease_ids: ['other', 'lease-b'] } }), [null, false, true]);
  delete slices.a.rounds[0].verify;
  slices.a.lease.state = 'SUBMITTED';
  slices.b.generation++;
  assert.deepEqual(await snapshot({ landed: group }), [null, null, null]);
});

test('only matching lease generations provide merged-tree verification evidence', async t => {
  const { repo, root, save } = fixture(t);
  const path = join(root, 'runs/r.json');
  const lease = { run_id: 'r', slice_id: 's', lease_id: 'l', generation: 3, state: 'ESCALATED', detail: 'VERIFY_TIMEOUT' };
  const row = { lease_id: 'l', generation: 3, turn: { exit_code: 0 } };
  const item = { generation: 3, lease, rounds: [row] };
  async function latest() {
    save(path, { instance_id: 'current', run_id: 'r', planned_slices: ['s'], slices: { s: item } });
    const [slice] = (await readStatus(repo)).runs[0].slices;
    return [slice.verify_ok, slice.verify_reason];
  }
  assert.deepEqual(await latest(), [false, 'VERIFY_TIMEOUT']);
  lease.generation++;
  assert.deepEqual(await latest(), [null, null]);
  row.verify = { ok: false, reason: 'VERIFY_NONZERO_EXIT' };
  item.generation++;
  assert.deepEqual(await latest(), [null, null]);
  row.generation++;
  lease.state = 'SUBMITTED';
  assert.deepEqual(await latest(), [false, 'VERIFY_NONZERO_EXIT']);
});

test('native child turn usage survives rollout indexing without increasing the parent bill', async t => {
  const f = fixture(t);
  const { repo, ts, event, journal, save } = f;
  const parent = 'thread', child = 'child-thread', turn_id = 'parent-turn';
  save(journal, { ...event, turn_started: true, exit_code: 0,
    metrics: { ...event.metrics, session_id: parent, branch: null, turn_id, input_tokens: 101, output_tokens: 23 } });
  const parentPath = rollout(f, parent, []);
  const childPath = rollout(f, child, []);
  const meta = (id, source) => ({ timestamp: ts, type: 'session_meta', payload: { id, cwd: repo, source } });
  const msg = payload => ({ timestamp: ts, type: 'event_msg', payload });
  save(parentPath, jsonl([
    meta(parent, 'cli'),
    msg({ type: 'task_started', turn_id }),
    msg({ type: 'item_completed', turn_id, thread_id: parent, item: { type: 'CollabAgentToolCall',
      id: 'spawn-child', tool: 'spawnAgent', status: 'completed', sender_thread_id: parent,
      receiver_thread_ids: [child] } }),
    msg({ type: 'task_complete', turn_id, last_agent_message: 'parent finished' }),
  ]));
  const childTurn = 'child-turn';
  save(childPath, jsonl([
    meta(child, { subagent: { thread_spawn: { parent_thread_id: parent, depth: 1,
      agent_nickname: 'helper', agent_role: 'worker' } } }),
    msg({ type: 'task_started', turn_id: childTurn, root_turn_id: turn_id }),
    msg({ type: 'token_usage_record', turn_id: childTurn, usage: { input_tokens: 19,
      cached_input_tokens: 4, output_tokens: 7, reasoning_output_tokens: 2, total_tokens: 26 } }),
    msg({ type: 'task_complete', turn_id: childTurn, last_agent_message: 'child finished' }),
  ]));
  const now = Date.parse(ts);
  const cold = await readTraceSnapshot(repo, now, { cold: true });
  const warm = await readTraceSnapshot(repo, now);
  assert.deepEqual(warm.traces, cold.traces);
  const children = cold.traces.flatMap(g => g.nodes).flatMap(n => n.llm_metrics?.child_turns ?? []);
  assert.deepEqual(children.map(row => [row.session_id, row.turn_id, row.input_tokens, row.output_tokens]),
    [[child, childTurn, 19, 7]]);
  assert.equal(cold.traces.reduce((sum, g) => sum + g.bill.llm.input_tokens, 0), 101);
  assert.equal(cold.traces.reduce((sum, g) => sum + g.bill.llm.output_tokens, 0), 23);
});

test('shared AGY wait detail returns only the local deduplicated OCC call summary', async t => {
  const { repo, dir, save, journal, ts } = fixture(t);
  const conv = '626fe218-454c-4cb6-9412-2ee2ca4b3001';
  const other = join(dir, 'other-repository');
  const pointer = (event_id, target, digest) => ({ event_id, ts, component: 'runtime_hook', action: 'post_tool_bbx',
    exit_code: 0, idempotency_key: `sess_ptr_${conv}_${digest}`,
    local_only: { repo: target, workspace: target, conversation_id: conv }, metrics: {} });
  const wait = (event_id, target) => ({ event_id, ts, component: 'worktree_occ', action: 'wait', exit_code: 0,
    local_only: { workspace: target, repo: target }, metrics: {} });
  save(journal, jsonl([pointer('ptr1', repo, '123456789abc'), pointer('ptr2', other, 'abcdef123456'),
    wait('wait1', repo), wait('wait2', other)]));
  const planner = (step_index, target) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: ts,
    content: 'PRIVATE_WAIT_PLANNER', tool_calls: [{ name: 'call_mcp_tool', arguments: {
      ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo: target }) } }] });
  const receipt = preflight_event_id => ({ type: 'GENERIC', content: JSON.stringify({ ok: true,
    preflight_event_id, message: 'PRIVATE_WAIT_RECEIPT' }) });
  save(join(dir, '.gemini/antigravity/brain', conv, '.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'PRIVATE_WAIT_REQUEST' },
    planner(1, repo), receipt('wait1'), planner(2, other), receipt('wait2')]));
  const detail = await readDetail(repo, `agy:${conv}`);
  assert.deepEqual(detail.steps, [{ kind: 'PLANNER_RESPONSE', ts, step_index: 1, summary: 'bbx_wait' }]);
  assert.equal(JSON.stringify(detail).includes('PRIVATE_WAIT_'), false);
});

import { indexCodexRollouts as indexedRootUsage } from '../traces.mjs';

test('native root usage deduplicates responses and distinguishes zero from unbaselined totals', async t => {
  const f = fixture(t);
  const path = rollout(f, 'thread', [['t1', 'one']]);
  const meta = JSON.parse((await fs.readFile(path, 'utf8')).split('\n')[0]);
  const rows = [meta];
  function event(type, turn_id, fields = {}) {
    rows.push({ type: 'event_msg', timestamp: f.ts, payload: { type, turn_id, ...fields } });
  }
  function total(turn, total_tokens, reasoning_output_tokens) {
    event('token_count', turn, { info: { total_token_usage: { total_tokens, reasoning_output_tokens } } });
  }
  event('task_started', 't1');
  total('t1', 100, 40);
  event('task_complete', 't1');
  event('task_started', 't2');
  total('t2', 110, 43);
  total('t2', 110, 43);
  event('task_complete', 't2');
  event('task_started', 't3');
  for (const response_id of ['one', 'one', 'two']) event('token_usage_record', 't3',
    { response_id, usage: { reasoning_output_tokens: 4 } });
  event('task_complete', 't3');
  event('task_started', 't4');
  event('token_usage_record', 't4', { response_id: 'zero', usage: { reasoning_output_tokens: 0 } });
  event('task_complete', 't4');
  await fs.writeFile(path, rows.map(r => JSON.stringify(r)).join('\n') + '\n');
  const facts = await indexedRootUsage();
  const turns = facts.filter(fact => fact.kind === 'codex_turn_span' && fact.payload.session_id === 'thread');
  assert.deepEqual(turns.map(fact => fact.payload.reasoning_tokens), [null, 3, 8, 0]);
});

test('rollout lookup reuses verified paths but reads fresh content and invalidates missing files', async t => {
  const f = fixture(t);
  const { repo, event, journal, save } = f;
  save(journal, { ...event, turn_started: true, exit_code: 0, metrics: { ...event.metrics, turn_id: 't1' } });
  const path = rollout(f, 'thread', [['t1', 'first']]);
  const reads = t.mock.method(fs, 'readdir');
  syncBuiltinESMExports();
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
  });
  const scans = () => reads.mock.calls.filter(c => c.arguments[0].includes('codex-home/sessions')).length;
  const loadSummary = async () => {
    const detail = await readDetail(repo, 'codex:thread/t1');
    return detail.steps.find(step => step.kind === 'task_complete')?.summary ?? null;
  };
  assert.equal(await loadSummary(), 'first');
  const initial = scans();
  assert.ok(initial > 0);
  rollout(f, 'thread', [['t1', 'second']]);
  assert.equal(await loadSummary(), 'second');
  assert.equal(scans(), initial);
  await fs.unlink(path);
  await assert.rejects(readDetail(repo, 'codex:thread/t1'), /TRACE_UNAVAILABLE|INVALID_DETAIL|ENOENT/);
  const next = new Date(Date.parse(f.ts) + 86400000).toISOString();
  rollout({ ...f, ts: next }, 'thread', [['t1', 'relocated']]);
  assert.equal(await loadSummary(), 'relocated');
  assert.ok(scans() > initial);
});

test('long AGY details keep head and tail steps with elision marker, report goalSummary clipping, and attribute pointerless coordinator gate failures', async t => {
  const f = fixture(t);
  const { repo, root, dir, save, journal, branch, ts } = f;
  // 1. Single shortened message (< 1 MiB, > 4096 chars) reports truncated = true
  const shortLeadPath = join(dir, '.gemini/antigravity/brain/lead-clip/.system_generated/logs/transcript.jsonl');
  const lock = `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo="${repo}"]`;
  save(shortLeadPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: lock },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'y'.repeat(5000) },
  ]));
  const clippedDetail = await readDetail(repo, 'agy:lead-clip');
  assert.equal(clippedDetail.truncated, true);
  assert.equal(clippedDetail.steps.length, 2);
  assert.ok(clippedDetail.steps[1].summary.endsWith('…'));

  // 2. Multi-step long session (> 1 MiB total) keeps head, elision marker, and latest tail steps
  const longLeadPath = join(dir, '.gemini/antigravity/brain/lead-long/.system_generated/logs/transcript.jsonl');
  const rows = [{ type: 'USER_INPUT', created_at: ts, content: lock }];
  const pad = 'z'.repeat(2000);
  for (let i = 1; i <= 620; i++) {
    rows.push({ type: 'PLANNER_RESPONSE', created_at: ts, step_index: i, content: `step-${i}-${pad}` });
  }
  save(longLeadPath, jsonl(rows));
  const longDetail = await readDetail(repo, 'agy:lead-long');
  assert.equal(longDetail.truncated, true);
  assert.equal(longDetail.steps[0].summary, '队长会话绑定');
  assert.ok(longDetail.steps[1].summary.startsWith('step-1-'));
  assert.ok(longDetail.steps.some(s => s.kind === 'elided' && s.summary === '中间记录已省略'));
  assert.ok(longDetail.steps.at(-1).summary.startsWith('step-620-'));

  // 3. Pointerless coordinator gate-failed review (only verify_failed + agy_response, no post_tool_bbx)
  //    attributes to confirmed delivery tree and exposes verified tool summary without leaking prose
  const coordId = 'coord-no-ptr';
  const coordPath = join(dir, '.gemini/antigravity/brain', coordId, '.system_generated/logs/transcript.jsonl');
  const gateFailReceipt = JSON.stringify({
    repo_head_sha: 'a'.repeat(40), instance_id: branch.instance_id, ok: false,
    exit_code: 124, reason: 'REVIEW_GATE_FAILED', preflight_event_id: 'evt_coord_gate_fail',
  });
  save(coordPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'PRIVATE_COORD_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'PRIVATE_COORD_THOUGHT',
      tool_calls: [{ id: 'rev1', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_review',
        Arguments: JSON.stringify({ repo, branch: 'feat/ui' }) }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'rev1', status: 'ERROR', error: gateFailReceipt,
      content: gateFailReceipt.slice(0, 32) + '\n<truncated>', truncated_fields: ['content'] },
  ]));
  save(journal, jsonl([
    { event_id: 'evt_coord_gate_fail', ts, component: 'bbx_cli', action: 'verify_failed',
      exit_code: 124, is_anomaly: true, anomaly_type: 'VERIFY_CMD_FAILED',
      local_only: { repo, workspace: repo, raw_diag: 'REVIEW_GATE_FAILED' },
      metrics: { instance_id: branch.instance_id, gate_reason: 'VERIFY_TIMEOUT' } },
    agyResponse(repo, coordId, 1, ts, 33),
  ]));
  const snapshot = await readTraceSnapshot(repo);
  const treeGraph = snapshot.traces.find(g => g.trace_id === `tree:${branch.instance_id}`);
  assert.ok(treeGraph);
  assert.equal(treeGraph.bill.llm.input_tokens, 33);
  assert.ok(treeGraph.nodes.some(n => n.kind === 'plan' && n.session_id === coordId));
  const coordDetail = await readDetail(repo, `agy:${coordId}`);
  assert.equal(coordDetail.truncated, false);
  assert.ok(coordDetail.steps.length >= 1);

  // 4. Inherited dynamic_read_pins list across reverify + multi-version same-path pins across continuation rebase
  rollout(f, 'worker-dyn', [
    ['t-r1', JSON.stringify({ state: 'need_context', reads: [
      { path: 'src/lib.js', start_line: 10, end_line: 25 },
      { path: 'src/rebased.js', start_line: 1, end_line: 8 },
    ] })],
    ['t-r1-end', 'blocked on rebase'],
    ['t-r3', JSON.stringify({ state: 'need_context', reads: [
      { path: 'src/lib.js', start_line: 60, end_line: 75 },
      { path: 'src/rebased.js', start_line: 40, end_line: 55 },
    ] })],
    ['t-r3-end', 'completed after rebase'],
  ]);
  rollout(f, 'worker-fresh', [
    ['t-r4-end', 'completed in fresh session without need_context'],
  ]);
  save(join(root, 'runs/dyn-inherit.json'), {
    run_id: 'dyn-inherit', instance_id: branch.instance_id, planned_slices: ['s'],
    slices: {
      s: {
        generation: 4,
        rounds: [
          { round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: false,
            pinned_oid: 'c'.repeat(40), candidate_round_id: 'r1',
            dynamic_read_pins: [
              { path: 'src/lib.js', blob_oid: 'b'.repeat(40) },
              { path: 'src/rebased.js', blob_oid: '1'.repeat(40) },
            ],
            attempt_states: { a1: 'started' }, context_attempt_states: { 'a1:ctx1': 'started' },
            prior_turn_ids: { a1: 't-r1' },
            turn: { session_id: 'worker-dyn', turn_id: 't-r1-end', exit_code: 0 },
            verify: { ok: false, reason: 'VERIFY_NONZERO_EXIT' } },
          { round_id: 'r2', generation: 2, dispatch_kind: 'reverify', state: 'finished', ok: true,
            pinned_oid: 'c'.repeat(40), candidate_round_id: 'r1',
            dynamic_read_pins: [
              { path: 'src/lib.js', blob_oid: 'b'.repeat(40) },
              { path: 'src/rebased.js', blob_oid: '1'.repeat(40) },
            ],
            verify: { ok: true, setup_ms: 5, exec_ms: 12, postcheck_ms: 2 } },
          { round_id: 'r3', generation: 3, dispatch_kind: 'worker', state: 'finished', ok: true,
            session_id: 'worker-dyn', pinned_oid: 'd'.repeat(40), candidate_round_id: 'r3',
            dynamic_read_pins: [
              { path: 'src/lib.js', blob_oid: 'b'.repeat(40) },
              { path: 'src/rebased.js', blob_oid: '1'.repeat(40) },
              { path: 'src/rebased.js', blob_oid: '2'.repeat(40) },
            ],
            attempt_states: { a3: 'started' }, context_attempt_states: { 'a3:ctx1': 'started' },
            prior_turn_ids: { a3: 't-r3' },
            turn: { session_id: 'worker-dyn', turn_id: 't-r3-end', exit_code: 0 },
            verify: { ok: true, setup_ms: 4, exec_ms: 9, postcheck_ms: 1 } },
          { round_id: 'r4', generation: 4, dispatch_kind: 'worker', state: 'finished', ok: true,
            session_id: null, pinned_oid: 'e'.repeat(40), candidate_round_id: 'r4',
            dynamic_read_pins: [
              { path: 'src/lib.js', blob_oid: 'b'.repeat(40) },
            ],
            attempt_states: { a4: 'started' },
            turn: { session_id: 'worker-fresh', turn_id: 't-r4-end', exit_code: 0 },
            verify: { ok: true, setup_ms: 3, exec_ms: 7, postcheck_ms: 1 } },
        ],
      },
    },
  });
  const inheritedSlice = await readDetail(repo, 'slice:dyn-inherit/s/2');
  assert.deepEqual(inheritedSlice.dynamic_read_pins, {
    'src/lib.js': 'b'.repeat(40),
    'src/rebased.js': '1'.repeat(40),
  });
  assert.deepEqual(inheritedSlice.reads, [
    { path: 'src/lib.js', start_line: 10, end_line: 25 },
    { path: 'src/rebased.js', start_line: 1, end_line: 8 },
  ]);
  assert.equal(inheritedSlice.ranges_unavailable, false);
  const rebasedSlice = await readDetail(repo, 'slice:dyn-inherit/s/3');
  assert.deepEqual(rebasedSlice.dynamic_read_pins, {
    'src/lib.js': 'b'.repeat(40),
    'src/rebased.js': ['1'.repeat(40), '2'.repeat(40)],
  });
  assert.deepEqual(rebasedSlice.reads, [
    { path: 'src/lib.js', start_line: 10, end_line: 25 },
    { path: 'src/rebased.js', start_line: 1, end_line: 8 },
    { path: 'src/lib.js', start_line: 60, end_line: 75 },
    { path: 'src/rebased.js', start_line: 40, end_line: 55 },
  ]);
  // Fresh session (--continue --fresh-session) sets session_id: null and must never inherit prior session need_context ranges
  const freshSessionSlice = await readDetail(repo, 'slice:dyn-inherit/s/4');
  assert.deepEqual(freshSessionSlice.dynamic_read_pins, { 'src/lib.js': 'b'.repeat(40) });
  assert.deepEqual(freshSessionSlice.reads, []);
  assert.equal(freshSessionSlice.ranges_unavailable, true);
  const rebasedGate = (await readTraceSnapshot(repo)).traces.flatMap(g => g.nodes)
    .find(n => n.id === 'local_gate:dyn-inherit:s:r3');
  assert.equal(rebasedGate.det_metrics.dynamic_read_pins_count, Object.keys(rebasedSlice.dynamic_read_pins).length);
});
