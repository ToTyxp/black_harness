(() => {
  const POLL_MS = 5000;
  const LIVE_POLL_MS = 2000;
  const TABS = ['atlas', 'cmds', 'speed'];
  const ACTION_LABELS = {
    sol_worker_run: 'Sol',
    astra_worker_run: 'Astra',
    reviewer_run: 'Review',
    plan_audit_run: 'Plan',
    pool_probe: 'Probe',
  };
  const $ = (id) => document.getElementById(id);

  const state = {
    busy: false,
    activeTab: 'atlas',
    status: null,
    statusSeq: 0,
    inFlightRefresh: null,
    lastSpeedJson: '',
    netSpeed: null,
    netTesting: false,
    pollTimer: null,
    toastTimer: null,
  };

  function syncScheme() {
    const probe = document.createElement('span');
    probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #ffffff)';
    document.documentElement.appendChild(probe);
    const c = getComputedStyle(probe).color;
    probe.remove();
    const nums = (c.match(/[\d.]+/g) || []).map(Number);
    if (nums.length < 3) return;
    const scale = c.startsWith('color(') ? 1 : 255;
    const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
    const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
    const theme = lum < 0.5 ? 'dark' : 'light';
    if (document.documentElement.dataset.theme !== theme) {
      document.documentElement.dataset.theme = theme;
    }
  }
  syncScheme();
  new MutationObserver(syncScheme).observe(document.documentElement, {
    attributes: true,
    attributeFilter: ['style'],
  });

  function showToast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.classList.add('hidden');
    }, 2400);
  }

  async function resolveContextPayload() {
    const params = new URLSearchParams(location.search);
    const conversationId = window.sidecar?.conversationId || params.get('conversationId') || '';
    let workspaceUri = '';
    try {
      if (typeof window.sidecar?.getWorkspaceUris === 'function') {
        const uris = await Promise.resolve(window.sidecar.getWorkspaceUris());
        if (Array.isArray(uris) && uris[0]) workspaceUri = String(uris[0]);
      } else if (Array.isArray(window.sidecar?.workspaceUris) && window.sidecar.workspaceUris[0]) {
        workspaceUri = String(window.sidecar.workspaceUris[0]);
      }
    } catch {
      // ignore and fall back to backend transcript lookup
    }
    return { workspaceUri, conversationId };
  }

  async function postApi(path, extra = {}) {
    const ctx = await resolveContextPayload();
    const f = window.sidecar?.fetch ? window.sidecar.fetch.bind(window.sidecar) : fetch;
    const res = await f(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ...ctx, ...extra }),
    });
    if (!res.ok) throw new Error(`${path}: HTTP ${res.status}`);
    return res.json();
  }

  async function sendOrCopyCommand(cmd) {
    try {
      if (typeof window.sidecar?.agent?.sendMessage === 'function') {
        await Promise.resolve(window.sidecar.agent.sendMessage(cmd));
        showToast('已直接发入当前对话: ' + cmd);
        return;
      }
    } catch {
      // fall back to clipboard
    }
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(cmd);
      showToast('已复制指令: ' + cmd);
    } else {
      showToast('指令: ' + cmd);
    }
  }

  async function copyCommandOnly(cmd) {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(cmd);
      showToast('已复制到剪贴板: ' + cmd);
    }
  }

  function setTab(tab) {
    state.activeTab = tab;
    TABS.forEach((k) => {
      const active = k === tab;
      $('tabbtn-' + k).classList.toggle('active', active);
      $('tabbtn-' + k).setAttribute('aria-selected', active ? 'true' : 'false');
      $('panel-' + k).classList.toggle('hidden', !active);
    });
    if (tab === 'speed') {
      refreshStatus().finally(scheduleNextPoll);
    } else {
      scheduleNextPoll();
    }
  }

  function formatDuration(ms) {
    const val = Number(ms) || 0;
    if (val <= 0) return '--';
    if (val < 1000) return Math.round(val) + 'ms';
    const sec = val / 1000;
    if (sec < 60) return sec.toFixed(1) + 's';
    const totalSec = Math.round(sec);
    const min = Math.floor(totalSec / 60);
    const rem = totalSec % 60;
    return `${min}m ${rem}s`;
  }

  function formatTokens(n) {
    const val = Number(n) || 0;
    if (val >= 1000000) return (val / 1000000).toFixed(2) + 'M';
    if (val >= 1000) return (val / 1000).toFixed(1) + 'k';
    return String(Math.round(val));
  }

  function formatShortTime(ts) {
    if (!ts || typeof ts !== 'string') return '';
    const d = new Date(ts);
    if (Number.isNaN(d.getTime())) return '';
    const hh = String(d.getHours()).padStart(2, '0');
    const mm = String(d.getMinutes()).padStart(2, '0');
    return `${hh}:${mm}`;
  }

  function makeMetricBox(label, val, sub = '') {
    const box = document.createElement('div');
    box.className = 'metric-box';
    const l = document.createElement('div');
    l.className = 'metric-label';
    l.textContent = label;
    const v = document.createElement('div');
    v.className = 'metric-val';
    v.textContent = val;
    box.append(l, v);
    if (sub) {
      const s = document.createElement('div');
      s.className = 'metric-sub';
      s.textContent = sub;
      box.appendChild(s);
    }
    return box;
  }

  function ensureSpeedSections() {
    const root = $('panel-speed');
    if (!root) return { codexBox: null, netBox: null };
    let codexBox = $('speed-codex-box');
    let netBox = $('speed-net-box');
    if (!codexBox || !netBox) {
      root.replaceChildren();
      codexBox = document.createElement('div');
      codexBox.id = 'speed-codex-box';
      codexBox.className = 'panel';
      netBox = document.createElement('div');
      netBox.id = 'speed-net-box';
      netBox.className = 'panel';
      root.append(codexBox, netBox);
    }
    return { codexBox, netBox };
  }

  function renderNetSpeedCard() {
    const { netBox } = ensureSpeedSections();
    if (!netBox) return;
    netBox.replaceChildren();

    const netCard = document.createElement('div');
    netCard.className = 'item-card';
    const nHead = document.createElement('div');
    nHead.className = 'item-head';
    const nTitle = document.createElement('span');
    nTitle.className = 'mono-title';
    nTitle.textContent = '网络测速（手动）';
    const nBtn = document.createElement('button');
    nBtn.type = 'button';
    nBtn.className = 'ghost-btn';
    nBtn.textContent = state.netTesting ? '测速中…' : '开始测速';
    nBtn.disabled = state.netTesting;
    nBtn.addEventListener('click', () => runNetSpeedTest());
    nHead.append(nTitle, nBtn);
    netCard.appendChild(nHead);

    const ns = state.netSpeed;
    if (ns && ns.ok) {
      const nGrid = document.createElement('div');
      nGrid.className = 'metric-grid';
      nGrid.append(
        makeMetricBox('Ping (TTFB)', `${ns.ping_ms} ms`, ns.connect_ms ? `建连 ${ns.connect_ms} ms` : ''),
        makeMetricBox('下行速率', `${ns.down_mbps} Mbps`, ns.tested_at || ''),
      );
      netCard.appendChild(nGrid);
    } else if (ns && !ns.ok) {
      const err = document.createElement('div');
      err.className = 'muted-line';
      err.textContent = '测速失败（可能超时或当前网络不可达），可点击重试。';
      netCard.appendChild(err);
    } else {
      const tip = document.createElement('div');
      tip.className = 'muted-line';
      tip.textContent = '点击「开始测速」手动测试当前网络 Ping 与下行速率（平时零流量）。';
      netCard.appendChild(tip);
    }
    netBox.appendChild(netCard);
  }

  async function runNetSpeedTest() {
    if (state.netTesting) return;
    state.netTesting = true;
    renderNetSpeedCard();
    try {
      const res = await postApi('/api/net-speed');
      if (res?.ok && res.net_speed) {
        state.netSpeed = { ok: true, ...res.net_speed };
        showToast(`测速完成：${res.net_speed.down_mbps} Mbps · ${res.net_speed.ping_ms} ms`);
      } else {
        state.netSpeed = { ok: false, error: res?.error || 'NET_SPEED_FAILED' };
        showToast('网络测速失败，请检查网络连接');
      }
    } catch {
      state.netSpeed = { ok: false, error: 'REQUEST_FAILED' };
      showToast('请求网络测速失败');
    } finally {
      state.netTesting = false;
      renderNetSpeedCard();
    }
  }

  function renderSpeed(metrics) {
    const { codexBox, netBox } = ensureSpeedSections();
    if (!codexBox) return;
    if (netBox && !netBox.childElementCount) {
      renderNetSpeedCard();
    }

    const m = metrics || {};
    const snapshotJson = JSON.stringify(m);
    if (snapshotJson === state.lastSpeedJson && codexBox.childElementCount > 0) {
      return;
    }
    state.lastSpeedJson = snapshotJson;
    codexBox.replaceChildren();

    const liveTurns = Array.isArray(m.live_turns) ? m.live_turns : [];
    const summary = m.summary || {};
    const recentRuns = Array.isArray(m.recent_runs) ? m.recent_runs : [];
    const liveCount = Math.max(Number(m.live_count) || 0, liveTurns.length);
    const hasLive = liveCount > 0;
    const liveTps = hasLive
      ? (typeof m.live_tok_per_sec === 'number'
        ? m.live_tok_per_sec
        : liveTurns.reduce((acc, t) => acc + (Number(t.tok_per_sec) || 0), 0))
      : 0;

    // 1. Codex 吞吐主卡
    const heroCard = document.createElement('div');
    heroCard.className = 'item-card' + (hasLive ? ' live-card' : '');

    const heroHead = document.createElement('div');
    heroHead.className = 'item-head';
    const heroTitle = document.createElement('span');
    heroTitle.className = 'mono-title';
    heroTitle.textContent = 'Codex 吞吐测速';
    const poolPill = document.createElement('span');
    if (hasLive) {
      poolPill.className = 'pill ok';
      poolPill.textContent = `LIVE · ${liveCount} 在途`;
    } else if (m.pool_running) {
      poolPill.className = 'pill ok';
      poolPill.textContent = '常驻池就绪';
    } else {
      poolPill.className = 'pill';
      poolPill.textContent = '常驻池待机';
    }
    heroHead.append(heroTitle, poolPill);

    const heroRow = document.createElement('div');
    heroRow.className = 'speed-hero';
    const valEl = document.createElement('span');
    valEl.className = 'speed-value' + (hasLive ? ' live' : '');
    const latestTps = Number(summary.latest_tok_per_sec) || 0;
    const primaryTps = hasLive ? liveTps : latestTps;
    valEl.textContent = primaryTps > 0 ? primaryTps.toFixed(1) : '--';
    const unitEl = document.createElement('span');
    unitEl.className = 'speed-unit';
    unitEl.textContent = 'tok/s';
    heroRow.append(valEl, unitEl);

    const heroDesc = document.createElement('div');
    heroDesc.className = 'muted-line';
    if (hasLive) {
      heroDesc.textContent = '基于最近 usage 的在途累计均速（已扣除工具耗时，每 2s 动态刷新）';
    } else if (summary.sample_count > 0 && latestTps > 0) {
      heroDesc.textContent = `最近一次编队输出速率 · 近 ${summary.sample_count} 次统计`;
    } else if (summary.sample_count > 0) {
      heroDesc.textContent = `最近一次运行无输出测速 · 近 ${summary.sample_count} 次统计`;
    } else {
      heroDesc.textContent = '暂无编队运行记录，派发任务后将自动动态统计。';
    }

    const grid = document.createElement('div');
    grid.className = 'metric-grid';
    const avgVal = summary.avg_tok_per_sec > 0 ? `${summary.avg_tok_per_sec} tok/s` : '--';
    const medSub = summary.median_tok_per_sec > 0 ? `中位 ${summary.median_tok_per_sec}` : '';
    const hitVal = summary.pool_hit_rate != null ? `${summary.pool_hit_rate}%` : '--';
    const tokVal = summary.total_output_tokens > 0 ? formatTokens(summary.total_output_tokens) : '--';
    const tokSub = summary.sample_count > 0 ? `近 ${summary.sample_count} 次累计` : '';
    grid.append(
      makeMetricBox('平均速率', avgVal, medSub),
      makeMetricBox('平均耗时', formatDuration(summary.avg_duration_ms)),
      makeMetricBox('常驻池命中', hitVal),
      makeMetricBox('输出 Tokens', tokVal, tokSub),
    );

    heroCard.append(heroHead, heroRow, heroDesc, grid);
    codexBox.appendChild(heroCard);

    // 2. 在途任务实时卡（仅运行中显示）
    if (hasLive) {
      const liveCard = document.createElement('div');
      liveCard.className = 'item-card live-card';
      const lHead = document.createElement('div');
      lHead.className = 'item-head';
      const lTitle = document.createElement('span');
      lTitle.className = 'mono-title';
      lTitle.textContent = liveCount > liveTurns.length ? `在途编队（展示前 ${liveTurns.length}/${liveCount}）` : '在途编队';
      lHead.appendChild(lTitle);
      liveCard.appendChild(lHead);

      liveTurns.forEach((t) => {
        const row = document.createElement('div');
        row.className = 'live-row';
        const top = document.createElement('div');
        top.className = 'run-top';

        const tags = document.createElement('div');
        tags.className = 'run-tags';
        const role = document.createElement('span');
        role.className = 'mono-title';
        role.textContent = t.role || 'worker';
        tags.appendChild(role);
        if (t.effort) {
          const eff = document.createElement('span');
          eff.className = 'pill';
          eff.textContent = t.effort;
          tags.appendChild(eff);
        }
        const phase = document.createElement('span');
        phase.className = 'pill ' + (t.in_tool ? 'warn' : 'ok');
        phase.textContent = t.in_tool ? '工具执行中' : '生成中';
        tags.appendChild(phase);

        const meta = document.createElement('span');
        meta.className = 'run-meta';
        const tpsStr = t.tok_per_sec > 0 ? `${t.tok_per_sec.toFixed(1)} t/s` : '预热中';
        meta.textContent = `${tpsStr} · ${formatDuration(t.elapsed_ms)} · ${formatTokens(t.output_tokens)} tok`;

        top.append(tags, meta);
        row.appendChild(top);
        liveCard.appendChild(row);
      });
      codexBox.appendChild(liveCard);
    }

    // 3. 近期运行趋势与明细
    const histCard = document.createElement('div');
    histCard.className = 'item-card';
    const hHead = document.createElement('div');
    hHead.className = 'item-head';
    const hTitle = document.createElement('span');
    hTitle.className = 'mono-title';
    hTitle.textContent = '近期运行速率';
    const hBadge = document.createElement('span');
    hBadge.className = 'pill';
    hBadge.textContent = `${recentRuns.length} 条`;
    hHead.append(hTitle, hBadge);
    histCard.appendChild(hHead);

    if (!recentRuns.length) {
      const empty = document.createElement('div');
      empty.className = 'muted-line';
      empty.textContent = '近几日暂无 Codex 运行遥测数据。';
      histCard.appendChild(empty);
    } else {
      const maxTps = Math.max(...recentRuns.map((r) => Number(r.tok_per_sec) || 0), 1);
      const list = document.createElement('div');
      list.className = 'run-list';
      recentRuns.forEach((r) => {
        const row = document.createElement('div');
        row.className = 'run-row';

        const top = document.createElement('div');
        top.className = 'run-top';
        const tags = document.createElement('div');
        tags.className = 'run-tags';

        const act = document.createElement('span');
        act.className = 'mono-title';
        act.textContent = ACTION_LABELS[r.action] || r.action;
        tags.appendChild(act);

        if (r.effort) {
          const eff = document.createElement('span');
          eff.className = 'pill';
          eff.textContent = r.effort;
          tags.appendChild(eff);
        }
        if (!r.ok) {
          const fail = document.createElement('span');
          fail.className = 'pill fail';
          fail.textContent = '异常';
          tags.appendChild(fail);
        }

        const meta = document.createElement('span');
        meta.className = 'run-meta';
        const tStr = formatShortTime(r.ts);
        const tps = Number(r.tok_per_sec) || 0;
        meta.textContent = `${tps > 0 ? tps.toFixed(1) + ' t/s' : '--'} · ${formatDuration(r.duration_ms)} · ${formatTokens(r.output_tokens)}${tStr ? ' · ' + tStr : ''}`;

        top.append(tags, meta);

        const track = document.createElement('div');
        track.className = 'bar-track';
        const fill = document.createElement('div');
        fill.className = 'bar-fill' + (r.ok ? '' : ' fail');
        const pct = tps > 0 ? Math.max(4, Math.min(100, Math.round((tps / maxTps) * 100))) : 0;
        fill.style.width = pct + '%';
        track.appendChild(fill);

        row.append(top, track);
        list.appendChild(row);
      });
      histCard.appendChild(list);
    }
    codexBox.appendChild(histCard);
  }

  function renderAtlas(modules) {
    const root = $('panel-atlas');
    root.replaceChildren();

    if (!modules.length) {
      const card = document.createElement('div');
      card.className = 'item-card';
      const msg = document.createElement('div');
      msg.className = 'muted-line';
      msg.textContent = '在项目根目录的 ARCHITECTURE.md 登记模块后，地图会显示模块职责与链路。';
      card.appendChild(msg);
      root.appendChild(card);
      return;
    }

    modules.forEach((m) => {
      const card = document.createElement('div');
      card.className = 'item-card';

      const head = document.createElement('div');
      head.className = 'item-head';
      const title = document.createElement('span');
      title.className = 'mono-title';
      title.textContent = m.module_id;
      head.appendChild(title);
      if (m.status) {
        const badge = document.createElement('span');
        badge.className = 'pill';
        badge.textContent = m.status;
        head.appendChild(badge);
      }

      const onlyLine = document.createElement('div');
      onlyLine.textContent = '只管：' + m.only_does;
      const neverLine = document.createElement('div');
      neverLine.className = 'muted-line';
      neverLine.textContent = '不管：' + m.never_does;
      const flowLine = document.createElement('div');
      flowLine.className = 'flow-line';
      flowLine.textContent = '链路：' + m.flow;

      card.append(head, onlyLine, neverLine, flowLine);
      root.appendChild(card);
    });
  }

  function renderCommands(cmds) {
    const root = $('panel-cmds');
    root.replaceChildren();
    cmds.forEach((c) => {
      const card = document.createElement('div');
      card.className = 'item-card';

      const head = document.createElement('div');
      head.className = 'item-head';
      const title = document.createElement('span');
      title.className = 'mono-title';
      title.textContent = c.cmd + ' · ' + c.label;

      const actions = document.createElement('div');
      actions.className = 'cmd-actions';
      const sendBtn = document.createElement('button');
      sendBtn.type = 'button';
      sendBtn.className = 'action-btn';
      sendBtn.textContent = '发入对话';
      sendBtn.addEventListener('click', () => sendOrCopyCommand(c.cmd));

      const copyBtn = document.createElement('button');
      copyBtn.type = 'button';
      copyBtn.className = 'ghost-btn';
      copyBtn.textContent = '复制';
      copyBtn.addEventListener('click', () => copyCommandOnly(c.cmd));

      actions.append(sendBtn, copyBtn);
      head.append(title, actions);

      const desc = document.createElement('div');
      desc.className = 'muted-line';
      desc.textContent = c.desc;

      card.append(head, desc);
      root.appendChild(card);
    });
  }

  function renderStatus(s) {
    if (!s) return;
    state.status = s;
    const hasWs = Boolean(s.has_workspace);
    const isActive = hasWs && !s.paused;

    const dot = $('ws-dot');
    dot.className = 'status-dot ' + (hasWs ? (isActive ? 'active' : 'paused') : '');

    $('ws-title').textContent = hasWs ? s.workspace_name : '当前对话未绑定项目工作区';

    if (!hasWs) {
      $('ws-desc').textContent = '打开项目对话后可暂停或恢复当前项目。';
    } else if (isActive) {
      $('ws-desc').textContent = '当前项目已启用。';
    } else {
      $('ws-desc').textContent = '当前项目已暂停。';
    }

    const toggle = $('ws-toggle');
    toggle.disabled = !hasWs || state.busy;
    toggle.classList.toggle('on', isActive);
    toggle.setAttribute('aria-checked', String(isActive));

    $('sha-pill').textContent = 'B0:' + (s.release_sha || '--');

    const timerPill = $('timer-pill');
    timerPill.textContent = s.timer_installed ? '定时巡检: 已开启' : '巡检: 手动模式';
    timerPill.className = 'pill ' + (s.timer_installed ? 'ok' : '');

    $('count-atlas').textContent = String((s.atlas_modules || []).length);
    $('count-cmds').textContent = String((s.slash_commands || []).length);

    const speedBadge = $('badge-speed');
    if (speedBadge) {
      const sm = s.speed_metrics || {};
      const liveTurns = Array.isArray(sm.live_turns) ? sm.live_turns : [];
      const liveCount = Math.max(Number(sm.live_count) || 0, liveTurns.length);
      const liveTps = typeof sm.live_tok_per_sec === 'number'
        ? sm.live_tok_per_sec
        : liveTurns.reduce((acc, t) => acc + (Number(t.tok_per_sec) || 0), 0);
      const latestTps = Number(sm.summary?.latest_tok_per_sec) || 0;
      if (liveCount > 0) {
        speedBadge.textContent = liveTps > 0 ? `${Math.round(liveTps)} t/s` : 'LIVE';
        speedBadge.classList.add('live');
      } else {
        speedBadge.textContent = latestTps > 0 ? `${Math.round(latestTps)} t/s` : '--';
        speedBadge.classList.remove('live');
      }
    }

    renderAtlas(s.atlas_modules || []);
    renderCommands(s.slash_commands || []);
    renderSpeed(s.speed_metrics);
  }

  function refreshStatus() {
    if (state.inFlightRefresh) return state.inFlightRefresh;
    const reqSeq = ++state.statusSeq;
    const p = (async () => {
      try {
        const res = await postApi('/api/status');
        if (!state.busy && state.statusSeq === reqSeq && res?.ok && res.status) {
          renderStatus(res.status);
          return true;
        }
      } catch {
        if (!state.busy && state.statusSeq === reqSeq && !state.status) {
          $('ws-desc').textContent = '连接本地侧车失败，正在自动重试…';
        }
      } finally {
        if (state.inFlightRefresh === p) {
          state.inFlightRefresh = null;
        }
      }
      return false;
    })();
    state.inFlightRefresh = p;
    return p;
  }

  function setBusy(busy) {
    state.busy = busy;
    $('scan-btn').disabled = busy;
    $('ws-toggle').disabled = busy || !state.status?.has_workspace;
    $('refresh-btn').disabled = busy;
  }

  async function switchMode(targetMode, msg) {
    if (state.busy || !state.status?.has_workspace) return;
    setBusy(true);
    state.statusSeq += 1;
    try {
      const res = await postApi('/api/toggle', { mode: targetMode });
      if (res?.ok && res.status) {
        renderStatus(res.status);
        showToast(msg);
      } else {
        showToast('项目开关更新失败');
      }
    } catch {
      showToast('请求侧车切换失败');
    } finally {
      setBusy(false);
    }
  }

  $('ws-toggle').addEventListener('click', () => {
    const nextMode = state.status?.paused ? 'active' : 'paused';
    switchMode(nextMode, nextMode === 'paused' ? '已暂停当前项目' : '已恢复当前项目');
  });

  $('scan-btn').addEventListener('click', async () => {
    if (state.busy) return;
    setBusy(true);
    state.statusSeq += 1;
    const btn = $('scan-btn');
    const orig = btn.textContent;
    btn.textContent = '扫描中…';
    try {
      const res = await postApi('/api/scan');
      if (res?.ok) {
        if (res.status) renderStatus(res.status);
        const sr = res.scan_result || {};
        showToast(`扫描完成：新事件 ${sr.new_events || 0} · 新增工单 ${sr.new_tickets || 0}`);
      } else {
        showToast('扫描失败');
      }
    } catch {
      showToast('请求日志扫描失败');
    } finally {
      setBusy(false);
      btn.textContent = orig;
    }
  });

  $('refresh-btn').addEventListener('click', async () => {
    if (await refreshStatus()) showToast('已刷新实时状态');
  });

  TABS.forEach((k) => {
    $('tabbtn-' + k).addEventListener('click', () => setTab(k));
  });

  function scheduleNextPoll() {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    const sm = state.status?.speed_metrics || {};
    const hasLive = Math.max(Number(sm.live_count) || 0, (sm.live_turns || []).length) > 0;
    const delay = state.activeTab === 'speed' && hasLive ? LIVE_POLL_MS : POLL_MS;
    state.pollTimer = setTimeout(async () => {
      if (!document.hidden && !state.busy && !state.netTesting) {
        await refreshStatus();
      }
      scheduleNextPoll();
    }, delay);
  }

  refreshStatus().finally(scheduleNextPoll);
})();
