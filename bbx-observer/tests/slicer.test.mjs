import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFileSync, chmodSync, linkSync, mkdirSync, renameSync, symlinkSync, unlinkSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { fixture } from './fixture.mjs';
import { MAX_JSONL_LINE_BYTES, ACTIVE_WINDOW_HOURS, INACTIVE_HIDE_HOURS } from '../config.mjs';
import { CanonicalFact, FlowNode, FlowEdge, DualBill, HardAlert, OrphanFact, assertTopologicalDag,
  projectPoolLive, QueryError, publicError } from '../projection.mjs';
import { ByteBudgetLru, JsonlTailCursor, decode, probePid, read, resolveRepository } from '../vault.mjs';
import { authenticate, transcriptLines } from '../lock.mjs';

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
