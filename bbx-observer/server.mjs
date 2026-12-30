import { readFileSync } from 'node:fs';
import { createServer } from 'node:http';
import { publicError, readDetail, readPool, readJournal, readRepos, readStatus,
  readTraceSnapshot, turnRepository, validDetail } from './reader.mjs';
import { POOL_INTERVAL_MS, REPO_INTERVAL_MS } from './config.mjs';

const host = '127.0.0.1';
const assets = new Map();
for (const file of ['index.html', 'styles.css', 'app.js', 'timeline.mjs', 'diagnose.mjs', 'config.mjs']) {
  const path = file === 'config.mjs' ? file : 'public/' + file;
  const type = file.endsWith('.html') ? 'text/html' : file.endsWith('.css') ? 'text/css' : 'text/javascript';
  assets.set(file === 'index.html' ? '/' : '/' + file, {
    type, body: readFileSync(new URL(path, import.meta.url)),
  });
}

function poll(interval, refresh) {
  let pending = false;
  async function tick() {
    if (pending) return;
    pending = true;
    try {
      await refresh();
    } finally {
      pending = false;
    }
  }
  tick();
  return setInterval(tick, interval);
}

async function snapshot(ref, previous, now, journal, poolOverlay) {
  try {
    return { ref, status: await readStatus(ref.repo, now, journal, poolOverlay) };
  } catch (error) {
    return { ref, status: previous, stale: !!previous, error: publicError(error) };
  }
}

export function startObserver(port = 0) {
  let closing = false;
  const timers = [];
  const clients = new Set();
  const latest = new Map();
  let repos = new Map();
  let liveTurns = [];
  let poolOverlay = {};

  function publish(name, data) {
    if (closing) return;
    const message = `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
    if (latest.get(name) === message) return;
    latest.set(name, message);
    for (const client of clients) {
      if (client.writableNeedDrain) client.destroy();
      else client.write(message);
    }
  }

  async function refreshPool() {
    try {
      const pool = await readPool();
      liveTurns = pool.live_turns;
      poolOverlay = { pool, pool_error: null };
      publish('pool', liveTurns.length ? { pool, at: Date.now() } : { pool });
    } catch (error) {
      const pubErr = publicError(error);
      liveTurns = [];
      poolOverlay = { pool: { running: false, live_turns: [] }, pool_error: pubErr };
      publish('pool', { error: pubErr });
    }
  }

  async function refreshRepos() {
    const now = Date.now();
    let refs, journal;
    try {
      journal = await readJournal(now);
      refs = new Map((await readRepos(now, journal)).map(ref => [ref.repo, ref]));
    } catch (error) {
      publish('repos', { repos: [...repos.values()], error: publicError(error) });
      return;
    }
    // A long turn or open lease can outlive its entry in the recent repository list.
    const known = [...repos.values()];
    const liveRepos = new Set(liveTurns.map(turn => turnRepository(known, turn)));
    for (const [path, { ref, status }] of repos) {
      if (!refs.has(path) && (liveRepos.has(path) || status?.leases?.length ||
          status?.delegations?.some(d => d.state === 'ACTIVE' || d.open_child_leases || d.unknown_child_leases))) {
        refs.set(path, ref);
      }
    }
    const snapshots = await Promise.all([...refs.values()].map(ref =>
      snapshot(ref, repos.get(ref.repo)?.status, now, journal, poolOverlay)));
    repos = new Map(snapshots.map(row => [row.ref.repo, row]));
    publish('repos', { repos: snapshots });
  }

  const server = createServer(async (req, res) => {
    res.setHeader('Cache-Control', 'no-store');
    res.setHeader('Content-Security-Policy', "default-src 'self'; img-src data:; frame-ancestors 'none'; base-uri 'none'; object-src 'none'");
    res.setHeader('X-Content-Type-Options', 'nosniff');
    res.setHeader('Cross-Origin-Resource-Policy', 'same-origin');
    res.setHeader('Referrer-Policy', 'no-referrer');
    const authority = host + ':' + req.socket.localPort;
    const origin = 'http://' + authority;
    if (req.method !== 'GET') return res.writeHead(405, { Allow: 'GET' }).end();
    if (req.headers.host !== authority || (req.headers.origin !== undefined && req.headers.origin !== origin)
        || !['same-origin', 'none', undefined].includes(req.headers['sec-fetch-site'])) return res.writeHead(403).end();
    const asset = assets.get(req.url);
    if (asset) return res.writeHead(200, { 'Content-Type': asset.type + '; charset=utf-8' }).end(asset.body);
    if (req.url === '/api/stream') {
      if (closing) return res.writeHead(503).end();
      res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8' });
      res.write(': connected\n\n');
      for (const message of latest.values()) res.write(message);
      clients.add(res);
      res.once('close', () => clients.delete(res));
      return;
    }
    const [route] = req.url.split('?', 1);
    if (route !== '/api/detail' && route !== '/api/traces') return res.writeHead(404).end();
    const params = new URLSearchParams(req.url.slice(route.length + 1));
    const repo = params.get('repo');
    const key = params.get('key');
    const trace = route === '/api/traces';
    if (!repos.has(repo) || (trace ? params.size !== 1 : params.size !== 2 || !validDetail(key))) {
      return res.writeHead(400).end();
    }
    res.setHeader('Content-Type', 'application/json; charset=utf-8');
    try {
      res.end(JSON.stringify(trace ? await readTraceSnapshot(repo) : await readDetail(repo, key)));
    } catch (error) {
      res.writeHead(502).end(JSON.stringify({ error: publicError(error) }));
    }
  });

  function stopPolling() {
    closing = true;
    for (const timer of timers.splice(0)) clearInterval(timer);
  }

  server.once('close', stopPolling);
  server.shutdown = () => {
    if (closing) return;
    stopPolling();
    server.close();
    for (const client of clients) client.end();
    clients.clear();
    const grace = setTimeout(() => server.closeAllConnections?.(), POOL_INTERVAL_MS);
    grace.unref();
    server.once('close', () => clearTimeout(grace));
  };
  return server.listen(port, host, () => {
    if (closing) return;
    timers.push(poll(POOL_INTERVAL_MS, refreshPool), poll(REPO_INTERVAL_MS, refreshRepos));
  });
}
