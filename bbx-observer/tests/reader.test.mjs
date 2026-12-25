import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, mkdirSync, symlinkSync, utimesSync } from 'node:fs';
import { Duplex } from 'node:stream';
import fs from 'node:fs/promises';
import net from 'node:net';
import { syncBuiltinESMExports } from 'node:module';
import { QueryError, requestStatus } from '../source.mjs';
import { join } from 'node:path';
import { createHash } from 'node:crypto';
import { readDetail, readPool, readRepos, readStatus, validDetail } from '../reader.mjs';
import { sessions } from '../public/timeline.mjs';
import { diagnose } from '../public/diagnose.mjs';
import { fixture } from './fixture.mjs';

test('private socket receives only status, rejects malformed and oversized responses', async () => {
  const live = { role: 'worker', sandbox: 'worktree', is_write: true, branch: 'feat/ui', slice_id: 's', repo_name: 'repo' };
  const pool = { running: true, max_active_turns: 16, max_active_write_turns: 12, active_write_turns: 1,
    active_read_turns: 0, queued_write_turns: 2, queued_read_turns: 3, live_turns: [live] };
  let reply = JSON.stringify({ ...pool, token: 'private' });
  function query() {
    const socket = new Duplex({
      read() {},
      write(data, encoding, done) {
        assert.deepEqual(JSON.parse(data), { action: 'status', token: 'private' });
        this.push(Buffer.from(reply));
        this.push(Buffer.from('\n'));
        this.push(null);
        done();
      },
    });
    return requestStatus(socket, 'private');
  }
  assert.deepEqual(await query(), pool);
  for (reply of ['{"running":true,"running":false}', '{"running":true,"n":1e400}', '{}', 'x'.repeat(1024 * 1024)]) {
    await assert.rejects(query());
  }
});

test('live detail checks the current pool session and exact repo or derived child path', async t => {
  const { dir, repo, root, save, branch } = fixture(t);
  const other = join(dir, 'other/repo');
  mkdirSync(join(other, '.git/bbx'), { recursive: true });
  const child = (await readStatus(repo)).branches[0].child_wt;
  save(join(root, 'instances/ui.json'), { ...branch, gate_evidence: { ...branch.gate_evidence, child_wt: other } });
  const endpoint = join(dir, 'pool.sock');
  save(endpoint, '');
  save(join(dir, 'pool-observer.json'), { socket_path: endpoint, token: 'private' });
  const pool = { running: true, max_active_turns: 16, max_active_write_turns: 12, active_write_turns: 0,
    active_read_turns: 3, queued_write_turns: 0, queued_read_turns: 0, live_turns: [
      { role: 'exec', repo, repo_name: 'repo', session_id: 'first' },
      { role: 'review', repo: child, session_id: 'reviewing' },
      { role: 'exec', repo: other, repo_name: 'repo', session_id: 'foreign' },
    ] };
  for (const { session_id } of pool.live_turns) {
    save(join(dir, 'codex-home/sessions/2026/12/21/rollout-2026-12-21T12-00-00-' + session_id + '.jsonl'),
      { type: 'event_msg', payload: { type: 'agent_message', message: session_id } });
  }
  const lstat = fs.lstat;
  t.mock.method(fs, 'lstat', async path => {
    const stat = await lstat(path);
    if (path === endpoint) stat.isSocket = () => true;
    return stat;
  });
  t.mock.method(net, 'createConnection', () => new Duplex({
    read() {},
    write(data, encoding, done) {
      this.push(JSON.stringify(pool) + '\n');
      this.push(null);
      done();
    },
  }));
  syncBuiltinESMExports();
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
  });
  for (const id of ['first', 'reviewing']) {
    assert.equal((await readDetail(repo, 'codex:' + id)).steps[0].summary, id);
    await assert.rejects(readDetail(other, 'codex:' + id), /INVALID_DETAIL/);
  }
  await assert.rejects(readDetail(repo, 'codex:foreign'), /INVALID_DETAIL/);
  pool.live_turns = [];
  await assert.rejects(readDetail(repo, 'codex:first'), /INVALID_DETAIL/);
});

