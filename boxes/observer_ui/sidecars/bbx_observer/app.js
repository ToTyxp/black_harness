const byId = (id) => document.getElementById(id);
const sidecar = window.sidecar;
const request = sidecar?.fetch ? sidecar.fetch.bind(sidecar) : window.fetch.bind(window);

async function read(path, data = {}) {
  const response = await request(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(data),
  });
  if (!response.ok) throw new Error('Query failed');
  const reply = await response.json();
  if (!reply.ok) throw new Error(reply.error);
  return reply;
}

async function workspaceUri() {
  const uris = typeof sidecar?.getWorkspaceUris === 'function'
    ? await sidecar.getWorkspaceUris()
    : sidecar?.workspaceUris;
  return Array.isArray(uris) && typeof uris[0] === 'string' ? uris[0] : '';
}

function setActiveTab(name) {
  for (const tab of document.querySelectorAll('.tab')) {
    const active = tab.dataset.tab === name;
    tab.classList.toggle('is-active', active);
    tab.setAttribute('aria-selected', String(active));
  }
  byId('panel-atlas').hidden = name !== 'atlas';
  byId('panel-runtime').hidden = name !== 'runtime';
}

for (const tab of document.querySelectorAll('.tab')) {
  tab.addEventListener('click', () => setActiveTab(tab.dataset.tab));
}

function renderRows(id, rows, labelFor, detailFor, timeFor) {
  const list = byId(id);
  list.replaceChildren();
  if (!rows.length) {
    const empty = document.createElement('li');
    empty.textContent = '暂无记录';
    empty.className = 'empty';
    list.append(empty);
    return;
  }
  for (const row of rows) {
    const item = document.createElement('li');
    const label = document.createElement('strong');
    const detail = document.createElement('span');
    const timestamp = document.createElement('time');
    label.textContent = labelFor(row) || '—';
    detail.textContent = detailFor(row) || '';
    const date = new Date(timeFor(row) || '');
    if (Number.isFinite(date.valueOf())) {
      timestamp.dateTime = date.toISOString();
      timestamp.textContent = date.toLocaleString();
    }
    item.append(label, detail, timestamp);
    list.append(item);
  }
}

const atlasViewer = byId('atlas-viewer');
const atlasFrame = byId('atlas-frame');
const atlasState = byId('atlas-state');
// Archify is self-contained. Its inline scripts and nested delta srcdoc frames run without network access.
const atlasFramePolicy = `<meta http-equiv="Content-Security-Policy" content="default-src 'none'; `
  + `script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-src 'self'; child-src 'self'; `
  + `img-src data: blob:; font-src data:; base-uri 'none'">`;
const ATLAS_MODE_LABELS = {
  llm_enriched: '已评注 (LLM)',
  deterministic: '实证骨架',
};
const LAYER_LABELS = {
  assembly: '总装',
  boxes: '黑盒',
  contracts: '契约',
  vocab: '语汇',
};
let atlasSelection = null;
let openingAtlas = false;

function injectFrameCsp(html) {
  if (/<head(?:\s[^>]*)?>/i.test(html)) {
    return html.replace(/<head(?:\s[^>]*)?>/i, (tag) => `${tag}\n${atlasFramePolicy}`);
  }
  return `${atlasFramePolicy}${html}`;
}

