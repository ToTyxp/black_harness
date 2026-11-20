(() => {
  const POLL_MS = 5000;
  const $ = (id) => document.getElementById(id);

  const state = {
    busy: false,
    status: null,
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
    ['atlas', 'cmds'].forEach((k) => {
      const active = k === tab;
      $('tabbtn-' + k).classList.toggle('active', active);
      $('tabbtn-' + k).setAttribute('aria-selected', active ? 'true' : 'false');
      $('panel-' + k).classList.toggle('hidden', !active);
    });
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

    renderAtlas(s.atlas_modules || []);
    renderCommands(s.slash_commands || []);
  }

  async function refreshStatus() {
    const previousStatus = state.status;
    try {
      const res = await postApi('/api/status');
      if (!state.busy && state.status === previousStatus && res?.ok && res.status) {
        renderStatus(res.status);
        return true;
      }
    } catch {
      if (!state.busy && state.status === previousStatus) {
        $('ws-desc').textContent = '连接本地侧车失败，正在自动重试…';
      }
    }
    return false;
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

  ['atlas', 'cmds'].forEach((k) => {
    $('tabbtn-' + k).addEventListener('click', () => setTab(k));
  });

  refreshStatus();
  setInterval(() => {
    if (!document.hidden && !state.busy) {
      refreshStatus();
    }
  }, POLL_MS);
})();