test('only observer credentials are opened and stale sockets are offline', async t => {
  const { dir, save } = fixture(t);
  const offline = { running: false, live_turns: [] };
  const endpoint = join(dir, 'pool.sock');
  const path = join(dir, 'pool-observer.json');
  save(join(dir, 'pool-state.json'), { socket_path: endpoint, token: 'control' });
  const opened = t.mock.method(fs, 'open');
  const lstat = fs.lstat;
  t.mock.method(fs, 'lstat', async name => {
    const stat = await lstat(name);
    if (name === endpoint) stat.isSocket = () => true;
    return stat;
  });
  let code;
  t.mock.method(net, 'createConnection', () => new Duplex({
    read() { this.destroy(code === 'QUERY_TIMEOUT' ? new QueryError(code) : Object.assign(new Error(), { code })); },
    write(data, encoding, done) {
      assert.deepEqual(JSON.parse(data), { action: 'status', token: 'observer' });
      done();
    },
  }));
  syncBuiltinESMExports();
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
  });
  assert.deepEqual(await readPool(), offline);
  assert.equal(opened.mock.callCount(), 0);
  save(path, '{');
  await assert.rejects(readPool(), new QueryError('INVALID_POOL'));
  save(path, { socket_path: '/tmp/bbx-runner-' + process.pid + '/pool.sock', token: 'observer' });
  assert.deepEqual(await readPool(), offline);
  save(path, { socket_path: endpoint, token: 'observer' });
  assert.deepEqual(await readPool(), offline);
  save(endpoint, '');
  for (code of ['ECONNREFUSED', 'ENOENT']) assert.deepEqual(await readPool(), offline);
  code = 'QUERY_TIMEOUT';
  await assert.rejects(readPool(), new QueryError(code));
});

test('default runtime trusts the HOME link only', async t => {
  const { dir, save } = fixture(t);
  process.env.HOME = join(dir, 'alias');
  symlinkSync(dir, process.env.HOME);
  delete process.env.BBX_CONFIG_DIR;
  const config = join(dir, '.config/bbx-runtime');
  const path = join(config, 'pool-observer.json');
  save(path, '{');
  await assert.rejects(readPool(), new QueryError('INVALID_POOL'));
  save(path, { socket_path: '/tmp/bbx-runner-' + process.pid + '/pool.sock', token: 'observer' });
  assert.deepEqual(await readPool(), { running: false, live_turns: [] });
  symlinkSync(config, join(dir, 'linked-config'));
  process.env.BBX_CONFIG_DIR = join(dir, 'linked-config');
  await assert.rejects(readPool(), /UNSAFE_PATH/);
  process.env.BBX_CONFIG_DIR = dir;
  symlinkSync(join(dir, 'missing'), join(dir, 'pool.sock'));
  save(join(dir, 'pool-observer.json'), { socket_path: join(dir, 'pool.sock'), token: 'observer' });
  await assert.rejects(readPool(), /UNSAFE_PATH/);
});

test('private state checks mode, owner, symlinks and socket placement before connecting', async t => {
  const { dir, save } = fixture(t);
  const path = join(dir, 'pool-observer.json');
  save(path, { socket_path: join(dir, 'elsewhere/pool.sock'), token: 'private' });
  await assert.rejects(readPool(), /INVALID_POOL/);
  chmodSync(path, 0o644);
  await assert.rejects(readPool(), /UNSAFE_PATH/);
  chmodSync(path, 0o600);
  const uid = process.getuid();
  const mock = t.mock.method(process, 'getuid', () => uid + 1);
  await assert.rejects(readPool(), /UNSAFE_PATH/);
  mock.mock.restore();
  const sub = join(dir, 'sub');
  mkdirSync(sub);
  symlinkSync(path, join(sub, 'pool-observer.json'));
  process.env.BBX_CONFIG_DIR = sub;
  await assert.rejects(readPool(), /UNSAFE_PATH/);
});

