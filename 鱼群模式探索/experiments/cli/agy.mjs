import { execFile, spawn } from 'node:child_process'
import { mkdir, mkdtemp, writeFile } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { createInterface } from 'node:readline'
import { promisify } from 'node:util'

const levels = ['none', 'low', 'medium', 'high', 'xhigh', 'max']
const tools = ['read_file', 'write_file', 'command', 'unsandboxed', 'mcp', 'read_url', 'execute_url', 'download_url']
const settings = JSON.stringify({
  agentMode: '', toolPermission: 'strict',
  permissions: { deny: tools.map(name => name + '(*)') },
})
const agent = `---
name: swarm-text
description: Return text only
mainAgent: true
subagent: false
tools: []
mcpServers: []
commandExecutionPolicy: off
---
Return only the requested text. No tools, commands, files, web calls, delegation or approval requests.
`

function splitModel(model) {
  const effort = model.split('-').at(-1)
  return levels.includes(effort) ? { base: model.slice(0, -(effort.length + 1)), effort } : { base: model }
}

export async function listAgyModels() {
  const { stdout } = await promisify(execFile)('agy', ['models'])
  const lowest = new Map()
  for (const row of stdout.split(/\r?\n/)) {
    const [model, label] = row.trim().split('\t')
    if (!label) continue
    const { base, effort } = splitModel(model)
    // Only direct generation models advertise a reasoning effort in this catalog.
    if (effort && (!lowest.has(base) || levels.indexOf(effort) < levels.indexOf(lowest.get(base).effort))) {
      lowest.set(base, { model, effort, fast: false })
    }
  }
  if (!lowest.size) throw new Error('agy models: no direct generation models')
  return [...lowest.values()]
}

