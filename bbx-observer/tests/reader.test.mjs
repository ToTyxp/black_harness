import test from 'node:test';
import assert from 'node:assert/strict';
import { chmodSync, mkdirSync, symlinkSync, utimesSync } from 'node:fs';
import { Duplex } from 'node:stream';
import { requestStatus } from '../source.mjs';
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

test('private state checks mode, owner, symlinks and socket placement before connecting', async t => {
  const { dir, save } = fixture(t);
  const path = join(dir, 'pool-state.json');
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
  symlinkSync(path, join(sub, 'pool-state.json'));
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
  save(join(root, 'merges/old.json'), { target_ref: branch.target_ref, instance_id: 'old', merged_at: ts,
    child_wt: '/wt/old', created_at: branch.created_at, base_ref: 'refs/heads/main', run_ids: ['r'],
    reviews: [{ ...report, out_path, round: 1, reviewed_sha: 'abc', started_at: ts, ended_at: ts }] });
  save(join(dir, 'codex-home/sessions/2026/12/21/rollout-2026-12-21T12-00-00-thread.jsonl'),
    { timestamp: ts, type: 'event_msg', payload: { type: 'agent_message', message: 'hello' } });
  const { branches } = await readStatus(repo);
  const old = branches.find(b => b.instance_ref === 'old');
  assert.equal(old.child_wt, '/wt/old');
  assert.equal(old.reviews[0].detail_id, 'old');
  assert.deepEqual(JSON.parse((await readDetail(repo, 'review:old/1')).report), report);
  assert.equal((await readDetail(repo, 'codex:thread')).steps[0].summary, 'hello');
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
    reviews: [{ ...binding, round: 1, verdict: 'ISSUES_FOUND', intent_aligned: true }],
    review_evidence: { 1: { ...binding, review_mode: 'incremental', started_at: ts, ended_at: ts } },
  });
  save(journal, { ...event, action: 'verify_failed', ts: branch.created_at, is_anomaly: true,
    metrics: { instance_id: branch.instance_id }, local_only: { repo, raw_diag: 'REVIEW_GATE_FAILED' } });
  const status = await readStatus(repo);
  assert.equal(status.events[0].action, 'review_gate_failed');
  assert.equal(status.branches[0].reviews[0].mode, 'incremental');
  const now = Date.now();
  const { repos } = sessions([{ ref: (await readRepos())[0], status }], null, now, now);
  assert.deepEqual(diagnose(repos).active.map(a => a.code), ['UNRESOLVED_BLOCK']);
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
