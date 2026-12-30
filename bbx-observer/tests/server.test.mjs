import assert from 'node:assert/strict';
import { chmodSync, mkdirSync, utimesSync } from 'node:fs';
import fs from 'node:fs/promises';
import { EventEmitter, once } from 'node:events';
import { get, Server } from 'node:http';
import { syncBuiltinESMExports } from 'node:module';
import net from 'node:net';
import { join } from 'node:path';
import { Duplex } from 'node:stream';
import test from 'node:test';
import { POOL_INTERVAL_MS, REPO_INTERVAL_MS, VERIFY_TAIL_MAX_BYTES } from '../config.mjs';
import { auditReplay, verify } from '../cli.mjs';
import { QueryError } from '../projection.mjs';
import { readDetail, readPool, readStatus, readTraceReplay, readTraceSnapshot } from '../reader.mjs';
import { hash } from '../vault.mjs';
import { startObserver } from '../server.mjs';
import { fixture } from './fixture.mjs';

test('loopback, GET and discovery restrictions, shared polling, lazy detail and lease retention',
  { timeout: 15000 }, async t => {
    const { repo, root, save, journal } = fixture(t);
    const lease = { state: 'UNKNOWN', branch: 'feat/ui', lease_id: 'l', run_id: 'r', slice_id: 's', generation: 1 };
    save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: 'current', target_ref: 'refs/heads/feat/ui',
      planned_slices: ['s'], slices: { s: { lease, spec: { intent: 'secret' }, rounds: [] } } });
    const ticks = new Map();
    t.mock.method(globalThis, 'setInterval', (tick, interval) => {
      assert.ok(!ticks.has(interval));
      ticks.set(interval, tick);
      return interval;
    });
    t.mock.method(Server.prototype, 'listen', function (port, host, ready) {
      assert.equal(host, '127.0.0.1');
      assert.equal(port, 0);
      ready();
      return this;
    });
    const server = startObserver();
    t.after(() => server.emit('close'));
    assert.deepEqual([...ticks.keys()], [POOL_INTERVAL_MS, REPO_INTERVAL_MS]);
    function request(url, method = 'GET', headers = {}) {
      const res = Object.assign(new EventEmitter(), {
        body: '', code: 200, setHeader(name, value) { this[name] = value; },
        writeHead(code) { this.code = code; return this; },
        write(text) { this.body += text; this.emit('message'); },
        end(text = '') { this.body += text; this.emit('end'); },
      });
      server.emit('request', { method, url, socket: { localPort: 5000 },
        headers: { host: '127.0.0.1:5000', ...headers } }, res);
      return res;
    }
    assert.match(request('/').body, /BBX Observer/);
    assert.equal(request('/reader.mjs').code, 404);
    assert.equal(request('/api/stream', 'POST').code, 405);
    assert.equal(request('/api/stream', 'GET', { host: 'example.com' }).code, 403);
    assert.equal(request('/api/stream', 'GET', { origin: 'https://example.com' }).code, 403);
    const first = request('/api/stream');
    while (!first.body.includes('event: repos') || !first.body.includes('event: pool')) await once(first, 'message');
    assert.doesNotMatch(first.body, /secret|error/);
    assert.equal(request('/api/stream').body, first.body);
    const idle = first.body;
    await ticks.get(POOL_INTERVAL_MS)();
    await ticks.get(REPO_INTERVAL_MS)();
    assert.equal(first.body, idle);

    assert.match(first['Content-Security-Policy'], /frame-ancestors 'none'/);
    assert.equal(request('/api/stream', 'GET', { 'sec-fetch-site': 'same-site' }).code, 403);
    const traces = '/api/traces?repo=' + encodeURIComponent(repo);
    assert.equal(request(traces, 'POST').code, 405);
    assert.equal(request(traces, 'GET', { 'sec-fetch-site': 'cross-site' }).code, 403);
    assert.equal(request('/api/traces?repo=/other').code, 400);
    assert.equal(request(traces + '&repo=/other').code, 400);
    assert.equal(request(traces + '&key=slice:r/s').code, 400);
    const graph = request(traces);
    await once(graph, 'end');
    assert.equal(graph.code, 200);
    assert.match(graph['Content-Type'], /application\/json/);
    assert.equal(JSON.parse(graph.body).raw_counts.runs, 1);
    assert.doesNotMatch(graph.body, /secret|output_tail|verify_cmd/);
    assert.equal(request('/api/detail?repo=/other&key=codex:s1').code, 400);
    const url = '/api/detail?repo=' + encodeURIComponent(repo) + '&key=';
    assert.equal(request(url + 'codex:../id').code, 400);
    assert.equal(request(url + 'slice:r/s&key=codex:extra').code, 400);
    const result = request(url + 'slice:r/s');
    await once(result, 'end');
    assert.equal(JSON.parse(result.body).intent, 'secret');
    save(journal, '');
    await ticks.get(REPO_INTERVAL_MS)();
    assert.match(request('/api/stream').body, /UNKNOWN/);
    assert.notEqual(first.body, idle);

    const cleared = t.mock.method(globalThis, 'clearInterval', interval => ticks.delete(interval));
    const close = t.mock.method(server, 'close', () => assert.equal(ticks.size, 0));
    const end = t.mock.method(first, 'end');
    const before = first.body;
    const pending = ticks.get(POOL_INTERVAL_MS)();
    server.shutdown();
    server.shutdown();
    assert.equal(cleared.mock.callCount(), 2);
    assert.equal(close.mock.callCount(), 1);
    assert.equal(end.mock.callCount(), 1);
    assert.equal(request('/api/stream').code, 503);
    await pending;
    assert.equal(first.body, before);
  });

