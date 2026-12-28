import { INACTIVE_HIDE_HOURS, WINDOW_MIN } from '../config.mjs';
import { HISTORY, MIN, WINDOW, jump, layout, pan, position, repositoryRows, sessions, viewport } from './timeline.mjs';
import { diagnose } from './diagnose.mjs';

const byId = id => document.getElementById(id);
const escape = value => String(value ?? '—').replaceAll('&', '&amp;').replaceAll('<', '&lt;')
  .replaceAll('>', '&gt;').replaceAll('"', '&quot;').replaceAll("'", '&#39;');
const fmt = t => t == null ? '—' : new Date(t).toTimeString().slice(0, 5);
const span = item => fmt(item.start) + '–' + (item.end == null && item.start != null ? '现在' : fmt(item.end));
const kinds = { write: '写工兵', read: '读工兵', review: '审查' };
const dot = cls => `<i class="dot ${cls}"></i>`;
const pill = html => `<span class="pill">${html}</span>`;
const stat = (name, value) => `<div><small>${name}</small>${escape(value)}</div>`;
const expanded = new Set();
const nodes = new Map();
let poolFrame = {}, repoFrame = { repos: [] };
let viewEnd = null, selected = null, pending = null, pinnedNow = false, autoAnchored = false;
let model, alerts, active, closed, view, width, left;
let drag = null;

function header() {
  const { pool } = poolFrame;
  const issues = [poolFrame.error, repoFrame.error].filter(Boolean);
  for (const { ref, status, error, stale, historyError } of repoFrame.repos) {
    if (error) issues.push(ref.repo_name + ' · ' + error + (stale ? '（保留上次快照）' : ''));
    if (historyError) issues.push(ref.repo_name + ' · 历史记录不完整 · ' + historyError);
    if (status && (status.corrupt_branches || status.corrupt_runs || status.corrupt_merges ||
        status.corrupt_delegations || status.corrupt_events)) {
      issues.push(ref.repo_name + ' · 部分记录损坏');
    }
  }
  byId('errors').textContent = issues.join(' · ');
  byId('repos').innerHTML = model.repos.map(repo => {
    const live = repo.leads.some(l => l.live || l.phases.some(p => p.end == null));
    const bad = alerts.active.some(a => a.repo === repo);
    const state = live ? '运行中' : '最近 ' + fmt(repo.last);
    return pill(`${dot(bad ? 'danger' : live ? 'running' : 'sub')}<b>${escape(repo.ref.repo_name)}</b>
      <span class="sub">${state}</span>`);
  }).join('');
  const items = [];
  if (pool) {
    const running = pool.running && !pool.stopping;
    if (!running && !pool.stopping) {
      items.push(dot('sub') + '热池未连接');
    } else {
      const reviews = pool.live_turns.filter(t => t.role === 'review').length;
      const threads = pool.live_turns.filter(t => t.role === 'exec').reduce((n, t) => n + (t.subagent_spawns ?? 0), 0);
      const readSlots = pool.active_read_turns ?? (pool.active_turns != null && pool.active_write_turns != null
        ? pool.active_turns - pool.active_write_turns : null);
      const reads = readSlots == null ? null : Math.max(0, readSlots - reviews);
      const occupied = pool.active_read_turns != null && pool.active_write_turns != null
        ? pool.active_read_turns + pool.active_write_turns : pool.active_turns;
      items.push(dot(running ? 'running' : 'sub') + '热池' + (pool.stopping ? '停止中' : '运行中'),
        `写工兵 <strong>${pool.active_write_turns ?? '—'}</strong> / ${pool.max_active_write_turns ?? '—'}`,
        `读工兵 <strong>${reads ?? '—'}</strong> · ${threads} 子线程`, `审查 <strong>${reviews}</strong>`,
        `总占 <strong>${occupied ?? '—'}</strong> / ${pool.max_active_turns ?? '—'}`,
        `排队 · 写 ${pool.queued_write_turns ?? '—'} / 读 ${pool.queued_read_turns ?? '—'}`);
    }
  } else items.push(poolFrame.error ? '热池不可用' : '正在读取热池…');
  byId('pool').innerHTML = items.map(pill).join('') +
    (model.hidden ? `<span class="sub">已退出 ${model.hidden} 个会话</span>` : '');
}

