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

test('observer modules depend only on lower layers and form a closed acyclic graph', async () => {
  const root = new URL('../', import.meta.url);
  const files = (await fs.readdir(root)).filter(name => name.endsWith('.mjs'));
  const graph = new Map(files.map(name => [name, new Set()]));
  const layers = [['config'], ['projection'], ['lock', 'vault'], ['trace_common', 'shell_scope'],
    ['codex_traces', 'agy_traces'], ['traces'], ['ingestors', 'correlator', 'reducer'],
    ['reader'], ['server', 'cli']];
  const rank = new Map(layers.flatMap((names, i) => names.map(name => [name + '.mjs', i])));
  for (const name of ['source.mjs', 'repository.mjs', 'journal.mjs']) assert.ok(!graph.has(name), name);
  for (const name of ['reader', 'ingestors', 'correlator', 'reducer', 'traces', 'agy_traces', 'codex_traces',
    'trace_common', 'shell_scope', 'vault', 'projection', 'lock', 'config']) {
    assert.ok(graph.has(name + '.mjs'), name);
  }
  for (const [name, dependencies] of graph) {
    const source = await fs.readFile(new URL(name, root), 'utf8');
    const imports = /\b(?:from\s*|import\s*(?:\(\s*)?)["'`]([^"'`]+)["'`]/g;
    for (const [, specifier] of source.matchAll(imports)) {
      if (!specifier.startsWith('.') && !specifier.startsWith('/') && !specifier.startsWith('file:')) continue;
      const target = new URL(specifier, root);
      const edge = `${name} -> ${specifier}`;
      assert.ok(target.href.startsWith(root.href), edge);
      const file = decodeURIComponent(target.pathname.slice(root.pathname.length));
      assert.doesNotMatch(file, /(?:^|\/)public\//, edge);
      assert.ok(graph.has(file), edge);
      dependencies.add(file);
    }
  }
  const done = new Set();
  function visit(name, path) {
    if (done.has(name)) return;
    assert.ok(!path.includes(name), [...path, name].join(' -> '));
    for (const dependency of graph.get(name)) visit(dependency, [...path, name]);
    done.add(name);
  }
  for (const name of files) visit(name, []);
  for (const [name, dependencies] of graph) {
    for (const dep of dependencies) assert.ok(rank.get(dep) < rank.get(name), `${name} -> ${dep}`);
  }
  assert.ok(graph.get('reader.mjs').has('correlator.mjs'));
});

test('a Git checkout without OCC retains a metered unbound stream across cold and warm reads', async t => {
  const { root, repo, ts, save, event, journal } = fixture(t);
  await fs.rm(root, { recursive: true });
  save(journal, { ...event, turn_started: true, exit_code: 0, metrics: { ...event.metrics,
    branch: null, turn_id: 'consultation', input_tokens: 11, output_tokens: 3 } });
  const now = Date.parse(ts);
  assert.equal((await resolveRepository(repo)).root, null);
  assert.deepEqual(await readRepos(now), [{ repo, repo_name: 'repo', updated_at: ts }]);
  const cold = await readTraceSnapshot(repo, now, { cold: true });
  const warm = await readTraceSnapshot(repo, now);
  assert.deepEqual(warm.traces, cold.traces);
  assert.deepEqual(warm.alerts, cold.alerts);
  assert.equal(cold.raw_counts.ledger_turns, 1);
  assert.equal(cold.accounted_counts.ledger_turns, 1);
  assert.equal(cold.raw_counts.instances, 0);
  const stream = cold.traces.find(g => g.trace_id === 'unbound_stream');
  assert.ok(stream);
  assert.ok(stream.nodes.some(n => n.exec_kind === 'llm'));
  assertTopologicalDag(stream.nodes, stream.edges);
  assert.deepEqual((await readStatus(repo, now)).branches, []);
  await assert.rejects(fs.stat(root), { code: 'ENOENT' });
});

test('session_busy echoes never grant a foreign turn, including after an authorized session read', async t => {
  const f = fixture(t);
  const { repo, save, event, journal } = f;
  const other = secondRepo(f);
  const first = new Date(Date.parse(f.ts) - 60000).toISOString();
  const metrics = { policy_id: 'guard:rpc_roles.exec.readonly', session_id: 'thread', input_tokens: 7, output_tokens: 2 };
  const completed = { ...event, ts: first, exit_code: 0, duration_ms: 1000, metrics };
  const rejected = { ...event, ts: first, event_id: 'busy', action: 'turn_failed', exit_code: 1, duration_ms: 0,
    metrics: { ...metrics, input_tokens: 0, output_tokens: 0 },
    local_only: { repo: other, workspace: other, raw_diag: 'session_busy' } };
  rollout({ ...f, ts: first }, 'thread', [['private', 'owner-only'], ['shared', 'other-only', f.ts]]);
  save(journal, jsonl([completed, rejected]));
  assert.equal((await readTraceSnapshot(other)).raw_counts.ledger_turns, 1);
  assert.match(JSON.stringify(await readDetail(repo, 'codex:thread/private')), /owner-only/);
  for (const key of ['codex:thread', 'codex:thread/private']) await assert.rejects(readDetail(other, key), /INVALID_DETAIL/);
  save(journal, jsonl([completed, rejected, { ...completed, ts: f.ts, event_id: 'second',
    local_only: { repo: other, workspace: other } }]));
  assert.doesNotMatch(JSON.stringify(await readDetail(repo, 'codex:thread')), /other-only/);
  const detail = JSON.stringify(await readDetail(other, 'codex:thread'));
  assert.match(detail, /other-only/);
  assert.doesNotMatch(detail, /owner-only/);
  await assert.rejects(readDetail(other, 'codex:thread/private'), /INVALID_DETAIL/);
});

test('receipt-free plugin status calls restrict even a locally locked and metered conversation', async t => {
  const f = fixture(t);
  const { dir, repo, save, ts, journal } = f;
  const other = secondRepo(f);
  const server = 'bbx-runtime_bbx';
  const path = join(dir, '.gemini/antigravity/brain/plugin/.system_generated/logs/transcript.jsonl');
  const lock = { type: 'USER_INPUT', created_at: ts,
    content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo="${repo}"]` };
  const foreign = agyCall(2, ts, 'bbx_status', { status: 'foreign-only' }, { repo: other }, server);
  const stop = agyResponse(repo, 'plugin', 2, ts, 5);
  save(path, jsonl([lock, ...agyCall(1, ts, 'bbx_review', { preflight_event_id: 'local' }, { repo }, server),
    ...foreign]));
  save(journal, jsonl([agyResponse(repo, 'plugin', 1, ts, 3), toolReceipt(repo, repo, 'plugin', 'local', ts), stop]));
  const detail = await readDetail(repo, 'agy:plugin');
  assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_review']]);
  assert.doesNotMatch(JSON.stringify(detail), /private-response|private-result|foreign-only|bbx_status|SUBAGENT_LOCK/);
  save(path, jsonl([lock, ...foreign]));
  save(journal, stop);
  const restricted = await readDetail(repo, 'agy:plugin');
  assert.deepEqual(restricted.steps, []);
  assert.doesNotMatch(JSON.stringify(restricted), /private-response|private-result|foreign-only|bbx_status|SUBAGENT_LOCK/);
});

test('shared coordinator returns only the requesting repository’s BBX tool summaries', async t => {
  const f = fixture(t);
  const { dir, repo, save, ts, journal } = f;
  const other = secondRepo(f);
  const owners = [repo, other];
  const tools = ['bbx_status', 'bbx_review'];
  save(join(dir, '.gemini/antigravity/brain/shared/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', content: 'private-prompt', created_at: ts },
    ...tools.flatMap((tool, i) => agyCall(i + 1, ts, tool, { preflight_event_id: `pre-${i}` })),
  ]));
  // Stop meters both responses against the workspace. Only the providerless receipt identifies the other target.
  for (const metered of [owners, [repo, repo]]) {
    save(journal, jsonl(owners.flatMap((owner, i) => [
      toolReceipt(owner, repo, 'shared', `pre-${i}`, ts), agyResponse(metered[i], 'shared', i + 1, ts, 1),
    ])));
    for (const [i, owner] of owners.entries()) {
      const detail = await readDetail(owner, 'agy:shared');
      assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[i + 1, tools[i]]]);
      assert.doesNotMatch(JSON.stringify(detail), /private-prompt|private-response|private-result/);
    }
  }
});

