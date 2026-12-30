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

const jsonl = rows => rows.map(row => JSON.stringify(row)).join('\n');

function saveLead({ dir, save, repo, branch }, recipient, version = branch.contract_version) {
  const primary_key = createHash('sha256').update(repo + '\0' + branch.instance_id).digest('hex');
  save(join(dir, 'leads', primary_key), { primary_key, contract_version: version, recipient });
}

function diagnostics(status, repo = status.checkout_paths[0], now = Date.now()) {
  const ref = { repo, repo_name: basename(repo), updated_at: new Date(now).toISOString() };
  const { repos } = sessions([{ ref, status }], null, now, now);
  assert.equal(repos.length, 1);
  return diagnose(repos);
}

function assertDiagnostics(status, expected) {
  const alerts = diagnostics(status);
  assert.deepEqual(alerts.active.map(a => [a.code, a.reason, a.worker?.data.slice_id ?? null]).sort(), expected.sort());
  assert.deepEqual(alerts.closed, []);
}

function assertGraphAlerts(snapshot, active, closed) {
  for (const [state, expected] of Object.entries({ active, closed })) {
    const actual = snapshot.alerts[state].map(alert => {
      const graph = snapshot.traces.find(g => g.trace_id === alert.trace_id);
      assert.ok(graph.nodes.some(n => n.id === alert.node_id), `missing alert node ${alert.node_id}`);
      assert.equal(alert.closed, state === 'closed');
      return [alert.code, alert.node_id];
    });
    assert.deepEqual(actual.sort(), expected.sort(), state);
  }
}

function secondRepo({ dir, save }) {
  const repo = join(dir, 'other/repo');
  mkdirSync(join(repo, '.git/objects'), { recursive: true });
  mkdirSync(join(repo, '.git/refs'));
  save(join(repo, '.git/HEAD'), 'ref: refs/heads/main');
  return repo;
}

function rollout({ dir, save, ts, repo }, session, turns) {
  const date = ts.slice(0, 10);
  const path = join(dir, 'codex-home/sessions', ...date.split('-'), `rollout-${date}T12-00-00-${session}.jsonl`);
  const event = (timestamp, payload) => ({ timestamp, type: 'event_msg', payload });
  save(path, jsonl([{ timestamp: ts, type: 'session_meta', payload: { id: session, cwd: repo, source: 'cli' } },
    ...turns.flatMap(([turn_id, message, timestamp = ts]) => [event(timestamp, { type: 'task_started', turn_id }),
      event(timestamp, { type: 'agent_message', turn_id, message }),
      event(timestamp, { type: 'task_complete', turn_id, last_agent_message: message })])]));
  return path;
}

test('observer modules depend only on lower layers and form a closed acyclic graph', async () => {
  const root = new URL('../', import.meta.url);
  const files = (await fs.readdir(root)).filter(name => name.endsWith('.mjs'));
  const graph = new Map(files.map(name => [name, new Set()]));
  const layers = [['config'], ['projection'], ['lock', 'vault'], ['traces'], ['ingestors', 'correlator', 'reducer'],
    ['reader'], ['server', 'cli']];
  const rank = new Map(layers.flatMap((names, i) => names.map(name => [name + '.mjs', i])));
  for (const name of ['source.mjs', 'repository.mjs', 'journal.mjs']) assert.ok(!graph.has(name), name);
  for (const name of ['reader', 'ingestors', 'correlator', 'reducer', 'traces', 'vault', 'projection', 'lock', 'config']) {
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

function agyResponse(repo, conversation_id, step, ts, input_tokens) {
  return { provider: 'agy', action: 'agy_response', ts, component: 'agy_hook',
    event_id: `response-${conversation_id}-${step}`, idempotency_key: `agy:${conversation_id}:${step}`,
    local_only: { repo, conversation_id }, metrics: { created_at: ts, input_tokens, output_tokens: 2 } };
}

function toolReceipt(repo, workspace, conversation_id, preflight_event_id, ts) {
  return { component: 'runtime_hook', action: 'post_tool_bbx', ts, event_id: `hook-${preflight_event_id}`,
    preflight_event_id, exit_code: 0, local_only: { repo, workspace, conversation_id } };
}

function agyCall(step_index, created_at, tool, result, params = {}, server = 'bbx') {
  const id = `call-${step_index}`;
  return [{ type: 'PLANNER_RESPONSE', created_at, step_index, content: 'private-response',
    tool_calls: [{ name: 'call_mcp_tool', id, arguments: JSON.stringify({ ServerName: server, ToolName: tool,
      Arguments: JSON.stringify(params) }) }] },
  { type: 'GENERIC', created_at, tool_call_id: id, content: JSON.stringify({ ...result, body: 'private-result' }) }];
}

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

function savePlanRelay({ repo, root, dir, branch, journal, save, ts }) {
  const brain = join(dir, '.gemini/antigravity/brain');
  const plan = join(brain, 'author', 'implementation_plan.md');
  const created = Date.parse(branch.gate_evidence.created_at);
  const written = new Date(created - 2000).toISOString();
  const stopped = new Date(created - 1000).toISOString();
  save(join(root, 'instances/ui.json'), { ...branch, contract: { ...branch.contract, plan } });
  save(join(brain, 'author/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: written, content: 'plan' },
    { type: 'PLANNER_RESPONSE', step_index: 1, created_at: written, content: 'draft' },
  ]));
  save(join(brain, 'successor/.system_generated/logs/transcript.jsonl'), jsonl([
    { type: 'USER_INPUT', created_at: ts, content: '/compact' },
    ...agyCall(1, ts, 'bbx_branch', { preflight_event_id: 'open', instance_id: branch.instance_id }, { repo, plan }),
  ]));
  save(journal, jsonl([agyResponse(repo, 'author', 1, written, 11),
    { component: 'runtime_hook', action: 'stop_check', event_id: 'stop', ts: stopped, exit_code: 0,
      idempotency_key: 'plan_sess_author', local_only: { repo, workspace: repo, conversation_id: 'author',
        raw_diag: join(brain, 'author') } },
    agyResponse(repo, 'successor', 1, ts, 23), toolReceipt(repo, repo, 'successor', 'open', ts)]));
  return { brain, plan, created, written, stopped };
}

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
function mockEndpoint(t, dir) {
  const root = '/tmp/bbx-runner-observer-' + process.pid;
  const endpoint = join(root, 'pool.sock');
  const { lstat, realpath } = fs;
  t.mock.method(fs, 'lstat', async path => {
    const stat = await lstat(path === root ? dir : path === endpoint ? join(dir, 'pool.sock') : path);
    if (path === endpoint) stat.isSocket = () => true;
    return stat;
  });
  t.mock.method(fs, 'realpath', async path => path === root || path === endpoint
    ? (process.platform === 'darwin' ? '/private' : '') + path : realpath(path));
  syncBuiltinESMExports();
  t.after(() => {
    t.mock.restoreAll();
    syncBuiltinESMExports();
  });
  return endpoint;
}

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

test('bound review evidence retires the gate alert and preserves the latest semantic blocker', async t => {
  const { root, repo, branch, event, journal, save, ts } = fixture(t);
  const binding = { reviewed_sha: 'abc', main_base_sha: 'def', contract_version: 1 };
  save(join(root, 'instances/ui.json'), { ...branch,
    reviews: [{ ...binding, out_path: '/report', round: 1, verdict: 'ISSUES_FOUND', intent_aligned: true }],
    review_evidence: { 1: { ...binding, review_mode: 'incremental' } },
    gate_evidence: { ...branch.gate_evidence, review_times: {
      '/report': { started_at: ts, ended_at: ts, preflight_gate_ms: 37, review_llm_ms: 1250 },
    } },
  });
  save(journal, { ...event, action: 'verify_failed', ts: branch.gate_evidence.created_at, is_anomaly: true,
    metrics: { instance_id: branch.instance_id }, local_only: { repo, raw_diag: 'REVIEW_GATE_FAILED' } });
  const status = await readStatus(repo);
  assert.equal(status.events[0].action, 'review_gate_failed');
  const [review] = status.branches[0].reviews;
  assert.equal(review.mode, 'incremental');
  assert.equal(review.preflight_gate_ms, 37);
  assert.equal(review.review_llm_ms, 1250);
  assertDiagnostics(status, [['UNRESOLVED_BLOCK', 'REVIEW_ISSUES_FOUND', null]]);
  assertGraphAlerts(await readTraceSnapshot(repo), [['UNRESOLVED_BLOCK', 'review_infer:current:r1']],
    [['HARD_EXEC_FAIL', 'rev_gate_fail:current:e']]);
});

test('merged reviews preserve zero model time and expose missing legacy timings as null', async t => {
  const { root, repo, save, ts } = fixture(t);
  const receipt = { target_ref: 'refs/heads/feat/timed', instance_id: 'timed-merge', verified_sha: 'abc' };
  const review = { verdict: 'PASS', intent_aligned: true, reviewed_sha: receipt.verified_sha };
  save(join(root, 'merges/timed.json'), receipt);
  save(join(root, 'merges/timed.history'), { ...receipt, base_ref: 'refs/heads/main',
    child_wt: repo, created_at: ts, merged_at: ts, reviews: [
      { ...review, round: 1, started_at: ts, ended_at: ts },
      { ...review, round: 2, started_at: ts, ended_at: ts, review_mode: 'gate_only_skip',
        preflight_gate_ms: 42, review_llm_ms: 0 },
    ] });
  const { branches, merges } = await readStatus(repo);
  for (const rows of [branches, merges]) {
    const { reviews } = rows.find(row => row.instance_ref === receipt.instance_id);
    assert.deepEqual(reviews.map(r => [r.preflight_gate_ms, r.review_llm_ms]), [[null, null], [42, 0]]);
  }
});

test('foreign instance evidence cannot date a branch or supply review timings', async t => {
  const { root, repo, branch, save, ts } = fixture(t);
  save(join(root, 'instances/ui.json'), { ...branch,
    reviews: [{ out_path: '/report', round: 1, verdict: 'PASS', intent_aligned: true, reviewed_sha: 'abc' }],
    gate_evidence: { instance_id: 'other', child_wt: '/foreign', created_at: ts,
      review_times: { '/report': { started_at: ts, ended_at: ts, preflight_gate_ms: 17, review_llm_ms: 900 } } } });
  const [row] = (await readStatus(repo)).branches;
  assert.equal(row.created_at, null);
  assert.notEqual(row.child_wt, '/foreign');
  assert.equal(row.reviews[0].ended_at, null);
  assert.equal(row.reviews[0].preflight_gate_ms, null);
  assert.equal(row.reviews[0].review_llm_ms, null);
});

test('all active leases probe a positive host PID without sending a signal', async t => {
  const { root, repo, branch, save } = fixture(t);
  const probe = t.mock.method(process, 'kill', pid => {
    if (pid === 10) throw Object.assign(new Error(), { code: 'ESRCH' });
    if (pid === 11) throw Object.assign(new Error(), { code: 'EPERM' });
  });
  const slices = {};
  for (const [id, job_pid, state, claimed] of [['pending', 10, 'ACTIVE', false], ['lost', 10, 'ACTIVE', true],
    ['alive', 12, 'ACTIVE', true], ['denied', 11, 'ACTIVE', true], ['missing', null, 'ACTIVE', true],
    ['submitted', 10, 'SUBMITTED', true]]) {
    slices[id] = { reservation: {}, claimed, generation: 1, rounds: [], lease: { state, job_pid, slice_id: id,
      run_id: 'r', instance_id: branch.instance_id, branch: 'feat/ui', generation: 1, lease_id: `lease-${id}` } };
  }
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: Object.keys(slices), slices });
  const { leases } = await readStatus(repo);
  assert.deepEqual(leases.map(l => l.state), ['UNKNOWN', 'UNKNOWN', 'ACTIVE', 'ACTIVE', 'UNKNOWN', 'SUBMITTED']);
  assert.deepEqual(probe.mock.calls.map(c => c.arguments), [[10, 0], [10, 0], [12, 0], [11, 0]]);
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: branch.instance_id,
    planned_slices: ['lost'], slices: { lost: slices.lost } });
  assertGraphAlerts(await readTraceSnapshot(repo), [['LEASE_UNKNOWN', 'wave_dispatch:r']], []);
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
  const f = fixture(t);
  const { root, dir, save, branch, ts } = f;
  const other = secondRepo(f);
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
    instance_id: 'deputy', gate_evidence: { ...branch.gate_evidence, instance_id: 'deputy' },
    contract: { base_ref: branch.target_ref, delegation_id: 'd' } });
  save(join(root, 'delegations/d.json'), { state: 'ACTIVE', generation: 1, delegation_id: 'd',
    child_instance_id: 'deputy', parent_instance_id: 'current', child_branch: child, parent_branch: 'feat/ui',
    created_at: branch.gate_evidence.created_at });
  const path = join(dir, '.gemini/antigravity/brain/dep/.system_generated/logs/transcript.jsonl');
  save(path, { type: 'SYSTEM_MESSAGE', created_at: ts, content: '<SYSTEM_MESSAGE>\n[Message] sender=p content=' +
    '[SUBAGENT_LOCK role=deputy branch=' + child + ' parent=feat/ui delegation=d gen=1 repo="' + repo + '" protect=secret]' });
  const stale = await fs.readFile(path, 'utf8');
  save(path, stale.trim().replace('gen=1', 'gen=2'));
  await assert.rejects(readDetail(repo, 'agy:dep'), /INVALID_DETAIL/);
  save(path, stale.trim());
  const { branches } = await readStatus(repo);
  assert.equal(branches.find(b => b.instance_ref === 'deputy').agy_lead_session_id, 'dep');
  const detail = await readDetail(repo, 'agy:dep');
  assert.deepEqual(detail.steps, []);
  assert.doesNotMatch(JSON.stringify(detail), /SUBAGENT_LOCK|secret/);
});

