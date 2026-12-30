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

test('fact identity and immutable payload ownership', () => {
  const payload = { session_id: 's', turn_id: 't', data: [{ n: 1 }] };
  const input = { kind: 'codex_turn_span', source: 'rollout', fact_id: 's:t', payload };
  const fact = CanonicalFact(input);
  payload.data[0].n++;
  assert.equal(fact.payload.data[0].n, 1);
  assert.throws(() => { fact.payload.data[0].n++; }, TypeError);
  assert.throws(() => CanonicalFact({ ...input, kind: 'other' }));
  assert.throws(() => CanonicalFact({ ...input, payload: { session_id: 's' } }));
  assert.throws(() => CanonicalFact({ ...input, payload: { ...payload, n: Infinity } }));
  assert.equal(ACTIVE_WINDOW_HOURS, INACTIVE_HIDE_HOURS);
});

test('node and bill variants reject mixed metrics and private fields', () => {
  const a = FlowNode({ id: 'a', kind: 'worker_infer', exec_kind: 'llm', llm_metrics: { provider: 'codex', input_tokens: 2 } });
  const b = FlowNode({ id: 'b', kind: 'local_gate', exec_kind: 'det', det_metrics: { exec_ms: 0, setup_ms: null } });
  assert.throws(() => FlowNode({ ...a, det_metrics: null }));
  assert.throws(() => FlowNode({ ...b, llm_metrics: {} }));
  assert.throws(() => FlowNode({ ...b, det_metrics: { command: 'private' } }));
  assert.throws(() => FlowNode({ ...a, llm_metrics: { child_turns: [{ turn_id: 't', output_tail: 'private' }] } }));
  assert.throws(() => FlowNode({ ...a, llm_metrics: { cache_hit_rate: 2 } }));
  assert.throws(() => DualBill({ llm: { exec_ms: 1 }, det: {} }));
  assert.equal(DualBill({ llm: { input_tokens: 2 }, det: { exec_ms: null } }).det.exec_ms, null);
  assert.throws(() => HardAlert({ code: 'unknown' }));
  assert.throws(() => OrphanFact({ fact_id: 'f', source: 'ledger', reason_code: 'ambiguous', candidate_count: -1 }));
  const edge = FlowEdge({ from: 'a', to: 'b', kind: 'edits' });
  assert.deepEqual(assertTopologicalDag({ nodes: [b, a], edges: [edge] }), ['a', 'b']);
  assert.throws(() => assertTopologicalDag([a, a], []), /INVALID_NODE_ID/);
  assert.throws(() => assertTopologicalDag([a], [edge]), /INVALID_EDGE/);
  assert.throws(() => assertTopologicalDag([a, b], [edge, { from: 'b', to: 'a' }]), /DAG_CYCLE/);
});

test('rollback aliases are consulted only for absent worker fields', () => {
  const pool = { running: true, max_active_turns: 2, max_active_write_turns: 1, active_write_turns: 1,
    active_read_turns: 0, queued_write_turns: 0, queued_read_turns: 0, live_turns: [{ is_write: true }] };
  assert.equal(projectPoolLive(pool).live_turns[0].is_worker, true);
  assert.equal(projectPoolLive({ ...pool, active_worker_turns: 0 }).active_worker_turns, 0);
  for (const invalid of [null, '1', -1]) {
    assert.throws(() => projectPoolLive({ ...pool, active_worker_turns: invalid }));
    assert.throws(() => projectPoolLive({ ...pool, live_turns: [{ is_worker: invalid, is_write: true }] }));
  }
});

test('lock authentication stops at the physical header boundary', () => {
  const lock = { type: 'USER_INPUT', content: '[SUBAGENT_LOCK role=squad_lead branch=feat/x repo=/repo]' };
  assert.equal(transcriptLines, 15);
  assert.equal(authenticate([...Array(14).fill({}), lock]).kind, 'locked');
  assert.equal(authenticate([...Array(15).fill({}), lock]).kind, 'untrusted');
  assert.equal(authenticate([{ type: 'PLANNER_RESPONSE' }, lock]).kind, 'untrusted');
});

test('strict decode and stable public errors', () => {
  for (const value of ['{"a":[{"x":1,"\\u0078":2}]}', 'NaN', '1e500', 'Infinity', Buffer.from([0xff])]) {
    assert.throws(() => decode(Buffer.from(value)), /INVALID_JSON/);
  }
  assert.deepEqual(decode(Buffer.from('[{"k":"}"},{"k":2}]')), [{ k: '}' }, { k: 2 }]);
  assert.equal(publicError(new Error('sensitive')), 'INVALID_STATUS');
  assert.equal(publicError(new QueryError('UNSAFE_PATH')), 'UNSAFE_PATH');
  assert.equal(probePid(process.pid), true);
  assert.throws(() => probePid(0));
});

test('Git identity survives absent OCC and verifies linked registrations in both directions', async t => {
  const { dir, save } = fixture(t);
  const primary = join(dir, 'plain'), common = join(primary, '.git');
  save(join(common, 'HEAD'), 'ref: refs/heads/main');
  mkdirSync(join(common, 'objects'));
  mkdirSync(join(common, 'refs'));
  const expected = { primary, common, root: null };
  assert.deepEqual(await resolveRepository(primary), expected);
  const linked = join(dir, 'linked'), entry = join(common, 'worktrees/w');
  save(join(linked, '.git'), 'gitdir: ' + entry);
  save(join(entry, 'commondir'), '../..');
  save(join(entry, 'gitdir'), join(linked, '.git'));
  assert.deepEqual(await resolveRepository(linked), expected);
  save(join(entry, 'gitdir'), join(primary, '.git'));
  await assert.rejects(resolveRepository(linked));
  symlinkSync(dir, join(common, 'bbx'));
  await assert.rejects(resolveRepository(primary), /UNSAFE_PATH/);
});

test('review ancestry follows verified commit parents and ignores message text and replacement objects', async t => {
  const { repo } = fixture(t), common = join(repo, '.git');
  const ancestor = 'a'.repeat(40), unrelated = 'b'.repeat(40);
  function commit(parent) {
    const body = `tree ${'c'.repeat(40)}\nparent ${parent}\n\nparent ${unrelated}\n`;
    const raw = Buffer.from(`commit ${body.length}\0${body}`);
    const oid = createHash('sha1').update(raw).digest('hex');
    const folder = join(common, 'objects', oid.slice(0, 2));
    mkdirSync(folder, { recursive: true });
    const path = join(folder, oid.slice(2));
    writeFileSync(path, deflateSync(raw));
    return { oid, path };
  }
  const middle = commit(ancestor), tip = commit(middle.oid);
  const query = () => readAncestors(common, [tip.oid], [ancestor, unrelated]);
  assert.deepEqual((await query()).get(tip.oid), new Set([ancestor]));
  const cache = new ByteBudgetLru(4096);
  const window = { tip: tip.oid, wanted: new Set([middle.oid, ancestor]), stops: new Set([middle.oid]) };
  const bounded = await readAncestors(common, [window, { tip: middle.oid, wanted: [ancestor], stops: [middle.oid] }], cache);
  assert.deepEqual(bounded.get(tip.oid), new Set([middle.oid]));
  assert.deepEqual(bounded.get(middle.oid), new Set());
  assert.equal(cache.size, 1);
  writeFileSync(middle.path, deflateSync('commit 0\0'));
  assert.equal((await query()).get(tip.oid).size, 0);
  const unbounded = { tip: tip.oid, wanted: [ancestor] };
  assert.deepEqual((await readAncestors(common, unbounded, cache)).get(tip.oid), new Set());
  assert.equal(cache.size, 1);
  assert.equal(commit(ancestor).oid, middle.oid);
  assert.deepEqual((await readAncestors(common, [unbounded], cache)).get(tip.oid), new Set([ancestor]));
  assert.equal(cache.size, 2);
  assert.deepEqual((await readAncestors(common, [window], cache)).get(tip.oid), new Set([middle.oid]));
  assert.deepEqual((await readAncestors(join(repo, 'other.git'), [unbounded], cache)).get(tip.oid), new Set());
});

test('exact GC hard-link pairs, immutable pending reports and ancestor protection', async t => {
  const { root, dir, save } = fixture(t);
  const live = join(root, 'delegation_branches/a.json');
  const archive = join(root, 'archive/delegation_branches');
  const peer = join(archive, 'a.json');
  mkdirSync(archive, { recursive: true });
  save(live, { a: 1 });
  linkSync(live, peer);
  for (const path of [live, peer]) assert.deepEqual(decode((await read(path)).bytes), { a: 1 });
  const extra = join(dir, 'extra');
  linkSync(live, extra);
  await assert.rejects(read(live), /UNSAFE_PATH/);
  unlinkSync(extra);
  renameSync(peer, join(archive, 'b.json'));
  await assert.rejects(read(live), /UNSAFE_PATH/);
  const report = join(dir, 'r1.json');
  save(report, {});
  linkSync(report, join(dir, '.r1.json.pending'));
  await assert.rejects(read(report, { review: true }), /UNSAFE_PATH/);
  chmodSync(report, 0o400);
  await assert.rejects(read(report), /UNSAFE_PATH/);
  assert.deepEqual(decode((await read(report, { review: true })).bytes), {});
  symlinkSync(root, join(dir, 'alias'));
  await assert.rejects(read(join(dir, 'alias/instances/ui.json')), /UNSAFE_PATH/);
});