// The process stays warm. Each prompt owns a new ACP session, with no transcript carried over.
export function createAgy({ cwd, model, effort, fast, closeGraceMs }) {
  if (!cwd || !model) throw new Error('agy requires cwd and model')
  if (fast) throw new Error('agy does not support a separate Fast tier')
  if (!Number.isSafeInteger(closeGraceMs) || closeGraceMs <= 0) throw new Error('agy requires closeGraceMs')
  const id = splitModel(model)
  const level = effort ?? id.effort
  if (!levels.includes(level) || (id.effort && level !== id.effort)) throw new Error('agy model/effort mismatch')
  const modelId = id.base + '-' + level
  let child, work, startPromise, closed = false, sessionId, turn, shutdownTimer
  let nextId = 0
  const pending = new Map()
  const exited = Promise.withResolvers()

  function end(error) {
    if (closed) return
    closed = true
    for (const job of pending.values()) job.reject(error)
    pending.clear()
    if (child?.pid && child.exitCode == null && child.signalCode == null) {
      child.stdin.end()
      shutdownTimer = setTimeout(forceStop, closeGraceMs)
    }
  }
  function forceStop() {
    end(new Error('agy unresponsive, worker closed'))
    if (child?.pid && child.exitCode == null && child.signalCode == null) child.kill('SIGKILL')
  }
  function send(message) {
    child.stdin.write(JSON.stringify({ jsonrpc: '2.0', ...message }) + '\n')
  }
  function ask(method, params) {
    if (closed) throw new Error('agy worker closed')
    const job = Promise.withResolvers()
    pending.set(++nextId, { ...job, method })
    send({ id: nextId, method, params })
    return job.promise
  }
  function cancel(error) {
    if (!turn || turn.error || closed) return
    turn.error = error || new DOMException('Cancelled', 'AbortError')
    if (turn.sent) send({ method: 'session/cancel', params: { sessionId } })
    turn.timer = setTimeout(forceStop, closeGraceMs)
  }
  function receive(message) {
    if (closed) return
    if (message.method && message.id != null) {
      const reply = message.method === 'session/request_permission'
        ? { result: { outcome: { outcome: 'cancelled' } } }
        : { error: { code: -32601, message: 'No client tools available' } }
      send({ id: message.id, ...reply })
      if (!message.params?.sessionId || message.params.sessionId === sessionId) {
        cancel(new Error('agy tool request denied'))
      }
      return
    }
    if (message.method === 'session/update') {
      if (!turn?.sent || turn.error || message.params.sessionId !== sessionId) return
      const update = message.params.update
      if (['tool_call', 'tool_call_update'].includes(update.sessionUpdate)) {
        cancel(new Error('agy tool use is forbidden'))
      } else if (update.sessionUpdate === 'agent_message_chunk' && update.content.type === 'text') {
        turn.text += update.content.text
        try { turn.onDelta?.(update.content.text) } catch (error) { cancel(error) }
      }
      return
    }
    const job = pending.get(message.id)
    if (!job) return
    pending.delete(message.id)
    if (message.error) job.reject(new Error(`agy ${job.method} failed (${message.error.code})`))
    else job.resolve(message.result)
  }

  async function newSession() {
    const session = await ask('session/new', { cwd: work, mcpServers: [] })
    sessionId = session.sessionId
    if (!sessionId || !session.models?.availableModels?.some(option => option.modelId === modelId)) {
      throw new Error(`agy model unavailable: ${modelId}`)
    }
    let options = session.configOptions
    const required = [['mode', 'default'], ['model', id.base], ['thought_level', level]]
    const current = key => options.find(option => option.id === key)?.currentValue
    for (const [configId, value] of required) {
      if (current(configId) !== value) {
        const result = await ask('session/set_config_option', { sessionId, configId, value })
        options = result.configOptions
      }
    }
    for (const [key, value] of required) {
      if (current(key) !== value) throw new Error(`agy did not set ${key}`)
    }
  }

  async function initialize() {
    work = await mkdtemp(join(resolve(cwd), 'agy-'))
    await mkdir(join(work, '.agents', 'agents'), { recursive: true })
    await writeFile(join(work, '.agents', 'agents', 'swarm-text.md'), agent)
    if (closed) throw new Error('agy worker closed')
    child = spawn('agy', [
      '--settings', settings, 'acp', '--stdio', '--sandbox', '--disable-telemetry',
      '--include-default-customizations=false', '--agent=swarm-text',
    ], { cwd: work, stdio: ['pipe', 'pipe', 'ignore'] })
    child.on('error', end)
    child.stdin.on('error', end)
    child.on('close', code => {
      clearTimeout(shutdownTimer)
      end(new Error(`agy exited (${code})`))
      exited.resolve()
    })
    createInterface({ input: child.stdout }).on('line', line => {
      try { receive(JSON.parse(line)) } catch { end(new Error('agy invalid ACP message')) }
    })
    const hello = await ask('initialize', {
      protocolVersion: 1, clientCapabilities: {}, clientInfo: { name: 'swarm', version: '1' },
    })
    if (!hello.agentCapabilities?.sessionCapabilities?.close) throw new Error('agy missing session/close')
    await newSession()
  }

  async function start() {
    if (closed) throw new Error('agy worker closed')
    startPromise ??= initialize().catch(async error => { await close(); throw error })
    return startPromise
  }

  async function run(prompt, { signal, onDelta } = {}) {
    if (closed) throw new Error('agy worker closed')
    if (!startPromise) throw new Error('agy worker not started')
    if (turn) throw new Error('agy worker busy')
    signal?.throwIfAborted()
    turn = { text: '', onDelta }
    const onAbort = () => cancel(signal.reason)
    signal?.addEventListener('abort', onAbort, { once: true })
    try {
      await startPromise
      if (!sessionId) await newSession()
      if (turn.error) throw turn.error
      turn.sent = true
      const result = await ask('session/prompt', { sessionId, prompt: [{ type: 'text', text: prompt }] })
      turn.sent = false
      if (result.stopReason !== 'end_turn') throw new Error(`agy stopped: ${result.stopReason}`)
      return { text: turn.text, usage: result.usage ?? null, model: modelId }
    } finally {
      try {
        turn.sent = false
        if (sessionId && !closed) await ask('session/close', { sessionId })
      } catch (error) {
        end(error)
        throw error
      } finally {
        sessionId = undefined
        signal?.removeEventListener('abort', onAbort)
        clearTimeout(turn.timer)
        const { error } = turn
        turn = null
        if (error) throw error
      }
    }
  }

  async function close() {
    if (!closed) {
      cancel(new Error('agy worker closed'))
      end(new Error('agy worker closed'))
    }
    if (!child) return
    await exited.promise
  }

  return { start, run, close, get closed() { return closed } }
}
