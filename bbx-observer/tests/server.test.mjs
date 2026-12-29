import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import { get, Server } from 'node:http';
import { join } from 'node:path';
import test from 'node:test';
import { POOL_INTERVAL_MS, REPO_INTERVAL_MS, VERIFY_TAIL_MAX_BYTES } from '../config.mjs';
import { auditReplay, verify } from '../cli.mjs';
import { readDetail, readTraceReplay, readTraceSnapshot } from '../reader.mjs';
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
