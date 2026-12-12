import assert from 'node:assert/strict'
import { randomUUID } from 'node:crypto'
import { mkdir, mkdtemp, rmdir, unlink, writeFile } from 'node:fs/promises'
import { request } from 'node:http'
import { fileURLToPath } from 'node:url'
import { test } from 'node:test'
import { chromium } from 'playwright-core'
import { serveArtifacts } from '../experiments/artifacts.mjs'
import { artifactHeaders } from '../experiments/probe.mjs'
import { settings } from '../experiments/settings.mjs'

const status = (url, options) => new Promise((resolve, reject) => {
  request(url, options, response => {
    response.resume()
    resolve(response.statusCode)
  }).on('error', reject).end()
})

test('只允许回环主机读取已登记作品，不提供首页、控制 API 或目录', async t => {
  const calls = []
  const server = await serveArtifacts(id => { calls.push(id) })
  t.after(() => server.close())
  const id = randomUUID()
  const link = server.url(id)
  const { origin, port } = new URL(link)
  assert.equal(link, `http://127.0.0.1:${port}/p/${id}`)
  assert.throws(() => server.url('not-an-id'), TypeError)
  assert.equal(await status(link, { headers: { host: 'unrelated.invalid:' + port } }), 403)
  for (const method of ['POST', 'HEAD', 'OPTIONS']) assert.equal(await status(link, { method }), 405)
  for (const path of ['/', '/api/state', '/api/events', '/api/command', '/p/', '/p/invalid',
    '/p/A1111111-1111-4111-8111-111111111111', '/p/' + id + '/more', '/p/' + id + '?list=true']) {
    assert.equal(await status(origin + path), 404)
  }
  assert.deepEqual(calls, [])
  assert.equal(await status(link), 404)
  assert.deepEqual(calls, [id])
})

test('从宿主聊天进入原型，原文可交互，CSP 生效，关闭后不可访问', async t => {
  const tmp = fileURLToPath(new URL('../tmp/', import.meta.url))
  await mkdir(tmp, { recursive: true })
  const dir = await mkdtemp(tmp + 'trial-artifact-')
  const path = dir + '/test.html'
  const html = `<!doctype html><meta charset="utf-8"><title>试读</title>
    <button data-try onclick="this.textContent='已标记'">标记</button>
    <script>
      document.addEventListener('securitypolicyviolation', event => {
        document.body.dataset.blocked = event.violatedDirective
      })
      fetch('/not-an-api').catch(() => {})
    </script>`
  await writeFile(path, html)
  t.after(async () => { await unlink(path); await rmdir(dir) })
  const id = randomUUID()
  const server = await serveArtifacts(key => key === id ? path : undefined)
  t.after(() => server.close())
  const url = server.url(id)
  const browser = await chromium.launch({ channel: settings.chrome, headless: true })
  t.after(() => browser.close())
  const page = await browser.newPage()
  page.setDefaultTimeout(settings.probeMs)
  const host = 'https://chat.example.invalid/'
  await page.route(host, route => route.fulfill({
    contentType: 'text/html; charset=utf-8', body: `<a href="${url}">试一试</a>`
  }))
  await page.goto(host)
  const [response] = await Promise.all([
    page.waitForResponse(url), page.getByRole('link', { name: '试一试' }).click()
  ])
  assert.equal(response.status(), 200)
  assert.equal(await response.text(), html)
  for (const [key, value] of Object.entries(artifactHeaders)) assert.equal(response.headers()[key], value)
  await page.locator('body[data-blocked="connect-src"]').waitFor()
  assert.equal(await page.evaluate(() => self.origin), 'null')
  await page.getByRole('button', { name: '标记' }).click()
  assert.equal(await page.locator('[data-try]').innerText(), '已标记')
  await server.close()
  await assert.rejects(status(url), { code: 'ECONNREFUSED' })
})