test('LRU accounts for UTF-8 bytes, reads, replacements and oversize entries', () => {
  const cache = new ByteBudgetLru(6);
  cache.set('a', '中');
  assert.equal(cache.bytes, 6);
  cache.set('b', 2, 3).set('c', 3, 3);
  assert.equal(cache.get('b'), 2);
  cache.set('d', 4, 2);
  assert.equal(cache.has('c'), false);
  cache.set('b', 5, 7);
  assert.equal(cache.bytes, 2);
  assert.equal(cache.size, 1);
  cache.clear();
  assert.equal(cache.bytes, 0);
});

test('JSONL cursor defers partial lines, skips oversize records and detects replacement and rewrite', async t => {
  const { dir } = fixture(t);
  const path = join(dir, 'stream');
  const cursor = new JsonlTailCursor();
  const rows = [];
  const scan = () => cursor.scan(path, row => rows.push(row), () => { rows.length = 0; });
  writeFileSync(path, '1\n{"x":');
  assert.equal((await scan()).committedOffset, 2);
  assert.equal((await scan()).lines, 0);
  appendFileSync(path, '2}\n' + 'x'.repeat(MAX_JSONL_LINE_BYTES + 1) + '\n{\n3\n');
  const result = await scan();
  assert.equal(result.reset, false);
  assert.equal(result.oversized_line, 1);
  assert.equal(result.invalid_json, 1);
  assert.deepEqual(rows.map(row => row.error ?? row.value), [1, { x: 2 }, 'oversized_line', 'invalid_json', 3]);
  assert.equal((await scan()).lines, 0);
  writeFileSync(path, '4\n');
  assert.equal((await scan()).reset, true);
  writeFileSync(path, '5\n6\n');
  assert.equal((await scan()).reset, true);
  assert.deepEqual(rows.map(row => row.value), [5, 6]);
  renameSync(path, path + '.old');
  writeFileSync(path, '5\n6\n7\n');
  assert.equal((await scan()).reset, true);
  assert.deepEqual(rows.map(row => row.ordinal), [1, 2, 3]);
});

const jsonl = rows => rows.map(row => JSON.stringify(row)).join('\n');
const msg = (type, turn_id, fields = {}) => ({ type: 'event_msg', payload: { type, turn_id, ...fields } });
const meta = (id, spawn) => ({ type: 'session_meta', payload: { id, cwd: '/repo', cli_version: '0.179.0',
  source: spawn ? { subagent: { thread_spawn: spawn } } : 'cli' } });
const rollout = (dir, id) => join(dir, 'codex-home/sessions/2026/01/01/rollout-2026-01-01T00-00-00-' + id + '.jsonl');

test('native rollout slices enforce grants, closed intervals and incremental checkpoints', async t => {
  const { dir, save, repo } = fixture(t), caches = createTraceCaches();
  const path = rollout(dir, 's');
  const reads = [{ path: 'src/a', start_line: 1, end_line: 4 }];
  save(path, jsonl([meta('s'), msg('task_started', 'first'),
    msg('item_completed', undefined, { item: { type: 'commandExecution', started_at_ms: 5, completed_at_ms: 13, command: 'private' } }),
    msg('token_usage_record', 'first', { usage: { input_tokens: 3 } }),
    msg('task_complete', 'first', { time_to_first_token_ms: 17, last_agent_message: JSON.stringify({ state: 'need_context', reads }) }),
    msg('item_completed', undefined, { item: { type: 'outside' } })]));
  const cold = await indexCodexRollouts(caches);
  assert.deepEqual(await indexCodexRollouts(caches), cold);
  appendFileSync(path, 'x'.repeat(MAX_JSONL_LINE_BYTES + 1) + '\n' + jsonl([
    msg('task_started', 'other'), msg('task_complete', 'other', { last_agent_message: 'private' })]) + '\n');
  const facts = await indexCodexRollouts(caches);
  assert.deepEqual(facts, await indexCodexRollouts());
  assert.equal(facts.length, 3);
  const busy = { kind: 'ledger_turn', repo, source: 'ledger', fact_id: 'busy', payload: { event_id: 'busy',
    provider: 'codex', action: 'turn_failed', reason: 'session_busy', policy_id: 'guard:rpc_roles.exec.readonly',
    session_id: 's', turn_id: 'other' } };
  const { grants } = correlateFacts({ repo, facts: [...facts, busy], live_turns: [{ repo, session_id: 's', turn_id: 'first' }] });
  const grant = grants.codex.get('s');
  const detail = await sliceCodexTrajectory('s', null, grant, caches);
  assert.deepEqual(detail.reads, reads);
  assert.equal(detail.steps[1].duration_ms, 8);
  assert.equal(detail.steps[2].input_tokens, 3);
  assert.equal(detail.steps.at(-1).time_to_first_token_ms, 17);
  assert.equal(detail.oversized_line, 1);
  assert.equal(detail.unattributed_steps, 1);
  assert.doesNotMatch(JSON.stringify(detail), /private|outside|other/);
  await assert.rejects(sliceCodexTrajectory('s', 'other', grant), /INVALID_DETAIL/);
  await assert.rejects(sliceCodexTrajectory('s', null, {}), /INVALID_DETAIL/);
  save(path, jsonl([meta('s'), msg('task_started', 'new'), msg('turn_aborted', 'new')]));
  await assert.rejects(sliceCodexTrajectory('s', 'first', grant, caches), /TRACE_UNAVAILABLE/);
});

test('only explicit parent calls propagate child grants across a reused thread', async t => {
  const { dir, save, repo } = fixture(t);
  const call = (turn, tool) => msg('item_completed', turn, { item: { type: 'collabAgentToolCall', tool, receiver_thread_ids: ['child'] } });
  save(rollout(dir, 'parent'), jsonl([meta('parent'), msg('task_started', 'a'), call('a', 'spawnAgent'),
    msg('task_complete', 'a'), msg('task_started', 'b'), call('b', 'sendInput'), msg('task_complete', 'b')]));
  const caches = createTraceCaches(), childPath = rollout(dir, 'child');
  save(childPath, jsonl([meta('child', { parent_thread_id: 'parent', depth: 1, agent_role: 'worker' }),
    { ...msg('task_started', 'x', { root_turn_id: 'a' }), timestamp: '2026-01-01T00:00:00.000Z' },
    msg('token_usage_record', 'x', { usage: { input_tokens: 11, cached_input_tokens: 3, output_tokens: 5 } }),
    { type: 'token_usage_record', payload: { reasoning_output_tokens: 2 } }]));
  const open = await indexCodexRollouts(caches);
  const children = (facts, id) => facts.find(f => f.kind === 'codex_turn_span' &&
    f.payload.session_id === 'parent' && f.payload.turn_id === id).payload.child_turns;
  assert.deepEqual(children(open, 'a'), [{ session_id: 'child', turn_id: 'x',
    input_tokens: 11, cached_input_tokens: 3, output_tokens: 5 }]);
  appendFileSync(childPath, jsonl([
    { ...msg('task_complete', 'x'), timestamp: '2026-01-01T00:00:00.125Z' },
    msg('token_usage_record', undefined, { input_tokens: 999 }),
    msg('task_started', 'y', { root_turn_id: 'b' }),
    msg('token_usage_record', 'y', { token_usage: { input_tokens: 17, output_tokens: 0 } }),
    msg('turn_aborted', 'y', { duration_ms: 42 }),
    msg('task_started', 'z'), msg('token_usage_record', 'z', { input_tokens: 500 }),
    msg('task_complete', 'z')]) + '\n');
  const facts = await indexCodexRollouts(caches);
  assert.deepEqual(facts, await indexCodexRollouts());
  assert.deepEqual(facts, await indexCodexRollouts(caches));
  assert.deepEqual(children(facts, 'a'), [{ session_id: 'child', turn_id: 'x',
    input_tokens: 11, cached_input_tokens: 3, output_tokens: 5, reasoning_tokens: 2, duration_ms: 125 }]);
  assert.deepEqual(children(facts, 'b'), [{ session_id: 'child', turn_id: 'y',
    input_tokens: 17, output_tokens: 0, duration_ms: 42 }]);
  for (const [turn_id, child] of [['a', 'x'], ['b', 'y']]) {
    const { grants } = correlateFacts({ repo, facts, live_turns: [{ repo, session_id: 'parent', turn_id }] });
    assert.deepEqual([...grants.codex.get('child').allowedTurnIds], [child]);
  }
});

