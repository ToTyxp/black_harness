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
    inFlightLive: null,
    cache: {
      atlas: '',
      cmds: '',
      hero: '',
      live: '',
      history: '',
    },
    openModelGroups: new Set(),
    sparkRefs: new Map(),
    netSpeed: null,
    netTesting: false,
    statusTimer: null,
    liveTimer: null,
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
      refreshSpeedLive().finally(scheduleLivePoll);
    } else {
      scheduleLivePoll();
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

  function formatBytes(n) {
    const val = Number(n) || 0;
    if (val >= 1000000) return (val / 1000000).toFixed(1) + ' MB';
    if (val >= 1000) return Math.round(val / 1000) + ' KB';
    return val > 0 ? `${val} B` : '';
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

  function ensureSpeedSlots() {
    const root = $('panel-speed');
    if (!root) return {};
    let heroSlot = $('speed-hero-slot');
    let liveSlot = $('speed-live-slot');
    let historySlot = $('speed-history-slot');
    let netSlot = $('speed-net-slot');
    if (!heroSlot || !liveSlot || !historySlot || !netSlot) {
      root.replaceChildren();
      heroSlot = document.createElement('div');
      heroSlot.id = 'speed-hero-slot';
      liveSlot = document.createElement('div');
      liveSlot.id = 'speed-live-slot';
      liveSlot.className = 'hidden';
      historySlot = document.createElement('div');
      historySlot.id = 'speed-history-slot';
      netSlot = document.createElement('div');
      netSlot.id = 'speed-net-slot';
      root.append(heroSlot, liveSlot, historySlot, netSlot);
    }
    return { heroSlot, liveSlot, historySlot, netSlot };
  }

  function updateSpeedBadge(metrics) {
    const speedBadge = $('badge-speed');
    if (!speedBadge) return;
    const sm = metrics || {};
    const liveTurns = Array.isArray(sm.live_turns) ? sm.live_turns : [];
    const liveCount = Math.max(Number(sm.live_count) || 0, liveTurns.length);
    const liveTps = typeof sm.live_tok_per_sec === 'number'
      ? sm.live_tok_per_sec
      : liveTurns.reduce((acc, t) => acc + (Number(t.tok_per_sec) || 0), 0);
    const latestTps = Number(sm.summary?.latest_tok_per_sec) || 0;
    if (liveCount > 0) {
      speedBadge.textContent = liveTps > 0 ? `${Math.round(liveTps)} tok/s` : 'LIVE';
      speedBadge.classList.add('live');
    } else {
      speedBadge.textContent = latestTps > 0 ? `${Math.round(latestTps)} tok/s` : '--';
      speedBadge.classList.remove('live');
    }
  }

  function renderSpeedHero(metrics) {
    const { heroSlot } = ensureSpeedSlots();
    if (!heroSlot) return;
    const m = metrics || {};
    const liveTurns = Array.isArray(m.live_turns) ? m.live_turns : [];
    const summary = m.summary || {};
    const liveCount = Math.max(Number(m.live_count) || 0, liveTurns.length);
    const hasLive = liveCount > 0;
    const liveTps = hasLive
      ? (typeof m.live_tok_per_sec === 'number'
        ? m.live_tok_per_sec
        : liveTurns.reduce((acc, t) => acc + (Number(t.tok_per_sec) || 0), 0))
      : 0;
    const poolState = m.pool_state || (m.pool_running ? 'ready' : 'idle');
    const agyCache = m.agy_session?.summary?.avg_cache_hit_rate ?? null;
    const heroKey = JSON.stringify({ poolState, liveCount, liveTps, summary, agyCache, scope: m.scope || 'all_local' });
    if (heroKey === state.cache.hero && heroSlot.childElementCount > 0) return;
    state.cache.hero = heroKey;
    heroSlot.replaceChildren();

    const heroCard = document.createElement('div');
    heroCard.className = 'item-card' + (hasLive ? ' live-card' : '');

    const heroHead = document.createElement('div');
    heroHead.className = 'item-head';
    const leftTags = document.createElement('div');
    leftTags.className = 'run-tags';
    const heroTitle = document.createElement('span');
    heroTitle.className = 'mono-title';
    heroTitle.textContent = 'Codex 吞吐测速';
    const scopePill = document.createElement('span');
    scopePill.className = 'pill';
    scopePill.textContent = '本机全部项目';
    leftTags.append(heroTitle, scopePill);

    const poolPill = document.createElement('span');
    if (hasLive) {
      poolPill.className = 'pill ok';
      poolPill.textContent = `LIVE · ${liveCount} 在途`;
    } else if (poolState === 'ready') {
      poolPill.className = 'pill ok';
      poolPill.textContent = '常驻池就绪';
    } else if (poolState === 'unavailable') {
      poolPill.className = 'pill warn';
      poolPill.textContent = '常驻池不可达';
    } else {
      poolPill.className = 'pill';
      poolPill.textContent = '常驻池待机';
    }
    heroHead.append(leftTags, poolPill);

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
      heroDesc.textContent = '基于最近 usage 的在途累计均速（已扣除工具耗时，每 2s 轻量刷新）';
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
    const medSub = summary.median_tok_per_sec > 0 ? `中位 ${summary.median_tok_per_sec} tok/s` : '';
    const cacheVal = summary.avg_cache_hit_rate != null ? `${summary.avg_cache_hit_rate}%` : '--';
    const cacheSub = agyCache != null ? `本会话 ${agyCache}%` : 'Prompt 缓存';
    const hitVal = summary.pool_hit_rate != null ? `${summary.pool_hit_rate}%` : '--';
    const tokVal = summary.total_output_tokens > 0 ? formatTokens(summary.total_output_tokens) : '--';
    const tokSub = summary.sample_count > 0 ? `近 ${summary.sample_count} 次累计` : '';
    grid.append(
      makeMetricBox('平均速率', avgVal, medSub),
      makeMetricBox('缓存命中率', cacheVal, cacheSub),
      makeMetricBox('常驻池命中', hitVal),
      makeMetricBox('输出 Tokens', tokVal, tokSub),
    );

    heroCard.append(heroHead, heroRow, heroDesc, grid);
    heroSlot.appendChild(heroCard);
  }

  function renderSpeedLiveCard(metrics) {
    const { liveSlot } = ensureSpeedSlots();
    if (!liveSlot) return;
    const m = metrics || {};
    const liveTurns = Array.isArray(m.live_turns) ? m.live_turns : [];
    const liveCount = Math.max(Number(m.live_count) || 0, liveTurns.length);
    const liveKey = JSON.stringify({ liveCount, liveTurns });
    if (liveKey === state.cache.live) return;
    state.cache.live = liveKey;
    liveSlot.replaceChildren();

    if (liveCount <= 0) {
      liveSlot.classList.add('hidden');
      return;
    }
    liveSlot.classList.remove('hidden');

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
      const tpsStr = t.tok_per_sec > 0 ? `${t.tok_per_sec.toFixed(1)} tok/s` : '预热中';
      const cacheStr = t.cache_hit_rate != null ? `缓存 ${t.cache_hit_rate}%` : '缓存 --';
      meta.textContent = `${tpsStr} · ${formatTokens(t.output_tokens)} tok · ${cacheStr}`;

      top.append(tags, meta);
      row.appendChild(top);
      liveCard.appendChild(row);
    });
    liveSlot.appendChild(liveCard);
  }

  function formatModelLabel(rawModel) {
    if (!rawModel) return 'Unknown';
    if (!rawModel.includes('-')) return rawModel;
    const words = [];
    rawModel.split('-').filter(Boolean).forEach((part) => {
      const prev = words[words.length - 1];
      if (/^\d+$/.test(part) && prev && /^\d+(\.\d+)*$/.test(prev)) {
        words[words.length - 1] = `${prev}.${part}`;
      } else {
        words.push(part[0].toUpperCase() + part.slice(1));
      }
    });
    return words.join(' ');
  }

  // ---- ECG sparkline (collapsed model preview) ----
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const SPARK_H = 24;
  const LIVE_ROLE_GROUP = {
    sol: 'codex:Codex Sol',
    astra: 'codex:Codex Astra',
    reviewer: 'codex:Astra Review',
    'plan-audit': 'codex:Astra Plan',
  };

  // points: chronological [{ v, fail }], v > 0. liveValue: number > 0 or 0.
  function sparkGeometry(points, liveValue) {
    const values = points.map((p) => p.v);
    if (liveValue > 0) values.push(liveValue);
    if (!values.length) return null;
    let lo = Math.min(...values);
    let hi = Math.max(...values);
    if (hi - lo < 1e-6) {
      lo *= 0.8;
      hi *= 1.2;
    } else {
      const pad = (hi - lo) * 0.15;
      lo = Math.max(0, lo - pad);
      hi += pad;
    }
    const n = values.length;
    const xAt = (i) => (n === 1 ? 98 : 2 + (96 * i) / (n - 1));
    const yAt = (v) => 21 - ((v - lo) / (hi - lo)) * 18;
    const pts = values.map((v, i) => ({ x: xAt(i), y: yAt(v) }));
    const histCount = points.length;
    const hist = pts.slice(0, histCount);
    const toPath = (arr) => arr.map((p, i) => `${i ? 'L' : 'M'}${p.x.toFixed(2)} ${p.y.toFixed(2)}`).join(' ');

    let line = '';
    let area = '';
    if (hist.length === 1 && liveValue <= 0) {
      line = `M70 ${hist[0].y.toFixed(2)} L98 ${hist[0].y.toFixed(2)}`;
    } else if (hist.length) {
      line = toPath(hist);
      const first = hist[0];
      const last = hist[hist.length - 1];
      area = `${line} L${last.x.toFixed(2)} ${SPARK_H} L${first.x.toFixed(2)} ${SPARK_H} Z`;
    }
    const liveLine = liveValue > 0 && hist.length ? toPath([hist[hist.length - 1], pts[n - 1]]) : '';
    const end = pts[n - 1];
    const pct = (p) => ({ x: p.x, y: (p.y / SPARK_H) * 100 });
    return {
      line,
      area,
      liveLine,
      end: pct(end),
      fails: points.map((p, i) => (p.fail ? pct(pts[i]) : null)).filter(Boolean),
    };
  }

  function svgEl(tag, attrs) {
    const el = document.createElementNS(SVG_NS, tag);
    Object.entries(attrs).forEach(([k, v]) => el.setAttribute(k, v));
    return el;
  }

  function placeDot(cls, p) {
    const dot = document.createElement('span');
    dot.className = cls;
    dot.style.left = p.x + '%';
    dot.style.top = p.y + '%';
    return dot;
  }

  function paintSpark(ref) {
    const live = ref.live || { active: false, value: 0 };
    const geo = sparkGeometry(ref.points, live.value);
    ref.wrap.classList.toggle('live', live.active);
    ref.wrap.replaceChildren();
    if (!geo) {
      ref.wrap.classList.add('empty');
      const tip = document.createElement('span');
      tip.className = 'spark-empty';
      tip.textContent = '暂无速率样本';
      ref.wrap.appendChild(tip);
    } else {
      ref.wrap.classList.remove('empty');
      const svg = svgEl('svg', { viewBox: `0 0 100 ${SPARK_H}`, preserveAspectRatio: 'none', 'aria-hidden': 'true' });
      if (geo.area) svg.appendChild(svgEl('path', { d: geo.area, class: 'spark-area' }));
      if (geo.line) svg.appendChild(svgEl('path', { d: geo.line, class: 'spark-line' }));
      if (geo.liveLine) svg.appendChild(svgEl('path', { d: geo.liveLine, class: 'spark-line spark-live-line' }));
      ref.wrap.appendChild(svg);
      geo.fails.forEach((p) => ref.wrap.appendChild(placeDot('spark-fail', p)));
      ref.wrap.appendChild(placeDot('spark-dot' + (live.active ? ' live' : ''), geo.end));
    }
    const latest = live.value > 0 ? live.value : ref.latest;
    ref.latestEl.textContent = latest > 0 ? latest.toFixed(1) : '--';
    ref.latestEl.classList.toggle('live', live.active);
    ref.latestTagEl.textContent = live.active ? 'LIVE' : '最新';
  }

  function buildSparkline(g, avgTps) {
    const chrono = g.runs.slice().reverse();
    const points = chrono
      .map((r) => ({ v: Number(r.tok_per_sec) || 0, fail: !r.ok }))
      .filter((p) => p.v > 0);
    const row = document.createElement('div');
    row.className = 'spark-row';

    const wrap = document.createElement('div');
    wrap.className = 'spark' + (g.source === 'antigravity' ? ' agy' : '');

    const nums = document.createElement('div');
    nums.className = 'spark-nums';
    const latestLine = document.createElement('div');
    latestLine.className = 'spark-latest-line';
    const latestTagEl = document.createElement('span');
    latestTagEl.className = 'spark-tag';
    const latestEl = document.createElement('span');
    latestEl.className = 'spark-latest';
    const unit = document.createElement('span');
    unit.className = 'spark-tag';
    unit.textContent = 'tok/s';
    latestLine.append(latestTagEl, latestEl, unit);
    const avgEl = document.createElement('div');
    avgEl.className = 'spark-avg';
    avgEl.textContent = avgTps > 0 ? `均 ${avgTps.toFixed(1)}` : '均 --';
    nums.append(latestLine, avgEl);

    row.append(wrap, nums);
    const ref = {
      wrap,
      latestEl,
      latestTagEl,
      points,
      latest: points.length ? points[points.length - 1].v : 0,
      live: null,
    };
    state.sparkRefs.set(g.key, ref);
    paintSpark(ref);
    return row;
  }

  function updateSparkLive(liveTurns) {
    const byKey = new Map();
    (Array.isArray(liveTurns) ? liveTurns : []).forEach((t) => {
      const key = LIVE_ROLE_GROUP[t.role];
      if (!key) return;
      const slot = byKey.get(key) || { active: true, sum: 0, cnt: 0 };
      const v = Number(t.tok_per_sec) || 0;
      if (v > 0) {
        slot.sum += v;
        slot.cnt += 1;
      }
      byKey.set(key, slot);
    });
    state.sparkRefs.forEach((ref, key) => {
      const slot = byKey.get(key);
      const next = slot
        ? { active: true, value: slot.cnt ? Math.round((slot.sum / slot.cnt) * 10) / 10 : 0 }
        : { active: false, value: 0 };
      const prev = ref.live || { active: false, value: 0 };
      if (prev.active === next.active && prev.value === next.value) return;
      ref.live = next;
      paintSpark(ref);
    });
  }

  function renderSpeedHistoryCard(metrics) {
    const { historySlot } = ensureSpeedSlots();
    if (!historySlot) return;
    const m = metrics || {};
    const codexRuns = Array.isArray(m.recent_runs) ? m.recent_runs : [];
    const agyRuns = Array.isArray(m.agy_session?.runs) ? m.agy_session.runs : [];
    const historyState = m.history_state || 'ok';
    const histKey = JSON.stringify({ historyState, codexRuns, agyRuns });
    if (histKey === state.cache.history && historySlot.childElementCount > 0) return;
    state.cache.history = histKey;
    historySlot.replaceChildren();
    state.sparkRefs = new Map();

    const allRuns = [...agyRuns, ...codexRuns];
    const groupsMap = new Map();
    allRuns.forEach((r) => {
      const source = r.source === 'antigravity' ? 'antigravity' : 'codex';
      const rawName = r.model || ACTION_LABELS[r.action] || r.action || 'Unknown';
      const key = `${source}:${rawName}`;
      if (!groupsMap.has(key)) {
        groupsMap.set(key, {
          key,
          source,
          label: source === 'antigravity' ? formatModelLabel(rawName) : rawName,
          runs: [],
        });
      }
      groupsMap.get(key).runs.push(r);
    });
    const groups = [...groupsMap.values()];

    const histCard = document.createElement('div');
    histCard.className = 'item-card';
    const hHead = document.createElement('div');
    hHead.className = 'item-head';
    const hTitle = document.createElement('span');
    hTitle.className = 'mono-title';
    hTitle.textContent = '各模型速率';
    const hBadge = document.createElement('span');
    if (historyState === 'unreadable' && !groups.length) {
      hBadge.className = 'pill warn';
      hBadge.textContent = '日志不可读';
    } else if (historyState === 'truncated_empty' && !groups.length) {
      hBadge.className = 'pill warn';
      hBadge.textContent = '尾窗无匹配';
    } else {
      hBadge.className = 'pill';
      hBadge.textContent = `${groups.length} 模型 · ${allRuns.length} 次`;
    }
    hHead.append(hTitle, hBadge);
    histCard.appendChild(hHead);

    if (!groups.length) {
      const empty = document.createElement('div');
      empty.className = 'muted-line';
      if (historyState === 'unreadable') {
        empty.textContent = '无法读取本机遥测日志目录，请检查目录权限。';
      } else if (historyState === 'truncated_empty') {
        empty.textContent = '最近日志文件的 1MB 尾窗内未找到运行记录。';
      } else {
        empty.textContent = '暂无运行遥测数据。';
      }
      histCard.appendChild(empty);
    } else {
      const maxTps = Math.max(...allRuns.map((r) => Number(r.tok_per_sec) || 0), 1);
      const list = document.createElement('div');
      list.className = 'run-list';

      groups.forEach((g) => {
        const tpsVals = g.runs.map((r) => Number(r.tok_per_sec) || 0).filter((v) => v > 0);
        const avgTps = tpsVals.length ? tpsVals.reduce((a, b) => a + b, 0) / tpsVals.length : 0;
        const cacheVals = g.runs.map((r) => r.cache_hit_rate).filter((v) => typeof v === 'number');
        const avgCache = cacheVals.length ? cacheVals.reduce((a, b) => a + b, 0) / cacheVals.length : null;

        const details = document.createElement('details');
        details.className = 'model-group';
        if (state.openModelGroups.has(g.key)) {
          details.open = true;
        }
        details.addEventListener('toggle', () => {
          if (details.open) state.openModelGroups.add(g.key);
          else state.openModelGroups.delete(g.key);
        });

        const summary = document.createElement('summary');
        summary.className = 'model-summary';

        const sumTop = document.createElement('div');
        sumTop.className = 'run-top';
        const sumTags = document.createElement('div');
        sumTags.className = 'run-tags';

        const caret = document.createElement('span');
        caret.className = 'model-caret';
        caret.textContent = '▶';
        sumTags.appendChild(caret);

        const nameEl = document.createElement('span');
        nameEl.className = 'mono-title';
        nameEl.textContent = g.label;
        sumTags.appendChild(nameEl);

        if (g.source === 'antigravity') {
          const srcPill = document.createElement('span');
          srcPill.className = 'pill agy';
          srcPill.textContent = '本会话';
          sumTags.appendChild(srcPill);
        }

        const cntPill = document.createElement('span');
        cntPill.className = 'pill';
        cntPill.textContent = `${g.runs.length} 次`;
        sumTags.appendChild(cntPill);

        const sumMeta = document.createElement('span');
        sumMeta.className = 'run-meta';
        sumMeta.textContent = avgCache != null ? `缓存 ${avgCache.toFixed(1)}%` : '缓存 --';

        sumTop.append(sumTags, sumMeta);

        summary.append(sumTop, buildSparkline(g, avgTps));
        details.appendChild(summary);

        const runsBox = document.createElement('div');
        runsBox.className = 'model-runs';
        g.runs.forEach((r, idx) => {
          const row = document.createElement('div');
          row.className = 'run-row';

          const top = document.createElement('div');
          top.className = 'run-top';
          const tags = document.createElement('div');
          tags.className = 'run-tags';

          const idxLabel = document.createElement('span');
          idxLabel.className = 'run-meta';
          idxLabel.textContent = `#${idx + 1}`;
          tags.appendChild(idxLabel);

          if (r.effort) {
            const eff = document.createElement('span');
            eff.className = 'pill';
            eff.textContent = r.effort;
            tags.appendChild(eff);
          }
          if (r.current_repo) {
            const cur = document.createElement('span');
            cur.className = 'pill ok';
            cur.textContent = '本项目';
            tags.appendChild(cur);
          }
          if (!r.ok) {
            const fail = document.createElement('span');
            fail.className = 'pill fail';
            fail.textContent = '异常';
            tags.appendChild(fail);
          }

          const meta = document.createElement('span');
          meta.className = 'run-meta';
          const tps = Number(r.tok_per_sec) || 0;
          const tpsText = tps > 0 ? `${tps.toFixed(1)} tok/s` : '--';
          const tokText = `${formatTokens(r.output_tokens)} tok`;
          const cacheText = r.cache_hit_rate != null ? `缓存 ${r.cache_hit_rate}%` : '缓存 --';
          meta.textContent = `${tpsText} · ${tokText} · ${cacheText}`;

          top.append(tags, meta);

          const track = document.createElement('div');
          track.className = 'bar-track';
          const fill = document.createElement('div');
          fill.className = 'bar-fill' + (!r.ok ? ' fail' : (g.source === 'antigravity' ? ' agy' : ''));
          const pct = tps > 0 ? Math.max(4, Math.min(100, Math.round((tps / maxTps) * 100))) : 0;
          fill.style.width = pct + '%';
          track.appendChild(fill);

          row.append(top, track);
          runsBox.appendChild(row);
        });
        details.appendChild(runsBox);
        list.appendChild(details);
      });
      histCard.appendChild(list);
    }
    historySlot.appendChild(histCard);
  }

  function renderNetSpeedCard() {
    const { netSlot } = ensureSpeedSlots();
    if (!netSlot) return;
    netSlot.replaceChildren();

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
      const jitterSub = ns.rtt_jitter_ms != null ? `抖动 ±${ns.rtt_jitter_ms} ms` : '';
      const connSub = ns.connect_ms ? `建连 ${ns.connect_ms} ms` : '';
      nGrid.append(
        makeMetricBox('真 RTT', `${ns.rtt_ms} ms`, jitterSub),
        makeMetricBox('首字节 TTFB', `${ns.ttfb_ms} ms`, connSub),
        makeMetricBox('下行速率', `${ns.down_mbps} Mbps`, ns.tested_at || ''),
        makeMetricBox('测速目标', ns.target || 'cloudflare', formatBytes(ns.bytes)),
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
      tip.textContent = '点击「开始测速」手动检测真 RTT（3 次热连接中位）、首字节 TTFB 与下行速率（平时零流量）。';
      netCard.appendChild(tip);
    }
    netSlot.appendChild(netCard);
  }

  async function runNetSpeedTest() {
    if (state.netTesting) return;
    state.netTesting = true;
    renderNetSpeedCard();
    try {
      const res = await postApi('/api/net-speed');
      if (res?.ok && res.net_speed) {
        state.netSpeed = { ok: true, ...res.net_speed };
        showToast(`测速完成：RTT ${res.net_speed.rtt_ms} ms · ${res.net_speed.down_mbps} Mbps`);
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
    const { netSlot } = ensureSpeedSlots();
    if (netSlot && !netSlot.childElementCount) {
      renderNetSpeedCard();
    }
    updateSpeedBadge(metrics);
    renderSpeedHero(metrics);
    renderSpeedLiveCard(metrics);
    renderSpeedHistoryCard(metrics);
    updateSparkLive(metrics?.live_turns);
  }

  function renderAtlas(modules) {
    const root = $('panel-atlas');
    const key = JSON.stringify(modules || []);
    if (key === state.cache.atlas && root.childElementCount > 0) return;
    state.cache.atlas = key;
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
    const key = JSON.stringify(cmds || []);
    if (key === state.cache.cmds && root.childElementCount > 0) return;
    state.cache.cmds = key;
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

    renderAtlas(s.atlas_modules || []);
    renderCommands(s.slash_commands || []);
    renderSpeed(s.speed_metrics);
    scheduleLivePoll();
  }

  function refreshSpeedLive() {
    if (state.inFlightLive) return state.inFlightLive;
    const p = (async () => {
      try {
        const res = await postApi('/api/speed-live');
        if (res?.ok && res.live) {
          const prevMetrics = state.status?.speed_metrics || {};
          const prevCount = Number(prevMetrics.live_count) || 0;
          const merged = { ...prevMetrics, ...res.live };
          if (state.status) {
            state.status = { ...state.status, speed_metrics: merged };
          }
          updateSpeedBadge(merged);
          renderSpeedHero(merged);
          renderSpeedLiveCard(merged);
          updateSparkLive(merged.live_turns);
          if (prevCount > 0 && Number(res.live.live_count) === 0) {
            refreshStatus();
          }
          return true;
        }
      } catch {
        // ignore transient live poll failure; full status poll handles recovery
      } finally {
        if (state.inFlightLive === p) {
          state.inFlightLive = null;
        }
      }
      return false;
    })();
    state.inFlightLive = p;
    return p;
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

  function scheduleLivePoll() {
    if (state.liveTimer) {
      clearTimeout(state.liveTimer);
      state.liveTimer = null;
    }
    const sm = state.status?.speed_metrics || {};
    const hasLive = Math.max(Number(sm.live_count) || 0, (sm.live_turns || []).length) > 0;
    if (state.activeTab !== 'speed' || !hasLive) return;
    state.liveTimer = setTimeout(async () => {
      if (!document.hidden && !state.busy && !state.netTesting && state.activeTab === 'speed') {
        await refreshSpeedLive();
      }
      scheduleLivePoll();
    }, LIVE_POLL_MS);
  }

  function scheduleStatusPoll() {
    if (state.statusTimer) clearTimeout(state.statusTimer);
    state.statusTimer = setTimeout(async () => {
      if (!document.hidden && !state.busy && !state.netTesting) {
        await refreshStatus();
      }
      scheduleStatusPoll();
    }, POLL_MS);
  }

  refreshStatus().finally(scheduleStatusPoll);
})();