function mini(now) {
  const history = { from: now - HISTORY, to: now };
  const x = t => position(t, history, 0, 1000);
  const leads = model.repos.flatMap(repo => repo.leads);
  const h = 28 / Math.max(1, leads.length);
  const parts = [];
  for (let hour = 1; hour < INACTIVE_HIDE_HOURS; hour++) {
    const tick = x(now - hour * 60 * MIN);
    parts.push(`<line x1="${tick}" x2="${tick}" y2="34"/>`);
  }
  leads.forEach((lead, i) => {
    for (const item of [...lead.phases, ...lead.workers]) {
      if (item.start == null || (item.end ?? now) < history.from) continue;
      parts.push(`<rect class="c${i % 6} ${active.has(item) ? 'bad' : item.kind in kinds ? 'accent' : 'phase'}"
        x="${x(item.start)}" y="${3 + i * h}" width="${Math.max(1, x(item.end ?? now) - x(item.start))}"
        height="${h * .83}" rx="1"/>`);
    }
  });
  byId('mini').innerHTML = `<svg viewBox="0 0 1000 34" height="34" preserveAspectRatio="none">${parts.join('')}
    <rect class="window" x="${x(view.from)}" width="${1000 * WINDOW / HISTORY}" y="1" height="32" rx="5"/></svg>`;
  byId('earliest').textContent = fmt(history.from) + '（' + INACTIVE_HIDE_HOURS + ' 小时前）';
}

function hit(key, title, content, action = 'select') {
  return `<g role="button" tabindex="0" class="hit" data-${action}="${escape(key)}">
    <title>${escape(title)}</title>${content}</g>`;
}

function hasWindowActivity(repos, win) {
  return repos.some(repo => repo.leads.some(l => l.live || l.open) || repositoryRows(repo.leads, win, expanded).active.length > 0);
}

function leadBrief(lead, { includeState = true, includeGoal = true } = {}) {
  const parts = [];
  if (lead.runs.length) parts.push(lead.runs.length + ' 波');
  const counts = Object.keys(kinds).map(k => {
    const n = lead.workers.filter(w => w.kind === k).length;
    return n ? n + ' ' + kinds[k][0] : '';
  }).filter(Boolean).join(' · ');
  if (counts) parts.push(counts);
  else if (!includeState && !lead.runs.length) parts.push('0 工兵');
  const review = lead.branch?.reviews?.at(-1);
  if (review) {
    const verdict = review.verdict === 'PASS' && review.intent_aligned ? 'PASS' : !review.intent_aligned ? '意图未对齐' : 'ISSUES_FOUND';
    parts.push(`r${review.round} ${verdict}`);
  }
  const timed = [...lead.phases.filter(p => p.kind !== 'merge'), ...lead.workers];
  const starts = timed.map(item => item.start).filter(t => t != null);
  const ends = timed.map(item => item.end).filter(t => t != null);
  if (starts.length && ends.length) {
    const duration = Math.max(...ends) - Math.min(...starts);
    if (duration > 0) parts.push('耗时 ' + (duration < MIN ? Math.max(1, Math.round(duration / 1000)) + 's' : Math.round(duration / MIN) + 'm'));
  }
  if (includeState) {
    if (lead.live) parts.push('运行中');
    else if (lead.merged) parts.push('最近活动 ' + fmt(lead.last || lead.merged) + ' · 已合入');
    else if (lead.last) parts.push('最近活动 ' + fmt(lead.last));
  }
  if (includeGoal) {
    const goal = [...lead.runs].reverse().find(r => r.goal?.trim())?.goal.trim();
    if (goal) parts.push(goal.length > 38 ? goal.slice(0, 38) + '…' : goal);
  }
  return parts.join(' · ');
}

