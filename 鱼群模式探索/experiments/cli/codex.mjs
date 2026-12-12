import { spawn } from 'node:child_process'
import { resolve } from 'node:path'
import { createInterface } from 'node:readline'

// The model supplies text. Neither a file in its working directory nor a model tool is an output channel.
const disabled = [
  'shell_tool', 'view_image', 'image_generation', 'plugins', 'browser_use', 'computer_use',
  'apps', 'memories', 'multi_agent', 'multi_agent_v2',
]
const stdioArgs = [
  'app-server', '--listen', 'stdio://', '-c', 'web_search="disabled"', '-c', 'project_doc_max_bytes=0',
  ...disabled.flatMap(feature => ['--disable', feature]),
]
const clientInfo = { name: 'fish_s3', title: 'Fish S3', version: '1.0.0' }

function connect(cwd, closeGraceMs) {
  const child = spawn('codex', stdioArgs, { cwd, stdio: ['pipe', 'pipe', 'ignore'] })
  let sequence = 0
  let failure, forceKill
  const pending = new Map()

  function stop(error) {
    if (failure) return
    failure = Object.assign(new Error(error.message ?? String(error), { cause: error }), {
      name: error.name ?? 'Error', closed: true,
    })
    for (const request of pending.values()) request.reject(failure)
    pending.clear()
    server.onFailure?.(failure)
    child.stdin.end()
    if (child.kill() && closeGraceMs != null) {
      forceKill = setTimeout(() => child.kill('SIGKILL'), closeGraceMs)
    }
  }

  function send(message) {
    child.stdin.write(JSON.stringify(message) + '\n')
  }

  function request(method, params) {
    if (failure) return Promise.reject(failure)
    return new Promise((resolve, reject) => {
      const id = ++sequence
      pending.set(id, { resolve, reject })
      send({ id, method, params })
    })
  }

  function receive({ id, method, params, result, error }) {
    if (method && id != null) {
      // No server-initiated calls, including command, file, permission or MCP approvals.
      send({ id, error: { code: -32601, message: 'Text-only client' } })
      throw new Error('Codex requested an unsupported client action: ' + method)
    }
    if (method) {
      if (method === 'mcpServer/startupStatus/updated') throw new Error('Unexpected Codex MCP server')
      server.onEvent?.(method, params)
      return
    }
    const rpc = pending.get(id)
    if (!rpc) throw new Error('Unexpected Codex response id')
    pending.delete(id)
    if (error) rpc.reject(new Error('Codex RPC: ' + error.message))
    else rpc.resolve(result)
  }

  const server = {
    request,
    get failure() { return failure },
    stop,
    async initialize() {
      await request('initialize', { clientInfo, capabilities: { experimentalApi: true, requestAttestation: false } })
      send({ method: 'initialized' })
    },
    async close() {
      stop(new Error('Codex worker closed'))
      await finished
    },
  }
  child.once('error', stop)
  child.stdin.on('error', stop)
  const finished = new Promise(resolve => child.once('close', (code, signal) => {
    stop(new Error('Codex app-server exited: ' + (signal ?? code)))
    clearTimeout(forceKill)
    resolve()
  }))
  createInterface({ input: child.stdout }).on('line', line => {
    if (failure) return
    try { receive(JSON.parse(line)) } catch (error) { stop(error) }
  })
  return server
}

export async function listCodexModels({ closeGraceMs } = {}) {
  const server = connect(process.cwd(), closeGraceMs)
  try {
    await server.initialize()
    const models = []
    let cursor
    do {
      const page = await server.request('model/list', { cursor, includeHidden: false })
      for (const entry of page.data) {
        if (entry.hidden) continue
        models.push({
          model: entry.model,
          effort: entry.supportedReasoningEfforts[0]?.reasoningEffort ?? entry.defaultReasoningEffort,
          fast: entry.serviceTiers.some(tier => tier.id === 'priority'),
        })
      }
      cursor = page.nextCursor
    } while (cursor)
    return models
  } finally {
    await server.close()
  }
}

function isTextOnly(result) {
  return result.thread.ephemeral && result.approvalPolicy === 'on-request' &&
    result.approvalsReviewer === 'user' && result.sandbox.type === 'readOnly' &&
    result.sandbox.networkAccess === false
}

