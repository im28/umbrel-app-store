import { execFile } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { promisify } from 'node:util'
import { createProxyServer } from 'http-proxy-3'

const login = '/umbrel-login'
const run = promisify(execFile)

function defaultGateway() {
  const route = readFileSync('/proc/net/route', 'utf8').split('\n')
    .map(line => line.trim().split(/\s+/)).find(fields => fields[1] === '00000000')
  if (!route || !/^[0-9A-F]{8}$/i.test(route[2])) throw Error('No Docker gateway')
  return [...Buffer.from(route[2], 'hex')].reverse().join('.')
}

async function issueCredential() {
  const { stdout } = await run('/home/t3/.local/bin/t3', [
    'auth', 'pairing', 'create', '--json', '--ttl', '1m', '--label', 'Umbrel dashboard',
  ], { timeout: 15000 })
  const { credential } = JSON.parse(stdout)
  if (!credential || typeof credential !== 'string') throw Error('Missing credential')
  return credential
}

// Umbrel strips its cookies. Trust only the host gateway on the protected route.
// An owner can disable app authentication in Umbrel settings. Check that the
// very same POST without a session is intercepted before issuing anything.
async function protectedByUmbrel(gateway, port) {
  const response = await fetch(`http://${gateway}:${port}${login}`, {
    method: 'POST', redirect: 'manual', signal: AbortSignal.timeout(3000),
  })
  await response.body?.cancel()
  if (response.status !== 302) return false
  const url = new URL(response.headers.get('location'))
  return url.pathname === '/app-auth' && url.searchParams.get('app') === 'im28-t3-code'
    && url.searchParams.get('path') === login
}

const page = `<!doctype html><meta charset="utf-8"><title>Opening T3 Code</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>body{color-scheme:light dark;background:Canvas;color:CanvasText;font:16px system-ui;margin:12vh auto;padding:1rem;max-width:32rem}</style>
<p>Opening T3 Code…</p><script>
fetch('/umbrel-login', {method:'POST', headers:{'X-T3-Dashboard':'1'}, redirect:'error'})
  .then(r => {
    if (!r.ok) throw Error()
    location.replace('/')
  }).catch(() => {
    document.querySelector('p').textContent = 'Could not open T3. Check that Umbrel authentication is enabled and T3 has started, then reload this page.'
  })
</script><noscript>Enable JavaScript to open T3 Code.</noscript>`

export function dashboard({ gateway, port = 3773, target = 'http://127.0.0.1:3773', issue = issueCredential }) {
  const proxy = createProxyServer({ target, ws: true })
  proxy.on('error', (_error, _req, res) => {
    if (!res.writeHead || res.headersSent) return res.destroy()
    res.writeHead(503).end('T3 is starting. Try again in a moment.')
  })
  const server = createServer(async (req, res) => {
    if (req.url !== login) return proxy.web(req, res)
    res.setHeader('Cache-Control', 'no-store')
    res.setHeader('Referrer-Policy', 'no-referrer')
    res.setHeader('Content-Security-Policy', "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'")
    if (req.socket.remoteAddress !== gateway) return res.writeHead(403).end()
    if (req.method === 'GET') return res.writeHead(200, {'Content-Type':'text/html; charset=utf-8'}).end(page)

    const proto = req.headers['x-forwarded-proto']
    if (req.method !== 'POST' || req.headers['x-t3-dashboard'] !== '1' ||
        !['http','https'].includes(proto) || req.headers.origin !== `${proto}://${req.headers.host}`) {
      return res.writeHead(403).end()
    }
    try {
      if (!await protectedByUmbrel(gateway, port)) return res.writeHead(403).end()
      const headers = { cookie: req.headers.cookie ?? '', 'user-agent': req.headers['user-agent'] ?? '' }
      const session = await fetch(target + '/api/auth/session', {
        headers, redirect: 'error', signal: AbortSignal.timeout(5000),
      })
      if (!session.ok) throw Error('Session check failed')
      const { authenticated } = await session.json()
      if (authenticated === false) {
        const credential = await issue()
        const result = await fetch(target + '/api/auth/browser-session', {
          method: 'POST', redirect: 'error', signal: AbortSignal.timeout(5000),
          headers: { ...headers, 'content-type': 'application/json' },
          body: JSON.stringify({ credential }),
        })
        const cookies = result.headers.getSetCookie()
        if (!result.ok || !(await result.json()).authenticated || !cookies.length) throw Error('Sign-in failed')
        res.setHeader('Set-Cookie', cookies.map(c => proto === 'https' ? c + '; Secure' : c))
      } else if (authenticated !== true) throw Error('Unexpected session response')
      res.writeHead(204).end()
    } catch {
      // CLI errors and HTTP responses can contain credentials.
      res.writeHead(503).end()
    }
  })
  server.on('upgrade', (req, socket, head) => proxy.ws(req, socket, head))
  return server
}

if (import.meta.main) dashboard({ gateway: defaultGateway() }).listen(3774, '0.0.0.0')
