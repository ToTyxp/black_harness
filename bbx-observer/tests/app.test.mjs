import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import { MIN, WINDOW } from '../public/timeline.mjs';

function checkInteraction(elements) {
  const writes = { timeline: 0, mini: 0 };
  for (const id of Object.keys(writes)) {
    const element = elements.get(id);
    let html = element.innerHTML;
    Object.defineProperty(element, 'innerHTML', {
      get() { return html; },
      set(value) { writes[id]++; html = value; },
    });
  }
  return (action, end) => {
    writes.timeline = writes.mini = 0;
    action();
    assert.deepEqual(writes, { timeline: 1, mini: 1 });
    const range = [end - WINDOW, end].map(t => new Date(t).toTimeString().slice(0, 5));
    assert.equal(elements.get('range').textContent, range.join(' – '));
    const follow = end === Date.now();
    assert.match(elements.get('mode').innerHTML, follow ? /实时跟随/ : /回看中/);
    assert.equal(elements.get('now').disabled, follow);
    assert.equal(elements.get('forward').disabled, follow);
    assert.equal(elements.get('back').disabled, false);
  };
}

async function mount(t) {
  const elements = new Map();
  const listeners = {};
  const stream = {};
  const requests = [];
  globalThis.document = {
    addEventListener(name, fn) { listeners[name] = fn; },
    getElementById(id) {
      if (id === 'detail-tabs') return null;
      if (!elements.has(id)) elements.set(id, {
        clientWidth: 900, addEventListener() {}, replaceChildren() {}, contains: () => false, querySelector: () => ({}),
      });
      return elements.get(id);
    },
  };
  globalThis.window = new EventTarget();
  globalThis.EventSource = class {
    addEventListener(name, fn) { stream[name] = fn; }
  };
  const ticks = new Map();
  t.mock.method(globalThis, 'setInterval', (fn, delay) => ticks.set(delay, fn));
  t.mock.method(globalThis, 'fetch', async url => {
    requests.push(Object.fromEntries(new URL(url, 'http://localhost').searchParams));
    return { ok: true, json: async () => ({ report: '{"verdict":"PASS","intent_aligned":true}' }) };
  });
  await import('../public/app.js?' + encodeURIComponent(t.name));
  return { elements, listeners, stream, requests, ticks };
}

test('timeline legend distinguishes worker and read worker labels', async () => {
  const html = await readFile(new URL('../public/index.html', import.meta.url), 'utf8');
  assert.ok(html.includes('<i class="write"></i>工兵</span>'));
  assert.ok(html.includes('<i class="read"></i>读工兵</span>'));
  assert.doesNotMatch(html, /写工兵/);
});

test('granted read slots include reviews and precede live turn registration', async t => {
  const { elements, stream } = await mount(t);
  function header(pool) {
    stream.pool({ data: JSON.stringify({ pool: { running: true, live_turns: [], ...pool }, at: Date.now() }) });
    return elements.get('pool').innerHTML;
  }
  const html = header({ active_turns: 2, active_worker_turns: 1, max_active_worker_turns: 12, active_read_turns: 3,
    queued_worker_turns: 2, queued_read_turns: 3, live_turns: [{ role: 'worker' }, { role: 'review' }] });
  assert.ok(html.includes('工兵槽 <strong>1</strong> / 12'));
  assert.ok(html.includes('排队 · 工兵 2 / 读 3'));
  assert.doesNotMatch(html, /写工兵/);
  assert.match(html, /读工兵 <strong>2</);
  assert.match(html, /审查 <strong>1</);
  assert.match(html, /总占 <strong>4</);
  assert.match(header({ active_turns: 3, active_worker_turns: 1, active_read_turns: 0 }), /读工兵 <strong>0</);
  assert.match(header({ active_turns: 3, active_worker_turns: 1 }), /读工兵 <strong>2</);
  assert.match(header({ active_worker_turns: 0, max_active_worker_turns: 12 }), /工兵槽 <strong>0</);
  stream.pool({ data: JSON.stringify({ pool: { running: false, stopping: false, live_turns: [] }, at: Date.now() }) });
  assert.match(elements.get('pool').innerHTML, /热池未连接/);
});