test('backfills round intervals from matched ledger events, ignores legacy merge review IDs, and hides deleted refs', async t => {
  const { root, repo, branch, ts, save, event, journal } = fixture(t);
  const endMs = Date.parse(ts);
  const startIso = new Date(endMs - 120000).toISOString();
  save(journal, [
    { ...event, event_id: 'evt_ok', duration_ms: 120000, metrics: { policy_id: 'guard:rpc_roles.worker.readonly' } },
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
  save(join(repo, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(repo, '.git/refs/heads/feat/ui'), '0'.repeat(40));
  const status = await readStatus(repo);
  assert.equal(status.corrupt_merges, 0);
  assert.deepEqual(status.read_turns, []);
  assert.deepEqual(status.branches.map(b => b.instance_ref), ['current', 'legacy']);
  const [s1, s2] = status.runs[0].slices;
  assert.equal(s1.started_at, startIso);
  assert.equal(s1.ended_at, ts);
  assert.equal(s2.ended_at, null);
  await fs.unlink(join(repo, '.git/refs/heads/feat/ui'));
  // While s2 holds an open UNKNOWN lease, current stays visible so the lease retains branch attribution.
  assert.deepEqual((await readStatus(repo)).branches.map(b => b.instance_ref), ['current', 'legacy']);
  save(join(root, 'runs/r1.json'), {
    run_id: 'r1', target_ref: branch.target_ref, instance_id: branch.instance_id, planned_slices: ['s1', 's2'],
    slices: {
      s1: { lease: null, rounds: [{ turn: { preflight_event_id: 'evt_ok', exit_code: 0 } }] },
      s2: { lease: null, rounds: [{ turn: { preflight_event_id: 'evt_unk', exit_code: 1 } }] },
    },
  });
  save(join(root, 'runs/gone-run.json'), {
    run_id: 'gone-run', target_ref: 'refs/heads/feat/deleted', instance_id: 'gone', planned_slices: ['g1'],
    slices: { g1: { lease: null, rounds: [{ ok: false, verify: { ok: false, reason: 'VERIFY_NONZERO_EXIT' } }] } },
  });
  save(journal, jsonl([
    { ...event, event_id: 'evt_gone_fail', action: 'verify_failed', is_anomaly: true,
      metrics: { instance_id: 'gone', branch: 'feat/deleted' } },
    { ...event, event_id: 'evt_gone_gate', action: 'review_gate_failed', is_anomaly: true,
      metrics: { branch: 'feat/deleted' } },
  ]));
  const hiddenStatus = await readStatus(repo);
  assert.deepEqual(hiddenStatus.branches.map(b => b.instance_ref), ['legacy']);
  assert.deepEqual(hiddenStatus.runs, []);
  assert.deepEqual(hiddenStatus.events, []);
  assert.deepEqual(diagnostics(hiddenStatus, repo).active, []);
  save(join(repo, '.git/packed-refs'), 'a'.repeat(40) + ' refs/heads/feat/ui');
  const restoredStatus = await readStatus(repo);
  assert.deepEqual(restoredStatus.branches.map(b => b.instance_ref), ['current', 'legacy']);
  assert.deepEqual(restoredStatus.runs.map(r => r.run_id), ['r1']);
});

test('linked checkouts share discovery, journal and workspaces only with reciprocal registration', async t => {
  const f = fixture(t);
  const { repo, root, dir, save, journal, event, ts } = f;
  const linked = join(dir, 'external');
  saveLead(f, 'primary-lead');
  saveLead({ ...f, repo: linked }, 'wrong-checkout');
  const entry = join(repo, '.git/worktrees/linked');
  save(join(linked, '.git'), 'gitdir: ' + entry);
  save(join(entry, 'commondir'), '../..');
  save(join(entry, 'gitdir'), join(linked, '.git'));
  save(journal, { ...event, event_id: 'external-history', duration_ms: 1000, exit_code: 0,
    local_only: { repo: linked }, metrics: { policy_id: 'guard:rpc_roles.exec.readonly', session_id: 'external-past' } });
  const ref = { repo, repo_name: 'repo', updated_at: ts };
  assert.deepEqual(await readRepos(), [ref]);
  const primary = await readStatus(repo);
  assert.equal(primary.events.length, 1);
  assert.ok(primary.checkout_paths.includes(linked));
  assert.equal(primary.branches[0].agy_lead_session_id, 'primary-lead');
  assert.equal((await readStatus(linked)).branches[0].agy_lead_session_id, 'primary-lead');
  assert.deepEqual(await readStatus(linked), primary);
  const turn = { role: 'exec', sandbox: 'readonly', is_worker: false, repo: linked,
    session_id: 'external-live', turn_id: 'external-turn', elapsed_sec: 1 };
  const snapshots = JSON.parse(JSON.stringify([{ ref, status: primary }]));
  assert.equal(turnRepository(snapshots, turn), repo);
  assert.equal(primary.read_turns.length, 1);
  const now = Date.parse(ts);
  const { repos } = sessions(snapshots, { live_turns: [turn] }, now, now);
  assert.equal(repos.length, 1);
  const main = repos[0].leads.find(lead => !lead.name);
  assert.ok(main);
  assert.equal(main.workers.length, 2);
  assert.equal(main.workers.find(worker => worker.live)?.live, turn);
  assert.equal(main.workers.find(worker => !worker.live)?.data.workspace, linked);
  save(join(root, 'workspace_id'), 'a1b2c3d4');
  assert.ok((await readStatus(linked)).branches[0].child_wt.startsWith(join(dir, '.bbx-worktrees-a1b2c3d4/children/')));
  save(join(root, 'workspace_id'), '../escape');
  await assert.rejects(readStatus(repo), /INVALID_REPO/);
  await fs.unlink(join(root, 'workspace_id'));
  save(join(entry, 'gitdir'), join(repo, '.git'));
  await assert.rejects(readStatus(linked));
  assert.deepEqual(await readRepos(), []);
  const unlinked = await readStatus(repo);
  assert.deepEqual(unlinked.events, []);
  assert.equal(turnRepository([{ ref, status: unlinked }], turn), null);
});

test('the timeline attaches live and historical readonly turns to the registered child checkout lead', async t => {
  const f = fixture(t);
  const { repo, root, dir, branch, save, journal, event, ts } = f;
  const child = join(dir, 'linked-child');
  const entry = join(repo, '.git/worktrees/child');
  save(join(child, '.git'), 'gitdir: ' + entry);
  save(join(entry, 'commondir'), '../..');
  save(join(entry, 'gitdir'), join(child, '.git'));
  save(join(root, 'instances/ui.json'), { ...branch, gate_evidence: { ...branch.gate_evidence, child_wt: child } });
  save(journal, { ...event, event_id: 'linked-history', session_id: 'past-session', duration_ms: 1000,
    exit_code: 0, local_only: { repo: child, workspace: child },
    metrics: { policy_id: 'guard:rpc_roles.exec.readonly' } });
  const now = Date.parse(ts);
  const [ref] = await readRepos(now);
  assert.equal(ref.repo, repo);
  const status = await readStatus(repo, now);
  assert.equal(status.branches[0].child_wt, child);
  assert.equal(status.read_turns.length, 1);
  const turn = { role: 'exec', sandbox: 'readonly', is_worker: false, repo: child, workspace: child,
    repo_name: basename(child), session_id: 'live-session', turn_id: 'linked-live', elapsed_sec: 1 };
  const snapshots = JSON.parse(JSON.stringify([{ ref, status }]));
  assert.equal(turnRepository(snapshots, turn), repo);
  const { repos } = sessions(snapshots, { live_turns: [turn] }, now, now);
  const lead = repos[0].leads.find(row => row.instanceRef === branch.instance_id);
  assert.ok(lead);
  assert.match(JSON.stringify(lead), /linked-history|past-session/);
  assert.match(JSON.stringify(lead), /linked-live|live-session/);
});

test('Darwin recovers APFS spelling and historical workspace hashes without accepting arbitrary symlinks',
  { skip: process.platform !== 'darwin' }, async t => {
    const { repo, dir, event, journal, save } = fixture(t);
    const alias = join(dir, 'REPO');
    if (!(await fs.stat(alias).catch(() => null))) return t.skip('case-sensitive filesystem');
    const child = (await readStatus(repo)).branches[0].child_wt;
    const hash = createHash('sha256').update(join(alias, '.git')).digest('hex').slice(0, 16);
    const oldChild = child.replace(/\.bbx-worktrees-\w+/, '.bbx-worktrees-' + hash);
    save(journal, [alias, repo, child, oldChild].map((repo, i) =>
      JSON.stringify({ ...event, event_id: 'id' + i, local_only: { repo } })).join('\n'));
    assert.deepEqual((await readRepos()).map(ref => ref.repo), [repo]);
    assert.equal((await readStatus(alias)).branches[0].child_wt, child);
    assert.equal((await readStatus(repo)).events.length, 4);
  });

test('archive fallbacks never shadow current rows and invalid parents affect only their own branch', async t => {
  const { repo, root, save, branch } = fixture(t);
  const run = { run_id: 'r', instance_id: 'current', planned_slices: [], slices: {}, goal: 'old' };
  const child = 'feat/ui--dep-d';
  const delegation = { state: 'ACTIVE', generation: 1, delegation_id: 'd', parent_branch: 'feat/ui',
    child_branch: child, child_instance_id: 'dep', parent_instance_id: branch.instance_id };
  save(join(root, 'delegation_branches/d.json'), { ...branch, target_ref: 'refs/heads/' + child, instance_id: 'dep' });
  save(join(root, 'archive/runs/r.json'), run);
  save(join(root, 'archive/delegations/d.json'), delegation);
  const archived = await readStatus(repo);
  assert.equal(archived.runs[0].goal, 'old');
  assert.equal(archived.delegations.length, 1);
  save(join(root, 'runs/r.json'), { ...run, goal: 'live' });
  save(join(root, 'delegations/d.json'), { ...delegation, parent_branch: '../invalid' });
  const current = await readStatus(repo);
  assert.deepEqual(current.runs.map(row => row.goal), ['live']);
  assert.equal(current.delegations.length, 1);
  assert.equal(current.corrupt_branches, 1);
  assert.deepEqual(current.branches.map(b => b.branch), ['feat/ui']);
});

test('large valid runs, damaged runs and lease indexes remain independent', async t => {
  const { repo, root, save } = fixture(t);
  save(join(root, 'runs/large.json'), { run_id: 'large', instance_id: 'current', slices: {}, planned_slices: [], log: 'x'.repeat(17 * 1024 * 1024) });
  save(join(root, 'runs/bad.json'), '{');
  const huge = join(root, 'runs/huge.json');
  save(huge, '');
  await fs.truncate(huge, 64 * 1024 * 1024 + 1);
  for (const run_id of ['large', 'bad', 'huge', 'missing']) {
    save(join(root, 'leases', run_id + '+s.json'), { run_id, slice_id: 's', lease_id: 'l', state: 'ACTIVE',
      generation: 1, branch: 'feat/ui', private: 'secret' });
  }
  const status = await readStatus(repo);
  assert.equal(status.corrupt_runs, 2);
  assert.deepEqual(status.runs.map(row => row.run_id), ['large']);
  assert.deepEqual(status.leases.map(l => l.run_id).sort(), ['bad', 'huge']);
  // The damaged runs have no verifiable host PID. Both index entries remain open.
  assert.deepEqual(status.leases.map(l => l.state), ['UNKNOWN', 'UNKNOWN']);
  assert.ok(status.leases.every(l => !('private' in l)));
  assertDiagnostics(status, [
    ['CONTROL_STATE_INCOMPLETE', '无法读取批次记录 × 2', null],
    ['LEASE_UNKNOWN', 'bad/s · 宿主失联，禁止重派', null],
    ['LEASE_UNKNOWN', 'huge/s · 宿主失联，禁止重派', null],
  ]);
  assertGraphAlerts(await readTraceSnapshot(repo), [
    ['CONTROL_STATE_INCOMPLETE', 'control_state'],
    ['LEASE_UNKNOWN', 'control_state'], ['LEASE_UNKNOWN', 'control_state'],
  ], []);
});

test('ready progress, committed absorption and current verification are independent', async t => {
  const { repo, root, save, branch, ts } = fixture(t);
  const failed = { turn: { exit_code: 0 }, verify: { ok: false, reason: 'VERIFY_NONZERO_EXIT', output: 'secret' } };
  const cancel = { turn: { exit_code: 130 }, fence_ok: false };
  const slices = {
    a: { rounds: [failed] }, b: { staged_oid: 'b', rounds: [failed] },
    c: { rounds: [failed, cancel] }, d: { rounds: [{ ...cancel, pinned_oid: 'p' }] },
    e: { rounds: [{ turn: { reason: 'turn_loop_breaker', exit_code: 124 } }] },
  };
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: 'current', slices, planned_slices: Object.keys(slices),
    partial_landed: { slice_heads: { a: 'a' } }, pending_landing: { slice_heads: { c: 'c' } } });
  const review = { verdict: 'PASS', intent_aligned: true, reviewed_sha: 'abc', round: 1, contract_version: 1, out_path: 'r' };
  const row = { ...branch, reviews: [review], gate_evidence: { ...branch.gate_evidence, review_times: { r: { ended_at: ts } } } };
  save(join(root, 'instances/ui.json'), row);
  const status = await readStatus(repo);
  const [run] = status.runs;
  assert.equal(run.ready_slices, 2);
  assert.equal(run.staged_slices, 1);
  assert.deepEqual(run.slices.map(s => s.absorbed), [true, false, false, false, false]);
  assert.deepEqual(run.slices.map(s => s.verify_ok), [false, false, null, null, null]);
  assert.equal(run.slices[2].fence_ok, null);
  assert.equal(run.slices[3].fence_ok, false);
  assert.doesNotMatch(JSON.stringify(run), /secret/);
  const snapshot = await readTraceSnapshot(repo);
  assert.equal(snapshot.raw_counts.slice_rounds, 6);
  assert.equal(snapshot.accounted_counts.slice_rounds, 6);
  assertDiagnostics(status, [
    ['HARD_EXEC_FAIL', 'VERIFY_NONZERO_EXIT', 'b'],
    ['HARD_EXEC_FAIL', 'fence_ok = false', 'd'],
    ['HARD_EXEC_FAIL', 'TURN_LOOP_BREAKER', 'e'],
  ]);
  const failure = slice => ['HARD_EXEC_FAIL', `local_gate:r:${slice}:r1`];
  assertGraphAlerts(snapshot, [failure('b'), ['SECURITY_DENY', 'local_gate:r:d:r1'], failure('e')],
    [failure('a'), failure('c')]);
  const gates = new Map(snapshot.traces.flatMap(g => g.nodes).filter(n => n.kind === 'local_gate')
    .map(n => [n.id, n.det_metrics]));
  assert.equal(gates.get('local_gate:r:b:r1').verify_reason, 'VERIFY_NONZERO_EXIT');
  assert.equal(gates.get('local_gate:r:c:r2').fence_ok, null);
  assert.equal(gates.get('local_gate:r:d:r1').fence_ok, false);
  assert.equal(gates.get('local_gate:r:e:r1').failure_class, 'TURN_LOOP_BREAKER');
  assert.ok(status.branches[0].phases.some(p => p.kind === 'wait_user'));
  save(join(root, 'instances/ui.json'), { ...row, contract_version: 2 });
  assert.ok(!(await readStatus(repo)).branches[0].phases.some(p => p.kind === 'wait_user'));
});

for (const provider of ['agy', 'codex']) {
  test(`${provider} hook denials count distinct events per host session without granting detail`, async t => {
    const f = fixture(t);
    const { repo, journal, dir, ts, save } = f;
    const id = 'host-one';
    if (provider === 'codex') rollout(f, id, [['private', 'not-authorized']]);
    else save(join(dir, '.gemini/antigravity/brain', id, '.system_generated/logs/transcript.jsonl'),
      { type: 'USER_INPUT', created_at: ts, content: 'not-authorized' });
    const deny = (event_id, conversation_id) => ({ provider, ts, event_id,
      component: provider === 'agy' ? 'runtime_hook' : 'codex_hook', action: 'pre_tool_deny',
      is_anomaly: true, anomaly_type: 'SUBAGENT_GUARD_DENY', exit_code: 2,
      local_only: { repo, workspace: repo, conversation_id }, metrics: {} });
    const events = [deny('one', id), deny('different', 'host-two'), deny('two', id), deny('three', id), deny('four', id)];
    for (const length of [1, 3, 4, 5]) {
      save(journal, jsonl(events.slice(0, length)));
      const status = await readStatus(repo);
      assert.equal(status.events.length, length);
      assert.ok(status.events.every(e => /^[0-9a-f]{64}$/.test(e.session_ref)));
      const expected = length >= 4 ? ['SECURITY_DENY'] : [];
      assert.deepEqual(diagnostics(status, repo).active.map(a => a.code), expected);
      const snapshot = await readTraceSnapshot(repo);
      assert.deepEqual(snapshot.alerts.active.map(a => a.code), expected);
      assert.deepEqual(snapshot.alerts.closed, []);
    }
    await assert.rejects(readDetail(repo, `${provider}:${id}`), /INVALID_DETAIL/);
  });
}

test('a finished blocked worker fails the status projection until a successful rework', async t => {
  const { repo, root, branch, save, ts } = fixture(t);
  const path = join(root, 'runs/blocked.json');
  const blocked = { state: 'finished', ok: false, started_at: ts, ended_at: ts,
    turn: { ok: true, exit_code: 0, worker_state: 'blocked' } };
  const write = rounds => save(path, { run_id: 'blocked', instance_id: branch.instance_id,
    target_ref: branch.target_ref, planned_slices: ['s'], slices: { s: { rounds } } });
  write([blocked]);
  const status = await readStatus(repo);
  const [slice] = status.runs[0].slices;
  assert.deepEqual([slice.verify_ok, slice.verify_reason], [false, 'WORKER_NOT_COMPLETED']);
  assert.equal((await readDetail(repo, 'slice:blocked/s/1')).local_verify, null);
  const before = await readTraceSnapshot(repo);
  const node = 'local_gate:blocked:s:r1';
  const expected = [['UNRESOLVED_BLOCK', node]];
  assertGraphAlerts(before, expected, []);
  const repaired = { state: 'finished', ok: true, started_at: ts, ended_at: ts,
    turn: { ok: true, exit_code: 0, worker_state: 'completed' }, fence_ok: true, verify: { ok: true } };
  write([blocked, repaired]);
  const [run] = (await readStatus(repo)).runs;
  assert.deepEqual(run.worker_rounds.map(row => row.round), [1, 2]);
  assert.equal(run.slices[0].verify_ok, true);
  assertGraphAlerts(await readTraceSnapshot(repo), [], expected);
});

test('one lease fence audit follows its failed round into closed alerts after rework lands', async t => {
  const { repo, root, journal, save, ts, branch } = fixture(t);
  const identity = { run_id: 'fence', slice_id: 's', instance_id: branch.instance_id, branch: 'feat/ui' };
  const ticket = { ...identity, lease_id: 'first-ticket', generation: 1 };
  const failed = { lease_id: ticket.lease_id, generation: 1, started_at: ts, ended_at: ts,
    ok: false, fence_ok: false, turn: { exit_code: 0 } };
  const audit = { ts, event_id: 'fence-audit', component: 'worktree_occ', action: 'verify_failed',
    is_anomaly: true, anomaly_type: 'GIT_FENCE_DENY', exit_code: 1, lease_id: ticket.lease_id,
    local_only: { repo }, metrics: ticket };
  save(journal, audit);
  const run = { run_id: 'fence', target_ref: branch.target_ref, instance_id: branch.instance_id, planned_slices: ['s'] };
  const path = join(root, 'runs/fence.json');
  save(path, { ...run, slices: { s: { generation: 1, rounds: [failed],
    lease: { ...ticket, state: 'ESCALATED', detail: 'GIT_FENCE_DENY' } } } });
  const expected = [['SECURITY_DENY', 'local_gate:fence:s:r1']];
  const status = await readStatus(repo);
  assert.deepEqual(status.runs[0].worker_rounds[0].audit_event_ids, [audit.event_id]);
  assert.deepEqual(diagnostics(status, repo).active.map(a => a.code), ['SECURITY_DENY']);
  assertGraphAlerts(await readTraceSnapshot(repo), expected, []);
  const landed_oid = 'a'.repeat(40);
  const repaired = { lease_id: 'next-ticket', generation: 2, ok: true, fence_ok: true, pinned_oid: landed_oid,
    started_at: ts, ended_at: ts, verify: { ok: true }, turn: { exit_code: 0 } };
  save(path, { ...run, slices: { s: { generation: 2, rounds: [failed, repaired],
    lease: { ...identity, generation: 2, lease_id: repaired.lease_id, state: 'ABSORBED' } } },
    landed: { lease_id: repaired.lease_id, landed_oid, slice_heads: { s: landed_oid }, landed_at: ts } });
  const after = await readStatus(repo);
  assert.deepEqual(after.runs[0].worker_rounds.map(r => r.audit_event_ids), [[audit.event_id], []]);
  assert.deepEqual(diagnostics(after, repo).active, []);
  const snapshot = await readTraceSnapshot(repo);
  assertGraphAlerts(snapshot, [], expected);
  assert.equal(snapshot.accounted_counts.ledger_events, 1);
});

test('replay escalations require the matching candidate and preserve absent verification timings', async t => {
  const { repo, root, branch, save } = fixture(t);
  const candidate = 'a'.repeat(40);
  const row = { ok: true, generation: 1, lease_id: 'ticket', head_sha: candidate, fence_ok: true, verify: { ok: true } };
  const lease = { run_id: 'replay', slice_id: 's', instance_id: branch.instance_id, branch: 'feat/ui',
    generation: 1, lease_id: row.lease_id, state: 'ESCALATED', candidate_oid: candidate };
  async function joins(detail, candidate_oid = candidate) {
    save(join(root, 'runs/replay.json'), { run_id: 'replay', instance_id: branch.instance_id, planned_slices: ['s'],
      slices: { s: { generation: 1, rounds: [row], lease: { ...lease, detail, candidate_oid } } } });
    const snapshot = await readTraceSnapshot(repo);
    return snapshot.traces.flatMap(g => g.nodes).filter(n => n.kind === 'join_gate');
  }
  for (const reason of ['BATCH_CONFLICT', 'EMPTY_DELTA', 'API_PIN_DRIFT', 'CANDIDATE_REBUILD_REQUIRED']) {
    const gates = await joins(reason);
    assert.equal(gates.length, 1, reason);
    assert.ok(JSON.stringify(gates[0]).includes(reason));
    assert.equal(gates[0].det_metrics.exec_ms, null);
  }
  assert.deepEqual(await joins('EMPTY_DELTA', 'b'.repeat(40)), []);
  assert.deepEqual(await joins('VERIFY_TIMEOUT'), []);
});

test('journal resumes closed records, isolates derived references and rescans replacements at the cursor', async t => {
  const { repo, root, journal, event, save, ts } = fixture(t);
  const now = Date.parse(ts);
  const gate = JSON.stringify({ ...event, action: 'review_gate_failed', metrics: { branch: 'feat/ui', denial_rules: ['rule'] } });
  save(journal, gate + '\n{');
  const first = await readJournal(now);
  const ids = ledger => ledger.facts.map(f => f.payload.event_id);
  assert.equal(first.corrupt.events, 1);
  assert.equal(first.facts[0].kind, 'ledger_occ_op');
  assert.ok(Object.isFrozen(first.facts[0]) && Object.isFrozen(first.facts[0].payload.metrics.denial_rules));
  assert.equal((await readStatus(repo, now, first)).events[0].instance_ref, 'current');
  assert.equal(first.facts[0].payload.instance_id, null);
  // Same-name --reset recreation after event.ts must keep pre-recreation event unattributed
  save(join(root, 'instances/ui.json'), {
    target_ref: 'refs/heads/feat/ui', instance_id: 'recreated', contract_version: 1,
    gate_evidence: { instance_id: 'recreated', created_at: new Date(now + 5000).toISOString() },
    contract: { base_ref: 'refs/heads/main' },
  });
  assert.equal((await readStatus(repo, now, first)).events[0].instance_ref, null);
  // Ambiguous same-name instances (e.g. undated legacy receipt alongside active instance) stay unattributed
  save(join(root, 'instances/ui.json'), {
    target_ref: 'refs/heads/feat/ui', instance_id: 'current', contract_version: 1,
    gate_evidence: { instance_id: 'current', created_at: new Date(now - 60000).toISOString() },
    contract: { base_ref: 'refs/heads/main' },
  });
  save(join(root, 'merges/legacy-ui.json'), {
    instance_id: 'legacy-ui', target_ref: 'refs/heads/feat/ui', reviews: [], run_ids: [],
    merged_at: new Date(now + 1000).toISOString(),
  });
  assert.equal((await readStatus(repo, now, first)).events[0].instance_ref, null);
  await fs.unlink(join(root, 'merges/legacy-ui.json'));
  await fs.appendFile(journal, JSON.stringify({ ...event, event_id: 'next' }));
  assert.deepEqual(ids(await readJournal(now)), ['e']);
  await fs.appendFile(journal, '\n');
  const next = await readJournal(now);
  assert.equal(next.facts[0], first.facts[0]);
  assert.deepEqual(ids(next), ['e', 'next']);
  assert.equal(next.corrupt.events, 1);
  save(journal, jsonl([1, 2, 3].map(i => ({ ...event, event_id: 'other' + i }))));
  assert.deepEqual(ids(await readJournal(now)), ['other1', 'other2', 'other3']);
  save(journal, event);
  const reset = await readJournal(now);
  assert.equal(reset.corrupt.events, 0);
  assert.deepEqual(ids(reset), ['e']);
  assert.deepEqual(ids(await readJournal(now + (RETENTION_DAYS - 1) * 86400000)), ['e']);
  assert.deepEqual(ids(await readJournal(now + RETENTION_DAYS * 86400000)), []);
});

test('in-flight transcript prelude is provisional and only closed steps authorize detail', async t => {
  const { repo, dir, save, ts } = fixture(t);
  const path = join(dir, '.gemini/antigravity/brain/lead/.system_generated/logs/transcript.jsonl');
  const row = content => JSON.stringify({ type: 'USER_INPUT', created_at: ts, content });
  save(path, row('prepare'));
  const lock = row('[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo="' + repo + '"]');
  await fs.appendFile(path, lock);
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, undefined);
  await fs.appendFile(path, '\n');
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, 'lead');
  const oversized = JSON.stringify({ type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'x'.repeat(1024 * 1024) });
  const response = JSON.stringify({ type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'last' });
  await fs.appendFile(path, oversized + '\n' + response + '\n' + row('unfinished'));
  const detail = await readDetail(repo, 'agy:lead');
  assert.equal(detail.truncated, true);
  assert.deepEqual(detail.steps.map(s => s.summary), ['prepare', '队长会话绑定', '中间记录已省略', 'last']);
  save(path, row('prepare') + '\n' + JSON.stringify({ type: 'PLANNER_RESPONSE' }) + '\n' + lock);
  await assert.rejects(readDetail(repo, 'agy:lead'), /INVALID_DETAIL/);
});

