import assert from 'node:assert/strict'
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises'
import { delimiter, join } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'
import { createCodex, listCodexModels } from '../experiments/cli/codex.mjs'

// A standalone protocol peer in PATH. Public calls only, with no model account or network.
const peer = String.raw`#!/usr/bin/env node
import { appendFileSync } from 'node:fs'
import { createInterface } from 'node:readline'
let seq = 0
let stall = false
let refuse = false
const log = message => appendFileSync(process.env.CODEX_FISH_TEST_LOG, JSON.stringify(message) + '\n')
log({ args: process.argv.slice(2) })
const send = message => process.stdout.write(JSON.stringify(message) + '\n')
const notify = (method, params) => send({ method, params })
const finish = (threadId, status) => notify('turn/completed', {threadId,turn:{status,error:{message:'generation failed'}}})
for await (const line of createInterface({ input: process.stdin })) {
  const msg=JSON.parse(line)
  log(msg)
  const { id, method, params:p }=msg
  const reply = result => send({ id, result })
  if (method==='initialize') reply({})
  if (method==='config/read') reply({config:{mcp_servers:{desk:{},other:{}}}})
  if (method==='model/list') {
    const name = p.cursor ?? 'first'
    const model = {model:name,hidden:false,serviceTiers:name==='first'?[{id:'priority'}]:[],
      supportedReasoningEfforts:[{reasoningEffort:'small'},{reasoningEffort:'large'}]}
    reply({data:[model,{hidden:true}],nextCursor:p.cursor?null:'next'})
  }
  if (method==='thread/start') {
    reply({thread:{id:'thread-'+ ++seq,ephemeral:true},model:p.model,serviceTier:p.model==='slow'?null:p.serviceTier,
      approvalPolicy:p.approvalPolicy,approvalsReviewer:p.approvalsReviewer,
      sandbox:{type:'readOnly',networkAccess:p.model==='permissive'}})
  }
  if (method==='turn/start') {
    const {threadId}=p
    const prompt=p.input[0].text
    if(prompt==='exit') process.exit(23)
    if(prompt==='error') {send({id,error:{message:'bad request'}});continue}
    reply({turn:{id:'turn-'+seq}})
    if(prompt==='permission') {send({id:30,method:'item/permissions/requestApproval',params:{threadId}});continue}
    if(prompt==='mcp') {notify('mcpServer/startupStatus/updated',{});continue}
    if(prompt==='broken') {process.stdout.write('invalid\n');continue}
    if(prompt==='failed') {finish(threadId,'failed');continue}
    if(prompt==='tool') {notify('item/started',{threadId,item:{type:'commandExecution'}});continue}
    notify('item/agentMessage/delta',{threadId:'other-thread',delta:'stale'})
    notify('item/started',{threadId,item:{type:'agentMessage',phase:'commentary'}})
    notify('item/agentMessage/delta',{threadId,delta:'commentary'})
    notify('item/started',{threadId,item:{type:'agentMessage',phase:'final_answer'}})
    notify('item/agentMessage/delta',{threadId,delta:'段落'})
    if(prompt==='stall') {stall=true; continue}
    if(prompt==='refuse') {refuse=true; continue}
    if(prompt==='wait') continue
    notify('item/completed',{threadId,item:{type:'agentMessage',text:prompt==='blank'?'':prompt}})
    notify('thread/tokenUsage/updated',{threadId,tokenUsage:{total:{totalTokens:17}}})
    finish(threadId,'completed')
  }
  if (method==='turn/interrupt') {
    if (stall) continue
    if (refuse) {send({id,error:{message:'interrupt refused'}});continue}
    reply({})
    finish(p.threadId,'interrupted')
  }
  if (method==='thread/unsubscribe') reply({status:'unsubscribed'})
}
`

async function setup(t, model = 'sample', closeGraceMs) {
  const root = fileURLToPath(new URL('../tmp/', import.meta.url))
  await mkdir(root, { recursive: true })
  const cwd = await mkdtemp(join(root, 'codex-test-'))
  const file = join(cwd, 'log')
  await writeFile(join(cwd, 'codex'), peer, { mode: 0o700 })
  const prev = process.env.PATH
  const previousLog = process.env.CODEX_FISH_TEST_LOG
  process.env.PATH = cwd + delimiter + prev
  process.env.CODEX_FISH_TEST_LOG = file
  const worker = createCodex({ cwd, model, effort: 'small', fast: true, closeGraceMs })
  t.after(async () => {
    await worker.close()
    process.env.PATH = prev
    if (previousLog === undefined) delete process.env.CODEX_FISH_TEST_LOG
    else process.env.CODEX_FISH_TEST_LOG = previousLog
    await rm(cwd, { recursive: true })
  })
  const log = async () => (await readFile(file, 'utf8')).trim().split('\n').map(line => JSON.parse(line))
  return { worker, log }
}

test('Codex lists visible models across pages, minimum effort and Fast support', async t => {
  await setup(t)
  assert.deepEqual(await listCodexModels(), [
    { model: 'first', effort: 'small', fast: true },
    { model: 'next', effort: 'small', fast: false },
  ])
})