test('discover real repositories only, count bad lines and project read metrics without delegation scope', async t => {
  const { dir, root, repo, ts, save, event, journal } = fixture(t);
  const alias = join(dir, 'alias');
  symlinkSync(repo, alias);
  save(journal, [JSON.stringify(event), '{', '{"a":1,"a":2}',
    JSON.stringify({ ...event, local_only: { repo: alias } })].join('\n'));
  save(join(root, 'delegations/d.json'), { state: 'ACTIVE', generation: 1, delegation_id: 'd',
    child_branch: 'feat/ui--dep-d', parent_branch: 'feat/ui', write_scope: ['secret'], protect: ['secret'] });
  symlinkSync(journal, join(root, 'instances/invalid.json'));
  assert.deepEqual(await readRepos(), [{ repo, repo_name: 'repo', updated_at: ts }]);
  const status = await readStatus(repo);
  assert.equal(status.corrupt_events, 2);
  assert.equal(status.corrupt_branches, 1);
  assert.equal(status.delegations[0].state, 'ACTIVE');
  assert.doesNotMatch(JSON.stringify(status), /secret|write_scope|protect/);
  for (const [field, value] of Object.entries(event.metrics)) assert.deepEqual(status.read_turns[0][field], value);
  for (const path of [alias, repo + '/../repo', 'relative', '--probe']) await assert.rejects(readStatus(path));
});

test('fresh round ignores slice history and stale bindings until lease ID and generation match', async t => {
  const { root, repo, ts, save, branch } = fixture(t);
  const lease = { state: 'ACTIVE', lease_id: 'l', generation: 1, thread_id: 'old', run_id: 'r', slice_id: 's', branch: 'feat/ui' };
  const current = { round_id: 'r2', started_at: ts, lease_id: 'l', generation: 2, spec: { intent: 'new' } };
  const slice = { session_id: 'old', lease, rounds: [{ round_id: 'r1', turn: { session_id: 'old', exit_code: 1 } }, current] };
  const run = { run_id: 'r', target_ref: branch.target_ref, instance_id: 'current', planned_slices: ['s'], slices: { s: slice } };
  async function latest() {
    save(join(root, 'runs/r.json'), run);
    return (await readStatus(repo)).runs[0].slices[0].session_id;
  }
  assert.equal(await latest(), null);
  Object.assign(lease, { generation: 2, lease_id: 'other', thread_id: 'new' });
  assert.equal(await latest(), null);
  lease.lease_id = 'l';
  assert.equal(await latest(), 'new');
  current.turn = { session_id: 'final', summary: 'done', assumptions: ['a'] };
  assert.equal(await latest(), 'final');
  assert.deepEqual(await readDetail(repo, 'slice:r/s'), { run_id: 'r', slice_id: 's', intent: 'new', summary: 'done', assumptions: ['a'] });
});