function renderAtlas(atlas, uri, hasWorkspace) {
  if (atlasSelection?.uri !== uri || atlasSelection?.atlas.version_id !== atlas?.version_id) {
    atlasState.textContent = '';
  }
  atlasSelection = atlas ? { atlas, uri } : null;
  byId('atlas').hidden = !atlas;
  byId('atlas-empty').hidden = Boolean(atlas);
  if (!atlas) {
    byId('atlas-empty-text').textContent = hasWorkspace
      ? '当前工作区尚未启用或生成黑盒架构地图。'
      : '当前会话未关联工作区。';
    return;
  }

  const { mode, checked_oid: checked, head_oid: head, summary, modules, violations, reviews = {} } = atlas;
  byId('atlas-mode').textContent = ATLAS_MODE_LABELS[mode] || mode || '—';
  byId('atlas-head').textContent = typeof head === 'string' && head ? head.slice(0, 12) : '—';
  byId('atlas-unchanged').hidden = !checked || !head || checked === head;
  byId('atlas-module-count').textContent = summary?.module_count ?? modules.length;
  byId('atlas-violation-count').textContent = summary?.violation_count ?? violations.length;
  byId('atlas-wide-count').textContent = summary?.wide_surface_count ?? modules.filter(({ flags }) => (
    Array.isArray(flags) && (flags.includes('wide_surface') || flags.includes('wide-surface'))
  )).length;
  byId('atlas-latest').disabled = !atlas.html_available;
  byId('atlas-delta').hidden = !atlas.delta_available;
  byId('atlas-copy-path').hidden = !atlas.html_path;

  const violWrap = byId('atlas-violations-wrap');
  const violList = byId('atlas-violations');
  violList.replaceChildren();
  violWrap.hidden = violations.length === 0;
  for (const v of violations) {
    const li = document.createElement('li');
    li.textContent = `[${v.rule_id || 'violation'}] ${v.message || v.subject_id || ''}`;
    violList.append(li);
  }

  const violationCounts = new Map();
  for (const { subject_id: subject } of violations) {
    violationCounts.set(subject, (violationCounts.get(subject) ?? 0) + 1);
  }
  const ranked = modules.map((module) => ({
    module,
    count: violationCounts.get(module.module_id) ?? module.violation_count ?? 0,
  })).sort((left, right) => {
    if (right.count !== left.count) return right.count - left.count;
    return (right.module.export_count ?? 0) - (left.module.export_count ?? 0);
  });

  const container = byId('atlas-modules');
  const openIds = new Set(
    Array.from(container.querySelectorAll('details[open]')).map((el) => el.dataset.moduleId),
  );
  container.replaceChildren();
  for (const { module, count } of ranked) {
    const card = document.createElement('details');
    card.className = 'module-card';
    card.dataset.moduleId = module.module_id;
    if (count) card.dataset.violation = 'true';
    if (openIds.has(module.module_id)) card.open = true;

    const summaryEl = document.createElement('summary');
    const titleWrap = document.createElement('span');
    titleWrap.className = 'module-title';
    const layerPill = document.createElement('span');
    layerPill.className = 'pill';
    layerPill.textContent = LAYER_LABELS[module.layer] || module.layer || '模块';
    const label = document.createElement('strong');
    label.textContent = module.label || module.module_id;
    titleWrap.append(layerPill, label);

    const metaWrap = document.createElement('span');
    metaWrap.className = 'module-meta';
    const badge = document.createElement('span');
    const flags = Array.isArray(module.flags) ? module.flags : [];
    const isWide = flags.includes('wide_surface') || flags.includes('wide-surface');
    if (count) {
      badge.className = 'pill pill-danger';
      badge.textContent = `${count} 违规`;
    } else if (isWide) {
      badge.className = 'pill pill-warn';
      badge.textContent = `${module.export_count ?? 0} 接口 · 宽`;
    } else {
      badge.className = 'pill';
      badge.textContent = `${module.export_count ?? 0} 接口`;
    }
    metaWrap.append(badge);
    summaryEl.append(titleWrap, metaWrap);

    const body = document.createElement('div');
    body.className = 'module-body';

    const review = reviews?.[module.module_id];
    if (review && typeof review === 'object') {
      const reviewBox = document.createElement('div');
      reviewBox.className = 'module-review';
      for (const [labelText, value] of [
        ['定位', review.verdict],
        ['接口', review.interface_comment],
        ['拓扑', review.topology_comment],
      ]) {
        if (!value) continue;
        const p = document.createElement('p');
        const k = document.createElement('span');
        k.className = 'review-label';
        k.textContent = `${labelText}:`;
        p.append(k, document.createTextNode(String(value)));
        reviewBox.append(p);
      }
      if (reviewBox.childElementCount) body.append(reviewBox);
    }

    const symbols = Array.isArray(module.symbols) ? module.symbols : [];
    if (symbols.length) {
      const symList = document.createElement('ul');
      symList.className = 'symbol-list';
      for (const sym of symbols.slice(0, 40)) {
        const li = document.createElement('li');
        const kind = document.createElement('span');
        kind.className = 'symbol-kind';
        kind.textContent = sym.kind || 'sym';
        li.append(kind, document.createTextNode(sym.signature || sym.name || ''));
        symList.append(li);
      }
      if (symbols.length > 40) {
        const more = document.createElement('li');
        more.textContent = `… 其余 ${symbols.length - 40} 个符号请在完整地图查看`;
        symList.append(more);
      }
      body.append(symList);
    } else {
      const none = document.createElement('p');
      none.className = 'empty';
      none.textContent = '无公开导出符号（顶层入口或声明式模块）';
      body.append(none);
    }

    card.append(summaryEl, body);
    container.append(card);
  }
}