test('cleanup retains a unique frozen plan handoff and rejects conflicting contracts', async t => {
  const f = fixture(t);
  const { repo, root, branch, save, ts } = f;
  const { plan } = savePlanRelay(f);
  const author = (await readJournal()).facts.find(fact => fact.payload.event_id === 'response-author-1').fact_id;
  await fs.unlink(join(root, 'instances/ui.json'));
  const { instance_id, target_ref, contract_version } = branch;
  const verified_sha = 'a'.repeat(40);
  const identity = { instance_id, target_ref, verified_sha };
  save(join(root, 'merges/main.json'), { ...identity, merged_at: ts, main_after: verified_sha,
    dest_ref: 'refs/heads/main', run_ids: ['frozen', 'later'] });
  save(join(root, 'merges/main.history'), { ...identity, created_at: branch.gate_evidence.created_at,
    merged_at: ts, base_ref: 'refs/heads/main', contract_version, reviews: [] });
  function freeze(run_id, path) {
    save(join(root, `archive/runs/${run_id}.json`), { run_id, instance_id, target_ref, contract_version,
      spec_version: contract_version, branch_contract: { ...branch.contract, plan: path },
      planned_slices: [], slices: {} });
  }
  async function references() {
    const snapshot = await readTraceSnapshot(repo);
    assert.equal(snapshot.raw_counts.instances, 0);
    assert.equal(snapshot.raw_counts.merges, 1);
    const nodes = snapshot.traces.flatMap(g => g.nodes);
    assert.equal(nodes.filter(n => !n.non_billing_ref && n.fact_ids?.includes(author)).length, 1);
    return nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(author));
  }
  freeze('frozen', plan);
  freeze('later', plan);
  assert.equal((await references()).length, 1);
  freeze('later', join(f.dir, 'different', 'implementation_plan.md'));
  assert.deepEqual(await references(), []);
});