test('receipt restores cleaned history and restricts reports and traces to the owning repo', async t => {
  const { dir, root, repo, ts, save, branch } = fixture(t);
  const other = join(dir, 'other');
  mkdirSync(join(other, '.git/bbx'), { recursive: true });
  const report = { verdict: 'ISSUES_FOUND', intent_aligned: true };
  const out_path = join(dir, 'bbx-reviews/old/r1.json');
  save(out_path, report);
  const owner = { target_ref: branch.target_ref, instance_id: 'old', verified_sha: 'abc' };
  save(join(root, 'merges/old.json'), { ...owner, run_ids: ['r'], parent_instance_id: 'parent' });
  save(join(root, 'merges/old.history'), { ...owner, merged_at: ts,
    run_ids: ['other'], parent_instance_id: 'other', main_after: 'other', delegation_id: 'delegation',
    child_wt: '/wt/old', created_at: branch.gate_evidence.created_at, base_ref: 'refs/heads/main',
    reviews: [{ ...report, out_path, round: 1, reviewed_sha: 'abc', started_at: ts, ended_at: ts }] });
  save(join(dir, 'codex-home/sessions/2026/12/21/rollout-2026-12-21T12-00-00-thread.jsonl'),
    { timestamp: ts, type: 'event_msg', payload: { type: 'agent_message', message: 'hello' } });
  const { branches, merges: [merge] } = await readStatus(repo);
  assert.deepEqual(merge.run_ids, ['r']);
  assert.equal(merge.parent_instance_ref, 'parent');
  assert.equal(merge.main_after, undefined);
  assert.equal(merge.delegation_id, 'delegation');
  assert.equal(merge.merged_at, ts);
  const old = branches.find(b => b.instance_ref === 'old');
  assert.equal(old.child_wt, '/wt/old');
  assert.equal(old.reviews[0].detail_id, 'old');
  assert.deepEqual(JSON.parse((await readDetail(repo, 'review:old/1')).report), report);
  assert.equal((await readDetail(repo, 'codex:thread')).steps[0].summary, 'hello');
  save(join(root, 'merges/old.history'), { ...owner, verified_sha: 'other',
    reviews: [{ ...report, out_path, round: 1, reviewed_sha: 'abc' }] });
  assert.equal((await readStatus(repo)).corrupt_merges, 1);
  await assert.rejects(readDetail(repo, 'review:old/1'), /INVALID_DETAIL/);
  for (const key of ['review:old/1', 'codex:thread', 'slice:r/s', 'agy:lead']) {
    await assert.rejects(readDetail(other, key), /INVALID_DETAIL/);
  }
  for (const key of ['codex:../a', 'agy:--help', 'review:a/0', 'review:a/9007199254740992',
    'slice:r/s/more', 'slice:children/s', 'slice:r/s.lock', 'slice:../s', 'unknown:abc', 'codex:s\n']) {
    assert.equal(validDetail(key), false);
    await assert.rejects(readDetail(repo, key), /INVALID_DETAIL/);
  }
});

test('AGY direct lock and versioned relay bind only the target branch', async t => {
  const { dir, repo, ts, save } = fixture(t);
  for (const id of ['direct', 'foreign']) {
    const target = id === 'direct' ? repo : repo + '2';
    save(join(dir, '.gemini/antigravity/brain', id, '.system_generated/logs/transcript.jsonl'),
      { type: 'USER_INPUT', created_at: ts, content: '[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=' + target + ' protect=x]' });
  }
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, 'direct');
  assert.equal((await readDetail(repo, 'agy:direct')).steps.length, 1);
  await assert.rejects(readDetail(repo, 'agy:foreign'), /INVALID_DETAIL/);
  const key = createHash('sha256').update(repo + '\0current').digest('hex');
  save(join(dir, 'leads', key), { contract_version: 1, recipient: 'bound', conversation: 'relay' });
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, 'bound');
});

test('bound review evidence retires the gate alert and preserves the latest semantic blocker', async t => {
  const { root, repo, branch, event, journal, save, ts } = fixture(t);
  const binding = { reviewed_sha: 'abc', main_base_sha: 'def', contract_version: 1 };
  save(join(root, 'instances/ui.json'), { ...branch,
    reviews: [{ ...binding, out_path: '/report', round: 1, verdict: 'ISSUES_FOUND', intent_aligned: true }],
    review_evidence: { 1: { ...binding, review_mode: 'incremental' } },
    gate_evidence: { ...branch.gate_evidence, review_times: { '/report': { started_at: ts, ended_at: ts } } },
  });
  save(journal, { ...event, action: 'verify_failed', ts: branch.gate_evidence.created_at, is_anomaly: true,
    metrics: { instance_id: branch.instance_id }, local_only: { repo, raw_diag: 'REVIEW_GATE_FAILED' } });
  const status = await readStatus(repo);
  assert.equal(status.events[0].action, 'review_gate_failed');
  assert.equal(status.branches[0].reviews[0].mode, 'incremental');
  const now = Date.now();
  const { repos } = sessions([{ ref: (await readRepos())[0], status }], null, now, now);
  assert.deepEqual(diagnose(repos).active.map(a => a.code), ['UNRESOLVED_BLOCK']);
});

