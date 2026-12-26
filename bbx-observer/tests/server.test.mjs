import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import { get, Server } from 'node:http';
import { join } from 'node:path';
import test from 'node:test';
import { POOL_INTERVAL_MS, REPO_INTERVAL_MS } from '../config.mjs';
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