function drawTimeline(now) {
  view = viewport(now, viewEnd ?? now);
  byId('range').textContent = fmt(view.from) + ' – ' + fmt(view.to);
  byId('mode').innerHTML = view.follow ? dot('danger') + '实时跟随'
    : (autoAnchored ? '回看最近活动' : '回看中') + ' · 距现在 ' + Math.round((now - view.to) / MIN) + ' 分钟';
  byId('now').disabled = byId('forward').disabled = view.follow;
  byId('back').disabled = view.from === now - HISTORY;
  mini(now);
  const el = byId('timeline');
  if (!model.repos.length) {
    el.textContent = repoFrame.error ? '无法读取仓库快照' : '暂无活跃仓库';
    return;
  }
  const total = el.clientWidth;
  left = Math.min(310, Math.floor(total * .38));
  width = Math.max(1, total - left - 20);
  const x = t => position(t, view, left, width);
  const parts = [], lines = [];
  let y = 28, color = 0;
  for (const repo of model.repos) {
    const rows = new Map();
    const group = repositoryRows(repo.leads, view, expanded);
    const heading = `<svg x="4" y="${y}" width="${left - 8}" height="22">
      <text y="15" font-size="13" font-weight="600">${escape(repo.ref.repo_name)}</text></svg>`;
    if (group.active.length) {
      parts.push(heading);
      y += 22;
    }
    function drawRow({ lead, index, open, row }, idle) {
      const cls = 'c' + (color + index) % 6;
      if (!idle) rows.set(lead.id, { y, cls, lead });
      const indent = Math.min(lead.depth * 14, left / 4);
      const role = !lead.name ? '' : lead.delegations.length || lead.branch?.delegation_id ? '副队长 ' : lead.parent ? '子支 ' : '树干 ';
      const title = role + lead.title;
      const bad = active.has(lead) || lead.workers.some(w => active.has(w));
      const textWidth = left - indent - 60;
      const counts = leadBrief(lead, { includeState: false, includeGoal: false });
      const idleText = idle ? leadBrief(lead) : '合流' + (lead.merged ? ' · 已合入' : '');
      parts.push(`<g class="${cls}" transform="translate(0 ${y})">`);
      parts.push(hit(lead.id, title, `
        <rect x="1" y="1" width="${total - 2}" height="${row.height - 2}" rx="10" class="row ${selected === lead.id ? 'selected' : ''}"/>
        <circle cx="${12 + indent}" cy="15" r="4.5" class="${bad ? 'bad' : 'accent'}"/>
        <svg x="${23 + indent}" width="${textWidth}" height="${row.height}">
          <text y="19" font-weight="600">${escape(title)}</text>
          ${row.idle ? '' : `<text y="40" class="sub">${escape(counts)}</text>`}
        </svg>
        ${row.idle ? `<svg x="${left + 6}" width="${Math.max(1, width - 8)}" height="${row.height}"><text y="18" class="sub">${escape(idleText)}</text></svg>` : ''}`));
      if (row.workers.length) parts.push(hit(lead.id, open ? '收起工兵' : '展开工兵', `
        <rect x="${left - 31}" y="5" width="24" height="22" rx="6" class="toggle"/>
        <text x="${left - 19}" y="20" text-anchor="middle">${open ? '▾' : '▸'}</text>`, 'toggle'));
      function bar(item, top, height, style, label, key) {
        const start = x(item.start);
        const size = Math.max(3, x(item.end ?? now) - start);
        const light = active.has(item) || item.kind === 'write';
        const text = size > 36 && height > 5 ? `<svg x="${start + 6}" width="${size - 10}" y="${top}" height="${height}">
          <text y="${height / 2 + 4}" class="${light ? 'light' : ''}">${escape(label)}</text></svg>` : '';
        parts.push(hit(key, label + ' · ' + span(item), `
          <rect x="${start}" width="${size}" y="${top}" height="${height}" rx="${height / 3}"
            class="${style} ${item.end == null ? 'live' : ''} ${selected === key ? 'picked' : ''}"/>${text}`));
      }
      for (const phase of row.phases) {
        bar(phase, 6, 22, phase.kind.startsWith('wait') ? 'phase wait' : 'phase', phase.label, lead.id);
      }
      for (const { worker, track } of row.workers) {
        const style = active.has(worker) ? 'bad' : closed.has(worker) ? 'resolved' : worker.kind;
        bar(worker, 34 + track * (open ? 24 : 6), open ? 18 : 4, style, worker.title, worker.id);
      }
      parts.push('</g>');
      y += row.height + 5;
    }
    for (const entry of group.active) drawRow(entry, false);
    if (group.idle.length) {
      const open = expanded.has(repo.ref.repo);
      const mixed = group.active.length > 0;
      const label = `${mixed ? '另有 ' : ''}${group.idle.length} 名队长此时段空闲 ${open ? '▾' : '▸'}`;
      const latestIdle = [...group.idle].sort((a, b) => (b.lead.last || 0) - (a.lead.last || 0))[0]?.lead;
      const preview = !open && width > 260 && latestIdle
        ? `最近：${latestIdle.title} · ${leadBrief(latestIdle, { includeGoal: false })}` : '';
      parts.push(hit(repo.ref.repo, open ? '收起空闲队长' : '展开空闲队长', `
        <rect x="1" y="${y}" width="${total - 2}" height="25" rx="8" class="row"/>
        ${mixed ? '' : heading}
        <text x="${mixed ? 8 : left + 6}" y="${y + 16}" class="sub">${escape(label)}</text>
        ${preview ? `<svg x="${mixed ? left + 6 : left + 165}" width="${Math.max(1, mixed ? width - 8 : width - 170)}" y="${y}" height="25"><text y="16" class="sub">${escape(preview)}</text></svg>` : ''}`, 'toggle'));
      y += 30;
      if (open) for (const entry of group.idle) drawRow(entry, true);
    }
    color += repo.leads.length;
    for (const row of rows.values()) {
      const parent = rows.get(row.lead.parentId);
      const t = row.lead.merged;
      if (!parent || parent === row || !t || t < view.from || t > view.to) continue;
      const end = x(t), start = Math.max(left, end - 32);
      const a = row.y + 15, b = parent.y + 15;
      parts.push(`<path class="merge ${row.cls}" d="M${start},${a} C${end},${a} ${start},${b} ${end},${b}"/>
        <circle class="accent ${row.cls}" cx="${end}" cy="${b}" r="3"/>`);
    }
    y += 6;
  }
  for (const t of view.ticks) {
    if (width < 340 && t % (10 * MIN)) continue;
    lines.push(`<line x1="${x(t)}" x2="${x(t)}" y1="24" y2="${y}"/>
      <text x="${x(t)}" y="15" text-anchor="middle" class="sub mono">${fmt(t)}</text>`);
  }
  if (view.follow) parts.push(`<line x1="${x(now)}" x2="${x(now)}" y1="22" y2="${y}" class="now"/>
    <circle cx="${x(now)}" cy="22" r="3" class="now"/>`);
  el.innerHTML = `<svg height="${y}">${lines.join('')}${parts.join('')}</svg>`;
}