test('providerless runtime receipts restrict a workspace-metered conversation to local tool summaries', async t => {
  const { dir, repo, save, journal, ts } = fixture(t);
  const local_only = { workspace: repo, repo, conversation_id: 'shared' };
  const events = [], rows = [{ type: 'USER_INPUT', created_at: ts, content: 'private' }];
  for (const [index, target] of [[1, repo], [2, '/other']]) {
    const preflight_event_id = 'pf' + index;
    events.push({ event_id: 'usage' + index, ts, provider: 'agy', action: 'agy_response', local_only,
      idempotency_key: 'shared:' + index, metrics: { created_at: ts, input_tokens: 2 } },
    { event_id: 'hook' + index, ts, component: 'runtime_hook', action: 'post_tool_bbx', exit_code: 0,
      preflight_event_id, local_only: { ...local_only, repo: target } });
    rows.push({ type: 'PLANNER_RESPONSE', step_index: index, created_at: ts, content: 'private',
      tool_calls: [{ name: 'call_mcp_tool', arguments: { ServerName: 'bbx', ToolName: 'bbx_review' } }] },
    { type: 'GENERIC', content: JSON.stringify({ preflight_event_id, instance_id: 'current' }) });
  }
  const lines = values => values.map(v => JSON.stringify(v)).join('\n');
  save(journal, lines(events));
  save(join(dir, '.gemini/antigravity/brain/shared/.system_generated/logs/transcript.jsonl'), lines(rows));
  const detail = await readDetail(repo, 'agy:shared');
  assert.deepEqual(detail.steps, [{ kind: 'PLANNER_RESPONSE', ts, step_index: 1, summary: 'bbx_review' }]);
  assert.doesNotMatch(JSON.stringify(detail), /private/);
});

test('relay recipient is versioned, shared by linked checkouts and grants no body access', async t => {
  const { dir, repo, save } = fixture(t);
  const linked = join(dir, 'linked'), entry = join(repo, '.git/worktrees/linked');
  save(join(linked, '.git'), 'gitdir: ' + entry);
  save(join(entry, 'commondir'), '../..');
  save(join(entry, 'gitdir'), join(linked, '.git'));
  const primary_key = hash(repo + '\0current'), path = join(dir, 'leads', primary_key);
  const binding = { primary_key, recipient: 'recipient', conversation: 'relay', contract_version: 1 };
  save(path, binding);
  for (const checkout of [repo, linked]) {
    assert.equal((await readStatus(checkout)).branches[0].agy_lead_session_id, 'recipient');
    await assert.rejects(readDetail(checkout, 'agy:recipient'), /INVALID_DETAIL/);
  }
  save(path, { ...binding, contract_version: 2 });
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, undefined);
  save(path, { ...binding, primary_key: 'other' });
  assert.equal((await readStatus(repo)).branches[0].agy_lead_session_id, undefined);
});

