// A tab represents one direction in one round. Retain the viewed version as
// new directions arrive, even when the server revises its grouping.
export function arrangement(items, activeId) {
  const active = items.find(item => item.id === activeId)
  const rounds = [...new Set(items.map(item => item.round))].sort((a, b) => b - a)
  const peers = items.filter(item => item.round === (active?.round ?? rounds[0]))
  const groups = Map.groupBy(peers, item => item.group || item.id)
  const current = active ?? peers[0]
  const variants = current ? groups.get(current.group || current.id) : []
  return {current, rounds, groups, variants}
}

export function feedbackFor(state, text, id, point) {
  const command = {type: 'feedback', project: state.project, round: state.round, text: text.trim()}
  if (id) command.id = id
  if (id && point) command.point = point
  return command
}

export function pointAt(rect, event) {
  const proportion = n => Math.min(1, Math.max(0, n))
  return {
    x: proportion((event.clientX - rect.left) / rect.width),
    y: proportion((event.clientY - rect.top) / rect.height)
  }
}

export function isLocalPage(path, origin) {
  if (!path?.startsWith('/')) return false
  try { return new URL(path, origin).origin === origin } catch { return false }
}

function mount() {
  const $ = selector => document.querySelector(selector)
  const frames = new Map()
  const prompt = $('#prompt'), reply = $('#reply'), scope = $('#scope')
  const viewer = $('#viewer'), target = $('#target'), pin = $('#pin')
  let state, activeId, point, drafting = false, pending = false, online = false
  let lastError = ''

  function refreshForms() {
    $('#start-form button').disabled = pending || !online || !prompt.value.trim()
    $('#reply-form button').disabled = pending || !online || !reply.value.trim()
    $('#stop').disabled = pending || !online
    prompt.readOnly = reply.readOnly = pending
    const notice = $('#notice')
    const noNewDraft = !drafting && state?.status === 'done' && state.items.length &&
      !state.items.some(item => item.round === state.round)
    notice.textContent = lastError || (!online ? '正在连接试用间…' :
      noNewDraft ? state.message || '这一轮没能生成新稿，仍可试用之前的版本。' : '')
    notice.hidden = !notice.textContent
  }

  function setMark(marking = false, location = null) {
    point = location
    target.hidden = !marking
    pin.hidden = !point
    $('#mark').setAttribute('aria-pressed', String(marking))
    if (point) {
      pin.style.left = `clamp(16px, ${point.x * 100}%, 100% - 16px)`
      pin.style.top = `clamp(16px, ${point.y * 100}%, 100% - 16px)`
      scope.value = 'item'
      reply.placeholder = '这里想怎么改？'
    } else {
      reply.placeholder = '说说你的想法…'
    }
  }

  function preview(item) {
    for (const [id, frame] of frames) frame.hidden = id !== item.id
    if (frames.has(item.id)) return
    const frame = document.createElement('iframe')
    frame.setAttribute('sandbox', 'allow-scripts')
    frame.referrerPolicy = 'no-referrer'
    frame.title = item.title
    frame.src = item.url
    $('#stage').append(frame)
    frames.set(item.id, frame)
  }

  // Avoid replacing controls underneath a pointer or resetting horizontal scroll.
  function choices(control, options, value) {
    const buttons = control.id === 'directions'
    const key = JSON.stringify(options)
    if (control.dataset.key !== key) {
      control.dataset.key = key
      control.replaceChildren(...options.map(([id, label], index) => {
        if (!buttons) return new Option(label, id)
        const button = document.createElement('button')
        button.dataset.order = String(index + 1).padStart(2, '0')
        button.value = id
        button.title = label
        const span = document.createElement('span')
        span.textContent = label
        button.append(span)
        return button
      }))
    }
    if (!buttons) control.value = value
    else for (const button of control.children) {
      button.setAttribute('aria-pressed', String(button.value === value))
    }
  }

  function show(id) {
    const {current, rounds, groups, variants} = arrangement(state.items, id)
    const running = state.status === 'running'
    if (activeId !== current?.id) {
      setMark()
      if (!reply.value) scope.value = current ? 'item' : 'idea'
    }
    activeId = current?.id
    scope.hidden = !current
    $('nav').hidden = !current
    $('#waiting').hidden = Boolean(current)
    $('#tip').textContent = current ? [current.action, current.result].filter(Boolean).join(' · ') : ''
    $('#tip').title = $('#tip').textContent
    if (!current) {
      $('#waiting h2').textContent = running ? state.question || '正在试做…' :
        state.status === 'stopped' ? '本轮已停止' : '还没有能试的版本'
      $('#question').hidden = running
      $('#waiting p').textContent = state.message || (running ? '第一份原型做好后会出现在这里。' : '补充一句想法，继续试试。')
      return
    }
    $('#question').hidden = false
    choices($('#round'), rounds.map(n => [n, `第 ${n} 轮`]), current.round)
    $('#latest').hidden = rounds[0] === current.round
    $('#latest').textContent = `看第 ${rounds[0]} 轮`
    const directions = [...groups.values()].map(([first]) => [first.id, first.title])
    choices($('#directions'), directions, variants[0].id)
    $('#variants').hidden = variants.length < 2
    choices($('#variants'), variants.map((item, i) => [item.id, `同类 ${i+1}/${variants.length} · ${item.title}`]), current.id)
    preview(current)
  }

  function render() {
    const trial = state.project && !drafting
    $('#intro').hidden = Boolean(trial)
    $('#trial').hidden = !trial
    $('#new').hidden = !trial
    $('#back-to-trial').hidden = !drafting || !state.project
    $('#idea').textContent = trial ? state.idea : ''
    $('#idea').title = $('#idea').textContent
    $('#stop').hidden = state.status !== 'running'
    $('#status').classList.toggle('busy', state.status === 'running')
    $('#status').textContent = state.status === 'running' ? `第 ${state.round} 轮试做中` :
      state.status === 'stopped' ? '已停止' : ''
    if (trial) {
      $('#question').textContent = state.question
      show(activeId)
    } else {
      $('#examples').replaceChildren(...state.examples.map(text => {
        const button = document.createElement('button')
        const icon = document.createElementNS('http://www.w3.org/2000/svg', 'svg')
        const use = document.createElementNS(icon.namespaceURI, 'use')
        icon.setAttribute('class', 'icon')
        use.setAttribute('href', '#example')
        icon.append(use)
        button.append(icon, text)
        button.onclick = () => {
          prompt.value = text
          prompt.focus()
          prompt.dispatchEvent(new Event('input'))
        }
        return button
      }))
    }
    refreshForms()
  }

  function apply(next) {
    if (state?.project !== next.project) {
      if (viewer.classList.contains('focused')) fullscreen(false)
      for (const frame of frames.values()) frame.remove()
      frames.clear()
      activeId = undefined
      drafting = false
      reply.value = ''
      scope.value = 'idea'
      setMark()
    } else if (next.round < state.round) return
    const items = next.items.filter(item => isLocalPage(item.url, location.origin))
    if (items.length !== next.items.length) lastError = '有一个原型地址不可用。'
    state = {...next, items}
    render()
  }

  async function command(payload, input) {
    if (pending || !online) return
    pending = true
    lastError = ''
    refreshForms()
    const before = state
    try {
      const response = await fetch('/api/command', {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-Swarm': '1'},
        body: JSON.stringify(payload)
      })
      const next = await response.json()
      if (!response.ok) throw new Error(next.error || '发送失败，请再试一次。')
      if (input) {
        input.value = ''
        input.style.height = ''
        setMark()
      }
      // An SSE snapshot can already contain work finished after command acceptance.
      if (state === before || (state.project === next.project && state.round < next.round)) apply(next)
    } catch (error) {
      lastError = error.message
    } finally {
      pending = false
      refreshForms()
    }
  }

  for (const input of [prompt, reply]) {
    input.oninput = () => {
      if (online) lastError = ''
      input.style.height = 'auto'
      input.style.height = input.scrollHeight + 'px'
      refreshForms()
    }
    input.onkeydown = event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
        event.preventDefault()
        if (input.value.trim()) input.form.requestSubmit()
      }
    }
  }
  $('#start-form').onsubmit = event => {
    event.preventDefault()
    command({type: 'start', text: prompt.value.trim()}, prompt)
  }
  $('#reply-form').onsubmit = event => {
    event.preventDefault()
    command(feedbackFor(state, reply.value, scope.value === 'item' ? activeId : null, point), reply)
  }
  $('#stop').onclick = () => command({type: 'stop', project: state.project, round: state.round})
  $('#new').onclick = () => { drafting = true; render(); prompt.focus() }
  $('#back-to-trial').onclick = () => { drafting = false; render() }
  $('#directions').onclick = event => {
    const button = event.target.closest('button')
    if (button?.getAttribute('aria-pressed') === 'false') show(button.value)
  }
  $('#round').onchange = event => show(state.items.find(item => item.round === Number(event.target.value)).id)
  $('#variants').onchange = event => show(event.target.value)
  $('#latest').onclick = () => show()
  scope.onchange = () => { if (scope.value === 'idea') setMark() }
  $('#mark').onclick = () => setMark(target.hidden)
  pin.onclick = () => setMark()
  target.onclick = event => {
    setMark(false, pointAt(target.getBoundingClientRect(), event))
    if (viewer.classList.contains('focused')) fullscreen(false)
    reply.focus()
  }
  function fullscreen(on) {
    viewer.classList.toggle('focused', on)
    $('#full').title = on ? '退出全屏' : '全屏'
    $('#full').setAttribute('aria-label', $('#full').title)
    $('#full use').setAttribute('href', on ? '#contract' : '#expand')
    if (!on && document.fullscreenElement) document.exitFullscreen()
    if (on && viewer.requestFullscreen) viewer.requestFullscreen().catch(() => {})
  }
  $('#full').onclick = () => fullscreen(!viewer.classList.contains('focused'))
  document.onfullscreenchange = () => { if (!document.fullscreenElement) fullscreen(false) }
  document.onkeydown = event => {
    if (event.key !== 'Escape') return
    if (!target.hidden || point) setMark()
    else if (viewer.classList.contains('focused')) fullscreen(false)
    else if (drafting) $('#back-to-trial').click()
  }

  async function connect() {
    try {
      const response = await fetch('/api/state', {cache: 'no-store'})
      if (!response.ok) throw new Error('无法读取试用状态，请刷新页面。')
      apply(await response.json())
    } catch (error) {
      lastError = error.message
      refreshForms()
    }
    const stream = new EventSource('/api/events')
    stream.onopen = () => { online = true; lastError = ''; refreshForms() }
    stream.onerror = () => { online = false; lastError = '连接中断，正在重连…'; refreshForms() }
    stream.onmessage = event => apply(JSON.parse(event.data))
  }
  connect()
}

if (typeof document !== 'undefined') mount()