async function copyText(text, okMsg) {
  try {
    await navigator.clipboard.writeText(text);
    atlasState.textContent = okMsg;
  } catch {
    atlasState.textContent = '剪贴板不可用';
  }
}

async function openAtlas(variant) {
  if (!atlasSelection || openingAtlas) return;
  const { atlas, uri } = atlasSelection;
  const versionId = atlas.version_id;
  openingAtlas = true;
  atlasState.textContent = '正在读取架构地图…';
  try {
    const reply = await read('/api/atlas-html', { workspaceUri: uri, variant, versionId });
    if (atlasSelection?.uri !== uri || atlasSelection?.atlas.version_id !== versionId) return;
    if (reply.versionId !== versionId || reply.variant !== variant) throw new Error('Atlas selection changed');
    const heading = variant === 'delta' ? '黑盒架构地图 · 增量对比' : '黑盒架构地图';
    byId('atlas-viewer-heading').textContent = heading;
    atlasFrame.title = heading;
    atlasFrame.srcdoc = injectFrameCsp(reply.html);
    atlasViewer.showModal();
    atlasState.textContent = '';
  } catch {
    if (atlasSelection?.uri === uri && atlasSelection?.atlas.version_id === versionId) {
      atlasState.textContent = '架构地图暂不可用，请刷新后重试';
    }
  } finally {
    openingAtlas = false;
  }
}

byId('atlas-latest').addEventListener('click', () => void openAtlas('latest'));
byId('atlas-delta').addEventListener('click', () => void openAtlas('delta'));
byId('atlas-copy').addEventListener('click', () => {
  if (atlasSelection?.atlas.steward_cmd) {
    void copyText(atlasSelection.atlas.steward_cmd, '已复制刷新命令');
  }
});
for (const btnId of ['atlas-copy-path', 'atlas-viewer-copy-path']) {
  byId(btnId).addEventListener('click', () => {
    if (atlasSelection?.atlas.html_path) {
      void copyText(atlasSelection.atlas.html_path, '已复制地图 HTML 路径，可直接用浏览器打开宽屏查看');
    }
  });
}
byId('atlas-close').addEventListener('click', () => atlasViewer.close());
atlasViewer.addEventListener('cancel', (event) => {
  event.preventDefault();
  if (document.activeElement !== atlasFrame) atlasViewer.close();
});
atlasViewer.addEventListener('close', () => atlasFrame.removeAttribute('srcdoc'));

