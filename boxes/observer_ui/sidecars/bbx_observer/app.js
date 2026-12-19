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
    return;
  }
  for (const row of rows) {
    const item = document.createElement('li');
    const label = document.createElement('strong');
    const detail = document.createElement('span');
    label.textContent = labelFor(row) || '—';
    detail.textContent = detailFor(row) || '';
    item.append(label, detail);
    const date = timeFor && new Date(timeFor(row) || '');
    if (date && Number.isFinite(date.valueOf())) {
      const timestamp = document.createElement('time');
      timestamp.dateTime = date.toISOString();
      timestamp.textContent = date.toLocaleString();
      item.append(timestamp);
    }
    list.append(item);
  }
}

function formatScope(scope) {
  if (!scope?.length) return '—';
  return scope.slice(0, 3).join('、') + (scope.length > 3 ? ` 等 ${scope.length} 项` : '');
}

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
  } catch (error) {
    const unreachable = error.message === 'POOL_UNREACHABLE';
    state.textContent = unreachable ? '热池失联' : '状态不可用';
    state.dataset.state = 'error';
    pill.textContent = unreachable ? '热池 · 失联' : '热池 · 离线';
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
    if (status) {
      renderRows('usage', status.usage ?? [],
        (row) => `${row.provider} · ${row.count} 次`,
        (row) => [
          `输入 ${row.input_tokens ?? '—'}`, `缓存读取 ${row.cached_input_tokens ?? '—'}`,
          `输出 ${row.output_tokens ?? '—'}`, `推理 ${row.reasoning_tokens ?? '—'}`,
          `耗时 ${row.duration_ms == null ? '—' : row.duration_ms + ' ms'}`,
        ].join(' · '));
      renderRows('delegations', status.delegations ?? [],
        (row) => [[row.parent_branch, row.child_branch].filter(Boolean).join(' → '),
          row.delegation_id, row.generation == null ? '' : `第 ${row.generation} 代`, row.state].filter(Boolean).join(' · '),
        (row) => [
          `写入范围 X：${formatScope(row.write_scope)}`,
          `在途子工兵 ${row.open_child_leases ?? '—'}（其中 UNKNOWN ${row.unknown_child_leases ?? '—'}）`,
          `冻结草稿 SHA：${row.frozen_draft_sha || '—'}`,
          `合并 OID：${row.merged_oid || '—'}`,
          `接管 OID：${row.takeover_oid || '—'}`,
        ].join(' · '));
      renderRows('leases', status.leases ?? [],
        (row) => [row.branch, row.run_id, row.slice_id, row.lease_id,
          row.generation == null ? '' : `第 ${row.generation} 代`].filter(Boolean).join(' · '),
        (row) => row.state);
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
    const corrupt = [
      ['运行记录', status?.corrupt_runs],
      ['合并记录', status?.corrupt_merges],
      ['委派记录', status?.corrupt_delegations],
      ['事件', status?.corrupt_events],
    ].filter(([, count]) => count > 0).map(([label, count]) => label + ' ' + count + ' 条');
    const warnings = [];
    if (status?.repo_error) warnings.push('Git 仓库状态不可用：' + status.repo_error);
    if (corrupt.length) warnings.push('已跳过损坏记录：' + corrupt.join('、'));
    state.textContent = status ? warnings.join('；') : '当前会话未关联工作区';
  } catch {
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