test('host hook identities group both providers without creating Codex or AGY read grants', async t => {
  const { repo, journal, save, ts } = fixture(t);
  const hook = { component: 'runtime_hook', action: 'pre_tool_deny', ts, exit_code: 1,
    anomaly_type: 'SUBAGENT_GUARD_DENY', local_only: { repo, conversation_id: 'host' } };
  save(journal, jsonl([
    { ...hook, event_id: 'a', provider: 'agy' },
    { ...hook, event_id: 'b', provider: 'codex' },
    { ...hook, event_id: 'c', component: 'codex_hook' },
    { ...hook, event_id: 'd', component: 'codex_hook', local_only: { repo, conversation_id: 'other' } },
    { ...hook, event_id: 'e', component: 'codex_hook', local_only: { repo, conversation_id: '../bad' } },
  ]));
  const { facts } = await ingestLedger();
  assert.deepEqual(facts.map(f => f.payload.host_session_id), ['host', 'host', 'host', 'other', null]);
  assert.equal(facts[0].payload.conv_id, 'host');
  for (const { payload } of facts.slice(1)) {
    assert.equal(payload.provider, 'codex');
    assert.equal(payload.conv_id, undefined);
    assert.equal(payload.session_id, null);
  }
  const { grants } = correlateFacts({ repo, facts });
  assert.equal(grants.codex.size, 0);
  assert.equal(grants.agy.size, 0);
});

test('AGY status without a receipt cannot expose a foreign target through workspace metering', async t => {
  const { repo, dir, journal, save, ts } = fixture(t);
  const path = join(dir, '.gemini/antigravity/brain/shared/.system_generated/logs/transcript.jsonl');
  const local_only = { repo, workspace: repo, conversation_id: 'shared' };
  save(journal, jsonl([...[1, 2].map(index => ({ provider: 'agy', component: 'agy_hook', action: 'agy_response',
    event_id: `step-${index}`, idempotency_key: `agy:shared:${index}`, ts, local_only, metrics: { created_at: ts } })),
    { component: 'runtime_hook', action: 'post_tool_bbx', event_id: 'local', preflight_event_id: 'pf',
      exit_code: 0, ts, local_only }]));
  const foreign = join(dir, 'foreign');
  const planner = (step_index, ...tool_calls) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: ts,
    content: 'private response', tool_calls });
  const local = { name: 'bbx-runtime_bbx_bbx_review', id: 'review', args: { repo } };
  const lazy = { name: 'call_mcp_tool', arguments: JSON.stringify({ ServerName: '"bbx-runtime_bbx"',
    ToolName: '"bbx_status"', Arguments: JSON.stringify({ repo: JSON.stringify(foreign) }) }) };
  for (const calls of [
    [lazy],
    [{ name: 'run_command', args: { CommandLine: `bbx status ${foreign}`, Cwd: repo } }],
    [{ name: 'run_command', arguments: JSON.stringify({ CommandLine: JSON.stringify(`bbx status '${foreign}'`) }) }],
    [local, { name: 'run_command', args: { CommandLine: `/opt/tools/bbx status "${foreign}"` } }],
    [{ name: 'run_command', args: { CommandLine: `bbx status ${repo} && bbx status ${foreign}` } }],
    [{ name: 'run_command', args: { CommandLine: `bbx status ${repo}\nbbx status ${foreign}` } }],
    [{ name: 'run_command', args: { CommandLine: `bbx status ${repo} --repo=${foreign}` } }],
    [{ name: 'run_command', args: { CommandLine: `bbx status ${repo}`, command: `bbx status ${foreign}` } }],
    [{ name: 'run_command', args: { CommandLine: 'bbx status "$TARGET"', Cwd: repo } }],
    [{ name: 'run_command', args: { CommandLine: 'bbx status', Cwd: repo } }],
    [{ name: 'run_command', args: { CommandLine: `env bbx status ${foreign}` } }],
    [{ name: 'call_mcp_tool', args: { serverName: 'extension_bbx', toolName: 'bbx_status', arguments: { repo: foreign } } }],
    [{ name: 'bbx_status', arguments: { repo: foreign } }],
    [{ name: 'bbx_bbx_status', args: JSON.stringify({ repo: foreign }) }],
    [{ name: 'bbx-runtime_bbx_bbx_status', arguments: { repo: foreign } }],
    [{ name: 'extension_bbx_bbx_status', args: { repo: foreign } }],
    [local, lazy],
    [{ name: 'call_mcp_tool', args: { ServerName: 'bbx', ToolName: 'bbx_status', Arguments: '{' } }],
    [{ name: 'call_mcp_tool', args: { ServerName: 'bbx', ToolName: 'bbx_status', Arguments: { repo }, arguments: { repo: foreign } } }],
    [{ name: 'bbx_status', args: {} }],
  ]) {
    save(path, jsonl([{ type: 'USER_INPUT', created_at: ts, content: 'private prompt' }, planner(1, local),
      { type: 'GENERIC', tool_call_id: 'review', content: JSON.stringify({ preflight_event_id: 'pf' }) },
      planner(2, ...calls), { type: 'GENERIC', content: 'private result' }]));
    const detail = await readDetail(repo, 'agy:shared');
    assert.deepEqual(detail.steps, [{ kind: 'PLANNER_RESPONSE', ts, step_index: 1, summary: 'bbx_review' }]);
  }
});

test('AGY local plugin calls normalize to one tool identity and retain verified plan paths', async t => {
  const { repo, dir, save, ts } = fixture(t);
  const plan = join(dir, 'plan.md');
  const calls = [
    { name: 'call_mcp_tool', args: { serverName: 'bbx-runtime_bbx', toolName: 'bbx_branch',
      arguments: JSON.stringify(JSON.stringify({ repo, plan })) } },
    { name: 'call_mcp_tool', arguments: { ServerName: 'plugin_bbx', ToolName: 'bbx_branch', Arguments: { repo, plan } } },
    { name: 'bbx_branch', args: { repo, plan } },
    { name: 'plugin_bbx_bbx_branch', arguments: JSON.stringify({ repo, plan }) },
    { name: 'run_command', args: { CommandLine: `bbx branch '${repo}' --plan "${plan}"` } },
  ];
  const rows = calls.map((call, step_index) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: ts, tool_calls: [call] }));
  save(join(dir, '.gemini/antigravity/brain/local/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'local' }, ...rows]));
  const [header, ...steps] = await ingestAgySteps('local', { repo, singleRepo: true,
    stepRepos: new Map(rows.map(row => [row.step_index, repo])) });
  assert.equal(header.payload.single_repo, true);
  assert.equal(steps.length, calls.length);
  for (const { payload } of steps) {
    assert.deepEqual([payload.server_name, payload.tool_name, payload.repo, payload.plan], ['bbx', 'bbx_branch', repo, plan]);
  }
});

test('AGY literal local CLI status establishes its target without a receipt', async t => {
  const { dir, repo, save, ts } = fixture(t);
  save(join(dir, '.gemini/antigravity/brain/status/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'status' },
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: ts, tool_calls: [
      { name: 'run_command', arguments: { CommandLine: `bbx status "${repo}"` } }] },
    { type: 'GENERIC', content: 'local result' }]));
  const [header, step] = await ingestAgySteps('status', { repo, singleRepo: true, stepRepos: new Map([[1, repo]]) });
  assert.equal(header.payload.single_repo, true);
  assert.equal(step.payload.tool_name, 'bbx_status');
  assert.equal(step.payload.repo, repo);
  assert.doesNotMatch(JSON.stringify(step), /CommandLine|local result/);
});