function renderLiveTurns(turns) {
  const list = byId('live-turns');
  list.replaceChildren();
  byId('live-turns-wrap').hidden = turns.length === 0;
  for (const turn of turns) {
    const row = document.createElement('li');
    const details = document.createElement('dl');
    for (const [label, value] of [
      ['会话', turn.session_id],
      ['回合', turn.turn_id],
      ['步数', turn.step_count],
      ['耗时', Number.isFinite(turn.elapsed_sec) ? `${turn.elapsed_sec.toFixed(1)} 秒` : null],
      ['最近工具', turn.last_tool_kind],
      ['推理强度', turn.effort],
      ['子代理', turn.subagent_spawns],
      ['tok/s', Number.isFinite(turn.tok_per_sec) ? turn.tok_per_sec.toFixed(1) : null],
    ]) {
      if (value == null) continue;
      const metric = document.createElement('div');
      const name = document.createElement('dt');
      const reading = document.createElement('dd');
      name.textContent = label;
      reading.textContent = value;
      metric.append(name, reading);
      details.append(metric);
    }
    row.append(details);
    list.append(row);
  }
}

let pollingPool = false;
async function refreshPool() {
  if (pollingPool) return;
  pollingPool = true;
  const state = byId('pool-state');
  const pill = byId('pool-pill');
  try {
    const { pool } = await read('/api/pool-live');
    const text = pool.stopping ? '正在停止' : pool.running ? '运行中' : '未运行';
    const dataState = pool.running && !pool.stopping ? 'live' : 'idle';
    state.textContent = text;
    state.dataset.state = dataState;
    pill.textContent = `热池 · ${text}`;
    pill.dataset.state = dataState;
    byId('active-turns').textContent = pool.active_turns ?? '—';
    byId('throughput').textContent = Number.isFinite(pool.recent_tok_per_sec)
      ? pool.recent_tok_per_sec.toFixed(1) : '—';
    byId('cache-rate').textContent = Number.isFinite(pool.cache_hit_rate)
      ? pool.cache_hit_rate.toLocaleString(undefined, { style: 'percent', maximumFractionDigits: 1 }) : '—';
    renderLiveTurns(pool.live_turns ?? []);
  } catch {
    state.textContent = '状态不可用';
    state.dataset.state = 'error';
    pill.textContent = '热池 · 离线';
    pill.dataset.state = 'error';
    for (const id of ['active-turns', 'throughput', 'cache-rate']) byId(id).textContent = '—';
    renderLiveTurns([]);
  } finally {
    pollingPool = false;
  }
}

let pollingLedger = false;
async function refreshLedger() {
  if (pollingLedger) return;
  pollingLedger = true;
  const state = byId('workspace-state');
  const ledger = byId('ledger');
  try {
    const uri = await workspaceUri();
    const { status } = await read('/api/status', { workspaceUri: uri });
    renderAtlas(status?.atlas, uri, Boolean(uri));
    if (status) {
      renderRows(
        'runs',
        status.runs,
        (row) => row.goal || row.run_id,
        (row) => Number.isInteger(row.total_slices) && row.total_slices > 0
          ? `${row.staged_slices ?? 0}/${row.total_slices} · ${row.last_event}`
          : row.last_event,
        (row) => row.updated_at,
      );
      renderRows('merges', status.merges, (row) => row.target_ref, (row) => row.verified_sha?.slice(0, 12),
        (row) => row.merged_at);
      renderRows('events', status.events, (row) => row.action,
        (row) => row.is_anomaly ? row.anomaly_type : row.component, (row) => row.ts);
    }
    ledger.hidden = !status;
    state.textContent = status ? '' : '当前会话未关联工作区';
  } catch {
    renderAtlas(null, '', false);
    ledger.hidden = true;
    state.textContent = '工作区账本暂不可用';
  } finally {
    pollingLedger = false;
  }
}

function refresh() {
  void refreshPool();
  void refreshLedger();
}

byId('refresh').addEventListener('click', refresh);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refresh();
});
setInterval(() => { if (!document.hidden) void refreshPool(); }, 3000);
setInterval(() => { if (!document.hidden) void refreshLedger(); }, 12000);
refresh();
