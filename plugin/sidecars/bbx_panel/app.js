(() => {
  const POLL_MS = 5000;
  const LIVE_POLL_MS = 2000;
  const TABS = ['atlas', 'cmds', 'speed'];
  const ACTION_LABELS = {
    sol_worker_run: 'Sol',
    astra_worker_run: 'Astra',
    reviewer_run: 'Astra Review',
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
    atlasSnapshot: null,
    cache: {
      atlas: '',
      cmds: '',
      overview: '',
      history: '',
    },
    openModelGroups: new Set(),
    sparkRefs: new Map(),
    overviewEl: null,
    netSpeed: null,
    netTesting: false,
    prefs: null,
    prefsPending: false,
    prefsSeq: 0,
    prefsTimer: null,
    prefsSave: Promise.resolve(),
    statusTimer: null,
    liveTimer: null,
    toastTimer: null,
  };

  function showToast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    if (state.toastTimer) clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.classList.add('hidden');
    }, 2400);
  }

  // ---- Appearance prefs (font family + size) ----
  const PREFS_KEY = 'bbx.ui_prefs';
  const BASE_FONT_SIZE = 13;
  const FONT_STACKS = {
    system: '"Inter", -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Hiragino Sans GB", "Segoe UI", system-ui, sans-serif',
    sf: '-apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", system-ui, sans-serif',
    pingfang: '"PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif',
    helvetica: '"Helvetica Neue", Helvetica, Arial, "PingFang SC", sans-serif',
    mono: '"SF Mono", "JetBrains Mono", ui-monospace, Menlo, "PingFang SC", monospace',
  };
  const DEFAULT_PREFS = { font: 'system', font_custom: '' };
  const CUSTOM_FONT_RE = /^[A-Za-z0-9 _\-,.'"\u4e00-\u9fff]{0,80}$/;
  let fontSizeSpec = { min: 11, max: 16, default: BASE_FONT_SIZE };

  function normalizePrefs(raw) {
    const p = { ...DEFAULT_PREFS, font_size: fontSizeSpec.default };
    if (!raw || typeof raw !== 'object') return p;
    if (typeof raw.font === 'string' && (raw.font in FONT_STACKS || raw.font === 'custom')) p.font = raw.font;
    if (typeof raw.font_custom === 'string' && CUSTOM_FONT_RE.test(raw.font_custom.trim())) {
      p.font_custom = raw.font_custom.trim();
    }
    if (p.font === 'custom' && !p.font_custom) p.font = 'system';
    const size = raw.font_size;
    if (typeof size === 'number' && Number.isInteger(size)) {
      p.font_size = Math.min(fontSizeSpec.max, Math.max(fontSizeSpec.min, size));
    }
    return p;
  }

  function samePrefs(a, b) {
    return a.font === b.font && a.font_custom === b.font_custom && a.font_size === b.font_size;
  }

  function syncPrefsForm(p, keepCustomMode = false) {
    const fontSel = $('prefs-font');
    if (!fontSel) return;
    if (!keepCustomMode) fontSel.value = p.font;
    if (document.activeElement !== $('prefs-font-custom')) $('prefs-font-custom').value = p.font_custom;
    $('prefs-custom-row').classList.toggle('hidden', fontSel.value !== 'custom');
    const slider = $('prefs-size');
    slider.min = String(fontSizeSpec.min);
    slider.max = String(fontSizeSpec.max);
    slider.value = String(p.font_size);
    $('prefs-size-val').textContent = `${p.font_size}px`;
  }

  function applyPrefs(raw, keepCustomMode = false) {
    const p = normalizePrefs(raw);
    const rootStyle = document.documentElement.style;
    const stack = p.font === 'custom' ? `${p.font_custom}, ${FONT_STACKS.system}` : FONT_STACKS[p.font];
    rootStyle.setProperty('--bbx-font', stack);
    rootStyle.setProperty('--bbx-fs-scale', String(p.font_size / BASE_FONT_SIZE));
    state.prefs = p;
    try {
      localStorage.setItem(PREFS_KEY, JSON.stringify(p));
    } catch {
      // storage may be unavailable in sandboxed webviews
    }
    syncPrefsForm(p, keepCustomMode);
    return p;
  }

  function schedulePrefsSave() {
    const seq = ++state.prefsSeq;
    const prefs = state.prefs;
    state.prefsPending = true;
    if (state.prefsTimer) clearTimeout(state.prefsTimer);
    state.prefsTimer = setTimeout(() => {
      state.prefsSave = state.prefsSave.then(async () => {
        if (state.prefsSeq !== seq) return;
        try {
          const res = await postApi('/api/prefs', { prefs });
          if (!res?.ok) throw new Error('PREFS_FAILED');
          if (state.prefsSeq === seq) adoptServerPrefs(res.prefs, res.prefs_spec);
        } catch {
          if (state.prefsSeq === seq) showToast('外观设置保存失败');
        } finally {
          if (state.prefsSeq === seq) state.prefsPending = false;
        }
      });
    }, 400);
  }

  function onPrefsFormChange() {
    const font = $('prefs-font').value;
    const customInput = $('prefs-font-custom');
    const custom = customInput.value.trim();
    const size = Number.parseInt($('prefs-size').value, 10);
    $('prefs-custom-row').classList.toggle('hidden', font !== 'custom');
    const customOk = CUSTOM_FONT_RE.test(custom);
    customInput.classList.toggle('invalid', font === 'custom' && !customOk);
    if (font === 'custom' && (!custom || !customOk)) {
      const fallbackFont = state.prefs?.font === 'custom' ? 'system' : (state.prefs?.font || 'system');
      applyPrefs({ font: fallbackFont, font_custom: '', font_size: size }, true);
      schedulePrefsSave();
      return;
    }
    applyPrefs({ font, font_custom: customOk ? custom : '', font_size: size });
    schedulePrefsSave();
  }

  function adoptServerPrefs(raw, spec) {
    let boundsChanged = false;
    if (spec && [spec.min, spec.max, spec.default].every(Number.isInteger) &&
        spec.min <= spec.default && spec.default <= spec.max) {
      boundsChanged = spec.min !== fontSizeSpec.min || spec.max !== fontSizeSpec.max ||
        spec.default !== fontSizeSpec.default;
      fontSizeSpec = spec;
    }
    const p = normalizePrefs(raw ?? state.prefs);
    if (boundsChanged || !samePrefs(p, state.prefs)) applyPrefs(p);
  }

  try {
    applyPrefs(JSON.parse(localStorage.getItem(PREFS_KEY) || 'null'));
  } catch {
    applyPrefs(null);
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
      pollStatus().finally(scheduleLivePoll);
    } else {
      scheduleLivePoll();
    }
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
    let historySlot = $('speed-history-slot');
    let netSlot = $('speed-net-slot');
    if (!historySlot || !netSlot) {
      root.replaceChildren();
      historySlot = document.createElement('div');
      historySlot.id = 'speed-history-slot';
      netSlot = document.createElement('div');
      netSlot.id = 'speed-net-slot';
      root.append(historySlot, netSlot);
    }
    return { historySlot, netSlot };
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

  // ---- Live turns folded into model groups ----
  const LIVE_ROLE_LABELS = {
    sol: 'Codex Sol',
    astra: 'Codex Astra',
    reviewer: 'Astra Review',
    'plan-audit': 'Astra Plan',
  };

  function liveByGroup(liveTurns) {
    const byKey = new Map();
    (Array.isArray(liveTurns) ? liveTurns : []).forEach((t) => {
      const label = t.role === 'reviewer' && t.model ? `${t.model} Review` : LIVE_ROLE_LABELS[t.role];
      if (!label) return;
      const key = `codex:${label}`;
      const slot = byKey.get(key) || { label, count: 0, sum: 0, measured: 0, inTool: 0 };
      const v = Number(t.tok_per_sec) || 0;
      slot.count += 1;
      if (v > 0) {
        slot.sum += v;
        slot.measured += 1;
      }
      if (t.in_tool) slot.inTool += 1;
      byKey.set(key, slot);
    });
    byKey.forEach((slot) => {
      slot.value = slot.measured ? Math.round((slot.sum / slot.measured) * 10) / 10 : 0;
      slot.phase = slot.inTool === slot.count ? '工具中' : '生成中';
    });
    return byKey;
  }

  // ---- Slim status strip (replaces the old hero + live cards) ----
  function paintOverview(metrics) {
    const el = state.overviewEl;
    if (!el) return;
    const m = metrics || {};
    const liveTurns = Array.isArray(m.live_turns) ? m.live_turns : [];
    const liveCount = Math.max(Number(m.live_count) || 0, liveTurns.length);
    const liveTps = typeof m.live_tok_per_sec === 'number'
      ? m.live_tok_per_sec
      : liveTurns.reduce((acc, t) => acc + (Number(t.tok_per_sec) || 0), 0);
    const poolState = m.pool_state || (m.pool_running ? 'ready' : 'idle');
    const poolHit = m.summary?.pool_hit_rate;
    const key = JSON.stringify({ liveCount, liveTps, poolState, poolHit });
    if (key === state.cache.overview && el.childElementCount > 0) return;
    state.cache.overview = key;
    el.replaceChildren();

    const status = document.createElement('span');
    if (liveCount > 0) {
      status.className = 'pill ok status-live';
      status.textContent = `LIVE · ${liveCount} 在途 · ${liveTps > 0 ? liveTps.toFixed(1) : '--'} tok/s`;
    } else if (poolState === 'ready') {
      status.className = 'pill ok';
      status.textContent = '常驻池就绪';
    } else if (poolState === 'unavailable') {
      status.className = 'pill warn';
      status.textContent = '常驻池不可达';
    } else {
      status.className = 'pill';
      status.textContent = '常驻池待机';
    }
    const right = document.createElement('span');
    right.className = 'run-meta';
    right.textContent = poolHit != null ? `常驻池命中 ${poolHit}%` : '';
    el.append(status, right);
  }

  // ---- Oscilloscope sparkline ----
  const SVG_NS = 'http://www.w3.org/2000/svg';
  const SPARK_H = 24;
  let sparkSeq = 0;

  // points: chronological [{ v, fail }], v > 0. liveValue: number > 0 or 0.
  function sparkGeometry(points, liveValue, avg) {
    const values = points.map((p) => p.v);
    if (liveValue > 0) values.push(liveValue);
    if (!values.length) return null;
    const minV = Math.min(...values);
    const maxV = Math.max(...values);
    let lo = minV;
    let hi = maxV;
    if (hi - lo < 1e-6) {
      lo *= 0.8;
      hi *= 1.2;
    } else {
      const pad = (hi - lo) * 0.18;
      lo = Math.max(0, lo - pad);
      hi += pad;
    }
    const n = values.length;
    const xAt = (i) => (n === 1 ? 97 : 3 + (94 * i) / (n - 1));
    const yAt = (v) => 21 - ((v - lo) / (hi - lo)) * 17;
    const pts = values.map((v, i) => ({ x: xAt(i), y: yAt(v) }));
    const hist = pts.slice(0, points.length);
    const fmt = (p, i) => `${i ? 'L' : 'M'}${p.x.toFixed(2)} ${p.y.toFixed(2)}`;
    const toPath = (arr) => arr.map(fmt).join(' ');

    let line = '';
    let area = '';
    if (hist.length === 1 && liveValue <= 0) {
      line = `M70 ${hist[0].y.toFixed(2)} L97 ${hist[0].y.toFixed(2)}`;
    } else if (hist.length) {
      line = toPath(hist);
      const first = hist[0];
      const last = hist[hist.length - 1];
      area = `${line} L${last.x.toFixed(2)} ${SPARK_H} L${first.x.toFixed(2)} ${SPARK_H} Z`;
    }
    const liveLine = liveValue > 0 && hist.length ? toPath([hist[hist.length - 1], pts[n - 1]]) : '';
    const avgY = avg > 0 && avg >= lo && avg <= hi ? yAt(avg) : null;
    const pct = (p) => ({ x: p.x, y: (p.y / SPARK_H) * 100 });
    return {
      line,
      area,
      liveLine,
      avgY,
      minV,
      maxV,
      end: pct(pts[n - 1]),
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

  // Peak / trough icons: chevron pointing at a rule line.
  const AXIS_ICON_PATHS = {
    max: ['M2 2.5H10', 'M3 8.5L6 5.5L9 8.5'],
    min: ['M2 9.5H10', 'M3 3.5L6 6.5L9 3.5'],
  };

  function axisLabel(cls, kind, value) {
    const el = document.createElement('span');
    el.className = 'spark-axis ' + cls;
    el.title = kind === 'max' ? '最高' : '最低';
    const icon = svgEl('svg', { viewBox: '0 0 12 12', class: 'spark-axis-icon', 'aria-hidden': 'true' });
    AXIS_ICON_PATHS[kind].forEach((d) => {
      icon.appendChild(svgEl('path', {
        d,
        fill: 'none',
        stroke: 'currentColor',
        'stroke-width': '1.6',
        'stroke-linecap': 'round',
        'stroke-linejoin': 'round',
      }));
    });
    const val = document.createElement('span');
    val.className = 'spark-axis-val';
    val.textContent = value;
    el.append(icon, val);
    return el;
  }

  function paintSpark(ref) {
    const live = ref.live || { active: false, value: 0 };
    const geo = sparkGeometry(ref.points, live.value, ref.avg);
    ref.wrap.classList.toggle('live', live.active);
    ref.wrap.replaceChildren();
    if (!geo) {
      ref.wrap.classList.add('empty');
      const tip = document.createElement('span');
      tip.className = 'spark-empty';
      tip.textContent = live.active ? '在途 · 等待首个 usage' : 'NO SIGNAL';
      ref.wrap.appendChild(tip);
    } else {
      ref.wrap.classList.remove('empty');
      const gradId = `bbx-spark-grad-${ref.id}`;
      const svg = svgEl('svg', { viewBox: `0 0 100 ${SPARK_H}`, preserveAspectRatio: 'none', 'aria-hidden': 'true' });
      const defs = svgEl('defs', {});
      const grad = svgEl('linearGradient', { id: gradId, x1: '0', y1: '0', x2: '0', y2: '1' });
      grad.append(
        svgEl('stop', { offset: '0', 'stop-color': 'currentColor', 'stop-opacity': '0.22' }),
        svgEl('stop', { offset: '1', 'stop-color': 'currentColor', 'stop-opacity': '0' }),
      );
      defs.appendChild(grad);
      svg.appendChild(defs);
      if (geo.avgY != null) {
        svg.appendChild(svgEl('path', { d: `M0 ${geo.avgY.toFixed(2)} L100 ${geo.avgY.toFixed(2)}`, class: 'spark-avg-line' }));
      }
      if (geo.area) svg.appendChild(svgEl('path', { d: geo.area, class: 'spark-area', fill: `url(#${gradId})` }));
      if (geo.line) svg.appendChild(svgEl('path', { d: geo.line, class: 'spark-line' }));
      if (geo.liveLine) svg.appendChild(svgEl('path', { d: geo.liveLine, class: 'spark-line spark-live-line' }));
      const scale = document.createElement('div');
      scale.className = 'spark-scale';
      scale.append(
        axisLabel('top', 'max', String(Math.round(geo.maxV))),
        axisLabel('bottom', 'min', String(Math.round(geo.minV))),
      );
      const plot = document.createElement('div');
      plot.className = 'spark-plot';
      plot.appendChild(svg);
      geo.fails.forEach((p) => plot.appendChild(placeDot('spark-fail', p)));
      plot.appendChild(placeDot('spark-dot' + (live.active ? ' live' : ''), geo.end));
      ref.wrap.append(scale, plot);
    }
    const latest = live.value > 0 ? live.value : ref.latest;
    ref.latestEl.textContent = latest > 0 ? latest.toFixed(1) : '--';
    ref.latestEl.classList.toggle('live', live.active);
    ref.latestTagEl.textContent = live.active ? 'LIVE' : '最新';
    if (ref.phasePill) {
      ref.phasePill.classList.toggle('hidden', !live.active);
      ref.phasePill.textContent = live.active ? `${live.phase}${live.count > 1 ? ` ×${live.count}` : ''}` : '';
    }
  }

  function buildSparkline(g, avgTps, phasePill) {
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
    sparkSeq += 1;
    const ref = {
      id: sparkSeq,
      wrap,
      latestEl,
      latestTagEl,
      phasePill,
      points,
      avg: avgTps,
      latest: points.length ? points[points.length - 1].v : 0,
      live: null,
    };
    state.sparkRefs.set(g.key, ref);
    paintSpark(ref);
    return row;
  }

  function updateSparkLive(liveTurns) {
    const byKey = liveByGroup(liveTurns);
    state.sparkRefs.forEach((ref, key) => {
      const slot = byKey.get(key);
      const next = slot
        ? { active: true, value: slot.value, phase: slot.phase, count: slot.count }
        : { active: false, value: 0, phase: '', count: 0 };
      const prev = ref.live || { active: false, value: 0, phase: '', count: 0 };
      if (prev.active === next.active && prev.value === next.value && prev.phase === next.phase && prev.count === next.count) return;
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
    const liveOnly = [];
    liveByGroup(m.live_turns).forEach((slot, key) => {
      if (!groupsMap.has(key)) liveOnly.push({ key, source: 'codex', label: slot.label, runs: [] });
    });
    const groups = [...liveOnly, ...groupsMap.values()];

    const histKey = JSON.stringify({ historyState, codexRuns, agyRuns, liveOnly: liveOnly.map((g) => g.key) });
    if (histKey === state.cache.history && historySlot.childElementCount > 0) {
      paintOverview(m);
      return;
    }
    state.cache.history = histKey;
    state.cache.overview = '';
    historySlot.replaceChildren();
    state.sparkRefs = new Map();

    const histCard = document.createElement('div');
    histCard.className = 'item-card';
    const hHead = document.createElement('div');
    hHead.className = 'item-head';
    const hLeft = document.createElement('div');
    hLeft.className = 'run-tags';
    const hTitle = document.createElement('span');
    hTitle.className = 'mono-title';
    hTitle.textContent = '各模型速率';
    const scopePill = document.createElement('span');
    scopePill.className = 'pill';
    scopePill.textContent = '本机全部项目';
    hLeft.append(hTitle, scopePill);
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
    hHead.append(hLeft, hBadge);

    const overview = document.createElement('div');
    overview.className = 'speed-overview';
    state.overviewEl = overview;
    histCard.append(hHead, overview);
    paintOverview(m);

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
          srcPill.textContent = m.agy_session?.scope === 'session' ? '本会话' : 'AGY';
          sumTags.appendChild(srcPill);
        }

        if (g.runs.length) {
          const cntPill = document.createElement('span');
          cntPill.className = 'pill';
          cntPill.textContent = `${g.runs.length} 次`;
          sumTags.appendChild(cntPill);
        }

        const phasePill = document.createElement('span');
        phasePill.className = 'pill ok status-live hidden';
        sumTags.appendChild(phasePill);

        const sumMeta = document.createElement('span');
        sumMeta.className = 'run-meta';
        sumMeta.textContent = avgCache != null ? `缓存 ${avgCache.toFixed(1)}%` : '缓存 --';

        sumTop.append(sumTags, sumMeta);

        summary.append(sumTop, buildSparkline(g, avgTps, phasePill));
        details.appendChild(summary);

        const runsBox = document.createElement('div');
        runsBox.className = 'model-runs';
        if (!g.runs.length) {
          const none = document.createElement('div');
          none.className = 'muted-line';
          none.textContent = '暂无历史记录，任务完成后会出现在这里。';
          runsBox.appendChild(none);
        }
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
    renderSpeedHistoryCard(metrics);
    updateSparkLive(metrics?.live_turns);
  }

  function renderAtlas(graph) {
    const root = $('panel-atlas');
    const key = JSON.stringify(graph ?? null);
    if (key === state.cache.atlas && root.childElementCount > 0) return;
    window.BBXAtlas.render(root, graph, { onExport: graph ? () => downloadAtlas(graph) : undefined });
    state.cache.atlas = key;
  }

  function downloadAtlas(graph) {
    const html = window.BBXAtlas.exportHtml(graph);
    const url = URL.createObjectURL(new Blob([html], { type: 'text/html;charset=utf-8' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = 'blackbox-atlas.html';
    link.hidden = true;
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 0);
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
    if (!s.speed_metrics && state.status?.repo_hash === s.repo_hash) {
      s = { ...s, speed_metrics: state.status.speed_metrics };
    }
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

    const autopilot = $('autopilot-toggle');
    const autopilotOn = hasWs && s.autopilot === true;
    autopilot.disabled = !hasWs || state.busy;
    autopilot.classList.toggle('on', isActive && autopilotOn);
    autopilot.setAttribute('aria-pressed', String(autopilotOn));
    autopilot.textContent = autopilotOn ? (s.paused ? 'Autopilot · 暂停' : 'Autopilot · 开启') : 'Autopilot';

    $('sha-pill').textContent = 'B0:' + (s.release_sha || '--');

    const timerPill = $('timer-pill');
    timerPill.textContent = s.timer_installed ? '定时巡检: 已开启' : '定时巡检: 未启动';
    timerPill.className = 'pill ' + (s.timer_installed ? 'ok' : '');
    timerPill.title = 'SMTP: ' + (s.smtp_configured ? '已配' : '待填') + ' · API: ' + (s.api_configured ? '已配' : '本地兜底');

    if (s.atlas_graph) {
      state.atlasSnapshot = { repoHash: s.repo_hash, fingerprint: s.atlas_fingerprint };
      $('count-atlas').textContent = String(s.atlas_graph.nodes.length);
      renderAtlas(s.atlas_graph);
    } else if (state.atlasSnapshot && state.atlasSnapshot.repoHash !== s.repo_hash) {
      state.atlasSnapshot = null;
      $('count-atlas').textContent = '--';
      renderAtlas(null);
    }
    const atlasStale = hasWs && state.atlasSnapshot?.fingerprint !== s.atlas_fingerprint;
    $('atlas-stale').classList.toggle('hidden', !atlasStale);
    const commands = Array.isArray(s.slash_commands) ? s.slash_commands : null;
    $('count-cmds').textContent = String(commands?.length ?? '--');

    renderCommands(commands ?? []);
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
          renderSpeedHistoryCard(merged);
          updateSparkLive(merged.live_turns);
          if (prevCount > 0 && Number(res.live.live_count) === 0) {
            pollStatus();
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

  function refreshStatus({ includeAtlas = true, includeSpeed = true } = {}) {
    const pending = state.inFlightRefresh;
    if (pending) {
      if ((includeAtlas && !pending.includeAtlas) || (includeSpeed && !pending.includeSpeed)) {
        return pending.promise.then(() => refreshStatus({ includeAtlas, includeSpeed }));
      }
      return pending.promise;
    }
    const reqSeq = ++state.statusSeq;
    const prefsSeq = state.prefsPending ? null : state.prefsSeq;
    const p = (async () => {
      try {
        const res = await postApi('/api/status', { include_atlas: includeAtlas, include_speed: includeSpeed });
        if (!state.busy && state.statusSeq === reqSeq && res?.ok && res.status) {
          if (prefsSeq === state.prefsSeq) adoptServerPrefs(res.status.ui_prefs, res.status.ui_prefs_spec);
          renderStatus(res.status);
          return true;
        }
      } catch {
        if (!state.busy && state.statusSeq === reqSeq && !state.status) {
          $('ws-desc').textContent = '连接本地侧车失败，正在自动重试…';
        }
      } finally {
        state.inFlightRefresh = null;
      }
      return false;
    })();
    state.inFlightRefresh = { promise: p, includeAtlas, includeSpeed };
    return p;
  }

  function pollStatus() {
    if (!state.status) return refreshStatus();
    return refreshStatus({ includeAtlas: false, includeSpeed: state.activeTab === 'speed' });
  }

  function setBusy(busy) {
    state.busy = busy;
    $('ws-toggle').disabled = busy || !state.status?.has_workspace;
    $('autopilot-toggle').disabled = busy || !state.status?.has_workspace;
    $('refresh-btn').disabled = busy;
    $('atlas-stale').disabled = busy;
  }

  function showWorkspaceControlError(res, fallback) {
    showToast(res?.error === 'REPO_HASH_MISMATCH' ? '当前项目已切换，请刷新后重试' : fallback);
  }

  async function switchMode(targetMode, msg) {
    if (state.busy || !state.status?.has_workspace) return;
    setBusy(true);
    state.statusSeq += 1;
    try {
      const res = await postApi('/api/toggle', { mode: targetMode, repo_hash: state.status.repo_hash });
      if (res?.ok && res.status) {
        renderStatus(res.status);
        showToast(msg);
      } else {
        showWorkspaceControlError(res, '项目开关更新失败');
      }
    } catch {
      showToast('请求侧车切换失败');
    } finally {
      setBusy(false);
    }
  }

  $('ws-toggle').addEventListener('click', () => {
    const nextMode = state.status?.paused ? 'active' : 'paused';
    return switchMode(nextMode, nextMode === 'paused' ? '已暂停当前项目' : '已恢复当前项目');
  });

  $('autopilot-toggle').addEventListener('click', async () => {
    if (state.busy || !state.status?.has_workspace) return;
    const nextState = state.status.autopilot ? 'off' : 'on';
    setBusy(true);
    state.statusSeq += 1;
    try {
      const res = await postApi('/api/autopilot', { state: nextState, repo_hash: state.status.repo_hash });
      if (!res?.ok) {
        showWorkspaceControlError(res, 'Autopilot 更新失败');
        return;
      }
      renderStatus({ ...state.status, autopilot: res.autopilot, paused: res.paused });
      showToast(res.autopilot ? (res.paused ? 'Autopilot 将在项目恢复后启用' : 'Autopilot 已开启') : 'Autopilot 已关闭');
    } catch {
      showToast('Autopilot 更新失败');
    } finally {
      setBusy(false);
    }
  });

  $('refresh-btn').addEventListener('click', async () => {
    if (await refreshStatus()) showToast('已刷新实时状态');
  });
  $('atlas-stale').addEventListener('click', async () => {
    if (await refreshStatus()) showToast('已刷新黑盒地图');
    else showToast('黑盒地图刷新失败');
  });

  $('prefs-btn').addEventListener('click', () => {
    const panel = $('prefs-panel');
    const open = panel.classList.toggle('hidden') === false;
    $('prefs-btn').setAttribute('aria-expanded', String(open));
    $('prefs-btn').classList.toggle('active', open);
  });
  $('prefs-font').addEventListener('change', onPrefsFormChange);
  $('prefs-font-custom').addEventListener('input', onPrefsFormChange);
  $('prefs-size').addEventListener('input', onPrefsFormChange);
  $('prefs-reset').addEventListener('click', () => {
    applyPrefs(DEFAULT_PREFS);
    schedulePrefsSave();
    showToast('已恢复默认外观');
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
        await pollStatus();
      }
      scheduleStatusPoll();
    }, POLL_MS);
  }

  refreshStatus().finally(scheduleStatusPoll);
})();