test('worker details report the sandbox independently of the worker slot', async t => {
  const { elements, stream, listeners } = await mount(t);
  const at = Date.now();
  const ref = { repo: '/src', repo_name: 'src', updated_at: new Date(at).toISOString() };
  const status = { branches: [], merges: [], events: [], runs: [] };
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  for (const sandbox of ['readonly', 'worktree']) {
    const turn = { role: 'worker', sandbox, is_worker: true, repo: ref.repo, slice_id: 's1', elapsed_sec: 5 };
    const pool = { running: true, active_worker_turns: 1, active_read_turns: 0, live_turns: [turn] };
    stream.pool({ data: JSON.stringify({ pool, at }) });
    const timeline = elements.get('timeline').innerHTML;
    assert.match(timeline, />1 工兵(?: · |<)/);
    assert.doesNotMatch(timeline, /写工兵/);
    const [, id] = timeline.match(/data-select="([^"]+)">\s*<title>s1 ·/);
    const dataset = { select: id.replaceAll('&quot;', '"') };
    listeners.click({ target: { closest: () => ({ dataset }) } });
    const summary = elements.get('summary').innerHTML;
    assert.match(summary, /类型<\/small>工兵/);
    assert.ok(summary.includes('沙箱</small>' + sandbox));
  }
});

test('a lost deputy alert selects the unprefixed unassigned row', async t => {
  const { elements, stream, listeners } = await mount(t);
  const updated_at = new Date(Date.now() - 60000).toISOString();
  const ref = { repo: '/src', repo_name: 'src', updated_at };
  const branch = { branch: 'child', instance_ref: 'new', delegation_id: 'new', base_ref: 'main' };
  const current = { child_branch: 'child', child_instance_ref: 'new', delegation_id: 'new', state: 'ACTIVE', updated_at };
  const old = { ...current, child_instance_ref: 'gone', delegation_id: 'old', state: 'ESCALATED' };
  const status = { branches: [branch], delegations: [current, old], merges: [], events: [], runs: [] };
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  const click = dataset => listeners.click({ target: { closest: () => ({ dataset }) } });
  click({ toggle: ref.repo });
  const timeline = elements.get('timeline');
  assert.match(timeline.innerHTML, /<title>副队长 child<\/title>/);
  assert.match(timeline.innerHTML, /<title>主控 \/ 未归属<\/title>/);
  assert.doesNotMatch(timeline.innerHTML, /副队长 主控 \/ 未归属/);
  const alerts = elements.get('alerts').innerHTML;
  assert.match(alerts, /UNRESOLVED_BLOCK · old · ESCALATED/);
  const [, id, at] = alerts.match(/data-select="([^"]+)" data-at="(\d+)"/);
  click({ select: id.replaceAll('&quot;', '"'), at });
  assert.match(timeline.innerHTML, /<title>主控 \/ 未归属<\/title>\s*<rect [^>]*class="row selected"/);
});

