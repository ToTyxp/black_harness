(() => {
  const POLL_MS = 5000;
  const $ = (id) => document.getElementById(id);

  const state = {
    tab: 'atlas',
    tabChosen: false,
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
    }, 2200);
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
      showToast('已复制指令 (粘贴回车即可执行): ' + cmd);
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
    state.tab = tab;
    ['atlas', 'cmds', 'inbox'].forEach((k) => {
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
      msg.textContent = '当前项目尚未建立 openspec/atlas.md 黑盒地图。';
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'action-btn';
      btn.style.alignSelf = 'flex-start';
      btn.textContent = '发 /bbx-spec 初始化黑盒地图';
      btn.addEventListener('click', () => sendOrCopyCommand('/bbx-spec'));
      card.append(msg, btn);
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
      const badge = document.createElement('span');
      badge.className = 'pill';
      badge.textContent = m.status;
      head.append(title, badge);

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

  function renderInbox(tickets) {
    const root = $('panel-inbox');
    root.replaceChildren();
    if (!tickets.length) {
      const card = document.createElement('div');
      card.className = 'item-card';
      const ok = document.createElement('div');
      ok.style.fontWeight = '500';
      ok.textContent = '✓ 当前无未结 OPEN 异常工单（Zero-Diff 静默守护中）';
      const sub = document.createElement('div');
      sub.className = 'muted-line';
      sub.textContent = '没有新增异常事件时，后台 0 API 消耗、0 报警邮件打扰。';
      card.append(ok, sub);
      root.appendChild(card);
      return;
    }

    tickets.forEach((t) => {
      const card = document.createElement('div');
      card.className = 'item-card';

      const head = document.createElement('div');
      head.className = 'item-head';
      const title = document.createElement('span');
      title.className = 'mono-title';
      title.textContent = '[' + t.severity + '] ' + t.ticket_id + ' · ' + t.summary_code;

      const fixBtn = document.createElement('button');
      fixBtn.type = 'button';
      fixBtn.className = 'action-btn';
      fixBtn.textContent = '呼叫 /bbx-doctor';
      fixBtn.addEventListener('click', () => sendOrCopyCommand('/bbx-doctor'));
      head.append(title, fixBtn);

      const meta = document.createElement('div');
      meta.className = 'flow-line';
      meta.textContent =
        '组件: ' + (t.components || []).join(', ') +
        ' | 类型: ' + (t.anomaly_types || []).join(', ') +
        ' | 事件数: ' + t.event_count;

      card.append(head, meta);
      root.appendChild(card);
    });
  }

  function renderStatus(s) {
    if (!s) return;
    state.status = s;
    const hasWs = Boolean(s.has_workspace);
    const isActive = s.workspace_mode === 'active';

    const dot = $('ws-dot');
    dot.className = 'status-dot ' + (hasWs ? (isActive ? 'active' : 'paused') : '');

    $('ws-title').textContent = hasWs
      ? ('当前项目：' + s.workspace_name)
      : '当前对话未绑定项目工作区';

    if (!hasWs) {
      $('ws-desc').textContent = '打开任意代码仓对话后，可直接拨动右侧开关启停该项目契约门禁。';
    } else if (isActive) {
      $('ws-desc').textContent = '契约黑盒门禁与异常遥测开启中（点击右侧开关可随时暂停本项目）';
    } else {
      $('ws-desc').textContent = '本项目已暂停门禁与遥测采集，处于自由对话开发模式';
    }

    const toggle = $('ws-toggle');
    toggle.disabled = !hasWs || state.busy;
    toggle.classList.toggle('on', hasWs && isActive);
    toggle.setAttribute('aria-checked', hasWs && isActive ? 'true' : 'false');

    $('sha-pill').textContent = 'B0:' + (s.release_sha || '--');

    const timerPill = $('timer-pill');
    timerPill.textContent = s.timer_installed ? '定时巡检: 已开启' : '巡检: 手动模式';
    timerPill.className = 'pill ' + (s.timer_installed ? 'ok' : '');

    const inboxPill = $('inbox-pill');
    inboxPill.textContent = 'OPEN 工单: ' + (s.open_count || 0);
    inboxPill.className = 'pill ' + ((s.open_count || 0) > 0 ? 'err' : 'ok');

    $('count-atlas').textContent = String((s.atlas_modules || []).length);
    $('count-cmds').textContent = String((s.slash_commands || []).length);
    $('count-inbox').textContent = String(s.open_count || 0);

    renderAtlas(s.atlas_modules || []);
    renderCommands(s.slash_commands || []);
    renderInbox(s.open_tickets || []);

    if (!state.tabChosen) {
      setTab((s.open_count || 0) > 0 ? 'inbox' : 'atlas');
    }
  }

  async function refreshStatus() {
    try {
      const res = await postApi('/api/status');
      if (res?.ok && res.status) {
        renderStatus(res.status);
      }
    } catch {
      $('ws-desc').textContent = '连接本地侧车失败，正在自动重试…';
    }
  }

  $('ws-toggle').addEventListener('click', async () => {
    if (state.busy || !state.status?.has_workspace) return;
    const nextMode = state.status.workspace_mode === 'active' ? 'paused' : 'active';
    state.busy = true;
    $('ws-toggle').disabled = true;
    try {
      const res = await postApi('/api/toggle', { mode: nextMode });
      if (res?.ok && res.status) {
        renderStatus(res.status);
        showToast(nextMode === 'paused' ? '已暂停当前项目契约门禁与遥测' : '已恢复当前项目契约黑盒门禁');
      } else {
        showToast('切换失败: ' + (res?.error || 'UNKNOWN'));
      }
    } catch {
      showToast('请求侧车切换失败');
    } finally {
      state.busy = false;
      $('ws-toggle').disabled = !state.status?.has_workspace;
    }
  });

  $('scan-btn').addEventListener('click', async () => {
    if (state.busy) return;
    state.busy = true;
    const btn = $('scan-btn');
    const orig = btn.textContent;
    btn.disabled = true;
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
      state.busy = false;
      btn.disabled = false;
      btn.textContent = orig;
    }
  });

  $('refresh-btn').addEventListener('click', () => {
    refreshStatus().then(() => showToast('已刷新实时状态'));
  });

  ['atlas', 'cmds', 'inbox'].forEach((k) => {
    $('tabbtn-' + k).addEventListener('click', () => {
      state.tabChosen = true;
      setTab(k);
    });
  });

  refreshStatus();
  setInterval(() => {
    if (!document.hidden && !state.busy) {
      refreshStatus();
    }
  }, POLL_MS);
})();