test('dead ACTIVE host becomes UNKNOWN before both graph and status projection', async t => {
  const { root, repo, save } = fixture(t);
  const lease = { state: 'ACTIVE', job_pid: 12345, branch: 'feat/ui', run_id: 'r', slice_id: 's', lease_id: 'l', generation: 1 };
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: 'current', target_ref: 'refs/heads/feat/ui',
    slices: { s: { lease, rounds: [{ lease_id: 'l', generation: 1, started_attempt_ids: ['a'] }] } } });
  t.mock.method(process, 'kill', (pid, signal) => {
    assert.equal(pid, lease.job_pid);
    assert.equal(signal, 0);
    throw Object.assign(new Error('gone'), { code: 'ESRCH' });
  });
  const { linked, snapshot, facts } = await readTraceReplay(repo, Date.now());
  assert.equal(facts.find(f => f.kind === 'occ_run').payload.slices.s.lease.state, 'ACTIVE');
  assert.equal(linked.runs.get('r').rounds[0].unknown, true);
  assert.equal(snapshot.alerts.active.filter(a => a.code === 'LEASE_UNKNOWN').length, 1);
  assert.equal((await readStatus(repo)).leases[0].state, 'UNKNOWN');
});

test('slice tails preserve complete UTF-8 suffixes and stay out of snapshots', async t => {
  const { root, repo, save } = fixture(t);
  const suffix = '界'.repeat(Math.floor(VERIFY_TAIL_MAX_BYTES / 3));
  const local_verify = { ok: false, exec_ms: 7, output_tail: 'prefix😀' + suffix, command: 'private' };
  const join_verify = { output_tail: 'a'.repeat(VERIFY_TAIL_MAX_BYTES + 1), exception: { text: 'private' } };
  save(join(root, 'runs/r.json'), { run_id: 'r', instance_id: 'current',
    slices: { s: { rounds: [{ local_verify, join_verify }] } } });
  const detail = await readDetail(repo, 'slice:r/s/1');
  assert.equal(detail.local_verify.output_tail, suffix);
  assert.equal(detail.local_verify.exec_ms, 7);
  assert.equal(Buffer.byteLength(detail.join_verify.output_tail), VERIFY_TAIL_MAX_BYTES);
  assert.doesNotMatch(JSON.stringify(detail), /private|command|exception/);
  assert.doesNotMatch(JSON.stringify(await readTraceSnapshot(repo)), /output_tail|private|prefix/);
});