function renderAlerts() {
  function render(alert) {
    const { repo, lead, worker, event, code, reason, at } = alert;
    const id = event ? JSON.stringify(['event', repo.ref.repo, event.event_id ?? event, code, alert.session_id])
      : worker?.id ?? lead?.id ?? JSON.stringify([repo.ref.repo, code]);
    if (event || !lead) nodes.set(id, alert);
    return `<button data-select="${escape(id)}" data-at="${at ?? ''}" class="${alerts.active.includes(alert) ? 'danger' : ''}">
      <b>${escape(repo.ref.repo_name)} · ${escape(worker?.title ?? lead?.title ?? event?.action ?? '控制状态')}</b>
      <small>${fmt(at)} · ${code} · ${escape(reason)}</small></button>`;
  }
  byId('count').textContent = alerts.active.length + ' 项';
  byId('alerts').innerHTML = alerts.active.map(render).join('') || '<p>暂无硬告警</p>';
  byId('history').hidden = !alerts.closed.length;
  byId('history').querySelector('summary').textContent = '已闭合历史告警 · ' + alerts.closed.length;
  byId('closed').innerHTML = alerts.closed.map(render).join('');
}

function leadSummary(lead) {
  const phases = lead.phases.map(p => pill(`${p.label} · ${span(p)}`)).join('');
  function group(title, workers) {
    const chips = workers.map(w => `<button class="${active.has(w) ? 'danger' : ''}" data-select="${escape(w.id)}">
      ${kinds[w.kind]} · ${escape(w.title)}${w.live ? ' · 运行中' : ''}</button>`).join('');
    return `<div><p>${escape(title)}</p><div class="line">${chips}</div></div>`;
  }
  const waves = lead.runs.map(run => group(`Wave · ${run.run_id} · ${run.goal}（${run.ready_slices}/${run.total_slices}）`,
    lead.workers.filter(w => w.run === run)));
  const others = lead.workers.filter(w => !w.run);
  if (others.length) waves.push(group('读工兵、审查与未绑定批次的回合', others));
  return `<div class="stats">${stat('最近活动', fmt(lead.last || null))}${stat('协调器', lead.branch?.coordinator)}
    ${stat('开放租约', lead.leases.length)}${stat('工兵与审查', lead.workers.length)}</div>
    <div class="line">${phases}${lead.merged ? pill('已合入 · ' + fmt(lead.merged)) : ''}</div>${waves.join('')}`;
}