test('/compact keeps the author’s plan as a non-billing reference across physical conversations', async t => {
  const f = fixture(t);
  const { repo, root, dir, branch, journal, save, ts } = f;
  const { brain, plan, created, written, stopped } = savePlanRelay(f);
  const ledger = await readJournal();
  assert.equal(ledger.facts.find(f => f.payload.event_id === 'stop').payload.plan, plan);
  const [author, successor] = ledger.facts.filter(f => f.kind === 'ledger_agy_step').map(f => f.fact_id);
  assert.ok(author && successor && author !== successor);
  const snapshot = await readTraceSnapshot(repo);
  assert.equal(snapshot.raw_counts.agy_steps, 2);
  assert.equal(snapshot.accounted_counts.agy_steps, 2);
  const stream = snapshot.traces.find(g => g.trace_id === 'unbound_stream');
  const tree = snapshot.traces.find(g => g.nodes.some(n => n.id === 'branch_open:current'));
  const billed = g => g.nodes.filter(n => n.exec_kind === 'llm' && !n.non_billing_ref).flatMap(n => n.fact_ids);
  assert.deepEqual(billed(stream), [author]);
  assert.deepEqual(billed(tree), [successor]);
  assert.deepEqual(tree.nodes.filter(n => n.non_billing_ref).flatMap(n => n.fact_ids), [author]);
  assert.deepEqual(tree.edges.filter(e => e.non_billing_ref).map(e => [e.from, e.to, e.kind]),
    [['ref:current:plan:author:1', 'branch_open:current', 'contract']]);
  assert.deepEqual([stream.bill.llm.input_tokens, tree.bill.llm.input_tokens], [11, 23]);
  assert.equal(snapshot.traces.reduce((sum, g) => sum + g.bill.llm.output_tokens, 0), 4);
});

test('shared lock authentication vectors', async () => {
  const path = new URL('../../tests/_support/subagent_lock.cases.json', import.meta.url);
  for (const { name, records, expected } of JSON.parse(await fs.readFile(path, 'utf8'))) {
    assert.deepEqual(authenticate(records), expected, name);
  }
});