function generate(server, threadId, prompt, effort, signal, onDelta) {
  signal?.throwIfAborted()
  const { promise, resolve, reject } = Promise.withResolvers()
  let usage = null
  let turnId
  let text = ''
  let commentary = false
  const abort = () => {
    if (turnId) server.request('turn/interrupt', { threadId, turnId }).catch(error => {
      if (server.onFailure === reject) server.stop(error)
    })
  }
  server.onFailure = reject
  server.onEvent = (method, event) => {
    if (event?.threadId !== threadId) return
    if (method === 'item/started' && !['userMessage', 'agentMessage', 'reasoning'].includes(event.item.type)) {
      throw new Error('Unexpected Codex item: ' + event.item.type)
    }
    if (method === 'item/started' && event.item.type === 'agentMessage') {
      commentary = event.item.phase === 'commentary'
    }
    if (method === 'item/agentMessage/delta' && !commentary && !signal?.aborted) onDelta?.(event.delta)
    if (method === 'item/completed' && event.item.type === 'agentMessage' && event.item.phase !== 'commentary') {
      text = event.item.text
    }
    if (method === 'thread/tokenUsage/updated') usage = event.tokenUsage.total
    if (method === 'turn/completed') {
      if (signal?.aborted) reject(signal.reason)
      else if (event.turn.status !== 'completed') reject(new Error(event.turn.error?.message ?? event.turn.status))
      else if (!text.trim()) reject(new Error('Codex returned no text'))
      else resolve({ text, usage })
    }
  }
  signal?.addEventListener('abort', abort, { once: true })
  server.request('turn/start', {
    threadId, effort, input: [{ type: 'text', text: prompt, text_elements: [] }],
  }).then(({ turn }) => {
    turnId = turn.id
    if (signal?.aborted) abort()
  }).catch(reject)
  return promise.finally(() => {
    signal?.removeEventListener('abort', abort)
    server.onEvent = server.onFailure = undefined
  })
}

export function createCodex({ cwd, model, effort, fast, closeGraceMs }) {
  const directory = resolve(cwd)
  let server, threadConfig, warmed, starting
  let busy = false
  let closed = false

  async function newThread() {
    const result = await server.request('thread/start', {
      cwd: directory, model, serviceTier: fast ? 'priority' : null,
      ephemeral: true, sandbox: 'read-only', approvalPolicy: 'on-request', approvalsReviewer: 'user',
      environments: [], dynamicTools: [], config: threadConfig,
      baseInstructions: 'You are a text-only generator. Return only the requested text. No tool calls, actions, or delegation.',
    })
    if (!isTextOnly(result)) server.stop(new Error('Codex did not confirm the requested restrictions'))
    if (result.model !== model || (fast && result.serviceTier !== 'priority')) {
      server.stop(new Error('Codex did not confirm requested model or speed tier'))
    }
    if (server.failure) throw server.failure
    return result.thread.id
  }

  async function prepare() {
    server = connect(directory, closeGraceMs)
    try {
      await server.initialize()
      // An empty map merges with inherited MCP registrations. Explicitly turn each one off.
      const { config } = await server.request('config/read', { cwd: directory })
      threadConfig = {
        mcp_servers: Object.fromEntries(Object.keys(config.mcp_servers ?? {}).map(id => [id, { enabled: false }])),
      }
      warmed = await newThread()
    } catch (error) {
      await server.close()
      throw Object.assign(error, { closed: true })
    }
  }

  return {
    get closed() { return closed || Boolean(server?.failure) },
    async start() {
      if (closed) throw Object.assign(new Error('Codex worker closed'), { closed: true })
      if (server?.failure) throw server.failure
      starting ??= prepare()
      await starting
    },
    async run(prompt, { signal, onDelta } = {}) {
      if (closed || !starting) throw Object.assign(new Error('Codex worker unavailable'), { closed })
      if (server.failure) throw server.failure
      if (busy) throw new Error('Codex worker busy')
      signal?.throwIfAborted()
      busy = true
      let threadId, forceClose
      const deadline = () => {
        forceClose = setTimeout(() => {
          server.stop(Object.assign(new Error('Codex cancellation timed out'), { name: 'AbortError' }))
        }, closeGraceMs)
      }
      if (closeGraceMs != null) signal?.addEventListener('abort', deadline, { once: true })
      try {
        await starting
        threadId = warmed ?? await newThread()
        warmed = undefined
        return { ...await generate(server, threadId, prompt, effort, signal, onDelta), model }
      } finally {
        try {
          if (threadId && !closed && !server.failure) {
            await server.request('thread/unsubscribe', { threadId }).catch(error => {
              server.stop(error)
              throw server.failure
            })
          }
        } finally {
          signal?.removeEventListener('abort', deadline)
          clearTimeout(forceClose)
          busy = false
        }
      }
    },
    async close() {
      closed = true
      await server?.close()
    },
  }
}