test('Codex uses one text-only process and a separate ephemeral thread per request', async t => {
  const { worker, log } = await setup(t)
  await Promise.all([worker.start(), worker.start()])
  const chunks = []
  const result = await worker.run('one', { onDelta: text => chunks.push(text) })
  assert.deepEqual(result, { text: 'one', usage: { totalTokens: 17 }, model: 'sample' })
  assert.deepEqual(chunks, ['段落'])
  assert.equal((await worker.run('two')).text, 'two')
  await worker.close()
  assert.equal(worker.closed, true)
  const records = await log()
  assert.equal(records.filter(it => it.args).length, 1)
  assert.ok(records[0].args.includes('shell_tool'))
  assert.ok(records[0].args.includes('web_search="disabled"'))
  const threads = records.filter(it => it.method === 'thread/start')
  assert.equal(threads.length, 2)
  for (const { params } of threads) {
    assert.equal(params.sandbox, 'read-only')
    assert.equal(params.approvalsReviewer, 'user')
    assert.equal(params.ephemeral, true)
    assert.deepEqual(params.environments, [])
    assert.deepEqual(params.config.mcp_servers, { desk: { enabled: false }, other: { enabled: false } })
  }
  for (const method of ['turn/start', 'thread/unsubscribe']) {
    assert.deepEqual(records.filter(it => it.method === method).map(it => it.params.threadId), ['thread-1', 'thread-2'])
  }
  await assert.rejects(worker.run('closed'), /unavailable/)
})

test('Codex refuses concurrency, propagates cancellation and accepts a fresh request', async t => {
  const { worker, log } = await setup(t)
  await worker.start()
  const controller = new AbortController()
  const run = worker.run('wait', { signal: controller.signal, onDelta: () => controller.abort() })
  await assert.rejects(worker.run('in parallel'), /busy/)
  await assert.rejects(run, { name: 'AbortError' })
  assert.equal(worker.closed, false)
  await assert.rejects(worker.run('ignored', { signal: controller.signal }), { name: 'AbortError' })
  assert.equal((await worker.run('fresh')).text, 'fresh')
  const records = await log()
  assert.deepEqual(records.filter(it => it.method === 'turn/interrupt').map(it => it.params),
    [{ threadId: 'thread-1', turnId: 'turn-1' }])
  assert.equal(records.filter(it => it.method === 'turn/start').length, 2)
})

test('Codex closes a worker whose interrupt is not acknowledged', async t => {
  const { worker } = await setup(t, 'sample', 50)
  await worker.start()
  const controller = new AbortController()
  await assert.rejects(worker.run('stall', {
    signal: controller.signal, onDelta: () => controller.abort(),
  }), { name: 'AbortError', closed: true, message: /timed out/ })
  assert.equal(worker.closed, true)
  await assert.rejects(worker.run('fresh'), { closed: true })
})

test('Codex closes when the server rejects cancellation', async t => {
  const { worker } = await setup(t)
  await worker.start()
  const controller = new AbortController()
  await assert.rejects(worker.run('refuse', {
    signal: controller.signal, onDelta: () => controller.abort(),
  }), { closed: true, message: /interrupt refused/ })
  assert.equal(worker.closed, true)
})

test('Codex close interrupts an in-flight request and can be called twice', async t => {
  const { worker } = await setup(t)
  await worker.start()
  const { promise, resolve } = Promise.withResolvers()
  const run = worker.run('wait', { onDelta: resolve })
  await promise
  await Promise.all([worker.close(), worker.close(), assert.rejects(run, { closed: true })])
  assert.equal(worker.closed, true)
})

test('Codex rejects a less restrictive thread before submitting input', async t => {
  const { worker, log } = await setup(t, 'permissive')
  await assert.rejects(worker.start(), /restrictions/)
  assert.equal((await log()).some(it => it.method === 'turn/start'), false)
})

test('Codex rejects mismatched service tier before submitting input', async t => {
  const { worker, log } = await setup(t, 'slow')
  await assert.rejects(worker.start(), /speed tier/)
  assert.equal((await log()).some(it => it.method === 'turn/start'), false)
})

test('Codex surfaces RPC rejection, failed turns and empty output', async t => {
  const { worker } = await setup(t)
  await worker.start()
  await assert.rejects(worker.run('error'), /bad request/)
  await assert.rejects(worker.run('failed'), /generation failed/)
  await assert.rejects(worker.run('blank'), /no text/)
})

for (const [prompt, reason] of [
  ['exit', /exited/], ['permission', /unsupported client action/], ['tool', /Unexpected Codex item/],
  ['mcp', /MCP server/], ['broken', { name: 'SyntaxError', closed: true }],
]) {
  test('Codex stops the worker on ' + prompt, async t => {
    const { worker } = await setup(t)
    await worker.start()
    await assert.rejects(worker.run(prompt), reason)
    await assert.rejects(worker.run('fresh'), reason)
  })
}