// Model the short runtime socket even when the sandbox TMPDIR exceeds sun_path.
test('private socket receives only status, rejects malformed and oversized responses', async () => {
  const live = { role: 'worker', branch: 'feat/ui', slice_id: 's', repo_name: 'repo' };
  const common = { running: true, max_active_turns: 16, active_read_turns: 0, queued_read_turns: 3 };
  const pool = { ...common, max_active_worker_turns: 12, active_worker_turns: 1, queued_worker_turns: 2 };
  const legacy = { ...common, max_active_write_turns: 12, active_write_turns: 1, queued_write_turns: 2 };
  function query(reply) {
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
  for (const sandbox of ['readonly', 'worktree']) {
    const status = { ...pool, live_turns: [{ ...live, sandbox, is_worker: true }] };
    const rollback = { ...legacy, live_turns: [{ ...live, sandbox, is_write: true }] };
    for (const input of [status, rollback]) {
      assert.deepEqual(await query(JSON.stringify({ ...input, token: 'private' })), status);
    }
  }
  const current = { ...common, max_active_worker_turns: 8, active_worker_turns: 0, queued_worker_turns: 0,
    live_turns: [{ role: 'exec', is_worker: false }] };
  const mixed = { ...legacy, ...current, live_turns: [{ ...current.live_turns[0], is_write: true }] };
  assert.deepEqual(await query(JSON.stringify(mixed)), current);
  for (const invalid of [{ max_active_worker_turns: 0 }, { active_worker_turns: null }, { queued_worker_turns: -1 }]) {
    await assert.rejects(query(JSON.stringify({ ...mixed, ...invalid })));
  }
  await assert.rejects(query(JSON.stringify({ ...legacy, active_write_turns: '1', live_turns: [] })));
  for (const reply of ['{"running":true,"running":false}', '{"running":true,"n":1e400}', '{}', 'x'.repeat(1024 * 1024)]) {
    await assert.rejects(query(reply));
  }
});

test('live detail checks the current pool session and exact repo or derived child path', async t => {
  const f = fixture(t);
  const { dir, repo, root, save, branch } = f;
  const other = secondRepo(f);
  const child = (await readStatus(repo)).branches[0].child_wt;
  save(join(root, 'instances/ui.json'), { ...branch, gate_evidence: { ...branch.gate_evidence, child_wt: other } });
  const endpoint = mockEndpoint(t, dir);
  save(join(dir, 'pool.sock'), '');
  save(join(dir, 'pool-observer.json'), { socket_path: endpoint, token: 'private' });
  const pool = { running: true, max_active_turns: 16, max_active_worker_turns: 12, active_worker_turns: 0,
    active_read_turns: 3, queued_worker_turns: 0, queued_read_turns: 0, live_turns: [
      { role: 'exec', repo, repo_name: 'repo', session_id: 'first' },
      { role: 'review', repo: child, session_id: 'reviewing' },
      { role: 'exec', repo: other, repo_name: 'repo', session_id: 'foreign' },
    ] };
  for (const turn of pool.live_turns) {
    turn.turn_id = 'live-' + turn.session_id;
    rollout({ ...f, repo: turn.repo }, turn.session_id, [[turn.turn_id, turn.session_id]]);
  }
  t.mock.method(net, 'createConnection', () => new Duplex({
    read() {},
    write(data, encoding, done) {
      this.push(JSON.stringify(pool) + '\n');
      this.push(null);
      done();
    },
  }));
  syncBuiltinESMExports();
  for (const id of ['first', 'reviewing']) {
    const detail = await readDetail(repo, `codex:${id}/live-${id}`);
    assert.ok(detail.steps.some(step => step.summary === id));
    await assert.rejects(readDetail(other, 'codex:' + id), /INVALID_DETAIL/);
  }
  await assert.rejects(readDetail(repo, 'codex:foreign'), /INVALID_DETAIL/);
  pool.live_turns = [];
  await assert.rejects(readDetail(repo, 'codex:first'), /INVALID_DETAIL/);
});

test('only observer credentials are opened and stale sockets are offline', async t => {
  const { dir, save } = fixture(t);
  const offline = { running: false, live_turns: [] };
  const endpoint = mockEndpoint(t, dir);
  const path = join(dir, 'pool-observer.json');
  save(join(dir, 'pool-state.json'), { socket_path: endpoint, token: 'control' });
  const opened = t.mock.method(fs, 'open');
  let code;
  t.mock.method(net, 'createConnection', () => new Duplex({
    read() { this.destroy(code === 'QUERY_TIMEOUT' ? new QueryError(code) : Object.assign(new Error(), { code })); },
    write(data, encoding, done) {
      assert.deepEqual(JSON.parse(data), { action: 'status', token: 'observer' });
      done();
    },
  }));
  syncBuiltinESMExports();
  assert.deepEqual(await readPool(), offline);
  assert.equal(opened.mock.callCount(), 0);
  save(path, '{');
  await assert.rejects(readPool(), new QueryError('INVALID_POOL'));
  save(path, { socket_path: '/tmp/bbx-runner-' + process.pid + '/pool.sock', token: 'observer' });
  assert.deepEqual(await readPool(), offline);
  save(path, { socket_path: endpoint, token: 'observer' });
  assert.deepEqual(await readPool(), offline);
  save(join(dir, 'pool.sock'), '');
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
  save(join(dir, 'pool-observer.json'), { socket_path: mockEndpoint(t, dir), token: 'observer' });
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
    child_branch: 'feat/ui--dep-d', parent_branch: 'feat/ui', child_instance_id: 'dep', parent_instance_id: 'current',
    write_scope: ['secret'], protect: ['secret'] });
  save(join(root, 'delegation_branches/d.json'), { target_ref: 'refs/heads/feat/ui--dep-d', instance_id: 'dep',
    contract: { base_ref: 'refs/heads/feat/ui', delegation_id: 'd' }, gate_evidence: { instance_id: 'dep', created_at: ts } });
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
  assert.deepEqual(await readDetail(repo, 'slice:r/s'), { run_id: 'r', slice_id: 's', round: 2, intent: 'new',
    summary: 'done', assumptions: ['a'], deliverables: [], dynamic_read_pins: {}, reads: [], read_pins: {}, ranges_unavailable: true,
    local_verify: null, join_verify: null });
});

