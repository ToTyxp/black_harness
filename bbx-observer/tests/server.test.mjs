import assert from 'node:assert/strict';
import { EventEmitter, once } from 'node:events';
import { Server } from 'node:http';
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
  });
