import assert from 'node:assert/strict'
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises'
import { delimiter, join, resolve } from 'node:path'
import { test } from 'node:test'
import { createAgy, listAgyModels } from '../experiments/cli/agy.mjs'

// Synthetic public CLI/ACP peer. The tests never touch a login or consume an inference.
const peer = `#!/usr/bin/env node
import assert from 'node:assert/strict'
import { createInterface } from 'node:readline'
const args = process.argv.slice(2)
if (args[0] === 'models') {
  console.log('one-medium\\tOne (Medium)\\ntwo-low\\tTwo (Low)\\none-low\\tOne (Low)\\nrouter\\tOrchestrator')
  process.exit()
}
assert.ok(args.includes('--sandbox'))
assert.ok(!args.includes('--dangerously-skip-permissions'))
const options = JSON.parse(args[args.indexOf('--settings') + 1])
assert.equal(options.toolPermission, 'strict')
for (const action of ['command', 'read_file', 'write_file', 'execute_url', 'read_url', 'mcp']) {
  assert.ok(options.permissions.deny.includes(action + '(*)'))
}
function send(msg) { console.log(JSON.stringify({ jsonrpc:'2.0', ...msg })) }
function notice(sessionId, sessionUpdate, text) {
  send({method:'session/update',params:{sessionId,update:{sessionUpdate,content:{type:'text',text}}}})
}
let sessionId, config, answer, command, denied, count = 0
for await (const line of createInterface({input:process.stdin})) {
  const {id,method,params,result}=JSON.parse(line)
  const ok=result=>send({id,result})
  if (method==='initialize') {
    assert.deepEqual(params.clientCapabilities,{})
    ok({agentCapabilities:{sessionCapabilities:{close:{}}}})
  } else if (method==='session/new') {
    assert.equal(sessionId,undefined)
    assert.deepEqual(params.mcpServers,[])
    sessionId='s'+(++count)
    config={mode:'default', model:'two', thought_level:'medium'}
    ok({sessionId,models:{availableModels:[{modelId:'one-low'}]},configOptions:[]})
  } else if (method==='session/set_config_option') {
    config[params.configId]=params.value
    ok({configOptions:Object.entries(config).map(([id,currentValue])=>({id,currentValue}))})
  } else if (method==='session/prompt') {
    assert.deepEqual(config,{mode:'default',model:'one',thought_level:'low'})
    assert.equal(sessionId,params.sessionId)
    answer=ok
    command=params.prompt[0].text
    if(command==='approval'){
      send({method:'session/request_permission',id:'ask',params:{sessionId}})
    } else if(command==='tool') {
      notice(sessionId,'tool_call','unwanted')
    } else if(command==='disconnect') {
      process.exit(2)
    } else if(command==='truncated') {
      ok({stopReason:'max_tokens'})
    } else if(command==='bad') {
      console.log('malformed')
    } else {
      notice('stale','agent_message_chunk','old')
      notice(sessionId,'agent_thought_chunk','hidden')
      notice(sessionId,'agent_message_chunk',sessionId)
      if(!['cancel','ignore'].includes(command)){
        notice(sessionId,'agent_message_chunk',command)
        ok({stopReason:'end_turn',usage:{outputTokens:1}})
      }
    }
  } else if (id==='ask') {
    assert.deepEqual(result.outcome,{outcome:'cancelled'})
    denied=true
  } else if (method==='session/cancel') {
    assert.equal(sessionId,params.sessionId)
    if (command==='approval') assert.ok(denied)
    if (command!=='ignore') {
      notice(sessionId,'agent_message_chunk','late')
      answer({stopReason:'cancelled'})
    }
  } else if (method==='session/close') {
    assert.equal(sessionId,params.sessionId)
    sessionId=undefined
    if(command==='unclosed') send({id,error:{code:-32000}})
    else ok({})
  } else throw new Error('Unexpected ACP call')
}
`