test('local gates share turn deliverables and dynamic pins with detail and count only matching lease pins', async t => {
  const { repo, root, branch, save } = fixture(t);
  const identity = { lease_id: 'lease', generation: 2 };
  const lease = { ...identity, run_id: 'r', slice_id: 's', state: 'SUBMITTED', read_pins: [
    { path: 'a.txt', blob_oid: 'a'.repeat(40) }, { path: 'b.txt', blob_oid: 'b'.repeat(40) }] };
  const row = { ...identity, round_id: 'r1', turn: { exit_code: 0, deliverables: [
    { op: 'modify', path: 'out.txt' }, { op: 'rename', path: 'new.txt', from_path: 'old.txt' }] },
    dynamic_read_pins: [{ path: 'extra.txt', blob_oid: 'c'.repeat(40) }] };
  for (const [patch, count] of [[{}, 2], [{ generation: 1 }, 0], [{ lease_id: 'other' }, 0]]) {
    save(join(root, 'runs/r.json'), { instance_id: branch.instance_id, target_ref: branch.target_ref, run_id: 'r',
      planned_slices: ['s'], slices: { s: { generation: 2, lease: { ...lease, ...patch }, rounds: [row] } } });
    const detail = await readDetail(repo, 'slice:r/s/1');
    assert.deepEqual(detail.deliverables, ['out.txt', 'new.txt']);
    assert.deepEqual(detail.dynamic_read_pins, { 'extra.txt': 'c'.repeat(40) });
    const gates = (await readTraceSnapshot(repo)).traces.flatMap(g => g.nodes).filter(n => n.kind === 'local_gate');
    assert.equal(gates.length, 1);
    const { det_metrics } = gates[0];
    assert.deepEqual(det_metrics.deliverables, detail.deliverables);
    assert.equal(det_metrics.dynamic_read_pins_count, Object.keys(detail.dynamic_read_pins).length);
    assert.equal(det_metrics.read_pins_count, count);
  }
});