function workerSummary(worker, now) {
  const { data, live, start, end, kind } = worker;
  const duration = start == null ? null : Math.max(0, Math.round(((end ?? now) - start) / 1000)) + ' 秒';
  const metrics = [
    ['类型', kinds[kind]], ['沙箱', live?.sandbox], ['时间', span(worker)], ['耗时', duration], ['轮次', data.round],
    ['子线程', live?.subagent_spawns ?? data.subagent_spawns], ['退出码', data.exit_code], ['围栏通过', data.fence_ok],
    ['验测通过', data.verify_ok], ['验测原因', data.verify_reason],
    ['账本事件', data.event_id], ['审批拒绝', data.approval_red], ['拦截规则', data.denial_rules?.join(' · ') || null],
    ['含假设', data.has_assumptions == null ? null : data.has_assumptions ? '是' : '否'],
    ['缓存命中', data.cache_hit_rate == null ? null : (100 * data.cache_hit_rate).toFixed(1) + '%'],
    ['上下文压缩', data.compaction_count], ['服务档位重试', data.tier_retries], ['审查模式', data.mode], ['裁决', data.verdict],
    ['意图对齐', data.intent_aligned], ['审查提交', data.reviewed_sha], ['会话', data.session_id ?? live?.session_id],
    ['最近工具', live?.last_tool_kind], ['步数', live?.step_count], ['策略', data.policy_id],
  ];
  return `<div class="stats">${metrics.filter(([, value]) => value != null).map(pair => stat(...pair)).join('')}</div>`;
}

function summary(now) {
  const node = nodes.get(selected);
  if (!node) {
    byId('summary').innerHTML = '<h2>节点详情</h2><p>选择队长、工兵或告警，查看阶段、批次与轨迹。</p>';
    return;
  }
  const { repo, lead, worker, event } = node;
  const crumb = `<span class="sub">L1 · ${escape(repo.ref.repo_name)}</span>`;
  if (!event && !lead) {
    byId('summary').innerHTML = crumb + '<h3>' + escape(node.reason) + '</h3>';
    return;
  }
  if (event) {
    byId('summary').innerHTML = `${crumb}<h3>${escape(node.reason)}</h3>
      <div class="stats">${stat('账本事件', event.event_id)}${stat('来源', event.component)}${stat('会话', node.session_id)}
        ${stat('动作', event.action)}${stat('时间', event.ts)}${stat('退出码', event.exit_code)}
        ${stat('审批拒绝', event.approval_red)}${stat('拦截规则', event.denial_rules?.join(' · '))}</div>`;
    return;
  }
  const path = worker ? ` › <button data-select="${escape(lead.id)}">${escape(lead.title)}</button>
    ${worker.run ? ' › Wave · ' + escape(worker.run.run_id) : ''} › ${escape(worker.title)}` : '';
  const status = active.has(worker ?? lead) ? '硬告警' : closed.has(worker) ? '已闭合' : worker?.live ? '运行中' : '';
  byId('summary').innerHTML = `<div class="line">${crumb}${path}</div>
    <div class="line"><h3>${escape(worker?.title ?? lead.title)}</h3>${status ? pill(status) : ''}</div>
    ${worker ? workerSummary(worker, now) : leadSummary(lead)}`;
}