test('AGY conversation pointers only recover explicitly targeted local GENERIC receipts', async t => {
  const { dir, repo, save, ts } = fixture(t), workspace = join(dir, 'workspace');
  const rows = [{ type: 'USER_INPUT', created_at: ts, content: 'AGY_SECRET_SENTINEL_9A2B prompt' }];
  const add = (step_index, name, args, fields) => {
    const id = `call-${step_index}`;
    rows.push({ type: 'PLANNER_RESPONSE', step_index, created_at: ts, content: 'AGY_SECRET_SENTINEL_9A2B response',
      tool_calls: [{ id, name, args }] },
    { type: 'GENERIC', tool_call_id: id, content: JSON.stringify({ ...fields, text: 'AGY_SECRET_SENTINEL_9A2B result' }) });
  };
  add(1, 'bbx_branch', { repo }, { instance_id: 'instance' });
  add(2, 'run_command', { CommandLine: `bbx exec ${repo} --prompt 'AGY_SECRET_SENTINEL_9A2B request'` }, { session_id: 'session' });
  add(3, 'bbx_batch', { repo }, { run_id: 'run' });
  add(4, 'bbx_branch', { repo: workspace }, { instance_id: 'instance' });
  add(5, 'bbx_exec', { repo }, { session_id: 'other' });
  add(6, 'bbx_exec', { repo }, { session_id: 'session', preflight_event_id: 'foreign' });
  add(7, 'bbx_branch', {}, { instance_id: 'instance' });
  add(8, 'bbx_branch', { repo }, { instance_id: 'instance', run_id: 'other' });
  add(9, 'bbx_status', { repo }, {});
  add(10, 'bbx_exec', { repo }, { session_id: 'session', preflight_event_id: 'unknown' });
  save(join(dir, '.gemini/antigravity/brain/pointer/.system_generated/logs/transcript.jsonl'), jsonl(rows));
  const options = { repo, singleRepo: true, stepRepos: new Map([[1, workspace], [2, workspace]]),
    receipts: new Map([['foreign', false]]), localIds: { instances: new Set(['instance']),
      runs: new Set(['run']), sessions: new Set(['session']) } };
  await assert.rejects(ingestAgySteps('pointer', options), /INVALID_DETAIL/);
  const [header, ...steps] = await ingestAgySteps('pointer', { ...options, anchoredHint: true });
  assert.equal(header.payload.single_repo, false);
  assert.deepEqual(steps.map(f => f.payload.step_index), [1, 2, 3]);
  assert.doesNotMatch(JSON.stringify(steps), /AGY_SECRET_SENTINEL_9A2B|CommandLine/);
  const detail = await sliceAgyTrajectory('pointer', { full: false,
    allowedSteps: new Set(steps.map(f => f.payload.step_index)) });
  assert.deepEqual(detail.steps.map(s => s.summary), ['bbx_branch', 'bbx_exec', 'bbx_batch']);
  assert.doesNotMatch(JSON.stringify(detail), /AGY_SECRET_SENTINEL_9A2B/);
  const hinted = await ingestAgySteps('pointer', { ...options, anchoredHint: true, localIds: null });
  assert.equal(hinted.length, 1);
  assert.equal(hinted[0].payload.single_repo, false);
});

test('AGY plan session pointers agree with quoted MCP plan arguments and reject mismatched identities', async t => {
  const { dir, save, ts, repo, journal } = fixture(t);
  const folder = join(dir, '.gemini/antigravity/brain/author');
  const plan = join(folder, 'implementation_plan.md');
  const pointer = { ts, event_id: 'stop', component: 'runtime_hook', action: 'stop_check', exit_code: 0,
    idempotency_key: 'plan_sess_author', local_only: { repo, workspace: repo, conversation_id: 'author', raw_diag: folder } };
  save(journal, jsonl([pointer, { ...pointer, event_id: 'wrong', idempotency_key: 'plan_sess_other' }]));
  const { facts } = await ingestLedger();
  assert.equal(facts[0].payload.plan, plan);
  assert.equal(facts[1].payload.plan, undefined);
  save(join(dir, '.gemini/antigravity/brain/next/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', content: 'resume', created_at: ts },
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: ts, tool_calls: [{ name: 'call_mcp_tool',
      arguments: { ServerName: 'bbx', ToolName: 'bbx_branch', Arguments: JSON.stringify({ plan }) } }] }]));
  const [, step] = await ingestAgySteps('next', { repo, stepRepos: new Map([[1, repo]]) });
  assert.equal(step.payload.plan, plan);
});

test('native AGY cache reads and successful branch snapshots retain only attribution fields', async t => {
  const { dir, save, ts, repo } = fixture(t);
  const path = join(dir, '.gemini/antigravity/brain/branch-session/.system_generated/logs/transcript.jsonl');
  const planner = (step_index, token_usage) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: ts,
    model: 'planner', token_usage, tool_calls: [{ name: 'call_mcp_tool', arguments: {
      ServerName: 'bbx', ToolName: 'bbx_branch', Arguments: JSON.stringify({ repo }) } }] });
  const response = extra => ({ type: 'GENERIC', content: JSON.stringify({ ok: true, branch: 'ui',
    target_ref: 'refs/heads/feat/ui', instance_id: 'i', contract_version: 2, child_wt: 'PRIVATE_CHILD_PATH', ...extra }) });
  save(path, jsonl([{ type: 'USER_INPUT', created_at: ts, content: 'plan' },
    planner(1, { input_tokens: 20, cache_read_tokens: 12 }), response({}),
    planner(2, { cached_input_tokens: 0, cache_read_tokens: 15 }), response({}),
    planner(3, { cache_read_tokens: 9 }), response({ ok: false })]));
  const facts = await ingestAgySteps('branch-session', { repo, stepRepos: new Map([[1, repo], [2, repo], [3, repo]]),
    localIds: { instances: new Set(['i']) } });
  assert.equal(facts.length, 3);
  const [, first, second] = facts;
  assert.equal(first.payload.model, 'planner');
  assert.equal(first.payload.cached_input_tokens, 12);
  assert.equal(second.payload.cached_input_tokens, 0);
  assert.equal(first.payload.instance_id, 'i');
  assert.equal(first.payload.branch, 'ui');
  assert.equal(first.payload.target_ref, 'refs/heads/feat/ui');
  assert.equal(first.payload.contract_version, 2);
  assert.equal(first.payload.preflight_event_id, undefined);
  assert.equal(JSON.stringify(facts).includes('PRIVATE_CHILD_PATH'), false);
});