test('merge paths and selection stay separate for same-named rows', async t => {
  const { elements, stream, listeners } = await mount(t);
  const ts = new Date(Date.now() - 60000).toISOString();
  const ref = { repo: '/src', repo_name: 'src', updated_at: ts };
  const idleAt = new Date(Date.now() - 40 * 60000).toISOString();
  const branch = { branch: 'child', instance_ref: 'live', base_ref: 'main', child_wt: '/wt', coordinator: 'agy',
    phases: [{ kind: 'plan', started_at: idleAt, ended_at: idleAt }] };
  const merges = ['first', 'second'].map(instance_ref =>
    ({ instance_ref, target_ref: 'child', dest_ref: 'parent', merged_at: ts }));
  const status = { branches: [branch], merges, events: [], runs: [] };
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  const html = elements.get('timeline').innerHTML;
  assert.equal(html.match(/<path class="merge /g).length, 2);
  assert.equal(html.match(/已合入/g).length, 2);
  assert.match(html, /另有 1 名队长此时段空闲 ▸/);
  listeners.click({ target: { closest: () => ({ dataset: { toggle: ref.repo } }) } });
  const expanded = elements.get('timeline').innerHTML;
  const keys = [...expanded.matchAll(/data-select="([^"]+)">\s*<title>[^<]*child<\/title>/g)].map(m => m[1]);
  assert.equal(new Set(keys).size, 3);
});

test('each fully idle repo occupies one clickable row and unfolds independently of the detail panel', async t => {
  const { elements, stream, listeners, requests } = await mount(t);
  const now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const last = now - 40 * MIN;
  const ts = new Date(last).toISOString();
  const branches = ['a', 'b'].map(branch => ({ branch, base_ref: 'main', child_wt: '/wt/' + branch,
    phases: [{ kind: 'plan', started_at: ts, ended_at: ts }] }));
  const status = { branches, merges: [], events: [], runs: [] };
  const repos = ['one', 'two'].map(repo_name => ({ ref: { repo: '/' + repo_name, repo_name, updated_at: ts }, status }));
  stream.repos({ data: JSON.stringify({ repos }) });
  assert.match(elements.get('mode').innerHTML, /回看最近活动/);
  elements.get('now').onclick();
  assert.match(elements.get('mode').innerHTML, /实时跟随/);
  const timeline = elements.get('timeline');
  const toggle = () => listeners.click({ target: { closest: () => ({ dataset: { toggle: '/one' } }) } });
  assert.equal(timeline.innerHTML.match(/class="row"/g).length, 2);
  assert.match(timeline.innerHTML, /data-toggle="\/one"/);
  assert.match(timeline.innerHTML, /2 名队长此时段空闲 ▸/);
  assert.doesNotMatch(timeline.innerHTML, /data-select/);
  timeline.setPointerCapture = () => {};
  const pointer = { pointerId: 1, button: 0, clientX: 50, clientY: 0,
    target: { closest: () => ({ dataset: { toggle: '/one' } }) } };
  timeline.onpointerdown(pointer);
  timeline.onpointermove({ ...pointer, clientX: 60 });
  timeline.onpointerup({ ...pointer, clientX: 60 });
  assert.match(elements.get('mode').innerHTML, /回看中/);
  assert.doesNotMatch(timeline.innerHTML, /data-select/);
  const check = checkInteraction(elements);
  check(elements.get('now').onclick, now);
  check(toggle, now);
  assert.equal(timeline.innerHTML.match(/data-select/g).length, 2);
  assert.match(timeline.innerHTML, /2 名队长此时段空闲 ▾/);
  const selectLead = name => () => {
    const rows = timeline.innerHTML.matchAll(/data-select="([^"]+)">\s*<title>树干 ([^<]+)<\/title>/g);
    const select = [...rows].find(row => row[2] === name)[1].replaceAll('&quot;', '"');
    listeners.click({ target: { closest: () => ({ dataset: { select } }) } });
  };
  check(selectLead('a'), last + 2 * MIN);
  assert.match(timeline.innerHTML, /<title>树干 a<\/title>\s*<rect [^>]*class="row selected"/);
  check(elements.get('now').onclick, now);
  check(toggle, now);
  assert.doesNotMatch(timeline.innerHTML, /data-select/);
  check(elements.get('back').onclick, now - WINDOW / 2);
  assert.doesNotMatch(timeline.innerHTML, /此时段空闲/);
  check(selectLead('b'), now - WINDOW / 2);
  assert.match(timeline.innerHTML, /<title>树干 b<\/title>\s*<rect [^>]*class="row selected"/);
  check(elements.get('forward').onclick, now);
  assert.doesNotMatch(timeline.innerHTML, /data-select/);
  assert.deepEqual(requests, []);
});

test('selecting reviews of the same round requests only the associated branch report', async t => {
  const { elements, listeners, stream, requests } = await mount(t);
  const ts = new Date().toISOString();
  const ref = { repo: '/src', repo_name: 'src', updated_at: ts };
  const branches = ['a', 'b', 'c'].map(name => ({
    branch: 'feat/' + name, base_ref: 'main', child_wt: '/wt/' + name, coordinator: 'agy',
    reviews: [{ detail_id: name === 'c' ? null : 'inst_' + name, mode: 'trunk_final',
      round: 1, verdict: 'PASS', intent_aligned: true, reviewed_sha: 'sha', ended_at: ts }],
  }));
  const status = { branches, runs: [], merges: [], events: [], corrupt_branches: 1 };
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  assert.match(elements.get('errors').textContent, /部分记录损坏/);
  assert.deepEqual(requests, []);
  const bars = elements.get('timeline').innerHTML.matchAll(/data-select="([^"]+)">\s*<title>r1 trunk_final/g);
  for (const [, id] of bars) {
    const dataset = { select: id.replaceAll('&quot;', '"') };
    listeners.click({ target: { closest: () => ({ dataset }) } });
  }
  assert.deepEqual(requests, [{ repo: '/src', key: 'review:inst_a/1' }, { repo: '/src', key: 'review:inst_b/1' }]);
  assert.match(elements.get('detail').textContent, /没有可读取的审查报告/);

  status.events = [{ event_id: 'failure', action: 'turn_failed', anomaly_type: 'TURN_TIMEOUT', approval_red: 1 }];
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  const reasons = [];
  for (const [, id] of elements.get('alerts').innerHTML.matchAll(/data-select="([^"]+)"/g)) {
    const dataset = { select: id.replaceAll('&quot;', '"') };
    listeners.click({ target: { closest: () => ({ dataset }) } });
    reasons.push(elements.get('summary').innerHTML.match(/<h3>([^<]+)<\/h3>/)[1]);
  }
  assert.deepEqual(reasons, ['TURN_TIMEOUT']);
});