function detailContent(data) {
  const note = data.truncated ? '<p>来源已标记内容不完整</p>' : '';
  if (data.report != null) return '<pre>' + escape(data.report) + '</pre>' + note;
  if (data.steps) return data.steps.map(step => `<div class="step"><small>${escape(step.ts)} · ${escape(step.kind)}
    ${escape(step.status ?? '')}</small>${escape(step.summary)}</div>`).join('') + note || '<p>暂无步进记录</p>';
  return `<p>切片意图</p><pre>${escape(data.intent)}</pre><p>结果</p><pre>${escape(data.summary)}</pre>
    ${data.assumptions?.length ? '<p>假设</p><pre>' + escape(data.assumptions.join('\n')) + '</pre>' : ''}`;
}

function details() {
  pending?.abort();
  const box = byId('detail');
  box.replaceChildren();
  box.scrollTop = 0;
  const node = nodes.get(selected);
  if (!node) return;
  const { repo, lead, worker } = node;
  async function load(key) {
    pending?.abort();
    pending = new AbortController();
    const { signal } = pending;
    box.textContent = '正在读取 ' + key;
    try {
      const response = await fetch('/api/detail?' + new URLSearchParams({ repo: repo.ref.repo, key }), { signal });
      if (!response.ok) {
        if (!signal.aborted) box.textContent = '详情读取失败 · HTTP ' + response.status;
        return;
      }
      const data = await response.json();
      if (!signal.aborted) box.innerHTML = `<small>${escape(key)}</small>` + detailContent(data);
    } catch {
      if (!signal.aborted) box.textContent = '无法读取详情，请检查本地连接。';
    }
  }
  if (node.event || !lead) {
    if (node.session_id) load('codex:' + node.session_id);
    return;
  }
  if (!worker) {
    if (lead.branch?.agy_lead_session_id) load('agy:' + lead.branch.agy_lead_session_id);
    else box.textContent = '没有绑定 AGY 会话。';
    return;
  }
  if (worker.data.verdict) {
    const { detail_id, round } = worker.data;
    if (detail_id) load(`review:${detail_id}/${round}`);
    else box.textContent = '本轮没有可读取的审查报告。';
    return;
  }
  const session = worker.data.session_id ?? worker.live?.session_id;
  const slice = worker.run && 'slice:' + worker.run.run_id + '/' + worker.data.slice_id;
  if (session && slice) {
    const controls = document.createElement('div');
    controls.className = 'seg';
    controls.innerHTML = '<button>步进轨迹</button><button>切片与假设</button>';
    controls.firstChild.onclick = () => load('codex:' + session);
    controls.lastChild.onclick = () => load(slice);
    box.before(controls);
    controls.id = 'detail-tabs';
  }
  if (session) load('codex:' + session);
  else if (slice) load(slice);
  else box.textContent = '快照未提供会话 ID。';
}

function select(id) {
  selected = id;
  byId('detail-tabs')?.remove();
  summary(Date.now());
  details();
}

function refresh() {
  const now = Date.now();
  model = sessions(repoFrame.repos, poolFrame.pool, poolFrame.at, now);
  nodes.clear();
  for (const repo of model.repos) {
    for (const lead of repo.leads) {
      nodes.set(lead.id, { repo, lead });
      for (const worker of lead.workers) nodes.set(worker.id, { repo, lead, worker });
    }
  }
  alerts = diagnose(model.repos);
  active = new Set(alerts.active.map(a => a.worker ?? a.lead));
  closed = new Set(alerts.closed.map(a => a.worker));
  const liveWindowActive = hasWindowActivity(model.repos, viewport(now, now));
  if (liveWindowActive && autoAnchored) {
    autoAnchored = false;
    viewEnd = null;
  } else if (!liveWindowActive && viewEnd == null && !pinnedNow) {
    const latest = Math.max(0, ...model.repos.flatMap(r => r.leads.flatMap(l => [
      ...l.phases.map(p => p.end ?? p.start),
      ...l.workers.map(w => w.end ?? w.start),
    ].filter(t => t != null))));
    if (latest > 0 && now - latest <= HISTORY) {
      viewEnd = Math.min(now, latest + 2 * MIN);
      autoAnchored = true;
    }
  }
  header();
  renderAlerts();
  if (!nodes.has(selected)) select(null);
  else summary(now);
  if (!drag) drawTimeline(now);
}

function move(end) {
  const now = Date.now();
  const next = viewport(now, end);
  viewEnd = next.follow ? null : next.to;
  drawTimeline(now);
}

