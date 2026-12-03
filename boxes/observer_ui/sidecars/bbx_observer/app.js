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

function renderRows(id, rows, labelFor, detailFor, timeFor) {
  const list = byId(id);
  list.replaceChildren();
  if (!rows.length) {
    const empty = document.createElement('li');
    empty.textContent = '暂无记录';
    empty.className = 'empty';
    list.append(empty);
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
let atlasSelection = null;
let openingAtlas = false;

function renderAtlas(atlas, uri) {
  if (atlasSelection?.uri !== uri || atlasSelection?.atlas.version_id !== atlas?.version_id) {
    atlasState.textContent = '';
  }
  atlasSelection = atlas ? { atlas, uri } : null;
  byId('atlas').hidden = !atlas;
  if (!atlas) return;

  const { mode, checked_oid: checked, head_oid: head, summary, modules, violations } = atlas;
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

  const violationCounts = new Map();
  for (const { subject_id: subject } of violations) {
    violationCounts.set(subject, (violationCounts.get(subject) ?? 0) + 1);
  }
  const ranked = modules.map((module) => ({
    module,
    count: violationCounts.get(module.module_id) ?? module.violation_count ?? 0,
  })).sort((left, right) => right.count - left.count);
  const list = byId('atlas-modules');
  list.replaceChildren();
  for (const { module, count } of ranked) {
    const item = document.createElement('li');
    const label = document.createElement('strong');
    const detail = document.createElement('span');
    label.textContent = module.label || module.module_id;
    detail.textContent = count ? `${count} 项违规` : `${module.export_count ?? 0} 个导出`;
    if (count) item.dataset.violation = 'true';
    item.append(label, detail);
    list.append(item);
  }
}

async function openAtlas(variant) {
  if (!atlasSelection || openingAtlas) return;
  const { atlas, uri } = atlasSelection;
  const versionId = atlas.version_id;
  openingAtlas = true;
  atlasState.textContent = '正在读取架构地图';
  try {
    const reply = await read('/api/atlas-html', { workspaceUri: uri, variant, versionId });
    if (atlasSelection?.uri !== uri || atlasSelection?.atlas.version_id !== versionId) return;
    if (reply.versionId !== versionId || reply.variant !== variant) throw new Error('Atlas selection changed');
    const heading = variant === 'delta' ? '黑盒架构地图 · 增量对比' : '黑盒架构地图';
    byId('atlas-viewer-heading').textContent = heading;
    atlasFrame.title = heading;
    atlasFrame.srcdoc = reply.html.replace(/^(\s*<!doctype html\s*>)?/i, `$&${atlasFramePolicy}`);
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
byId('atlas-copy').addEventListener('click', async () => {
  if (!atlasSelection) return;
  try {
    await navigator.clipboard.writeText(atlasSelection.atlas.steward_cmd);
    atlasState.textContent = '已复制 CLI 命令';
  } catch {
    atlasState.textContent = '无法复制 CLI 命令';
  }
});
byId('atlas-close').addEventListener('click', () => atlasViewer.close());
atlasViewer.addEventListener('cancel', (event) => {
  event.preventDefault();
  if (document.activeElement !== atlasFrame) atlasViewer.close();
});
atlasViewer.addEventListener('close', () => atlasFrame.removeAttribute('srcdoc'));

let pollingPool = false;
async function refreshPool() {
  if (pollingPool) return;
  pollingPool = true;
  const state = byId('pool-state');
  try {
    const { pool } = await read('/api/pool-live');
    state.textContent = pool.stopping ? '正在停止' : pool.running ? '运行中' : '未运行';
    state.dataset.state = pool.running && !pool.stopping ? 'live' : 'idle';
    byId('active-turns').textContent = pool.active_turns ?? '—';
    byId('throughput').textContent = Number.isFinite(pool.recent_tok_per_sec)
      ? pool.recent_tok_per_sec.toFixed(1) : '—';
    byId('cache-rate').textContent = Number.isFinite(pool.cache_hit_rate)
      ? pool.cache_hit_rate.toLocaleString(undefined, { style: 'percent', maximumFractionDigits: 1 }) : '—';
  } catch {
    state.textContent = '运行池状态不可用';
    state.dataset.state = 'error';
    for (const id of ['active-turns', 'throughput', 'cache-rate']) byId(id).textContent = '—';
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
    renderAtlas(status?.atlas, uri);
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
    renderAtlas(null, '');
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