test('foreign instance evidence cannot date a branch or its reviews', async t => {
  const { root, repo, branch, save, ts } = fixture(t);
  save(join(root, 'instances/ui.json'), { ...branch,
    reviews: [{ out_path: '/report', round: 1, verdict: 'PASS', intent_aligned: true, reviewed_sha: 'abc' }],
    gate_evidence: { instance_id: 'other', child_wt: '/foreign', created_at: ts,
      review_times: { '/report': { started_at: ts, ended_at: ts } } } });
  const [row] = (await readStatus(repo)).branches;
  assert.equal(row.created_at, null);
  assert.notEqual(row.child_wt, '/foreign');
  assert.equal(row.reviews[0].ended_at, null);
});

test('only claimed active leases probe a positive host PID without sending a signal', async t => {
  const { root, repo, branch, save } = fixture(t);
  const probe = t.mock.method(process, 'kill', pid => {
    if (pid === 10) throw Object.assign(new Error(), { code: 'ESRCH' });
    if (pid === 11) throw Object.assign(new Error(), { code: 'EPERM' });
  });
  const slices = {};
  for (const [id, job_pid, state, claimed] of [['pending', 10, 'ACTIVE', false], ['lost', 10, 'ACTIVE', true],
    ['alive', 12, 'ACTIVE', true], ['denied', 11, 'ACTIVE', true], ['missing', null, 'ACTIVE', true],
    ['submitted', 10, 'SUBMITTED', true]]) {
    slices[id] = { reservation: {}, claimed, rounds: [], lease: { state, job_pid, slice_id: id } };
  }
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: Object.keys(slices), slices });
  const { leases } = await readStatus(repo);
  assert.deepEqual(leases.map(l => l.state), ['ACTIVE', 'UNKNOWN', 'ACTIVE', 'ACTIVE', 'UNKNOWN', 'SUBMITTED']);
  assert.deepEqual(probe.mock.calls.map(c => c.arguments), [[10, 0], [12, 0], [11, 0]]);
});

test('lost shared hosts leave projected UNKNOWN rounds open despite matching ledger events', async t => {
  const { root, repo, branch, save, event, journal, ts } = fixture(t);
  t.mock.method(process, 'kill', pid => {
    if (pid === 10) throw Object.assign(new Error(), { code: 'ESRCH' });
  });
  const slices = {}, events = [];
  for (const [slice_id, job_pid] of [['a', 10], ['b', 10], ['live', 12]]) {
    events.push({ ...event, event_id: slice_id, duration_ms: 1000,
      metrics: { policy_id: 'guard:rpc_roles.worker.worktree' } });
    slices[slice_id] = { reservation: {}, claimed: true, lease: { state: 'ACTIVE', job_pid, slice_id },
      rounds: [{ turn: { preflight_event_id: slice_id } }] };
  }
  save(journal, events.map(row => JSON.stringify(row)).join('\n'));
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: Object.keys(slices), slices });
  const { leases, runs: [run] } = await readStatus(repo);
  assert.deepEqual(leases.map(row => row.state), ['UNKNOWN', 'UNKNOWN', 'ACTIVE']);
  assert.deepEqual(run.slices.map(row => row.ended_at), [null, null, ts]);
});

test('a receipt cannot claim a foreign journal through its display path', async t => {
  const { root, dir, save, branch, ts } = fixture(t);
  const other = join(dir, 'other');
  save(join(other, '.git/bbx/merges/m.json'), { target_ref: branch.target_ref, instance_id: 'old',
    merged_at: ts, child_wt: join(dir, 'repo'), run_ids: [] });
  assert.deepEqual((await readStatus(other)).events, []);
  await assert.rejects(readDetail(other, 'codex:thread'), /INVALID_DETAIL/);
  const link = join(root, 'runs');
  symlinkSync(join(other, '.git/bbx/merges'), link);
  await assert.rejects(readStatus(join(dir, 'repo')), /UNSAFE_PATH/);
});