test('replay checks nested orphan counts, unique billing and cold/warm parity', async t => {
  const { repo, root, journal, event, save } = fixture(t);
  const now = Date.now();
  save(journal, { ...event, metrics: { ...event.metrics, input_tokens: 12, turn_id: 'turn' } });
  save(join(root, 'runs/lost.json'), { run_id: 'lost', instance_id: 'gone',
    slices: { s: { rounds: [{ started_attempt_ids: ['a'], context_attempt_states: { b: 'unused' } }] } } });
  const report = await verify(repo, now);
  assert.equal(report.ok, true, JSON.stringify(report));
  const [result] = report.repos;
  assert.equal(result.orphan_counts.started_attempts, 1);
  assert.equal(result.orphan_counts.slice_rounds, 1);
  assert.equal(result.orphan_reasons.RUN_OWNER_MISSING, 1);
  assert.equal(result.idempotent, true);
  assert.ok(result.timing_ms.cold.total >= 0 && result.timing_ms.warm.total >= 0);
  const replay = await readTraceReplay(repo, now, { caches: {} });
  const graph = replay.snapshot.traces.find(g => g.bill.llm.input_tokens === 12);
  graph.bill = { ...graph.bill, llm: { ...graph.bill.llm, input_tokens: 24 } };
  assert.throws(() => auditReplay(replay), /BILL_MISMATCH/);
  assert.equal((await verify(join(repo, 'missing'), now)).ok, false);

  // Default verify(undefined, now) targets active (<6h) repos plus >6h repos with open leases, skipping idle >6h repos
  const { dir } = { dir: join(repo, '..') };
  const idleRepo = join(dir, 'idle-old');
  const openLeaseRepo = join(dir, 'open-old');
  for (const r of [idleRepo, openLeaseRepo]) {
    mkdirSync(join(r, '.git/objects'), { recursive: true });
    mkdirSync(join(r, '.git/refs'), { recursive: true });
    mkdirSync(join(r, '.git/bbx/instances'), { recursive: true });
    mkdirSync(join(r, '.git/bbx/runs'), { recursive: true });
    save(join(r, '.git/HEAD'), 'ref: refs/heads/main');
  }
  const tenHoursAgo = new Date(now - 10 * 3600 * 1000).toISOString();
  save(join(openLeaseRepo, '.git/bbx/instances/ui.json'), {
    target_ref: 'refs/heads/feat/ui', instance_id: 'inst-open', contract_version: 1,
    gate_evidence: { instance_id: 'inst-open', created_at: tenHoursAgo },
    contract: { base_ref: 'refs/heads/main' },
  });
  save(join(openLeaseRepo, '.git/bbx/runs/r-open.json'), {
    run_id: 'r-open', instance_id: 'inst-open', target_ref: 'refs/heads/feat/ui',
    created_at: tenHoursAgo, planned_slices: ['s1'],
    slices: {
      s1: {
        lease: { state: 'UNKNOWN', lease_id: 'l-open', generation: 1, branch: 'feat/ui', run_id: 'r-open', slice_id: 's1' },
        rounds: [],
      },
    },
  });
  const oldDate = new Date(tenHoursAgo);
  utimesSync(join(openLeaseRepo, '.git/bbx/runs/r-open.json'), oldDate, oldDate);
  const oldJournal = join(dir, 'logs/events', tenHoursAgo.slice(0, 10) + '.jsonl');
  const activeEvent = { ...event, ts: new Date(now - 60000).toISOString(),
    metrics: { ...event.metrics, input_tokens: 12, turn_id: 'turn' } };
  const idleEvent = { ...event, event_id: 'e-idle', ts: tenHoursAgo,
    local_only: { repo: idleRepo, workspace: idleRepo },
    metrics: { ...event.metrics, input_tokens: 5, turn_id: 't-idle' } };
  const openEvent = { ...event, event_id: 'e-open', ts: tenHoursAgo,
    local_only: { repo: openLeaseRepo, workspace: openLeaseRepo },
    metrics: { ...event.metrics, input_tokens: 7, turn_id: 't-open' } };
  if (oldJournal === journal) {
    save(journal, [activeEvent, idleEvent, openEvent].map(r => JSON.stringify(r)).join('\n'));
  } else {
    save(journal, activeEvent);
    save(oldJournal, [idleEvent, openEvent].map(r => JSON.stringify(r)).join('\n'));
  }
  const defaultReport = await verify(undefined, now);
  assert.equal(defaultReport.ok, true, JSON.stringify(defaultReport));
  assert.deepEqual(defaultReport.repos.map(r => r.repo).sort(), [openLeaseRepo, repo].sort());

  // Live in-flight turn on an otherwise >6h idle repository also retains it in default verify
  const livePool = {
    running: true,
    live_turns: [{ role: 'exec', sandbox: 'readonly', is_worker: false, repo: idleRepo,
      session_id: 's-live-idle', turn_id: 't-live-idle', elapsed_sec: 12 }],
  };
  const liveReport = await verify(undefined, now, { pool: livePool });
  assert.equal(liveReport.ok, true, JSON.stringify(liveReport));
  assert.deepEqual(liveReport.repos.map(r => r.repo).sort(), [idleRepo, openLeaseRepo, repo].sort());
});