async function fixture(t, overrides) {
  await mkdir('tmp', { recursive: true })
  const cwd = await mkdtemp('tmp/agy-test-')
  const path = process.env.PATH
  process.env.PATH = resolve(cwd) + delimiter + path
  const config = { cwd, model: 'one-low', effort: 'low', fast: false, closeGraceMs: 2000, ...overrides }
  const worker = createAgy(config)
  t.after(async () => {
    process.env.PATH = path
    await worker.close()
    await rm(cwd, { recursive: true, force: true })
  })
  await writeFile(join(cwd, 'agy'), peer, { mode: 0o700 })
  return worker
}

test('agy chooses minimum visible effort for each direct model', async t => {
  await fixture(t)
  assert.deepEqual(await listAgyModels(), [
    { model: 'one-low', effort: 'low', fast: false },
    { model: 'two-low', effort: 'low', fast: false },
  ])
})

test('agy isolates prompts and forwards only matching text and usage', async t => {
  const worker = await fixture(t)
  await worker.start()
  const chunks = []
  const response = await worker.run('A', { onDelta: text => chunks.push(text) })
  assert.deepEqual(chunks, ['s1', 'A'])
  assert.deepEqual(response, { text: 's1A', model: 'one-low', usage: { outputTokens: 1 } })
  assert.equal((await worker.run('B')).text, 's2B')
  await assert.rejects(worker.run('truncated'), /max_tokens/)
  await worker.close()
  assert.equal(worker.closed, true)
  await assert.rejects(worker.run('C'), /closed/)
})

test('agy cancels a live request, rejects overlapping prompts and keeps the process warm', async t => {
  const worker = await fixture(t)
  await worker.start()
  const ctrl = new AbortController()
  const chunks = []
  const run = worker.run('cancel', { signal: ctrl.signal, onDelta(text) { chunks.push(text); ctrl.abort() } })
  await assert.rejects(worker.run('overlap'), /busy/)
  await assert.rejects(run, { name: 'AbortError' })
  assert.deepEqual(chunks, ['s1'])
  assert.equal(worker.closed, false)
  await assert.rejects(worker.run('skipped', { signal: ctrl.signal }), { name: 'AbortError' })
  assert.equal((await worker.run('ok')).text, 's2ok')
})

test('agy refuses permissions and tool calls and can render in a fresh session afterwards', async t => {
  const worker = await fixture(t)
  await worker.start()
  await assert.rejects(worker.run('approval'), /tool request denied/)
  await assert.rejects(worker.run('tool'), /tool use is forbidden/)
  assert.equal((await worker.run('ok')).text, 's3ok')
})

test('agy fails on an unexpected model without generating under another model', async t => {
  const worker = await fixture(t, { model: 'missing-low' })
  await assert.rejects(worker.start(), /model unavailable/)
  assert.equal(worker.closed, true)
})

test('agy retires a process that ignores cancellation', async t => {
  const worker = await fixture(t, { closeGraceMs: 20 })
  await worker.start()
  const ctrl = new AbortController()
  await assert.rejects(worker.run('ignore', { signal: ctrl.signal, onDelta: () => ctrl.abort() }), { name: 'AbortError' })
  assert.equal(worker.closed, true)
})

test('agy aborts the live turn on close and handles repeated close', async t => {
  const worker = await fixture(t)
  await worker.start()
  const started = Promise.withResolvers()
  const active = worker.run('cancel', { onDelta: started.resolve })
  await started.promise
  const failure = assert.rejects(active, /worker closed/)
  await Promise.all([worker.close(), worker.close(), failure])
  await assert.rejects(worker.start(), /worker closed/)
})

test('agy retires a process if the prior context cannot be closed', async t => {
  const worker = await fixture(t)
  await worker.start()
  await assert.rejects(worker.run('unclosed'), /session\/close failed/)
  assert.equal(worker.closed, true)
})

for (const fault of ['bad', 'disconnect']) {
  test('agy propagates ACP failure: ' + fault, async t => {
    const worker = await fixture(t)
    await worker.start()
    await assert.rejects(worker.run(fault), /invalid ACP|exited/)
    assert.equal(worker.closed, true)
  })
}