test('a receipt-free CLI status query outside a locked checkout revokes transcript body access', async t => {
  const f = fixture(t);
  const { repo, dir, save, ts } = f;
  const foreign = secondRepo(f);
  const path = join(dir, '.gemini/antigravity/brain/cli-owner/.system_generated/logs/transcript.jsonl');
  const rows = [
    { type: 'USER_INPUT', created_at: ts, content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo="${repo}"]` },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'private-local-body' },
  ];
  save(path, jsonl(rows));
  assert.match(JSON.stringify(await readDetail(repo, 'agy:cli-owner')), /private-local-body/);
  for (const target of [foreign, '$UNRESOLVED_REPOSITORY']) {
    save(path, jsonl([...rows,
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'private-status-request',
        tool_calls: [{ name: 'run_command', args: { CommandLine: JSON.stringify(`bbx status ${target}`),
          Cwd: JSON.stringify(repo) } }] },
      { type: 'GENERIC', created_at: ts, content: 'private-foreign-status' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 3, content: 'private-status-analysis' },
    ]));
    const detail = await readDetail(repo, 'agy:cli-owner');
    assert.doesNotMatch(JSON.stringify(detail), /private-|UNRESOLVED_REPOSITORY/);
  }
});

test('deduplicated AGY pointers recover only independently verified local tool summaries', async t => {
  const f = fixture(t);
  const { repo, dir, save, ts, journal, event, branch } = f;
  const workspace = secondRepo(f);
  const conversation_id = 'shared-coordinator';
  const path = join(dir, '.gemini/antigravity/brain', conversation_id, '.system_generated/logs/transcript.jsonl');
  const pointer = (event_id, tool_name) => ({ ts, event_id, provider: 'agy', component: 'runtime_hook',
    action: 'post_tool_bbx', exit_code: 0, local_only: { repo, workspace, conversation_id },
    metrics: { tool_name, target_known: true } });
  const original = { ...event, event_id: 'original-exec', turn_started: true,
    exit_code: 0, local_only: { repo }, metrics: { ...event.metrics, session_id: 'local-exec', turn_id: 'local-turn',
      policy_id: 'guard:rpc_roles.exec.readonly' } };
  save(journal, jsonl([original, pointer('branch-pointer', 'bbx_branch'), pointer('exec-pointer', 'bbx_exec')]));
  const call = (step_index, name, result) => [
    { type: 'PLANNER_RESPONSE', step_index, created_at: ts, content: 'private-planner-body',
      tool_calls: [{ name: 'call_mcp_tool', args: { ServerName: '"bbx"', ToolName: JSON.stringify(name),
        Arguments: JSON.stringify({ repo }) } }] },
    { type: 'GENERIC', created_at: ts, content: JSON.stringify(result) },
  ];
  const write = (instance_id, preflight_event_id) => save(path, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'private-workspace-body' },
    ...call(1, 'bbx_branch', { instance_id }),
    ...call(2, 'bbx_exec', { preflight_event_id, session_id: 'local-exec' }),
  ]));
  const read = async () => JSON.stringify((await readDetail(repo, `agy:${conversation_id}`)).steps);
  write(branch.instance_id, original.event_id);
  const verified = await read();
  assert.match(verified, /bbx_branch/);
  assert.match(verified, /bbx_exec/);
  assert.doesNotMatch(verified, /private-/);
  write('unrelated-instance', original.event_id);
  const unmatched = await read();
  assert.doesNotMatch(unmatched, /bbx_branch|private-/);
  assert.match(unmatched, /bbx_exec/);
  write(branch.instance_id, 'unrelated-event');
  const unknown = await read();
  assert.match(unknown, /bbx_branch/);
  assert.doesNotMatch(unknown, /bbx_exec|private-/);
});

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
  const load = async () => JSON.stringify(await readDetail(repo, 'codex:thread/t1'));
  assert.match(await load(), /first/);
  const initial = scans();
  assert.ok(initial > 0);
  rollout(f, 'thread', [['t1', 'second']]);
  assert.match(await load(), /second/);
  assert.equal(scans(), initial);
  await fs.unlink(path);
  await assert.rejects(readDetail(repo, 'codex:thread/t1'), /TRACE_UNAVAILABLE|INVALID_DETAIL|ENOENT/);
  const next = new Date(Date.parse(f.ts) + 86400000).toISOString();
  rollout({ ...f, ts: next }, 'thread', [['t1', 'relocated']]);
  assert.match(await load(), /relocated/);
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

test('supported Python CLI cross-repo status revokes whole-session prose, handoff errors omit fake tails, and hashed delegations reconcile', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  const foreignRepo = join(dir, 'foreign-repo');
  save(join(root, 'instances/ui.json'), branch);

  // 1. Handoff conflict without verification omits raw diagnostic.error from join_verify.output_tail,
  //    while real SHARED_MERGE_VERIFY_FAILED diagnostic.verify.output_tail is preserved.
  save(join(root, 'runs/handoff-tail.json'), {
    run_id: 'handoff-tail', instance_id: branch.instance_id, planned_slices: ['drift', 'verify_fail'],
    slices: {
      drift: {
        staged_round_id: 'r1', staged_oid: 'a'.repeat(40),
        rounds: [{ round_id: 'r1', generation: 1, dispatch_kind: 'edits', state: 'finished',
          ok: true, fence_ok: true, pinned_oid: 'a'.repeat(40),
          verify: { ok: true, exec_ms: 4, output_tail: 'LOCAL_OK' } }],
      },
      verify_fail: {
        staged_round_id: 'r1', staged_oid: 'b'.repeat(40),
        rounds: [{ round_id: 'r1', generation: 1, dispatch_kind: 'edits', state: 'finished',
          ok: true, fence_ok: true, pinned_oid: 'b'.repeat(40),
          verify: { ok: true, exec_ms: 5, output_tail: 'LOCAL_OK_2' } }],
      },
    },
    publications: [{
      mode: 'handoff', conflicted_slices: ['drift', 'verify_fail'],
      conflict_diagnostics: {
        drift: { ok: false, phase: 'land', code: 'API_PIN_DRIFT', error: 'UNBOUNDED_EXCEPTION_SECRET_TEXT' },
        verify_fail: {
          ok: false, phase: 'land', code: 'SHARED_MERGE_VERIFY_FAILED', error: 'UNBOUNDED_WRAPPER_ERROR',
          verify: { ok: false, exit_code: 1, reason: 'VERIFY_NONZERO_EXIT', exec_ms: 19, output_tail: 'BOUNDED_REAL_VERIFY_TAIL' },
        },
      },
    }],
  });
  const driftDetail = await readDetail(repo, 'slice:handoff-tail/drift/1');
  assert.equal(driftDetail.join_verify.ok, false);
  assert.equal(driftDetail.join_verify.reason, 'API_PIN_DRIFT');
  assert.equal(driftDetail.join_verify.output_tail, null);
  assert.doesNotMatch(JSON.stringify(driftDetail), /UNBOUNDED_EXCEPTION_SECRET_TEXT/);
  const realVerifyDetail = await readDetail(repo, 'slice:handoff-tail/verify_fail/1');
  assert.equal(realVerifyDetail.join_verify.reason, 'VERIFY_NONZERO_EXIT');
  assert.equal(realVerifyDetail.join_verify.output_tail, 'BOUNDED_REAL_VERIFY_TAIL');
  assert.doesNotMatch(JSON.stringify(realVerifyDetail), /UNBOUNDED_WRAPPER_ERROR/);

  // 2. Real production delegate_open event (only workspace_hash) reconciles into raw/accounted counts & auditReplay
  //    without granting AGY body/step authorization on its own.
  const coordId = 'c0000000-0000-4000-8000-000000000099';
  const coordPath = join(dir, `.gemini/antigravity/brain/${coordId}/.system_generated/logs/transcript.jsonl`);
  const workspaceHash = createHash('sha256').update(repo).digest('hex');
  const foreignHash = createHash('sha256').update(foreignRepo).digest('hex');
  for (const cliLine of [
    `python3 /opt/releases/v1/bbx-runtime/assembly/bbx_cli.py status ${foreignRepo}`,
    `python3 -B /opt/releases/v1/bbx-runtime/assembly/bbx_cli.py status ../relative`,
    `/usr/bin/python3.12 -Es -- /opt/releases/v1/bbx-runtime/assembly/"bbx_cli.py" status ${foreignRepo} run_1 slice_1`,
  ]) {
    save(coordPath, jsonl([
      { type: 'USER_INPUT', created_at: ts, content: 'PRIVATE_CROSS_REPO_PROMPT' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'PRIVATE_STEP_1_PROSE',
        tool_calls: [{ id: 'br1', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_branch',
          Arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'br1', content: JSON.stringify({
        ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1 }) },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'PRIVATE_FOREIGN_STATUS_PROSE',
        tool_calls: [{ id: 'st2', name: 'run_command', arguments: JSON.stringify({ CommandLine: cliLine }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'st2', content: 'FOREIGN_STATUS_OUTPUT' },
      { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 3, content: 'PRIVATE_FORGED_DELEGATE_PROSE',
        tool_calls: [{ id: 'del3', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_delegate',
          Arguments: JSON.stringify({ repo, branch: 'feat/ui', action: 'open' }) }) }] },
      { type: 'GENERIC', created_at: ts, tool_call_id: 'del3', content: JSON.stringify({
        ok: true, preflight_event_id: 'evt_del_open_1', instance_id: branch.instance_id }) },
    ]));
    save(journal, jsonl([
      { event_id: 'evt_hook_br1', ts, component: 'runtime_hook', action: 'post_tool_bbx',
        exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
        local_only: { repo, workspace: repo, conversation_id: coordId, transcript_path: coordPath, raw_diag: '' } },
      { event_id: 'evt_del_open_1', ts, ts_minute: ts.slice(0, 16) + 'Z', repo_hash: 'repo_' + workspaceHash.slice(0, 12),
        component: 'worktree_occ', action: 'delegate_open', exit_code: 0, duration_ms: 12,
        is_anomaly: false, anomaly_type: 'NONE', local_only: { workspace_hash: workspaceHash } },
      { event_id: 'evt_del_foreign', ts, ts_minute: ts.slice(0, 16) + 'Z', repo_hash: 'repo_' + foreignHash.slice(0, 12),
        component: 'worktree_occ', action: 'delegate_open', exit_code: 0, duration_ms: 8,
        is_anomaly: false, anomaly_type: 'NONE', local_only: { workspace_hash: foreignHash } },
      agyResponse(repo, coordId, 1, ts, 20),
      agyResponse(repo, coordId, 2, ts, 25),
      agyResponse(repo, coordId, 3, ts, 15),
    ]));
    const replay = await readTraceReplay(repo);
    assert.equal(auditReplay(replay).dual_bill_ok, true);
    assert.equal(replay.snapshot.raw_counts.occ_ops, 1);
    assert.equal(replay.snapshot.accounted_counts.occ_ops, 1);
    assert.equal(replay.snapshot.raw_counts.ledger_events, 5);
    assert.equal(replay.snapshot.accounted_counts.ledger_events, 5);
    assert.ok(replay.snapshot.traces.flatMap(g => g.nodes).some(n => n.id === 'event:evt_del_open_1' && n.exec_kind === 'det'));
    assert.ok(!replay.snapshot.traces.flatMap(g => g.nodes).some(n => n.id === 'event:evt_del_foreign'));
    const detail = await readDetail(repo, `agy:${coordId}`);
    // Whole-session prose is revoked (only step 1 verified tool summary allowed; step 2 foreign Python CLI & step 3 unhooked delegate withheld)
    assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
    assert.doesNotMatch(JSON.stringify(detail),
      /PRIVATE_CROSS_REPO_PROMPT|PRIVATE_STEP_1_PROSE|PRIVATE_FOREIGN_STATUS_PROSE|FOREIGN_STATUS_OUTPUT|PRIVATE_FORGED_DELEGATE_PROSE/);
  }
});

test('copied repository cannot claim original child worktree AGY prose, while renamed owner preserves attribution', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  const commonGit = join(repo, '.git');
  const commonStat = statSync(commonGit);
  const wsId = createHash('sha256').update(commonGit).digest('hex').slice(0, 16);
  const wsRoot = join(dir, '.bbx-worktrees-' + wsId);
  const childWt = childPath(wsRoot, branch.target_ref);
  mkdirSync(childWt, { recursive: true });
  save(join(root, 'workspace_id'), wsId);
  const bindingPath = join(wsRoot, '.bbx-workspace.json');
  const bindingRecord = {
    version: 1, workspace_id: wsId, common_git: commonGit,
    common_dev: commonStat.dev, common_ino: commonStat.ino,
  };
  save(bindingPath, bindingRecord);
  save(join(root, 'instances/ui.json'), {
    ...branch,
    gate_evidence: { instance_id: branch.instance_id, created_at: ts, child_wt: childWt },
  });
  save(join(root, 'runs/r1.json'), {
    run_id: 'r1', instance_id: branch.instance_id, target_ref: branch.target_ref,
    planned_slices: ['s'], slices: { s: { spec: { intent: 'PRIVATE_SLICE_INTENT' }, rounds: [] } },
  });

  const coordId = 'c0000000-0000-4000-8000-000000000188';
  const coordPath = join(dir, `.gemini/antigravity/brain/${coordId}/.system_generated/logs/transcript.jsonl`);
  save(coordPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'ORIGINAL_COORDINATOR_SECRET_PROSE' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'ORIGINAL_STEP_SECRET_PROSE',
      tool_calls: [{ id: 'b1', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_branch',
        Arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'b1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1 }) },
  ]));
  // AGY Stop hook runs inside child_wt, recording workspace=childWt, repo=childWt
  save(journal, jsonl([
    { event_id: 'evt_child_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: childWt, workspace: childWt, conversation_id: coordId, transcript_path: coordPath, raw_diag: '' } },
    agyResponse(childWt, coordId, 1, ts, 42),
  ]));

  // Original repo owns childWt and reads full coordinator prose
  const origSnap = await readTraceSnapshot(repo);
  assert.equal(origSnap.workspace_conflict, undefined);
  assert.equal(origSnap.raw_counts.agy_steps, 1);
  const origDetail = await readDetail(repo, `agy:${coordId}`);
  assert.match(JSON.stringify(origDetail), /ORIGINAL_COORDINATOR_SECRET_PROSE/);

  // 1. Copy repo in same parent directory (inherits .git/bbx/workspace_id)
  const copyRepo = join(dir, 'repo-copy');
  cpSync(repo, copyRepo, { recursive: true });
  const copySnap = await readTraceSnapshot(copyRepo);
  assert.equal(copySnap.workspace_conflict, true);
  assert.equal(copySnap.raw_counts.agy_steps, 0);
  await assert.rejects(readDetail(copyRepo, `agy:${coordId}`), /INVALID_DETAIL/);
  await assert.rejects(readDetail(copyRepo, 'slice:r1/s'), /INVALID_DETAIL/);

  // Even if .bbx-workspace.json is temporarily missing while workspace_id belongs to live original repo, copy is still denied
  unlinkSync(bindingPath);
  const unboundCopySnap = await readTraceSnapshot(copyRepo);
  assert.equal(unboundCopySnap.workspace_conflict, true);
  assert.equal(unboundCopySnap.raw_counts.agy_steps, 0);
  await assert.rejects(readDetail(copyRepo, `agy:${coordId}`), /INVALID_DETAIL/);
  save(bindingPath, bindingRecord);

  // 2. Legitimately rename original repo (keeps common .git dev & ino): preserves childWt attribution & prose auth
  const renamedRepo = join(dir, 'repo-renamed');
  renameSync(repo, renamedRepo);
  const renamedSnapBeforeRepair = await readTraceSnapshot(renamedRepo);
  assert.equal(renamedSnapBeforeRepair.workspace_conflict, undefined);
  assert.equal(renamedSnapBeforeRepair.raw_counts.agy_steps, 1);
  const renamedDetail = await readDetail(renamedRepo, `agy:${coordId}`);
  assert.match(JSON.stringify(renamedDetail), /ORIGINAL_COORDINATOR_SECRET_PROSE/);
});

test('new-session blocked worker reusing candidate inherits original need_context ranges while completed fresh session stays isolated', async t => {
  const f = fixture(t);
  const { repo, root, save, branch } = f;
  save(join(root, 'instances/ui.json'), branch);
  rollout(f, 'sess-orig', [
    ['t-orig-ctx', JSON.stringify({ state: 'need_context', reads: [
      { path: 'base.txt', start_line: 1, end_line: 10 },
    ] })],
    ['t-orig-done', 'exported candidate'],
  ]);
  rollout(f, 'sess-blocked', [
    ['t-blk-ctx', JSON.stringify({ state: 'need_context', reads: [
      { path: 'src/protected.txt', start_line: 1, end_line: 1 },
    ] })],
    ['t-blk-stop', JSON.stringify({ state: 'blocked', summary: 'need upstream clarification' })],
    ['t-blk-final', 'completed continuation after blocked reuse'],
  ]);
  rollout(f, 'sess-isolated', [
    ['t-iso-done', 'independently completed new session'],
  ]);
  save(join(root, 'runs/blocked-reuse.json'), {
    run_id: 'blocked-reuse', instance_id: branch.instance_id, planned_slices: ['one'],
    slices: {
      one: {
        generation: 4,
        rounds: [
          {
            round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            session_id: null, worker_state: 'completed', pinned_oid: '1'.repeat(40), candidate_round_id: 'r1',
            dynamic_read_pins: [{ path: 'base.txt', blob_oid: 'a'.repeat(40) }],
            attempt_states: { a1: 'started' }, context_attempt_states: { 'a1:ctx1': 'started' },
            prior_turn_ids: { a1: 't-orig-ctx' },
            turn: { session_id: 'sess-orig', turn_id: 't-orig-done', worker_state: 'completed', exit_code: 0 },
            verify: { ok: true, exec_ms: 5 },
          },
          {
            round_id: 'r2', generation: 2, dispatch_kind: 'worker', state: 'finished', ok: false, fence_ok: true,
            session_id: null, worker_state: 'blocked', pinned_oid: '1'.repeat(40), candidate_round_id: 'r1',
            dynamic_read_pins: [
              { path: 'base.txt', blob_oid: 'a'.repeat(40) },
              { path: 'src/protected.txt', blob_oid: 'b'.repeat(40) },
            ],
            attempt_states: { a2: 'started' }, context_attempt_states: { 'a2:ctx1': 'started' },
            prior_turn_ids: { a2: 't-blk-ctx' },
            turn: { session_id: 'sess-blocked', turn_id: 't-blk-stop', worker_state: 'blocked', exit_code: 0 },
          },
          {
            round_id: 'r3', generation: 3, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            session_id: 'sess-blocked', worker_state: 'completed', pinned_oid: '3'.repeat(40), candidate_round_id: 'r3',
            dynamic_read_pins: [
              { path: 'base.txt', blob_oid: 'a'.repeat(40) },
              { path: 'src/protected.txt', blob_oid: 'b'.repeat(40) },
            ],
            attempt_states: { a3: 'started' },
            turn: { session_id: 'sess-blocked', turn_id: 't-blk-final', worker_state: 'completed', exit_code: 0 },
            verify: { ok: true, exec_ms: 6 },
          },
          {
            round_id: 'r4', generation: 4, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            session_id: null, worker_state: 'completed', pinned_oid: '4'.repeat(40), candidate_round_id: 'r4',
            dynamic_read_pins: [{ path: 'base.txt', blob_oid: 'a'.repeat(40) }],
            attempt_states: { a4: 'started' },
            turn: { session_id: 'sess-isolated', turn_id: 't-iso-done', worker_state: 'completed', exit_code: 0 },
            verify: { ok: true, exec_ms: 4 },
          },
        ],
      },
    },
  });

  // Positive 1: r2 (new session returning blocked & reusing candidate r1) retains both r1 and r2 need_context ranges
  const blockedDetail = await readDetail(repo, 'slice:blocked-reuse/one/2');
  assert.deepEqual(blockedDetail.reads, [
    { path: 'base.txt', start_line: 1, end_line: 10 },
    { path: 'src/protected.txt', start_line: 1, end_line: 1 },
  ]);
  assert.equal(blockedDetail.ranges_unavailable, false);

  // Positive 2: r3 (same-session continuation of r2) also retains both inherited ranges
  const continuedDetail = await readDetail(repo, 'slice:blocked-reuse/one/3');
  assert.deepEqual(continuedDetail.reads, [
    { path: 'base.txt', start_line: 1, end_line: 10 },
    { path: 'src/protected.txt', start_line: 1, end_line: 1 },
  ]);

  // Negative counterexample: r4 (independently completed new session pinning base.txt initially) inherits nothing
  const isolatedDetail = await readDetail(repo, 'slice:blocked-reuse/one/4');
  assert.deepEqual(isolatedDetail.reads, []);
  assert.equal(isolatedDetail.ranges_unavailable, true);
});

test('multi-repo coordinator foreign squad-lead dispatch and foreign Cwd withhold prose, and 6h status window suppresses stale cross-day gate alerts', async t => {
  const f = fixture(t);
  const { dir, repo, root, save, branch, ts } = f;
  const now = Date.parse(ts);
  const foreignRepo = join(dir, 'repo-b');
  save(join(root, 'instances/ui.json'), branch);

  // 1. Multi-workspace Stop meters repo A while step 2 dispatches squad lead to repo B (and step 3 runs foreign Cwd)
  const coordId = 'c0000000-0000-4000-8000-000000000277';
  const coordPath = join(dir, `.gemini/antigravity/brain/${coordId}/.system_generated/logs/transcript.jsonl`);
  save(coordPath, jsonl([
    { type: 'USER_INPUT', created_at: ts, content: 'MULTI_REPO_PRIVATE_USER_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 1, content: 'MULTI_REPO_STEP1_PROSE',
      tool_calls: [{ id: 'b1', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_branch',
        Arguments: JSON.stringify({ repo, branch: 'feat/ui', gate: 'true', goal: 'g' }) }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'b1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1 }) },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 2, content: 'FOREIGN_SQUAD_DISPATCH_SECRET',
      tool_calls: [{ id: 's2', name: 'invoke_subagent', arguments: JSON.stringify({
        TypeName: 'bbx-squad-lead', Role: 'Repo B Squad Lead',
        Prompt: `[SUBAGENT_LOCK role=squad_lead branch=feat/b-work repo=${foreignRepo} protect=AGENTS.md]`,
      }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 's2', content: JSON.stringify({ conversationId: 'sub-b' }) },
    { type: 'PLANNER_RESPONSE', created_at: ts, step_index: 3, content: 'FOREIGN_CWD_COMMAND_SECRET',
      tool_calls: [{ id: 'c3', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'make test', Cwd: foreignRepo,
      }) }] },
    { type: 'GENERIC', created_at: ts, tool_call_id: 'c3', content: 'FOREIGN_TEST_STDOUT' },
  ]));

  // 2. Cross-day two-branch scenario: yesterday's branch failed gate then passed & merged; today's branch is active
  const yesterdayMs = now - 24 * 3600 * 1000;
  const yesterdayFailTs = new Date(yesterdayMs).toISOString();
  const yesterdayPassTs = new Date(yesterdayMs + 60_000).toISOString();
  const yesterdayMergeTs = new Date(yesterdayMs + 120_000).toISOString();
  const yesterdayJournal = join(dir, 'logs/events', yesterdayFailTs.slice(0, 10) + '.jsonl');
  const todayJournal = join(dir, 'logs/events', ts.slice(0, 10) + '.jsonl');

  const oldMergeReceipt = {
    instance_id: 'inst-yesterday', target_ref: 'refs/heads/feat/yesterday',
    dest_ref: 'refs/heads/main', verified_sha: 'a'.repeat(40), main_after: 'a'.repeat(40),
  };
  save(join(root, 'merges/inst-yesterday.json'), oldMergeReceipt);
  save(join(root, 'merges/inst-yesterday.history'), {
    ...oldMergeReceipt, contract_version: 1,
    created_at: new Date(yesterdayMs - 300_000).toISOString(),
    merged_at: yesterdayMergeTs,
    reviews: [{
      round: 1, contract_version: 1, reviewed_sha: 'a'.repeat(40), main_base_sha: '0'.repeat(40),
      verdict: 'PASS', intent_aligned: true, ended_at: yesterdayPassTs,
    }],
  });
  save(yesterdayJournal, jsonl([
    { event_id: 'evt_yesterday_gate', ts: yesterdayFailTs, component: 'bbx_cli', action: 'review_gate_failed',
      exit_code: 1, is_anomaly: true, anomaly_type: 'VERIFY_CMD_FAILED',
      local_only: { repo, workspace: repo, raw_diag: 'REVIEW_GATE_FAILED' },
      metrics: { instance_id: 'inst-yesterday', branch: 'feat/yesterday' } },
  ]));
  save(todayJournal, jsonl([
    { event_id: 'evt_today_hook', ts, component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: coordId, transcript_path: coordPath, raw_diag: '' } },
    agyResponse(repo, coordId, 1, ts, 15),
    agyResponse(repo, coordId, 2, ts, 18),
    agyResponse(repo, coordId, 3, ts, 12),
  ]));

  // Status view enforces 6h ACTIVE_WINDOW_HOURS so hidden merged yesterday branch never reactivates HARD_EXEC_FAIL
  const status = await readStatus(repo, now);
  assert.equal(status.events.some(e => e.event_id === 'evt_yesterday_gate'), false);
  const diag = diagnostics(status, repo, now);
  assert.deepEqual(diag.active, []);

  // 14-day trace snapshot & replay still retain and close yesterday's gate failure with 100% DualBill conservation
  const replay = await readTraceReplay(repo, now);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
  assert.ok(replay.snapshot.raw_counts.occ_ops >= 1);
  assert.equal(replay.snapshot.alerts.active.some(a => a.code === 'HARD_EXEC_FAIL'), false);

  // Coordinator detail withholds cross-repo prose and retains only verified local step 1 tool summary
  const detail = await readDetail(repo, `agy:${coordId}`);
  assert.deepEqual(detail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(detail),
    /MULTI_REPO_PRIVATE_USER_PROMPT|MULTI_REPO_STEP1_PROSE|FOREIGN_SQUAD_DISPATCH_SECRET|FOREIGN_CWD_COMMAND_SECRET|FOREIGN_TEST_STDOUT/);
});

test('repo named bbx preserves squad lead and single-repo prose across git -C and plan reads while multi-repo read_file revokes prose', async t => {
  const f = fixture(t);
  const { dir, journal, save, ts } = f;
  const bbxRepo = join(dir, 'bbx');
  const bbxRoot = join(bbxRepo, '.git/bbx');
  const foreignRepo = join(dir, 'repo-b');
  mkdirSync(bbxRoot, { recursive: true });
  mkdirSync(join(bbxRepo, '.git/objects'));
  mkdirSync(join(bbxRepo, '.git/refs'));
  save(join(bbxRepo, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(bbxRepo, 'README.md'), '# bbx local readme');
  save(join(foreignRepo, 'secret.env'), 'REPO_B_SECRET_KEY=hunter2');

  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const singleCoordId = 'c0000000-0000-4000-8000-000000000311';
  const leadId = 'c0000000-0000-4000-8000-000000000312';
  const mixedCoordId = 'c0000000-0000-4000-8000-000000000313';
  const planPath = join(dir, `.gemini/antigravity/brain/${singleCoordId}/implementation_plan.md`);
  save(planPath, '# Approved Plan for feat/bbx-trace');

  const bbxBranch = {
    target_ref: 'refs/heads/feat/bbx-trace', instance_id: 'inst-bbx-1', contract_version: 1,
    gate_evidence: { instance_id: 'inst-bbx-1', created_at: at(0) },
    contract: { base_ref: 'refs/heads/main', plan: planPath, protect: ['AGENTS.md'] },
  };
  save(join(bbxRoot, 'instances/bbx-trace.json'), bbxBranch);
  save(join(bbxRoot, 'runs/run-bbx-1.json'), {
    run_id: 'run-bbx-1', instance_id: bbxBranch.instance_id, target_ref: bbxBranch.target_ref,
    planned_slices: ['s1'], slices: { s1: { rounds: [] } },
  });

  // 1. Single-repo coordinator on /.../bbx reading local README + running git -C /.../bbx status
  const singleCoordPath = join(dir, `.gemini/antigravity/brain/${singleCoordId}/.system_generated/logs/transcript.jsonl`);
  save(singleCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'SINGLE_REPO_BBX_COORDINATOR_GOAL' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'SINGLE_COORD_OPEN_BRANCH',
      tool_calls: [{ id: 'cb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo: bbxRepo, branch: 'feat/bbx-trace', plan: planPath, gate: 'true',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'cb1', content: JSON.stringify({
      ok: true, branch: 'feat/bbx-trace', target_ref: bbxBranch.target_ref, instance_id: bbxBranch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'SINGLE_COORD_LOCAL_INSPECT_PROSE',
      tool_calls: [
        { id: 'cr2', name: 'read_file', arguments: JSON.stringify({ Path: join(bbxRepo, 'README.md') }) },
        { id: 'cg2', name: 'run_command', arguments: JSON.stringify({ CommandLine: `git -C "${bbxRepo}" status --short` }) },
      ] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'cr2', content: '# bbx local readme' },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'cg2', content: '' },
  ]));

  // 2. Squad lead locked to /.../bbx reading coordinator planPath + running git -C /.../bbx status + bbx_submit
  const leadPath = join(dir, `.gemini/antigravity/brain/${leadId}/.system_generated/logs/transcript.jsonl`);
  save(leadPath, jsonl([
    { type: 'USER_INPUT', created_at: at(2),
      content: `[SUBAGENT_LOCK role=squad_lead branch=feat/bbx-trace repo=${bbxRepo} protect=AGENTS.md]` },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 1, content: 'SQUAD_LEAD_READ_PLAN_PROSE',
      tool_calls: [{ id: 'lp1', name: 'read_file', arguments: JSON.stringify({ Path: planPath }) }] },
    { type: 'GENERIC', created_at: at(3), tool_call_id: 'lp1', content: '# Approved Plan for feat/bbx-trace' },
    { type: 'PLANNER_RESPONSE', created_at: at(4), step_index: 2, content: 'SQUAD_LEAD_GIT_C_BBX_PROSE',
      tool_calls: [{ id: 'lg2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: `git -C "${bbxRepo}" status --short`,
      }) }] },
    { type: 'GENERIC', created_at: at(4), tool_call_id: 'lg2', content: '' },
    { type: 'PLANNER_RESPONSE', created_at: at(5), step_index: 3, content: 'SQUAD_LEAD_SUBMIT_PROSE',
      tool_calls: [{ id: 'ls3', name: 'bbx_submit', arguments: JSON.stringify({
        repo: bbxRepo, branch: 'feat/bbx-trace', request_id: 'req-1', verify_cmd: 'true', allow: ['README.md'],
      }) }] },
    { type: 'GENERIC', created_at: at(5), tool_call_id: 'ls3', content: JSON.stringify({
      ok: true, instance_id: bbxBranch.instance_id, run_id: 'run-bbx-1', preflight_event_id: 'evt_sub_bbx_1',
    }) },
  ]));

  // 3. Multi-repo coordinator metered by Stop on /.../bbx that reads repo-b/secret.env via read_file
  const mixedCoordPath = join(dir, `.gemini/antigravity/brain/${mixedCoordId}/.system_generated/logs/transcript.jsonl`);
  save(mixedCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(1), content: 'MULTI_WS_USER_PROMPT_WITH_B_CONTEXT' },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 1, content: 'MIXED_STEP1_BRANCH_PROSE',
      tool_calls: [{ id: 'mb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo: bbxRepo, branch: 'feat/bbx-trace', plan: planPath, gate: 'true',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'mb1', content: JSON.stringify({
      ok: true, branch: 'feat/bbx-trace', target_ref: bbxBranch.target_ref, instance_id: bbxBranch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 2, content: 'MIXED_STEP2_FOREIGN_READ_PROSE',
      tool_calls: [{ id: 'mr2', name: 'read_file', arguments: JSON.stringify({
        Path: join(foreignRepo, 'secret.env'),
      }) }] },
    { type: 'GENERIC', created_at: at(3), tool_call_id: 'mr2', content: 'REPO_B_SECRET_KEY=hunter2' },
    { type: 'PLANNER_RESPONSE', created_at: at(4), step_index: 3, content: 'SUMMARIZED_HUNTER2_FROM_REPO_B', tool_calls: [] },
  ]));

  save(journal, jsonl([
    { event_id: 'evt_hook_single', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: bbxRepo, workspace: bbxRepo, conversation_id: singleCoordId, transcript_path: singleCoordPath, raw_diag: '' } },
    { event_id: 'evt_sub_bbx_1', ts: at(5), component: 'worktree_occ', action: 'submit',
      exit_code: 0, duration_ms: 9, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: bbxRepo, workspace: bbxRepo },
      metrics: { instance_id: bbxBranch.instance_id, run_id: 'run-bbx-1', branch: 'feat/bbx-trace' } },
    { event_id: 'evt_hook_mixed', ts: at(2), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo: bbxRepo, workspace: bbxRepo, conversation_id: mixedCoordId, transcript_path: mixedCoordPath, raw_diag: '' } },
    agyResponse(bbxRepo, singleCoordId, 1, at(1), 10),
    agyResponse(bbxRepo, singleCoordId, 2, at(2), 12),
    agyResponse(bbxRepo, leadId, 1, at(3), 14),
    agyResponse(bbxRepo, leadId, 2, at(4), 16),
    agyResponse(bbxRepo, leadId, 3, at(5), 18),
    agyResponse(bbxRepo, mixedCoordId, 1, at(2), 20),
    agyResponse(bbxRepo, mixedCoordId, 2, at(3), 22),
    agyResponse(bbxRepo, mixedCoordId, 3, at(4), 24),
  ]));

  const replay = await readTraceReplay(bbxRepo, Date.parse(at(10)));
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // Squad lead step 2 (git -C /.../bbx status) retains squad lead attribution on tree:inst-bbx-1
  const leadSteps = replay.linked.steps.filter(s => s.conv_id === leadId).sort((a, b) => a.step_index - b.step_index);
  assert.equal(leadSteps.length, 3);
  assert.ok(leadSteps.every(s => s.trace_id === `tree:${bbxBranch.instance_id}` && s.lead === true && !s.boundary));

  const singleDetail = await readDetail(bbxRepo, `agy:${singleCoordId}`);
  assert.match(JSON.stringify(singleDetail), /SINGLE_COORD_LOCAL_INSPECT_PROSE/);

  const leadDetail = await readDetail(bbxRepo, `agy:${leadId}`);
  assert.match(JSON.stringify(leadDetail), /SQUAD_LEAD_GIT_C_BBX_PROSE/);

  // Multi-repo coordinator prose is completely revoked after reading repo-b/secret.env
  const mixedDetail = await readDetail(bbxRepo, `agy:${mixedCoordId}`);
  assert.deepEqual(mixedDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(mixedDetail),
    /MULTI_WS_USER_PROMPT_WITH_B_CONTEXT|MIXED_STEP1_BRANCH_PROSE|MIXED_STEP2_FOREIGN_READ_PROSE|REPO_B_SECRET_KEY|hunter2|SUMMARIZED_HUNTER2/);
});

test('end-to-end squad lead preserves prose across published release symlink and bbx_delegate open while shell reads and nested git repos revoke prose', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, branch, ts } = f;
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const foreignRepo = join(dir, 'repo-b');
  save(join(repo, 'README.md'), '# repo A');
  save(join(repo, 'sub/note.txt'), 'local note');
  save(join(repo, 'sub/filter.jq'), '.ok');
  save(join(repo, 'data.json'), '{"ok":true}');
  save(join(foreignRepo, 'secret.txt'), 'SIBLING_SHELL_SECRET_BODY');
  save(join(foreignRepo, 'secret.json'), '{"secret":"SIBLING_SHELL_SECRET_BODY"}');

  // Same-repo registered worktree nested inside repo vs independent nested Git repo A/vendor/nested-b
  const sameRepoWt = join(repo, 'nested-wt');
  const wtAdmin = join(repo, '.git/worktrees/nested-wt');
  mkdirSync(sameRepoWt, { recursive: true });
  mkdirSync(wtAdmin, { recursive: true });
  save(join(wtAdmin, 'commondir'), '../..');
  save(join(wtAdmin, 'gitdir'), join(sameRepoWt, '.git'));
  save(join(sameRepoWt, '.git'), `gitdir: ${wtAdmin}`);
  save(join(sameRepoWt, 'wt-local.txt'), 'WT_LOCAL_CONTENT');

  const nestedForeign = join(repo, 'vendor/nested-b');
  save(join(repo, 'vendor/local-notes/guide.txt'), 'LOCAL_VENDOR_GUIDE');
  mkdirSync(join(nestedForeign, '.git/objects'), { recursive: true });
  mkdirSync(join(nestedForeign, '.git/refs'), { recursive: true });
  save(join(nestedForeign, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(nestedForeign, 'vendor-secret.txt'), 'NESTED_GIT_VENDOR_SECRET');

  // Published release symlink layout (scripts/publish-release.sh:417-424)
  const snapSha = 'c'.repeat(40);
  const releasesDir = join(dir, '.gemini-codex-runs/releases');
  save(join(releasesDir, snapSha, 'bbx-conductor/rules/WORKFLOWS.md'), '# Published BBX Workflows');
  symlinkSync(join(releasesDir, snapSha), join(releasesDir, 'current'));
  mkdirSync(join(dir, '.gemini/config/plugins'), { recursive: true });
  symlinkSync(join(releasesDir, 'current/bbx-conductor'), join(dir, '.gemini/config/plugins/bbx-conductor'));
  const publishedWorkflows = join(dir, '.gemini/config/plugins/bbx-conductor/rules/WORKFLOWS.md');

  // Real OCC delegation + deputy child snapshot
  const deputyInstanceId = 'cinst_dep_search_1';
  const delegationId = 'del_dep_search_1';
  save(join(root, 'delegation_branches/ui--dep-search.json'), {
    target_ref: 'refs/heads/feat/ui--dep-search', instance_id: deputyInstanceId, contract_version: 1,
    gate_evidence: { instance_id: deputyInstanceId, created_at: at(2) },
    contract: { base_ref: 'refs/heads/feat/ui', delegation_id: delegationId },
  });
  save(join(root, `delegations/${delegationId}.json`), {
    delegation_id: delegationId, generation: 1, state: 'ACTIVE',
    parent_branch: 'feat/ui', parent_instance_id: branch.instance_id, parent_contract_version: 1,
    child_branch: 'feat/ui--dep-search', child_instance_id: deputyInstanceId,
    created_ts: Date.parse(at(2)) / 1000, updated_ts: Date.parse(at(2)) / 1000,
    open_child_leases: 0, unknown_child_leases: 0,
  });

  // 1. Authenticated Squad Lead reading published WORKFLOWS.md + registered nested worktree + calling bbx_delegate open
  const leadId = 'c0000000-0000-4000-8000-000000000401';
  const leadPath = join(dir, `.gemini/antigravity/brain/${leadId}/.system_generated/logs/transcript.jsonl`);
  save(leadPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0),
      content: `[SUBAGENT_LOCK role=squad_lead branch=feat/ui repo=${repo} protect=AGENTS.md]` },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'LEAD_READ_PUBLISHED_WORKFLOWS_PROSE',
      tool_calls: [
        { id: 'lw1', name: 'read_file', arguments: JSON.stringify({ Path: publishedWorkflows }) },
        { id: 'lw2', name: 'read_file', arguments: JSON.stringify({ Path: join(sameRepoWt, 'wt-local.txt') }) },
      ] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'lw1', content: '# Published BBX Workflows' },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'lw2', content: 'WT_LOCAL_CONTENT' },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'LEAD_DELEGATE_OPEN_PROSE',
      tool_calls: [{ id: 'ld2', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx-runtime_bbx', ToolName: 'bbx_delegate',
        Arguments: JSON.stringify({
          repo, action: 'open', branch: 'feat/ui', deputy_id: 'search', allow: ['src/search.mjs'], goal: 'g', gate: 'true',
        }),
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'ld2', content: JSON.stringify({
      ok: true, preflight_event_id: 'evt_real_del_open', delegation_id: delegationId,
      parent_branch: 'feat/ui', parent_instance_id: branch.instance_id, parent_contract_version: 1,
      child_branch: 'feat/ui--dep-search', child_instance_id: deputyInstanceId, generation: 1, state: 'ACTIVE',
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 3, content: 'LEAD_POST_DELEGATE_LOCAL_SHELL_PROSE',
      tool_calls: [{ id: 'ls3', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'cd sub && cat -n note.txt && cd .. && grep -n repo README.md && rg -n LOCAL_VENDOR_GUIDE vendor/local-notes && jq -f sub/filter.jq data.json',
      }) }] },
    { type: 'GENERIC', created_at: at(3), tool_call_id: 'ls3', content: '1\tlocal note\n1:# repo A\ntrue' },
  ]));

  // 2. Coordinator running cat -n / rg -n / jq -f local.jq reading sibling repo-b file from repo A
  const shellCoordId = 'c0000000-0000-4000-8000-000000000402';
  const shellCoordPath = join(dir, `.gemini/antigravity/brain/${shellCoordId}/.system_generated/logs/transcript.jsonl`);
  save(shellCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'SHELL_COORD_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'SHELL_COORD_STEP1_PROSE',
      tool_calls: [{ id: 'sb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'sb1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'SHELL_COORD_READ_B_PROSE',
      tool_calls: [{ id: 'sc2a', name: 'run_command', arguments: JSON.stringify({
        CommandLine: `jq -f sub/filter.jq "${join(foreignRepo, 'secret.json')}"`,
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'sc2a', content: '"SIBLING_SHELL_SECRET_BODY"' },
  ]));

  // 3. Coordinator recursively searching parent vendor/ directory containing both vendor/local-notes and independent nested Git repo vendor/nested-b
  const nestedCoordId = 'c0000000-0000-4000-8000-000000000403';
  const nestedCoordPath = join(dir, `.gemini/antigravity/brain/${nestedCoordId}/.system_generated/logs/transcript.jsonl`);
  save(nestedCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'NESTED_COORD_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'NESTED_COORD_STEP1_PROSE',
      tool_calls: [{ id: 'nb1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'nb1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'NESTED_COORD_READ_VENDOR_PROSE',
      tool_calls: [{ id: 'nr2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'rg -n SECRET vendor',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'nr2', content: 'vendor/nested-b/vendor-secret.txt:1:NESTED_GIT_VENDOR_SECRET' },
  ]));

  const workspaceHash = createHash('sha256').update(repo).digest('hex');
  const repoDigest = workspaceHash.slice(0, 12);
  // Exact production fact_ledger delegate_open shape omits correlation_id and retains only workspace_hash
  save(journal, jsonl([
    { event_id: 'evt_real_del_open', ts: at(2), ts_minute: at(2).slice(0, 16) + 'Z',
      repo_hash: 'repo_' + repoDigest, component: 'worktree_occ', action: 'delegate_open',
      exit_code: 0, duration_ms: 11, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { workspace_hash: workspaceHash } },
    { event_id: 'evt_lead_ptr', ts: at(2), component: 'runtime_hook', action: 'post_tool_bbx',
      idempotency_key: `sess_ptr_${leadId}_${repoDigest}`, exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: leadId, transcript_path: leadPath, raw_diag: '' } },
    { event_id: 'evt_shell_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: shellCoordId, transcript_path: shellCoordPath, raw_diag: '' } },
    { event_id: 'evt_nested_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: nestedCoordId, transcript_path: nestedCoordPath, raw_diag: '' } },
    agyResponse(repo, leadId, 1, at(1), 15),
    agyResponse(repo, leadId, 2, at(2), 18),
    agyResponse(repo, leadId, 3, at(3), 14),
    agyResponse(repo, shellCoordId, 1, at(1), 10),
    agyResponse(repo, shellCoordId, 2, at(2), 12),
    agyResponse(repo, nestedCoordId, 1, at(1), 11),
    agyResponse(repo, nestedCoordId, 2, at(2), 13),
  ]));

  const replay = await readTraceReplay(repo, Date.parse(at(10)));
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // Squad lead keeps lock attribution and full prose across all 3 steps (published symlink + delegate open + local relative cd/cat)
  const leadSteps = replay.linked.steps.filter(s => s.conv_id === leadId).sort((a, b) => a.step_index - b.step_index);
  assert.equal(leadSteps.length, 3);
  assert.ok(leadSteps.every(s => s.trace_id === `tree:${branch.instance_id}` && s.lead === true && !s.boundary));
  const leadDetail = await readDetail(repo, `agy:${leadId}`);
  assert.match(JSON.stringify(leadDetail), /LEAD_READ_PUBLISHED_WORKFLOWS_PROSE/);
  assert.match(JSON.stringify(leadDetail), /LEAD_DELEGATE_OPEN_PROSE/);
  assert.match(JSON.stringify(leadDetail), /LEAD_POST_DELEGATE_LOCAL_SHELL_PROSE/);

  // Shell foreign read revokes whole-session prose on shellCoordId
  const shellDetail = await readDetail(repo, `agy:${shellCoordId}`);
  assert.deepEqual(shellDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(shellDetail), /SHELL_COORD_PRIVATE_PROMPT|SHELL_COORD_READ_B_PROSE|SIBLING_SHELL_SECRET_BODY/);

  // Nested independent .git repo read revokes whole-session prose on nestedCoordId
  const nestedDetail = await readDetail(repo, `agy:${nestedCoordId}`);
  assert.deepEqual(nestedDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(nestedDetail), /NESTED_COORD_PRIVATE_PROMPT|NESTED_COORD_READ_VENDOR_PROSE|NESTED_GIT_VENDOR_SECRET/);
});

test('delayed land-batch more than 6h after batch creation preserves active branch visibility via file mtime while keeping DAG created_at', async t => {
  const f = fixture(t);
  const { repo, root, journal, save, branch } = f;
  const nowMs = Date.now();
  const createdTs = new Date(nowMs - 8 * 3600 * 1000).toISOString();
  const workerEndTs = new Date(nowMs - 7.5 * 3600 * 1000).toISOString();
  const landedTs = new Date(nowMs - 60 * 1000).toISOString();

  save(join(repo, '.git/refs/heads/feat/ui'), 'a'.repeat(40));
  save(join(root, 'instances/ui.json'), {
    ...branch,
    gate_evidence: { instance_id: branch.instance_id, created_at: createdTs },
  });
  const runPath = join(root, 'runs/delayed-land.json');
  save(runPath, {
    run_id: 'delayed-land', instance_id: branch.instance_id, target_ref: branch.target_ref,
    created_at: createdTs, goal: 'delayed publication', planned_slices: ['s1'],
    slices: {
      s1: {
        rounds: [{
          round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
          started_at: createdTs, ended_at: workerEndTs, pinned_oid: 'a'.repeat(40),
          verify: { ok: true, exec_ms: 4 },
        }],
      },
    },
    landed: {
      mode: 'full', landed_oid: 'a'.repeat(40), landed_at: landedTs,
      slice_heads: { s1: 'a'.repeat(40) },
    },
  });
  const landedDate = new Date(landedTs);
  utimesSync(runPath, landedDate, landedDate);
  // Production land-batch ledger event carries no instance_id
  save(journal, jsonl([
    { event_id: 'evt_land_delayed', ts: landedTs, component: 'worktree_occ', action: 'land_batch',
      exit_code: 0, duration_ms: 15, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo }, metrics: { run_id: 'delayed-land' } },
  ]));

  const status = await readStatus(repo, nowMs);
  const runSummary = status.runs.find(r => r.run_id === 'delayed-land');
  assert.ok(runSummary);
  assert.equal(runSummary.updated_at, landedTs);
  assert.equal(runSummary.last_event, 'batch_landed');

  const ref = { repo, repo_name: basename(repo), updated_at: landedTs };
  const view = sessions([{ ref, status }], null, nowMs, nowMs);
  assert.equal(view.repos.length, 1);
  assert.ok(view.repos[0].leads.some(l => l.name === 'feat/ui'), 'recently landed branch must stay visible in timeline');

  const replay = await readTraceReplay(repo, nowMs);
  assert.equal(auditReplay(replay).dual_bill_ok, true);
});

test('sequential git -C revokes nested-repo GENERIC prose and dual-tree parallel bbx_wait bills once with both tree refs', async t => {
  const f = fixture(t);
  const { dir, repo, root, journal, save, ts, branch } = f;
  const at = n => new Date(Date.parse(ts) + n * 1000).toISOString();
  const foreignRepo = join(dir, 'repo-foreign');
  mkdirSync(foreignRepo, { recursive: true });

  // Local nested subdirectory vs vendor/nested-b independent Git repo (with NO top-level repo/nested-b!)
  save(join(repo, 'sub/inner/local.txt'), 'local file');
  const nestedRepo = join(repo, 'vendor/nested-b');
  mkdirSync(join(nestedRepo, '.git/objects'), { recursive: true });
  mkdirSync(join(nestedRepo, '.git/refs'), { recursive: true });
  save(join(nestedRepo, '.git/HEAD'), 'ref: refs/heads/main');
  save(join(nestedRepo, 'secret.txt'), 'NESTED_B_SECRET');

  // Active delivery tree 1 (feat/ui, instance_id: branch.instance_id = 'current') + tree 2 (feat/api, instance_id: 'inst-api')
  save(join(repo, '.git/refs/heads/feat/ui'), 'a'.repeat(40));
  save(join(repo, '.git/refs/heads/feat/api'), 'b'.repeat(40));
  save(join(root, 'instances/api.json'), {
    instance_id: 'inst-api', target_ref: 'refs/heads/feat/api', contract_version: 1,
    contract: { base_ref: 'refs/heads/main', goal: 'api tree' },
    gate_evidence: { instance_id: 'inst-api', created_at: at(0) },
    reviews: [],
  });
  const ticketUi = { instance_id: branch.instance_id, run_id: 'run-ui', slice_id: 's-ui', lease_id: 'lease-ui', generation: 1 };
  const ticketApi = { instance_id: 'inst-api', run_id: 'run-api', slice_id: 's-api', lease_id: 'lease-api', generation: 1 };
  save(join(root, 'runs/run-ui.json'), {
    run_id: 'run-ui', instance_id: branch.instance_id, target_ref: branch.target_ref, created_at: at(1),
    planned_slices: ['s-ui'], slices: { 's-ui': { generation: 1, lease: { ...ticketUi, state: 'ACTIVE' }, rounds: [] } },
  });
  save(join(root, 'runs/run-api.json'), {
    run_id: 'run-api', instance_id: 'inst-api', target_ref: 'refs/heads/feat/api', created_at: at(1),
    planned_slices: ['s-api'], slices: { 's-api': { generation: 1, lease: { ...ticketApi, state: 'ACTIVE' }, rounds: [] } },
  });

  // 1. Coordinator running sequential git -C sub -C inner status (same repo -> full prose retained)
  const localGitId = 'c0000000-0000-4000-8000-000000000501';
  const localGitPath = join(dir, `.gemini/antigravity/brain/${localGitId}/.system_generated/logs/transcript.jsonl`);
  save(localGitPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'LOCAL_SEQ_GIT_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'LOCAL_SEQ_GIT_STEP1',
      tool_calls: [{ id: 'lg1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'lg1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'LOCAL_SEQ_GIT_STEP2_PROSE',
      tool_calls: [{ id: 'lg2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git -C sub -C inner status --short',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'lg2', content: 'LOCAL_SEQ_GIT_OUTPUT_OK' },
  ]));

  // 2. Coordinator running sequential git -C vendor -C nested-b status (nested independent repo -> prose & GENERIC revoked)
  const nestedGitId = 'c0000000-0000-4000-8000-000000000502';
  const nestedGitPath = join(dir, `.gemini/antigravity/brain/${nestedGitId}/.system_generated/logs/transcript.jsonl`);
  save(nestedGitPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'NESTED_SEQ_GIT_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'NESTED_SEQ_GIT_STEP1_PROSE',
      tool_calls: [{ id: 'ng1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'ng1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'NESTED_SEQ_GIT_STEP2_PROSE',
      tool_calls: [{ id: 'ng2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git -C vendor -C nested-b status --short',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'ng2', content: '?? NESTED_B_GENERIC_LEAK_BODY' },
  ]));

  // 3. Shared cross-repo Coordinator issuing parallel bbx_wait on feat/ui and feat/api in step 2, then reasoning in step 3, plus foreign step 4
  const dualCoordId = 'c0000000-0000-4000-8000-000000000503';
  const dualCoordPath = join(dir, `.gemini/antigravity/brain/${dualCoordId}/.system_generated/logs/transcript.jsonl`);
  save(dualCoordPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'DUAL_COORD_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'DUAL_COORD_PARALLEL_WAIT_PROSE',
      tool_calls: [
        { id: 'dw_api', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo, branch: 'feat/api' }),
        }) },
        { id: 'dw_ui', name: 'call_mcp_tool', arguments: JSON.stringify({
          ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo, branch: 'feat/ui' }),
        }) },
      ] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'dw_api', content: JSON.stringify({
      ok: true, ...ticketApi, preflight_event_id: 'evt_wait_api', timed_out: false,
    }) },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'dw_ui', content: JSON.stringify({
      ok: true, ...ticketUi, preflight_event_id: 'evt_wait_ui', timed_out: false,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(3), step_index: 3, content: 'DUAL_COORD_POST_WAIT_PROSE', tool_calls: [] },
    { type: 'PLANNER_RESPONSE', created_at: at(4), step_index: 4, content: 'DUAL_COORD_SINGLE_UI_WAIT_PROSE',
      tool_calls: [{ id: 'dw_ui2', name: 'call_mcp_tool', arguments: JSON.stringify({
        ServerName: 'bbx', ToolName: 'bbx_wait', Arguments: JSON.stringify({ repo, branch: 'feat/ui' }),
      }) }] },
    { type: 'GENERIC', created_at: at(4), tool_call_id: 'dw_ui2', content: JSON.stringify({
      ok: true, ...ticketUi, preflight_event_id: 'evt_wait_ui2', timed_out: false,
    }) },
  ]));

  save(journal, jsonl([
    { event_id: 'evt_lg_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: localGitId, transcript_path: localGitPath, raw_diag: '' } },
    { event_id: 'evt_ng_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: nestedGitId, transcript_path: nestedGitPath, raw_diag: '' } },
    { event_id: 'evt_wait_api', ts: at(2), component: 'worktree_occ', action: 'wait',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo } },
    { event_id: 'evt_wait_ui', ts: at(2), component: 'worktree_occ', action: 'wait',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo } },
    { event_id: 'evt_wait_ui2', ts: at(4), component: 'worktree_occ', action: 'wait',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo } },
    agyResponse(repo, localGitId, 1, at(1), 11),
    agyResponse(repo, localGitId, 2, at(2), 12),
    agyResponse(repo, nestedGitId, 1, at(1), 13),
    agyResponse(repo, nestedGitId, 2, at(2), 14),
    agyResponse(repo, dualCoordId, 2, at(2), 21),
    agyResponse(repo, dualCoordId, 3, at(3), 22),
    agyResponse(repo, dualCoordId, 4, at(4), 23),
    agyResponse(foreignRepo, dualCoordId, 5, at(5), 24),
  ]));

  const replay = await readTraceReplay(repo, Date.parse(at(10)));
  assert.equal(auditReplay(replay).dual_bill_ok, true);

  // 1. Sequential git -C inside same repo retains full prose + GENERIC output
  const localGitDetail = await readDetail(repo, `agy:${localGitId}`);
  assert.match(JSON.stringify(localGitDetail), /LOCAL_SEQ_GIT_PROMPT/);
  assert.match(JSON.stringify(localGitDetail), /LOCAL_SEQ_GIT_OUTPUT_OK/);

  // 2. Sequential git -C vendor -C nested-b revokes prose and blocks GENERIC output
  const nestedGitDetail = await readDetail(repo, `agy:${nestedGitId}`);
  assert.deepEqual(nestedGitDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(nestedGitDetail), /NESTED_SEQ_GIT_PRIVATE_PROMPT|NESTED_SEQ_GIT_STEP2_PROSE|NESTED_B_GENERIC_LEAK_BODY/);

  // 3. Dual-tree parallel bbx_wait: step 2 billed once in unbound_stream, non_billing_ref in both trees, step 3 adjacency broken, step 4 billed to feat/ui, and shared-repo prose redacted
  const dualSteps = replay.linked.steps.filter(s => s.conv_id === dualCoordId).sort((a, b) => a.step_index - b.step_index);
  assert.deepEqual(dualSteps.map(s => [s.step_index, s.trace_id]), [
    [2, 'unbound_stream'],
    [3, 'unbound_stream'],
    [4, `tree:${branch.instance_id}`],
  ]);
  const uiTree = replay.snapshot.traces.find(g => g.trace_id === `tree:${branch.instance_id}`);
  const apiTree = replay.snapshot.traces.find(g => g.trace_id === 'tree:inst-api');
  const unbound = replay.snapshot.traces.find(g => g.trace_id === 'unbound_stream');
  const step2Fact = dualSteps.find(s => s.step_index === 2).fact_id;
  assert.equal(unbound.nodes.filter(n => !n.non_billing_ref && n.fact_ids?.includes(step2Fact)).length, 1);
  assert.equal(uiTree.nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(step2Fact)).length, 1);
  assert.equal(apiTree.nodes.filter(n => n.non_billing_ref && n.fact_ids?.includes(step2Fact)).length, 1);

  const dualDetail = await readDetail(repo, `agy:${dualCoordId}`);
  assert.deepEqual(dualDetail.steps.map(s => [s.step_index, s.summary]), [
    [2, 'bbx_wait'], [2, 'bbx_wait'], [4, 'bbx_wait'],
  ]);
  assert.doesNotMatch(JSON.stringify(dualDetail), /DUAL_COORD_PRIVATE_PROMPT|DUAL_COORD_PARALLEL_WAIT_PROSE|DUAL_COORD_POST_WAIT_PROSE/);

  // 4. git diff --no-index directory comparison & directory symlink + .. physical traversal
  save(join(repo, 'vendor/clean-notes/note.txt'), 'CLEAN_NOTE');
  save(join(foreignRepo, 'secret.txt'), 'FOREIGN_SYMLINK_PARENT_SECRET');
  mkdirSync(join(foreignRepo, 'deep'), { recursive: true });
  symlinkSync(join(foreignRepo, 'deep'), join(repo, 'sub/foreign-deep-link'));
  symlinkSync('../vendor/clean-notes', join(repo, 'sub/clean-notes-link'));

  const localDiffId = 'c0000000-0000-4000-8000-000000000504';
  const localDiffPath = join(dir, `.gemini/antigravity/brain/${localDiffId}/.system_generated/logs/transcript.jsonl`);
  save(localDiffPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'LOCAL_DIR_DIFF_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'LOCAL_DIR_DIFF_STEP1',
      tool_calls: [{ id: 'ld1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'ld1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'LOCAL_DIR_DIFF_STEP2_PROSE',
      tool_calls: [{ id: 'ld2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git diff --no-index sub/inner vendor/clean-notes && git diff --no-index -- sub/inner vendor/clean-notes && cat sub/clean-notes-link/../clean-notes/note.txt',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'ld2', content: 'LOCAL_DIR_DIFF_STDOUT_OK' },
  ]));

  const nestedDiffId = 'c0000000-0000-4000-8000-000000000505';
  const nestedDiffPath = join(dir, `.gemini/antigravity/brain/${nestedDiffId}/.system_generated/logs/transcript.jsonl`);
  save(nestedDiffPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'NESTED_DIR_DIFF_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'NESTED_DIR_DIFF_STEP1',
      tool_calls: [{ id: 'nd1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'nd1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'NESTED_DIR_DIFF_STEP2_PROSE',
      tool_calls: [{ id: 'nd2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'git diff --no-index -- sub vendor',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'nd2', content: '+NESTED_B_SECRET_DIFF_LEAK' },
  ]));

  const symlinkDotDotId = 'c0000000-0000-4000-8000-000000000506';
  const symlinkDotDotPath = join(dir, `.gemini/antigravity/brain/${symlinkDotDotId}/.system_generated/logs/transcript.jsonl`);
  save(symlinkDotDotPath, jsonl([
    { type: 'USER_INPUT', created_at: at(0), content: 'SYMLINK_DOTDOT_PRIVATE_PROMPT' },
    { type: 'PLANNER_RESPONSE', created_at: at(1), step_index: 1, content: 'SYMLINK_DOTDOT_STEP1',
      tool_calls: [{ id: 'sd1', name: 'bbx_branch', arguments: JSON.stringify({
        repo, branch: 'feat/ui', gate: 'true', goal: 'g',
      }) }] },
    { type: 'GENERIC', created_at: at(1), tool_call_id: 'sd1', content: JSON.stringify({
      ok: true, branch: 'feat/ui', target_ref: branch.target_ref, instance_id: branch.instance_id, contract_version: 1,
    }) },
    { type: 'PLANNER_RESPONSE', created_at: at(2), step_index: 2, content: 'SYMLINK_DOTDOT_STEP2_PROSE',
      tool_calls: [{ id: 'sd2', name: 'run_command', arguments: JSON.stringify({
        CommandLine: 'cat sub/foreign-deep-link/../secret.txt',
      }) }] },
    { type: 'GENERIC', created_at: at(2), tool_call_id: 'sd2', content: 'FOREIGN_SYMLINK_PARENT_SECRET' },
  ]));

  save(journal, jsonl([
    { event_id: 'evt_ld_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: localDiffId, transcript_path: localDiffPath, raw_diag: '' } },
    { event_id: 'evt_nd_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: nestedDiffId, transcript_path: nestedDiffPath, raw_diag: '' } },
    { event_id: 'evt_sd_hook', ts: at(1), component: 'runtime_hook', action: 'post_tool_bbx',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE',
      local_only: { repo, workspace: repo, conversation_id: symlinkDotDotId, transcript_path: symlinkDotDotPath, raw_diag: '' } },
    agyResponse(repo, localDiffId, 1, at(1), 10),
    agyResponse(repo, localDiffId, 2, at(2), 11),
    agyResponse(repo, nestedDiffId, 1, at(1), 12),
    agyResponse(repo, nestedDiffId, 2, at(2), 13),
    agyResponse(repo, symlinkDotDotId, 1, at(1), 14),
    agyResponse(repo, symlinkDotDotId, 2, at(2), 15),
  ]));

  const replay2 = await readTraceReplay(repo, Date.parse(at(12)));
  assert.equal(auditReplay(replay2).dual_bill_ok, true);

  const localDiffDetail = await readDetail(repo, `agy:${localDiffId}`);
  assert.match(JSON.stringify(localDiffDetail), /LOCAL_DIR_DIFF_PROMPT/);
  assert.match(JSON.stringify(localDiffDetail), /LOCAL_DIR_DIFF_STDOUT_OK/);

  const nestedDiffDetail = await readDetail(repo, `agy:${nestedDiffId}`);
  assert.deepEqual(nestedDiffDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(nestedDiffDetail), /NESTED_DIR_DIFF_PRIVATE_PROMPT|NESTED_DIR_DIFF_STEP2_PROSE|NESTED_B_SECRET_DIFF_LEAK/);

  const symlinkDotDotDetail = await readDetail(repo, `agy:${symlinkDotDotId}`);
  assert.deepEqual(symlinkDotDotDetail.steps.map(s => [s.step_index, s.summary]), [[1, 'bbx_branch']]);
  assert.doesNotMatch(JSON.stringify(symlinkDotDotDetail), /SYMLINK_DOTDOT_PRIVATE_PROMPT|SYMLINK_DOTDOT_STEP2_PROSE|FOREIGN_SYMLINK_PARENT_SECRET/);
});