test('shutdown closes a live loopback SSE subscription', { timeout: 5000 }, async t => {
  fixture(t);
  const server = startObserver();
  try {
    await once(server, 'listening');
  } catch (error) {
    if (error.code === 'EPERM') return t.skip('sandbox denies loopback listen');
    throw error;
  }
  t.after(() => server.shutdown());
  const req = get('http://127.0.0.1:' + server.address().port + '/api/stream', { agent: false });
  t.after(() => req.destroy());
  const [res] = await once(req, 'response');
  assert.equal(res.statusCode, 200);
  await once(res, 'data');
  const closed = Promise.all([once(res, 'end'), once(server, 'close')]);
  server.shutdown();
  server.shutdown();
  await closed;
});

test('hot-pool QUERY_TIMEOUT surfaces pool error, revokes live grants, and preserves repo status and historical details',
  { timeout: 15000 }, async t => {
    const f = fixture(t);
    const { dir, repo, root, journal, save, ts } = f;
    const reviewOut = join(dir, 'bbx-reviews/current/r1.json');
    const reviewReport = { verdict: 'PASS', intent_aligned: true };
    save(reviewOut, reviewReport);
    chmodSync(reviewOut, 0o400);
    save(join(root, 'instances/ui.json'), {
      ...f.branch,
      reviews: [{ round: 1, contract_version: 1, reviewed_sha: 'a'.repeat(40), main_base_sha: '0'.repeat(40),
        verdict: 'PASS', intent_aligned: true, out_path: reviewOut }],
    });
    save(join(root, 'runs/r1.json'), {
      run_id: 'r1', instance_id: 'current', target_ref: 'refs/heads/feat/ui', planned_slices: ['s'],
      slices: {
        s: {
          spec: { intent: 'DISK_SLICE_INTENT' },
          rounds: [{
            round_id: 'r1', generation: 1, dispatch_kind: 'worker', state: 'finished', ok: true, fence_ok: true,
            attempt_states: { a1: 'started' },
            turn: { ok: true, exit_code: 0, session_id: 'hist-sess', turn_id: 'hist-turn',
              metrics: { started_attempt_ids: ['a1'], input_tokens: 12, output_tokens: 4 } },
            verify: { ok: true, exec_ms: 8, output_tail: 'HIST_VERIFY_OK' },
          }],
        },
      },
    });
    const date = ts.slice(0, 10);
    const makeRollout = (sid, tid, msg) => save(
      join(dir, 'codex-home/sessions', ...date.split('-'), `rollout-${date}T12-00-00-${sid}.jsonl`), [
        { timestamp: ts, type: 'session_meta', payload: { id: sid, cwd: repo, source: 'cli' } },
        { timestamp: ts, type: 'event_msg', payload: { type: 'task_started', turn_id: tid } },
        { timestamp: ts, type: 'event_msg', payload: { type: 'agent_message', turn_id: tid, message: msg } },
        { timestamp: ts, type: 'event_msg', payload: { type: 'task_complete', turn_id: tid, last_agent_message: msg } },
      ].map(r => JSON.stringify(r)).join('\n'));
    makeRollout('hist-sess', 'hist-turn', 'HISTORICAL_WORKER_MESSAGE');
    makeRollout('live-sess', 'live-turn', 'LIVE_UNPERSISTED_MESSAGE');
    save(journal, JSON.stringify({
      event_id: 'evt-reg', ts, component: 'bbx_cli', action: 'repo_register',
      exit_code: 0, is_anomaly: false, anomaly_type: 'NONE', local_only: { repo, workspace: repo },
    }));

    const poolRoot = '/tmp/bbx-runner-observer-' + process.pid;
    const endpoint = join(poolRoot, 'pool.sock');
    const { lstat, realpath } = fs;
    t.mock.method(fs, 'lstat', async path => {
      const stat = await lstat(path === poolRoot ? dir : path === endpoint ? join(dir, 'pool.sock') : path);
      if (path === endpoint) stat.isSocket = () => true;
      return stat;
    });
    t.mock.method(fs, 'realpath', async path => path === poolRoot || path === endpoint
      ? (process.platform === 'darwin' ? '/private' : '') + path : realpath(path));
    save(join(dir, 'pool.sock'), '');
    save(join(dir, 'pool-observer.json'), { socket_path: endpoint, token: 'observer' });
    let poolHealthy = true;
    t.mock.method(net, 'createConnection', () => new Duplex({
      read() {},
      write(_data, _enc, done) {
        if (!poolHealthy) {
          done();
          this.destroy(new QueryError('QUERY_TIMEOUT'));
          return;
        }
        this.push(JSON.stringify({
          running: true, max_active_turns: 16, max_active_worker_turns: 12,
          active_worker_turns: 0, active_read_turns: 1, queued_worker_turns: 0, queued_read_turns: 0,
          live_turns: [{
            session_id: 'live-sess', turn_id: 'live-turn', role: 'exec', repo, workspace: repo,
            repo_name: 'repo', started_at: ts,
          }],
        }) + '\n');
        this.push(null);
        done();
      },
    }));
    syncBuiltinESMExports();
    t.after(() => {
      t.mock.restoreAll();
      syncBuiltinESMExports();
    });

    // While healthy, live turn is granted
    const liveBefore = await readDetail(repo, 'codex:live-sess/live-turn');
    assert.ok(liveBefore.steps.some(s => s.summary === 'LIVE_UNPERSISTED_MESSAGE'));

    // Flip pool to QUERY_TIMEOUT before starting server (simulating first panel open during pool hang)
    poolHealthy = false;
    await assert.rejects(readPool(), new QueryError('QUERY_TIMEOUT'));

    const ticks = new Map();
    t.mock.method(globalThis, 'setInterval', (tick, interval) => {
      ticks.set(interval, tick);
      return interval;
    });
    t.mock.method(Server.prototype, 'listen', function (_port, _host, ready) {
      ready();
      return this;
    });
    const server = startObserver();
    t.after(() => server.emit('close'));
    function request(url) {
      const res = Object.assign(new EventEmitter(), {
        body: '', code: 200, setHeader(name, value) { this[name] = value; },
        writeHead(code) { this.code = code; return this; },
        write(text) { this.body += text; this.emit('message'); },
        end(text = '') { this.body += text; this.emit('end'); },
      });
      server.emit('request', { method: 'GET', url, socket: { localPort: 5000 },
        headers: { host: '127.0.0.1:5000' } }, res);
      return res;
    }

    const stream = request('/api/stream');
    while (!stream.body.includes('event: repos') || !stream.body.includes('event: pool')) await once(stream, 'message');
    assert.match(stream.body, /event: pool\ndata: \{"error":"QUERY_TIMEOUT"\}/);
    const reposLine = stream.body.split('\n').find(line => line.startsWith('data: {"repos":'));
    assert.ok(reposLine);
    const reposPayload = JSON.parse(reposLine.slice(6));
    assert.equal(reposPayload.repos.length, 1);
    assert.equal(reposPayload.repos[0].error, undefined);
    assert.equal(reposPayload.repos[0].status.branches[0].branch, 'feat/ui');
    assert.equal(reposPayload.repos[0].status.runs[0].run_id, 'r1');

    // /api/traces succeeds with pool_error and full historical DAG
    const traceRes = request('/api/traces?repo=' + encodeURIComponent(repo));
    await once(traceRes, 'end');
    assert.equal(traceRes.code, 200);
    const tracePayload = JSON.parse(traceRes.body);
    assert.equal(tracePayload.pool_error, 'QUERY_TIMEOUT');
    assert.equal(tracePayload.raw_counts.runs, 1);

    // Historical slice, review and Codex worker turn details all succeed 200 OK
    const baseDetail = '/api/detail?repo=' + encodeURIComponent(repo) + '&key=';
    for (const [key, pattern] of [
      ['slice:r1/s/1', /DISK_SLICE_INTENT/],
      ['review:current/1', /verdict.*PASS/],
      ['codex:hist-sess/hist-turn', /HISTORICAL_WORKER_MESSAGE/],
    ]) {
      const res = request(baseDetail + key);
      await once(res, 'end');
      assert.equal(res.code, 200, key);
      assert.match(res.body, pattern);
    }

    // Live-only unpersisted Codex grant is immediately revoked while pool is timing out
    const revokedRes = request(baseDetail + 'codex:live-sess/live-turn');
    await once(revokedRes, 'end');
    assert.equal(revokedRes.code, 502);
    assert.match(revokedRes.body, /INVALID_DETAIL/);
  });