const step = WINDOW_MIN / 2;
byId('back').textContent = '◀ ' + step + ' 分钟';
byId('forward').textContent = step + ' 分钟 ▶';
byId('back').onclick = () => { autoAnchored = false; pinnedNow = false; move(view.to - WINDOW / 2); };
byId('forward').onclick = () => {
  autoAnchored = false;
  pinnedNow = false;
  move(view.to + WINDOW / 2 >= Date.now() - MIN / 4 ? Infinity : view.to + WINDOW / 2);
};
byId('now').onclick = () => { pinnedNow = true; autoAnchored = false; move(Infinity); };

function activate(target) {
  if (!target) return;
  const { toggle, select: id, at } = target.dataset;
  if (toggle) {
    if (expanded.has(toggle)) expanded.delete(toggle);
    else expanded.add(toggle);
  } else if (id) {
    select(id);
    const node = nodes.get(id);
    if (at) {
      autoAnchored = false;
      pinnedNow = false;
      return move(Number(at) + WINDOW / 2);
    } else if (node?.lead && !node.worker && layout(node.lead, view, expanded.has(node.lead.id)).idle && node.lead.last > 0) {
      autoAnchored = false;
      pinnedNow = false;
      return move(Math.min(Date.now(), node.lead.last + 2 * MIN));
    }
  }
  drawTimeline(Date.now());
}

const timeline = byId('timeline');
document.addEventListener('click', e => {
  if (!timeline.contains(e.target) || e.detail === 0) activate(e.target.closest('[data-select], [data-toggle]'));
});
timeline.addEventListener('keydown', e => {
  if (e.key === 'Enter' || e.key === ' ') {
    e.preventDefault();
    activate(e.target.closest('.hit'));
  }
});
timeline.addEventListener('wheel', e => {
  const delta = Math.abs(e.deltaX) > Math.abs(e.deltaY) ? e.deltaX : e.shiftKey ? e.deltaY : 0;
  if (!delta || !width) return;
  e.preventDefault();
  autoAnchored = false;
  pinnedNow = false;
  move(pan(view.to, delta * (e.deltaMode === 1 ? 16 : e.deltaMode === 2 ? width : 1), width));
}, { passive: false });

for (const el of [timeline, byId('mini')]) {
  el.onpointerdown = event => {
    if (event.button !== 0 || drag) return;
    el.setPointerCapture(event.pointerId);
    drag = { id: event.pointerId, x: event.clientX, y: event.clientY, end: view.to, hit: event.target.closest('.hit') };
    if (el !== timeline) el.onpointermove(event);
  };
  el.onpointermove = event => {
    if (drag?.id !== event.pointerId) return;
    if (el !== timeline) {
      autoAnchored = false;
      pinnedNow = false;
      const rect = el.getBoundingClientRect();
      move(jump(Date.now(), (event.clientX - rect.left) / rect.width));
    } else {
      const dx = drag.x - event.clientX;
      if (Math.hypot(dx, event.clientY - drag.y) > 4) drag.moved = true;
      if (drag.moved && width) {
        autoAnchored = false;
        pinnedNow = false;
        move(pan(drag.end, dx, width));
      }
    }
  };
  el.onpointerup = event => {
    if (drag?.id !== event.pointerId) return;
    if (el === timeline && !drag.moved && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) <= 4) activate(drag.hit);
    drag = null;
  };
  el.onlostpointercapture = event => {
    if (drag?.id === event.pointerId) drag = null;
  };
}

const stream = new EventSource('/api/stream');
stream.onopen = () => { byId('connection').textContent = '只读 · 实时'; };
stream.onerror = () => { byId('connection').textContent = '只读 · 连接中断，正在重连'; };
stream.addEventListener('pool', event => { poolFrame = JSON.parse(event.data); refreshVisible(); });
stream.addEventListener('repos', event => { repoFrame = JSON.parse(event.data); refreshVisible(); });
window.addEventListener('resize', () => drawTimeline(Date.now()));
refresh();
function refreshVisible() {
  if (!document.hidden) refresh();
}
document.addEventListener('visibilitychange', refreshVisible);
setInterval(refreshVisible, 60 * 1000);
setInterval(() => { if (!document.hidden && !drag) drawTimeline(Date.now()); }, 1000);