test('first publication time dates receipts without a merged_at field', async t => {
  const { root, repo, branch, save } = fixture(t);
  const path = join(root, 'merges/main.json');
  save(path, { instance_id: 'old', target_ref: branch.target_ref, run_ids: [] });
  const publication = new Date('2026-01-01T00:00:00Z');
  utimesSync(path, publication, publication);
  const status = await readStatus(repo);
  assert.equal(status.merges[0].merged_at, publication.toISOString());
  assert.equal(status.branches.find(b => b.instance_ref === 'old').merged_at, publication.toISOString());
});

test('deputy header binds by repo, branch, parent and delegation without exposing the lock', async t => {
  const { dir, root, repo, branch, ts, save } = fixture(t);
  const child = 'feat/ui--dep-d';
  save(join(root, 'delegation_branches/d.json'), { ...branch, target_ref: 'refs/heads/' + child,
    instance_id: 'deputy', contract: { base_ref: branch.target_ref } });
  save(join(root, 'delegations/d.json'), { state: 'ACTIVE', generation: 1, delegation_id: 'd',
    child_instance_id: 'deputy', parent_instance_id: 'current', child_branch: child, parent_branch: 'feat/ui' });
  const path = join(dir, '.gemini/antigravity/brain/dep/.system_generated/logs/transcript.jsonl');
  save(path, { type: 'SYSTEM_MESSAGE', created_at: ts, content: '<SYSTEM_MESSAGE>\n[Message] sender=p content=' +
    '[SUBAGENT_LOCK role=deputy branch=' + child + ' parent=feat/ui delegation=d gen=1 repo="' + repo + '" protect=secret]' });
  const { branches } = await readStatus(repo);
  assert.equal(branches.find(b => b.instance_ref === 'deputy').agy_lead_session_id, 'dep');
  assert.doesNotMatch(JSON.stringify(await readDetail(repo, 'agy:dep')), /SUBAGENT_LOCK|secret/);
});

test('backfills round intervals from matched ledger events, ignores legacy merge review IDs, and hides deleted refs', async t => {
  const { root, repo, branch, ts, save, event, journal } = fixture(t);
  const endMs = Date.parse(ts);
  const startIso = new Date(endMs - 120000).toISOString();
  save(journal, [
    { ...event, event_id: 'evt_ok', duration_ms: 120000, metrics: { policy_id: 'guard:rpc_roles.worker.worktree' } },
    { ...event, event_id: 'evt_unk', duration_ms: 60000, metrics: { policy_id: 'guard:rpc_roles.worker.worktree' } },
  ].map(row => JSON.stringify(row)).join('\n'));
  save(join(root, 'runs/r1.json'), {
    run_id: 'r1', target_ref: branch.target_ref, instance_id: branch.instance_id, planned_slices: ['s1', 's2'],
    slices: {
      s1: { lease: null, rounds: [{ turn: { preflight_event_id: 'evt_ok', exit_code: 0 } }] },
      s2: { lease: { state: 'UNKNOWN', lease_id: 'l2', generation: 1, branch: 'feat/ui', run_id: 'r1', slice_id: 's2' },
        rounds: [{ turn: { preflight_event_id: 'evt_unk', exit_code: 1 } }] },
    },
  });
  save(join(root, 'merges/legacy.json'), { instance_id: 'legacy', target_ref: 'refs/heads/feat/legacy',
    reviews: ['rev_old_id'], run_ids: [] });
  save(join(root, 'instances/deleted.json'), { ...branch, target_ref: 'refs/heads/feat/deleted', instance_id: 'gone' });
  save(join(repo, '.git/HEAD'), 'ref: refs/heads/main\n');
  save(join(repo, '.git/refs/heads/feat/ui'), '0'.repeat(40));
  const status = await readStatus(repo);
  assert.equal(status.corrupt_merges, 0);
  assert.deepEqual(status.branches.map(b => b.instance_ref), ['current', 'legacy']);
  const [s1, s2] = status.runs[0].slices;
  assert.equal(s1.started_at, startIso);
  assert.equal(s1.ended_at, ts);
  assert.equal(s2.ended_at, null);
});