test('slice verification is round-specific, byte bounded and absent from public snapshots', async t => {
  const f = fixture(t);
  const { root, repo, branch, save } = f;
  const local = { ok: false, exit_code: 1, reason: 'VERIFY_NONZERO_EXIT', vacuous: false,
    setup_ms: 10, exec_ms: 20, postcheck_ms: 30 };
  const joined = { ...local, ok: true, exit_code: 0, reason: 'PASS', exec_ms: 45, output_tail: 'join-private' };
  const tail = '界'.repeat(VERIFY_TAIL_MAX_BYTES) + 'local-private';
  const rounds = [{ round_id: 'r1', spec: { intent: 'first' }, verify: { ...local, output_tail: 'first-private' } },
    { round_id: 'r2', spec: { intent: 'second' }, turn: { summary: 'done', assumptions: ['input'] },
      deliverables: ['result.txt'], dynamic_read_pins: { 'input.txt': 'abc' },
      local_verify: { ...local, output_tail: tail, command: 'hidden-command', error: { message: 'hidden-error' } },
      join_verify: { ...joined, command: 'hidden-command' } }];
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id, target_ref: branch.target_ref,
    planned_slices: ['s'], slices: { s: { rounds } } });
  for (const view of [await readStatus(repo), await readTraceSnapshot(repo)]) {
    assert.doesNotMatch(JSON.stringify(view), /output_tail|hidden-command|hidden-error|first-private|local-private|join-private/);
  }
  const detail = await readDetail(repo, 'slice:r/s');
  assert.deepEqual(detail, await readDetail(repo, 'slice:r/s/2'));
  const { output_tail: suffix, ...verification } = detail.local_verify;
  assert.deepEqual(verification, local);
  assert.ok(Buffer.byteLength(suffix) <= VERIFY_TAIL_MAX_BYTES && Buffer.byteLength(suffix) > VERIFY_TAIL_MAX_BYTES - 3);
  assert.ok(tail.endsWith(suffix));
  assert.deepEqual(detail.join_verify, joined);
  assert.deepEqual(detail.deliverables, ['result.txt']);
  assert.deepEqual(detail.dynamic_read_pins, { 'input.txt': 'abc' });
  assert.equal(detail.ranges_unavailable, true);
  assert.doesNotMatch(JSON.stringify(detail), /hidden-command|hidden-error|first-private/);
  const first = await readDetail(repo, 'slice:r/s/1');
  assert.equal(first.intent, 'first');
  assert.deepEqual(first.local_verify, { ...local, output_tail: 'first-private' });
  assert.equal(first.join_verify, null);
  for (const key of ['slice:r/s/0', 'slice:r/s/3', 'slice:r/unknown', 'slice:r/s/01']) {
    await assert.rejects(readDetail(repo, key), /INVALID_DETAIL/);
  }
  await assert.rejects(readDetail(secondRepo(f), 'slice:r/s'), /INVALID_DETAIL/);
});

test('receipt restores cleaned history and restricts reports and traces to the owning repo', async t => {
  const f = fixture(t);
  const { dir, root, repo, ts, save, branch, event, journal } = f;
  const other = secondRepo(f);
  const report = { verdict: 'ISSUES_FOUND', intent_aligned: true };
  const out_path = join(dir, 'bbx-reviews/old/r1.json');
  save(out_path, report);
  const owner = { target_ref: branch.target_ref, instance_id: 'old', verified_sha: 'abc' };
  save(join(root, 'merges/old.json'), { ...owner, run_ids: ['r'], parent_instance_id: 'parent' });
  save(join(root, 'merges/old.history'), { ...owner, merged_at: ts,
    run_ids: ['other'], parent_instance_id: 'other', main_after: 'other', delegation_id: 'delegation',
    child_wt: '/wt/old', created_at: branch.gate_evidence.created_at, base_ref: 'refs/heads/main',
    reviews: [{ ...report, out_path, round: 1, reviewed_sha: 'abc', started_at: ts, ended_at: ts }] });
  save(journal, { ...event, turn_started: true, exit_code: 0, metrics: { ...event.metrics, turn_id: 't1' } });
  rollout(f, 'thread', [['t1', 'hello']]);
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
  assert.match(JSON.stringify(await readDetail(repo, 'codex:thread/t1')), /hello/);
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

test('versioned relay recipients are display-only and expire on contract changes', async t => {
  const f = fixture(t);
  const { repo, root, dir, branch, ts, save } = f;
  save(join(dir, '.gemini/antigravity/brain/recipient/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'private' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'private' },
  ]));
  saveLead({ ...f, branch: { ...branch, instance_id: 'other' } }, 'foreign');
  const lead = async () => (await readStatus(repo)).branches[0].agy_lead_session_id;
  assert.equal(await lead(), undefined);
  saveLead(f, 'recipient');
  assert.equal(await lead(), 'recipient');
  await assert.rejects(readDetail(repo, 'agy:recipient'), /INVALID_DETAIL/);
  save(join(root, 'instances/ui.json'), { ...branch, contract_version: 2 });
  assert.equal(await lead(), undefined);
  saveLead(f, 'updated', 2);
  assert.equal(await lead(), 'updated');
});

test('AGY direct lock binds only the target branch and requires steps for body access', async t => {
  const { dir, repo, ts, save } = fixture(t);
  for (const id of ['direct', 'foreign']) {
    const target = id === 'direct' ? repo : repo + '2';
    save(join(dir, '.gemini/antigravity/brain', id, '.system_generated/logs/transcript.jsonl'),
      { type: 'USER_INPUT', created_at: ts, content: '[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=' + target + ' protect=x]' });
  }
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, 'direct');
  assert.deepEqual((await readDetail(repo, 'agy:direct')).steps, []);
  await assert.rejects(readDetail(repo, 'agy:foreign'), /INVALID_DETAIL/);
});