test('AGY provisional headers, receipt metadata and shared conversation redaction', async t => {
  const { dir, save, ts, repo } = fixture(t), caches = createTraceCaches();
  const path = join(dir, '.gemini/antigravity/brain/c/.system_generated/logs/transcript.jsonl');
  const sentinel = 'AGY_REDACTION_SENTINEL_7F3C';
  save(path, jsonl([{ type: 'USER_INPUT', created_at: ts, content: sentinel + ' prelude' }]));
  assert.equal(await headerAt('c', caches), null);
  const planner = step_index => ({ type: 'PLANNER_RESPONSE', step_index, created_at: ts, content: sentinel,
    model: 'model', token_usage: { input_tokens: 7 }, tool_calls: [{ name: 'call_mcp_tool', arguments: {
      ServerName: '"bbx"', ToolName: JSON.stringify(JSON.stringify('bbx_review')), Other: sentinel } }] });
  const receipt = { instance_id: 'i', run_id: 'r', preflight_event_id: 'pf1' };
  appendFileSync(path, jsonl([planner(1), { type: 'GENERIC', content: JSON.stringify(receipt) }, planner(2)]) + '\n');
  const facts = await ingestAgySteps('c', { repo, stepRepos: new Map([[1, repo], [2, '/other']]), singleRepo: true }, caches);
  assert.equal(facts[0].payload.single_repo, false);
  assert.equal(facts[1].payload.instance_id, 'i');
  assert.equal(facts[1].payload.input_tokens, 7);
  assert.equal(facts.length, 2);
  assert.equal(JSON.stringify(facts).includes(sentinel), false);
  facts.push({ kind: 'ledger_agy_step', source: 'ledger', fact_id: 'e', repo, ts,
    payload: { conv_id: 'c', step_index: 1, event_id: 'e' } });
  // Metering alone does not establish the target of the tool call.
  const unverified = correlateFacts({ repo, facts }).grants.agy.get('c');
  assert.equal(unverified.full, false);
  assert.deepEqual(unverified.allowedSteps, new Set());
  assert.deepEqual((await sliceAgyTrajectory('c', unverified, caches)).steps, []);
  facts.push({ kind: 'ledger_hook', source: 'ledger', fact_id: 'hook1', repo, ts,
    payload: { event_id: 'hook1', component: 'runtime_hook', action: 'post_tool_bbx',
      workspace: repo, conv_id: 'c', preflight_event_id: 'pf1', exit_code: 0 } });
  const grant = correlateFacts({ repo, facts }).grants.agy.get('c');
  assert.equal(grant.full, false);
  assert.deepEqual(grant.allowedSteps, new Set([1]));
  const detail = await sliceAgyTrajectory('c', grant, caches);
  assert.equal(JSON.stringify(detail).includes(sentinel), false);
  assert.deepEqual(detail.steps, [{ kind: 'PLANNER_RESPONSE', ts, step_index: 1, summary: 'bbx_review' }]);
  await assert.rejects(sliceAgyTrajectory('c', undefined), /INVALID_DETAIL/);
  save(path, jsonl([{ type: 'USER_INPUT', created_at: ts, content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=${repo}]` }]));
  assert.equal((await headerAt('c', caches)).payload.lock.repo, repo);
});

test('AGY boundaries stay on the header and cannot authorize prose or summaries', async t => {
  const { dir, save, repo, ts } = fixture(t);
  const path = join(dir, '.gemini/antigravity/brain/boundary/.system_generated/logs/transcript.jsonl');
  const call = id => ({ id, call_id: id, name: 'call_mcp_tool', arguments: {
    ServerName: '"bbx"', ToolName: '"bbx_wait"' } });
  save(path, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'prelude' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 7, content: 'foreign prose', tool_calls: [call('a'), call('b')] },
    { type: 'GENERIC', tool_call_id: 'b', content: JSON.stringify({ instance_id: 'other', preflight_event_id: 'b' }) },
    { type: 'GENERIC', tool_call_id: 'a', content: JSON.stringify({ instance_id: 'local', preflight_event_id: 'a' }) },
  ]));
  const facts = await ingestAgySteps('boundary', { repo, singleRepo: true, stepRepos: new Map([[7, repo]]),
    receipts: new Map([['a', true], ['b', true]]) });
  assert.equal(facts.length, 1);
  assert.equal(facts[0].payload.single_repo, false);
  assert.deepEqual(facts[0].payload.boundary_steps, [7]);
  assert.equal(JSON.stringify(facts).includes('foreign prose'), false);
  const result = await sliceAgyTrajectory('boundary', { full: true, allowedSteps: new Set([7]), boundarySteps: new Set([7]) });
  assert.deepEqual(result.steps, []);
});

test('shared AGY summaries validate ticketed wait, real pending timeout, multi-batch wait and gate-failed review', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const path = join(dir, '.gemini/antigravity/brain/tickets/.system_generated/logs/transcript.jsonl');
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const call = (id, tool) => ({ id, name: 'call_mcp_tool', arguments: {
    ServerName: '"bbx"', ToolName: JSON.stringify(tool) } });
  const planner = (step_index, ...tools) => ({ type: 'PLANNER_RESPONSE', step_index, created_at: at(step_index),
    content: 'private conversation', tool_calls: tools });
  const ticket = { instance_id: 'i', run_id: 'run', slice_id: 's', lease_id: 'l1', generation: 1 };
  const ticket2 = { instance_id: 'i', run_id: 'run2', slice_id: 's2', lease_id: 'l2', generation: 1 };
  const wait = { ok: true, ...ticket, preflight_event_id: 'wait', timed_out: false };
  const timeout = { ok: true, preflight_event_id: 'timeout', timed_out: true, pending: ['l1', 'l2'] };
  const gateFailed = { ok: false, instance_id: 'i', reason: 'REVIEW_GATE_FAILED', preflight_event_id: 'gate-fail' };
  const reviewed_sha = 'a'.repeat(40);
  const reviewed = { instance_id: 'i', session_id: 'reviewer', preflight_event_id: 'pf',
    reviewed_sha, round: 1, contract_version: 1, verdict: 'PASS', gate_only_refresh: false };
  save(path, jsonl([{ type: 'USER_INPUT', created_at: ts, content: 'prelude' },
    planner(1, call('c1', 'bbx_wait')), { type: 'GENERIC', tool_call_id: 'c1', content: JSON.stringify(wait) },
    planner(2, call('c2', 'bbx_review')), { type: 'GENERIC', tool_call_id: 'c2', content: JSON.stringify(reviewed) },
    planner(3, call('c3', 'bbx_wait')), { type: 'GENERIC', tool_call_id: 'c3', content: JSON.stringify(timeout) },
    planner(4, call('c4a', 'bbx_wait'), call('c4b', 'bbx_wait')),
    { type: 'GENERIC', tool_call_id: 'c4a', content: JSON.stringify({ ...wait, preflight_event_id: 'wait-a' }) },
    { type: 'GENERIC', tool_call_id: 'c4b', content: JSON.stringify({ ok: true, ...ticket2, preflight_event_id: 'wait-b', timed_out: false }) },
    planner(5, call('c5', 'bbx_review')), { type: 'GENERIC', tool_call_id: 'c5', content: JSON.stringify(gateFailed) }]));
  const receipts = new Map([['wait', true], ['pf', true], ['timeout', true],
    ['wait-a', true], ['wait-b', true], ['gate-fail', true]]);
  const stepRepos = new Map([[1, repo], [2, repo], [3, repo], [4, repo], [5, repo], [6, '/other']]);
  const facts = await ingestAgySteps('tickets', { repo, stepRepos, receipts }, caches);
  assert.deepEqual(await ingestAgySteps('tickets', { repo, stepRepos, receipts }, caches), facts);
  assert.equal(facts[1].payload.lease_id, 'l1');
  assert.equal(facts[2].payload.reviewed_sha, reviewed_sha);
  assert.deepEqual(facts[3].payload.pending, ['l1', 'l2']);
  assert.equal(facts[3].payload.instance_id, undefined);
  assert.equal(facts[3].payload.timed_out, true);
  assert.equal(facts[5].payload.reason, 'REVIEW_GATE_FAILED');
  function add(kind, payload, n) {
    facts.push({ kind, payload, repo, ts: at(n), source: 'fixture', fact_id: `receipt${facts.length}` });
  }
  add('occ_instance', { instance_id: 'i', created_at: ts, target_ref: 'refs/heads/feat/ui', reviews: [
    { round: 1, reviewed_sha, verdict: 'PASS', intent_aligned: true, started_at: at(1), ended_at: at(3) }] }, 0);
  add('occ_run', { run_id: 'run', instance_id: 'i', created_at: ts, slices: { s: {
    generation: 1, lease: { ...ticket, state: 'ABORTED' }, rounds: [] } } }, 0);
  add('occ_run', { run_id: 'run2', instance_id: 'i', created_at: ts, slices: { s2: {
    generation: 1, lease: { ...ticket2, state: 'ACTIVE' }, rounds: [] } } }, 0);
  add('ledger_occ_op', { component: 'worktree_occ', action: 'wait', event_id: 'wait' }, 1);
  add('ledger_occ_op', { component: 'worktree_occ', action: 'wait', event_id: 'timeout' }, 3);
  add('ledger_occ_op', { component: 'worktree_occ', action: 'wait', event_id: 'wait-a' }, 4);
  add('ledger_occ_op', { component: 'worktree_occ', action: 'wait', event_id: 'wait-b' }, 4);
  add('ledger_occ_op', { component: 'bbx_cli', action: 'review_gate_failed', event_id: 'gate-fail',
    instance_id: 'i', exit_code: 1 }, 5);
  add('ledger_turn', { provider: 'codex', action: 'turn_complete', event_id: 'reviewed', preflight_event_id: 'pf',
    policy_id: 'guard:rpc_roles.review', branch: 'ui', session_id: 'reviewer', turn_id: 't', turn_started: true,
    exit_code: 0, metrics: { input_tokens: 11, output_tokens: 4 } }, 2);
  for (const index of [1, 2, 3, 4, 5]) add('ledger_agy_step', { event_id: `step${index}`, provider: 'agy',
    action: 'agy_response', step_index: index, conv_id: 'tickets', step_ts: at(index),
    metrics: { input_tokens: 10 } }, index);
  const linked = correlateFacts({ repo, facts });
  const grant = linked.grants.agy.get('tickets');
  assert.deepEqual(grant, { full: false, allowedSteps: new Set([1, 2, 3, 4, 5]) });
  assert.deepEqual(linked.steps.map(s => [s.step_index, s.trace_id]), [1, 2, 3, 4, 5].map(i => [i, 'tree:i']));
  const detail = await sliceAgyTrajectory('tickets', grant, caches);
  assert.deepEqual(detail.steps.map(s => s.summary),
    ['bbx_wait', 'bbx_review', 'bbx_wait', 'bbx_wait', 'bbx_wait', 'bbx_review']);
  assert.equal(JSON.stringify(detail).includes('private conversation'), false);
  const wrong = structuredClone(facts);
  wrong[1].payload.generation = 2;
  wrong[2].payload.reviewed_sha = 'b'.repeat(40);
  wrong[3].payload.pending = ['different'];
  wrong[4].payload.bbx_calls[1].lease_id = 'missing';
  wrong[5].payload.verdict = 'PASS';
  const rejected = correlateFacts({ repo, facts: wrong });
  assert.deepEqual(rejected.grants.agy.get('tickets').allowedSteps, new Set());
  // Cross-tree pending tickets must split to unbound_stream rather than picking either tree.
  const crossTree = structuredClone(facts);
  crossTree.push({ kind: 'occ_instance', source: 'fixture', fact_id: 'inst-j', repo, ts,
    payload: { instance_id: 'j', created_at: ts, target_ref: 'refs/heads/feat/other', reviews: [] } });
  crossTree.push({ kind: 'occ_run', source: 'fixture', fact_id: 'run-j', repo, ts,
    payload: { run_id: 'runj', instance_id: 'j', created_at: ts, slices: { sj: {
      generation: 1, lease: { instance_id: 'j', run_id: 'runj', slice_id: 'sj', lease_id: 'lj', generation: 1, state: 'ACTIVE' },
      rounds: [] } } } });
  crossTree[3].payload.pending = ['l1', 'lj'];
  const split = correlateFacts({ repo, facts: crossTree });
  assert.equal(split.grants.agy.get('tickets').allowedSteps.has(3), false);
  assert.equal(split.steps.find(s => s.step_index === 3).trace_id, 'unbound_stream');
});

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
    { ordinal: 6, timestamp: '2026-01-01T00:00:04.600Z', ...msg('task_complete', 'child-turn', {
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
    ['task_started', 'child-turn'], ['token_usage_record', 'child-turn'], ['task_complete', 'child-turn'],
  ]);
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
  save(cliPath, jsonl([
    lockRow,
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), tool_calls: [{ name: 'run_command',
      args: { CommandLine: `bbx submit "${repo}" --branch feat/ui --request-id req1 --verify-cmd "npm test" --slices '[{"slice_id":"s1","scope":{"allowed":["src/**"]}}]'` } }] },
    { type: 'GENERIC', content: JSON.stringify({ run_id: 'r1' }) },
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), tool_calls: [{ name: 'run_command',
      args: { CommandLine: `bbx wait "${repo}" --branch feat/ui --lease-ids '["l1"]'` } }] },
    { type: 'GENERIC', content: JSON.stringify({ timed_out: true, pending: ['l1'] }) },
  ]));
  const cliFacts = await ingestAgySteps('cli-json', {
    repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
    localIds: { runs: new Set(['r1']), leases: new Set(['l1']) },
  }, caches);
  assert.equal(cliFacts[0].payload.single_repo, true);
  assert.equal(cliFacts[0].payload.boundary_steps, undefined);
  assert.deepEqual(cliFacts.slice(1).map(f => f.payload.tool_name), ['bbx_submit', 'bbx_wait']);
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

test('AGY host file read/edit tools verify target paths, symlinks and relative Cwd while revoking cross-repo prose', async t => {
  const { dir, repo, save, ts } = fixture(t);
  const foreign = join(dir, 'foreign-repo');
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'file-auth';
  const transcriptPath = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);
  const ownPlan = join(dir, `.gemini/antigravity/brain/${convId}/implementation_plan.md`);
  const guidanceDoc = join(dir, '.gemini/config/plugins/bbx-conductor/rules/WORKFLOWS.md');
  const sharedCoordPlan = join(dir, '.gemini/antigravity/brain/coord-owner/implementation_plan.md');
  const foreignPlan = join(dir, '.gemini/antigravity/brain/coord-owner/foreign_plan.md');
  save(join(repo, 'README.md'), '# local');
  save(join(repo, 'src/app.mjs'), 'export default 1;');
  save(ownPlan, '# plan');
  save(guidanceDoc, '# workflows');
  save(sharedCoordPlan, '# frozen local plan');
  save(foreignPlan, '# foreign plan');
  save(join(foreign, 'secret.txt'), 'TOP_SECRET_B');
  symlinkSync(join(foreign, 'secret.txt'), join(repo, 'escape-link.txt'));
  symlinkSync(join(foreign, 'missing-subdir'), join(repo, 'dangling-escape'));

  const localBranchStep = {
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'LOCAL_BRANCH_PROSE',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  };
  const localBranchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-local', contract_version: 1,
    }),
  };

  // Positive: local repo read/edit, own brain plan, read-only guidance root, frozen localReadFiles, and Cwd+relative search
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_GOAL' },
    localBranchStep, localBranchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'READ_LOCAL_FILES',
      tool_calls: [
        { id: 'r1', name: 'read_file', arguments: { Path: join(repo, 'README.md') } },
        { id: 'r2', name: 'view_file', arguments: { TargetFile: ownPlan } },
        { id: 'r3', name: 'read_file', arguments: { Path: guidanceDoc } },
        { id: 'r4', name: 'read_file', arguments: { Path: sharedCoordPlan } },
        { id: 'r5', name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'src' } },
        { id: 'w1', name: 'edit_file', arguments: { Path: join(repo, 'src/app.mjs') } },
      ] },
  ]));
  const okFacts = await ingestAgySteps(convId, {
    repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
    localIds: { instances: new Set(['inst-local']) },
    localReadFiles: [sharedCoordPlan],
  }, createTraceCaches());
  assert.equal(okFacts[0].payload.single_repo, true);
  assert.equal(okFacts[0].payload.boundary_steps, undefined);
  assert.equal(okFacts[0].payload.conflict_steps, undefined);
  assert.doesNotMatch(JSON.stringify(okFacts.slice(1)), /host_reads|host_writes|README|app\.mjs/);

  // Negative: foreign read, symlink escape, dangling symlink escape, .. traversal, write to guidance root, unanchored relative path
  for (const [badCall, expectConflict] of [
    [{ name: 'read_file', arguments: { Path: join(foreign, 'secret.txt') } }, true],
    [{ name: 'view_file', arguments: { AbsolutePath: join(repo, 'escape-link.txt') } }, true],
    [{ name: 'read_file', arguments: { Path: join(repo, 'dangling-escape/secret.txt') } }, true],
    [{ name: 'read_file', arguments: { Path: `${repo}/../foreign-repo/secret.txt` } }, true],
    [{ name: 'read_file', arguments: { Path: foreignPlan } }, true],
    [{ name: 'grep_search', arguments: { Cwd: repo, SearchPath: '../foreign-repo' } }, true],
    [{ name: 'write_file', arguments: { Path: guidanceDoc } }, true],
    [{ name: 'read_file', arguments: { Path: 'src/app.mjs' } }, false],
  ]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_GOAL' },
      localBranchStep, localBranchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'FOREIGN_FILE_PROSE',
        tool_calls: [{ id: 'bad2', ...badCall }] },
    ]));
    const rejectedFacts = await ingestAgySteps(convId, {
      repo, singleRepo: true, stepRepos: new Map([[1, repo], [2, repo]]),
      localIds: { instances: new Set(['inst-local']) },
      localReadFiles: [sharedCoordPlan],
    }, createTraceCaches());
    assert.equal(rejectedFacts[0].payload.single_repo, false, JSON.stringify(badCall));
    assert.deepEqual(rejectedFacts[0].payload.boundary_steps, [2]);
    assert.deepEqual(rejectedFacts[0].payload.conflict_steps, expectConflict ? [2] : undefined);
  }
});

test('repository named bbx distinguishes git -C path arguments from wrapped or unverified BBX CLI executables', async t => {
  const { dir, save, ts } = fixture(t);
  const bbxRepo = join(dir, 'bbx');
  const otherRepo = join(dir, 'other');
  mkdirSync(bbxRepo, { recursive: true });
  mkdirSync(otherRepo, { recursive: true });
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'bbx-named-repo';
  const transcriptPath = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);
  const branchStep = targetRepo => ({
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'OPEN_BRANCH',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo: targetRepo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  });
  const branchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-bbx', contract_version: 1,
    }),
  };

  // 1. Local git -C /.../bbx status (including env wrapper) stays verified & single_repo=true
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'CHECK_BBX_REPO' },
    branchStep(bbxRepo), branchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'GIT_STATUS_LOCAL',
      tool_calls: [{ id: 'g2', name: 'run_command', arguments: {
        CommandLine: `git -C "${bbxRepo}" status --short && env GIT_OPTIONAL_LOCKS=0 git -C ${bbxRepo} rev-parse HEAD`,
      } }] },
  ]));
  const localBbx = await ingestAgySteps(convId, {
    repo: bbxRepo, singleRepo: true, stepRepos: new Map([[1, bbxRepo], [2, bbxRepo]]),
    localIds: { instances: new Set(['inst-bbx']) },
  }, createTraceCaches());
  assert.equal(localBbx[0].payload.single_repo, true);
  assert.equal(localBbx[0].payload.boundary_steps, undefined);
  assert.equal(localBbx[0].payload.conflict_steps, undefined);

  // 2. Foreign git -C /.../bbx from otherRepo (and git -C /.../other from bbxRepo) records conflict_steps & revokes prose
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'CHECK_OTHER_REPO' },
    branchStep(otherRepo), branchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'FOREIGN_BBX_GIT_C',
      tool_calls: [{ id: 'g2', name: 'run_command', arguments: { CommandLine: `git -C "${bbxRepo}" status` } }] },
  ]));
  const foreignGitC = await ingestAgySteps(convId, {
    repo: otherRepo, singleRepo: true, stepRepos: new Map([[1, otherRepo], [2, otherRepo]]),
    localIds: { instances: new Set(['inst-bbx']) },
  }, createTraceCaches());
  assert.equal(foreignGitC[0].payload.single_repo, false);
  assert.deepEqual(foreignGitC[0].payload.boundary_steps, [2]);
  assert.deepEqual(foreignGitC[0].payload.conflict_steps, [2]);

  // 3. Wrapped / subshell BBX CLI commands remain conservatively unverified
  for (const cmd of [`env FOO=1 bbx status "${bbxRepo}"`, `sh -c 'bbx status ${bbxRepo}'`]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'WRAPPED_BBX' },
      branchStep(bbxRepo), branchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'WRAPPED_CALL',
        tool_calls: [{ id: 'w2', name: 'run_command', arguments: { CommandLine: cmd } }] },
    ]));
    const wrapped = await ingestAgySteps(convId, {
      repo: bbxRepo, singleRepo: true, stepRepos: new Map([[1, bbxRepo], [2, bbxRepo]]),
      localIds: { instances: new Set(['inst-bbx']) },
    }, createTraceCaches());
    assert.equal(wrapped[0].payload.single_repo, false, cmd);
    assert.deepEqual(wrapped[0].payload.boundary_steps, [2]);
  }
});

test('AGY shell file operands, relative cd, nested independent git repos and published release symlinks enforce exact ownership', async t => {
  const { dir, repo, save, ts } = fixture(t);
  const foreign = join(dir, 'foreign-repo');
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'shell-and-nested';
  const transcriptPath = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);

  // 1. Ordinary subdirectory inside repo
  save(join(repo, 'README.md'), '# local readme');
  save(join(repo, 'packages/sub/index.mjs'), 'export const x = 1;');

  // 2. Same-repo registered Git worktree nested inside repo
  const sameRepoWt = join(repo, 'worktrees-nested/child');
  const wtAdmin = join(repo, '.git/worktrees/child');
  mkdirSync(sameRepoWt, { recursive: true });
  mkdirSync(wtAdmin, { recursive: true });
  save(join(wtAdmin, 'commondir'), '../..');
  save(join(wtAdmin, 'gitdir'), join(sameRepoWt, '.git'));
  save(join(sameRepoWt, '.git'), `gitdir: ${wtAdmin}`);
  save(join(sameRepoWt, 'child-file.mjs'), 'export const child = true;');

  // 3. Independent nested Git repository A/vendor/B with its own .git alongside an ordinary sibling vendor/clean-lib
  save(join(repo, 'vendor/clean-lib/helper.mjs'), 'export const helper = 2;');
  const nestedForeign = join(repo, 'vendor/subrepo');
  mkdirSync(join(nestedForeign, '.git/objects'), { recursive: true });
  mkdirSync(join(nestedForeign, '.git/refs'), { recursive: true });
  save(join(nestedForeign, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(nestedForeign, 'nested-secret.txt'), 'NESTED_SUBREPO_SECRET');
  const oversizedDir = join(repo, 'oversized-tree');
  for (let idx = 0; idx < 265; idx++) save(join(oversizedDir, `f-${idx}.txt`), 'line');

  // 4. Sibling foreign repo + symlinks inside repo (both direct file symlink and directory symlinks combined with ..)
  save(join(repo, 'filter.jq'), '.ok');
  save(join(repo, 'data.json'), '{"ok":true}');
  save(join(foreign, 'secret.txt'), 'FOREIGN_SIBLING_SECRET');
  save(join(foreign, 'secret.json'), '{"secret":"FOREIGN_JSON_SECRET"}');
  mkdirSync(join(foreign, 'nested-dir'), { recursive: true });
  mkdirSync(join(repo, 'links-box'), { recursive: true });
  symlinkSync(join(foreign, 'secret.txt'), join(repo, 'escape-link.txt'));
  symlinkSync(join(foreign, 'nested-dir'), join(repo, 'links-box/foreign-dir-link'));
  symlinkSync('../vendor/clean-lib', join(repo, 'links-box/clean-link'));

  // 5. Published release symlink layout (scripts/publish-release.sh:417-424) + retired snapshot + rogue external symlink
  const activeSha = 'a'.repeat(40);
  const retiredSha = 'b'.repeat(40);
  const releasesDir = join(dir, '.gemini-codex-runs/releases');
  const activeWorkflows = join(releasesDir, activeSha, 'bbx-conductor/rules/WORKFLOWS.md');
  const retiredWorkflows = join(releasesDir, retiredSha, 'bbx-conductor/rules/WORKFLOWS.md');
  save(activeWorkflows, '# Active Release Workflows');
  save(retiredWorkflows, '# Retired Release Workflows');
  symlinkSync(join(releasesDir, activeSha), join(releasesDir, 'current'));
  mkdirSync(join(dir, '.gemini/config/plugins'), { recursive: true });
  symlinkSync(join(releasesDir, 'current/bbx-conductor'), join(dir, '.gemini/config/plugins/bbx-conductor'));
  symlinkSync(foreign, join(dir, '.gemini/config/plugins/evil-plugin'));
  const pluginWorkflowsLink = join(dir, '.gemini/config/plugins/bbx-conductor/rules/WORKFLOWS.md');
  const roguePluginLink = join(dir, '.gemini/config/plugins/evil-plugin/secret.txt');

  const localBranchStep = {
    type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'OPEN_LOCAL',
    tool_calls: [{ id: 'br1', name: 'bbx_branch', arguments: { repo, branch: 'feat/ui', gate: 'true', goal: 'g' } }],
  };
  const localBranchReceipt = {
    type: 'GENERIC', tool_call_id: 'br1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: 'refs/heads/feat/ui', instance_id: 'inst-local', contract_version: 1,
    }),
  };

  // Positive: local shell reads (including line-number options cat -n, grep -n, rg -n), relative cd, ordinary subdir, same-repo registered worktree, and published release symlink
  save(transcriptPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_INSPECTION' },
    localBranchStep, localBranchReceipt,
    { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'LOCAL_CHECKS',
      tool_calls: [
        { id: 'c1', name: 'run_command', arguments: {
          CommandLine: 'cd packages/sub && cat -n index.mjs && cd ../.. && head -n 5 README.md && grep -rn export packages/sub && rg -n export vendor/clean-lib && rg -n export worktrees-nested && rg -n -C 2 export packages/sub/index.mjs && jq -rf filter.jq data.json && sed -n -e "1p" README.md && test -f README.md && echo EXISTS',
        } },
        { id: 'c2', name: 'run_command', arguments: {
          CommandLine: `git -C "${sameRepoWt}" status --short && git -C packages -C sub status --short && git -C worktrees-nested -C child status --short && git -C packages/sub -C ../../vendor/clean-lib status --short && git diff --no-index packages/sub vendor/clean-lib && git diff --no-index -- packages/sub vendor/clean-lib && cat links-box/clean-link/../clean-lib/helper.mjs && cat -nb "${pluginWorkflowsLink}"`,
        } },
        { id: 'r0', name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'vendor/clean-lib', Query: 'helper' } },
        { id: 'r1', name: 'read_file', arguments: { Path: join(repo, 'packages/sub/index.mjs') } },
        { id: 'r2', name: 'read_file', arguments: { Path: join(sameRepoWt, 'child-file.mjs') } },
        { id: 'r3', name: 'read_file', arguments: { Path: pluginWorkflowsLink } },
      ] },
  ]));
  const okFacts = await ingestAgySteps(convId, {
    repo, paths: new Set([repo, sameRepoWt]), singleRepo: true,
    stepRepos: new Map([[1, repo], [2, repo]]),
    localIds: { instances: new Set(['inst-local']) },
  }, createTraceCaches());
  assert.equal(okFacts[0].payload.single_repo, true);
  assert.equal(okFacts[0].payload.boundary_steps, undefined);
  assert.equal(okFacts[0].payload.conflict_steps, undefined);
  assert.doesNotMatch(JSON.stringify(okFacts.slice(1)), /host_shells|WORKFLOWS|child-file/);

  // Negative matrix: line-number options (cat -n, grep -n, rg -n, rg --files), foreign shell operands, relative cd escape, bare symlink read, nested independent .git repo, retired release, rogue plugin symlink
  for (const [badCall, expectConflict] of [
    [{ name: 'run_command', arguments: { CommandLine: `cat "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `cat -n "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat -nb ../foreign-repo/secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `grep -n SECRET "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'grep -rn SECRET ../foreign-repo' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `rg -n SECRET "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `rg --line-number -C 2 SECRET "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `rg --files "${foreign}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `jq -f filter.jq "${join(foreign, 'secret.json')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'jq --from-file filter.jq ../foreign-repo/secret.json' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `jq -rf filter.jq "${join(foreign, 'secret.json')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'jq --from-file=filter.jq ../foreign-repo/secret.json' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `sed -f filter.jq "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `awk -f filter.jq "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat --unknown-arity-flag README.md' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'cat ../foreign-repo/secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cd ../foreign-repo && cat secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `cat < "${join(foreign, 'secret.txt')}"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat escape-link.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `python3 -c "print(open('${join(foreign, 'secret.txt')}').read())"` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cd - && cat secret.txt' } }, false],
    [{ name: 'read_file', arguments: { Path: join(nestedForeign, 'nested-secret.txt') } }, true],
    [{ name: 'run_command', arguments: { CommandLine: `git -C "${nestedForeign}" status` } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C vendor -C subrepo status' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C vendor -C subrepo -C missing-leaf status' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C packages/sub -C ../../vendor/subrepo status' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C "$UNKNOWN_DIR" -C packages/sub status' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'git diff --no-index packages vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git diff --no-index -- packages vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git diff packages vendor --no-index' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git grep --no-index SECRET -- vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git diff --no-index packages oversized-tree' } }, false],
    [{ name: 'run_command', arguments: { CommandLine: 'cat links-box/foreign-dir-link/../secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat links-box/clean-link/../subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cd links-box/clean-link && cat ../subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'git -C links-box/foreign-dir-link/.. status' } }, true],
    [{ name: 'read_file', arguments: { Path: `${repo}/links-box/foreign-dir-link/../secret.txt` } }, true],
    [{ name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'links-box/foreign-dir-link/..', Query: 'SECRET' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'cat vendor/subrepo/nested-secret.txt' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg SECRET vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'grep -rn SECRET vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg --files vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'find vendor -type f' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg SECRET' } }, true],
    [{ name: 'grep_search', arguments: { Cwd: repo, SearchPath: 'vendor', Query: 'SECRET' } }, true],
    [{ name: 'find_by_name', arguments: { Cwd: repo, SearchDirectory: 'vendor' } }, true],
    [{ name: 'run_command', arguments: { CommandLine: 'rg line oversized-tree' } }, false],
    [{ name: 'read_file', arguments: { Path: retiredWorkflows } }, true],
    [{ name: 'read_file', arguments: { Path: roguePluginLink } }, true],
  ]) {
    save(transcriptPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'LOCAL_INSPECTION' },
      localBranchStep, localBranchReceipt,
      { type: 'PLANNER_RESPONSE', step_index: 2, created_at: at(2), content: 'BAD_STEP_PROSE',
        tool_calls: [{ id: 'bad2', ...badCall }] },
    ]));
    const badFacts = await ingestAgySteps(convId, {
      repo, paths: new Set([repo, sameRepoWt]), singleRepo: true,
      stepRepos: new Map([[1, repo], [2, repo]]),
      localIds: { instances: new Set(['inst-local']) },
    }, createTraceCaches());
    assert.equal(badFacts[0].payload.single_repo, false, JSON.stringify(badCall));
    assert.deepEqual(badFacts[0].payload.boundary_steps, [2], JSON.stringify(badCall));
    assert.deepEqual(badFacts[0].payload.conflict_steps, expectConflict ? [2] : undefined, JSON.stringify(badCall));
  }
});

test('readAncestors halts diverged stop walks at the fork base without traversing pre-fork root history', async t => {
  const { repo } = fixture(t);
  const common = join(repo, '.git');
  const writeCommit = (label, parents = []) => {
    const body = `tree ${'0'.repeat(40)}\n` + parents.map(p => `parent ${p}\n`).join('') + `\n${label}\n`;
    const header = `commit ${Buffer.byteLength(body)}\0`;
    const full = Buffer.concat([Buffer.from(header), Buffer.from(body)]);
    const oid = createHash('sha1').update(full).digest('hex');
    const dir = join(common, 'objects', oid.slice(0, 2));
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, oid.slice(2)), deflateSync(full));
    return oid;
  };
  // Build 40 pre-fork commits H0 -> ... -> H39 -> forkBase
  let prev = null;
  for (let i = 0; i < 40; i++) prev = writeCommit(`hist-${i}`, prev ? [prev] : []);
  const forkBase = writeCommit('fork-base', [prev]);
  // Main advances 2 commits past forkBase: forkBase -> M1 -> M2
  const m1 = writeCommit('main-1', [forkBase]);
  const m2 = writeCommit('main-2', [m1]);
  // Feature branch commits forkBase -> C1 -> C2, while C3 is a later unreachable artifact
  const c1 = writeCommit('feat-1', [forkBase]);
  const c2 = writeCommit('feat-2', [c1]);
  const c3 = writeCommit('feat-3-later', [c2]);

  const cache = new Map();
  const res = await readAncestors(common, [{ tip: c2, wanted: new Set([c1, c3]), stops: new Set([m2]) }], undefined, cache);
  assert.deepEqual(res.get(c2), new Set([c1]));
  // Interleaved stop overtake stops near forkBase rather than opening all 40 pre-fork commits
  assert.ok(cache.size <= 10, `expected bounded traversal <= 10 commits, got ${cache.size}`);
});

test('same-step dual-tree verified BBX calls preserve metadata and refs while redacting shared-repo prose', async t => {
  const { dir, save, repo, ts } = fixture(t), caches = createTraceCaches();
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const convId = 'dual-tree-step';
  const path = join(dir, `.gemini/antigravity/brain/${convId}/.system_generated/logs/transcript.jsonl`);
  const call = (id, tool) => ({ id, name: 'call_mcp_tool', arguments: {
    ServerName: '"bbx"', ToolName: JSON.stringify(tool), Arguments: JSON.stringify({ repo }) } });
  const ticketA = { instance_id: 'inst-a', run_id: 'run-a', slice_id: 'sa', lease_id: 'la', generation: 1 };
  const ticketB = { instance_id: 'inst-b', run_id: 'run-b', slice_id: 'sb', lease_id: 'lb', generation: 1 };
  save(path, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'SHARED_COORD_USER_SECRET' },
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: at(1), content: 'DUAL_WAIT_PRIVATE_PROSE',
      tool_calls: [call('wa', 'bbx_wait'), call('wb', 'bbx_wait')] },
    { type: 'GENERIC', tool_call_id: 'wa', content: JSON.stringify({ ok: true, ...ticketA, preflight_event_id: 'wait-a', timed_out: false }) },
    { type: 'GENERIC', tool_call_id: 'wb', content: JSON.stringify({ ok: true, ...ticketB, preflight_event_id: 'wait-b', timed_out: false }) },
  ]));
  const localIds = {
    instances: new Set(['inst-a', 'inst-b']),
    runs: new Set(['run-a', 'run-b']),
    leases: new Set(['la', 'lb']),
    traceByInstance: new Map([['inst-a', 'tree:inst-a'], ['inst-b', 'tree:inst-b']]),
    traceByRun: new Map([['run-a', 'tree:inst-a'], ['run-b', 'tree:inst-b']]),
    traceByLease: new Map([['la', 'tree:inst-a'], ['lb', 'tree:inst-b']]),
  };
  const receipts = new Map([['wait-a', true], ['wait-b', true]]);
  // Shared coordinator also metered step 2 in /other-repo
  const facts = await ingestAgySteps(convId, {
    repo, singleRepo: false, stepRepos: new Map([[1, repo], [2, '/other-repo']]),
    receipts, localIds,
  }, caches);
  assert.equal(facts.length, 2);
  assert.equal(facts[0].payload.single_repo, false);
  assert.equal(facts[0].payload.boundary_steps, undefined);
  assert.equal(facts[1].payload.bbx_calls.length, 2);

  const fullFacts = [
    ...facts,
    { kind: 'occ_instance', source: 'fixture', fact_id: 'ia', repo, ts,
      payload: { instance_id: 'inst-a', created_at: ts, target_ref: 'refs/heads/feat/alpha', reviews: [] } },
    { kind: 'occ_instance', source: 'fixture', fact_id: 'ib', repo, ts,
      payload: { instance_id: 'inst-b', created_at: ts, target_ref: 'refs/heads/feat/beta', reviews: [] } },
    { kind: 'occ_run', source: 'fixture', fact_id: 'ra', repo, ts,
      payload: { run_id: 'run-a', instance_id: 'inst-a', created_at: ts,
        slices: { sa: { generation: 1, lease: { ...ticketA, state: 'ACTIVE' }, rounds: [] } } } },
    { kind: 'occ_run', source: 'fixture', fact_id: 'rb', repo, ts,
      payload: { run_id: 'run-b', instance_id: 'inst-b', created_at: ts,
        slices: { sb: { generation: 1, lease: { ...ticketB, state: 'ACTIVE' }, rounds: [] } } } },
    { kind: 'ledger_occ_op', source: 'fixture', fact_id: 'owa', repo, ts: at(1),
      payload: { component: 'worktree_occ', action: 'wait', event_id: 'wait-a' } },
    { kind: 'ledger_occ_op', source: 'fixture', fact_id: 'owb', repo, ts: at(1),
      payload: { component: 'worktree_occ', action: 'wait', event_id: 'wait-b' } },
    { kind: 'ledger_agy_step', source: 'fixture', fact_id: 's1', repo, ts: at(1),
      payload: { event_id: 's1', provider: 'agy', action: 'agy_response', conv_id: convId, step_index: 1,
        step_ts: at(1), metrics: { input_tokens: 17 } } },
    { kind: 'ledger_agy_step', source: 'fixture', fact_id: 's2', repo: '/other-repo', ts: at(2),
      payload: { event_id: 's2', provider: 'agy', action: 'agy_response', conv_id: convId, step_index: 2,
        step_ts: at(2), metrics: { input_tokens: 9 } } },
  ];
  const linked = correlateFacts({ repo, facts: fullFacts });
  const grant = linked.grants.agy.get(convId);
  assert.deepEqual(grant, { full: false, allowedSteps: new Set([1]) });
  const step1 = linked.steps.find(s => s.step_index === 1);
  assert.equal(step1.trace_id, 'unbound_stream');
  assert.deepEqual(step1.refs.map(r => r.instance_id).sort(), ['inst-a', 'inst-b']);
  const detail = await sliceAgyTrajectory(convId, grant, caches);
  assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_wait'], [1, 'bbx_wait']]);
  assert.doesNotMatch(JSON.stringify(detail), /SHARED_COORD_USER_SECRET|DUAL_WAIT_PRIVATE_PROSE/);
});