test('clicking a failed review security alert loads its Codex trace without a report', async t => {
  const { elements, listeners, stream, requests } = await mount(t);
  const now = Date.now();
  t.mock.method(Date, 'now', () => now);
  const failure = now - 40 * MIN;
  const ts = new Date(failure).toISOString();
  const ref = { repo: '/src', repo_name: 'src', updated_at: ts };
  const events = [{ event_id: 'failed', component: 'codex_runner', action: 'turn_failed', ts,
    anomaly_type: 'TURN_LOOP_BREAKER', approval_red: 3, session_id: 'review-1' }];
  const status = { branches: [], merges: [], runs: [], events };
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  assert.deepEqual(requests, []);
  const html = elements.get('alerts').innerHTML;
  assert.match(html, /SECURITY_DENY/);
  const [, id, at] = html.match(/data-select="([^"]+)" data-at="(\d+)"/);
  const dataset = { select: id.replaceAll('&quot;', '"'), at };
  const check = checkInteraction(elements);
  check(() => listeners.click({ target: { closest: () => ({ dataset }) } }), failure + WINDOW / 2);
  assert.match(elements.get('summary').innerHTML, /review-1/);
  assert.deepEqual(requests, [{ repo: ref.repo, key: 'codex:review-1' }]);
});

test('gate events, a historical denial and their lead open independent details', async t => {
  const { elements, listeners, stream, requests } = await mount(t);
  const ts = new Date(Date.now() - 60000).toISOString();
  const ref = { repo: '/src', repo_name: 'src', updated_at: ts };
  const branch = { branch: 'ui', instance_ref: 'live', agy_lead_session_id: 'owner', base_ref: 'main', child_wt: '/wt' };
  const events = ['gate1', 'gate2'].map(event_id => ({ event_id, action: 'review_gate_failed', instance_ref: 'live', ts }));
  events.push({ event_id: 'retry', ts, action: 'turn_complete' });
  const run = { run_id: 'batch', ready_slices: 2, staged_slices: 1, total_slices: 3, goal: 'g', instance_ref: 'live', target_ref: 'ui', updated_at: ts,
    slices: [{ slice_id: 'one', round: 4, session_id: 'fresh', event_id: 'final', ended_at: ts, exit_code: 0 }],
    worker_rounds: ['timeout', 'retry', 'final'].map((event_id, i) => ({ event_id, slice_id: 'one',
      round: [1, 2, 4][i], session_id: i === 2 ? 'fresh' : 'first', approval_red: 2 - i, audit_event_ids: [] })) };
  const status = { branches: [branch], merges: [], runs: [run], events };
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  function click(id) {
    const dataset = { select: id.replaceAll('&quot;', '"') };
    listeners.click({ target: { closest: () => ({ dataset }) } });
    return elements.get('summary').innerHTML;
  }
  const ids = [...elements.get('alerts').innerHTML.matchAll(/data-select="([^"]+)"/g)].map(m => m[1]);
  assert.equal(new Set(ids).size, 3);
  const summaries = ids.map(click);
  for (const event of events) assert.equal(summaries.filter(html => html.includes(event.event_id)).length, 1);
  assert.deepEqual(requests, [{ repo: ref.repo, key: 'codex:first' }]);
  const lead = elements.get('timeline').innerHTML.match(/data-select="([^"]+)">\s*<title>树干 ui/);
  assert.match(click(lead[1]), /Wave · batch · g（2\/3）/);
  assert.deepEqual(requests.at(-1), { repo: ref.repo, key: 'agy:owner' });
});

test('hidden documents pause redraw and refresh on return, control alerts need no lead or detail lookup', async t => {
  const { elements, stream, listeners, requests, ticks } = await mount(t);
  const ref = { repo: '/src', repo_name: 'src', updated_at: new Date().toISOString() };
  const status = { branches: [], merges: [], events: [], runs: [], corrupt_runs: 2 };
  const timeline = elements.get('timeline');
  timeline.innerHTML = 'unchanged';
  document.hidden = true;
  stream.repos({ data: JSON.stringify({ repos: [{ ref, status }] }) });
  ticks.get(1000)();
  ticks.get(60000)();
  assert.equal(timeline.innerHTML, 'unchanged');
  document.hidden = false;
  listeners.visibilitychange();
  assert.notEqual(timeline.innerHTML, 'unchanged');
  const alerts = elements.get('alerts').innerHTML;
  assert.match(alerts, /CONTROL_STATE_INCOMPLETE/);
  const select = alerts.match(/data-select="([^"]+)"/)[1].replaceAll('&quot;', '"');
  listeners.click({ target: { closest: () => ({ dataset: { select } }) } });
  assert.match(elements.get('summary').innerHTML, /无法读取批次记录 × 2/);
  assert.deepEqual(requests, []);
  timeline.innerHTML = 'pending';
  ticks.get(60000)();
  assert.notEqual(timeline.innerHTML, 'pending');
});
