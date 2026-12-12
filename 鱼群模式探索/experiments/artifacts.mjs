import { once } from 'node:events'
import { readFile } from 'node:fs/promises'
import { createServer } from 'node:http'
import { artifactHeaders } from './probe.mjs'

const loopback = '127.0.0.1'
const prefix = '/p/'
const isArtifactId = id => typeof id === 'string' &&
  /^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$/.test(id)

/** Expose only the verified file selected by the caller, unchanged. */
export async function serveArtifacts(resolveFile) {
  const server = createServer(async (req, res) => {
    if (req.headers.host !== host) return res.writeHead(403).end()
    if (req.method !== 'GET') return res.writeHead(405, { allow: 'GET' }).end()
    const id = req.url.startsWith(prefix) && req.url.slice(prefix.length)
    if (!isArtifactId(id)) return res.writeHead(404).end()
    try {
      const path = resolveFile(id)
      if (!path) return res.writeHead(404).end()
      const html = await readFile(path)
      res.writeHead(200, artifactHeaders).end(html)
    } catch (error) {
      res.writeHead(error.code === 'ENOENT' ? 404 : 500).end()
    }
  })
  server.listen(0, loopback)
  await once(server, 'listening')
  const host = `${loopback}:${server.address().port}`
  let closing
  return {
    url(id) {
      if (!isArtifactId(id)) throw new TypeError('无效的作品 ID')
      return `http://${host}${prefix}${id}`
    },
    async close() {
      if (!closing) {
        closing = server[Symbol.asyncDispose]()
        server.closeAllConnections()
      }
      await closing
    }
  }
}
