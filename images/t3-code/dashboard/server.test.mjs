import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createServer } from 'node:http'
import { once } from 'node:events'
import { dashboard } from './server.mjs'

const host = '127.0.0.1'
async function start(t, server) {
  server.listen(0, host)
  await once(server, 'listening')
  t.after(() => { server.closeAllConnections(); server.close() })
  return 'http://' + host + ':' + server.address().port
}

async function setup(t, { auth = true, gateway = host, reject = false } = {}) {
  const state = { issued: 0, exchanges: 0 }
  const t3 = createServer(async (req, res) => {
    if (req.url === '/api/auth/session') {
      return res.end(JSON.stringify({ authenticated: req.headers.cookie === 't3_session=valid' }))
    }
    if (req.url === '/api/auth/browser-session') {
      let body = ''
      for await (const chunk of req) body += chunk
      assert.deepEqual(JSON.parse(body), { credential:'one-time-secret' })
      state.exchanges++
      if (reject) return res.writeHead(401).end('one-time-secret')
      res.setHeader('Set-Cookie', 't3_session=valid; Path=/; HttpOnly; SameSite=Lax')
      return res.end('{"authenticated":true}')
    }
    res.end(req.headers.authorization + ' ' + req.url)
  })
  t3.on('upgrade', (_, socket) => socket.end('HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n'))
  const target = await start(t, t3)
  const umbrella = createServer((req, res) => {
    assert.equal(req.url, '/umbrel-login')
    assert.equal(req.method, 'POST')
    assert.equal(req.headers.cookie, undefined)
    if (!auth) return res.writeHead(403).end()
    res.writeHead(302, {location:'http://umbrel.local/app-auth?app=im28-t3-code&path=%2Fumbrel-login'}).end()
  })
  const port = Number(new URL(await start(t, umbrella)).port)
  const base = await start(t, dashboard({gateway, port, target, issue: async () => {
    state.issued++
    return 'one-time-secret'
  }}))
  const post = (headers = {}) => fetch(base + '/umbrel-login', {
    method: 'POST',
    headers: {origin:base, 'x-forwarded-proto':'http', 'x-t3-dashboard':'1', ...headers},
  })
  return {state, base, post}
}

test('dashboard signs in once and keeps an existing T3 session', async t => {
  const {base, post, state} = await setup(t)
  const page = await fetch(base + '/umbrel-login')
  assert.equal(page.status, 200)
  assert.equal(page.headers.get('cache-control'), 'no-store')
  assert.equal(state.issued, 0)
  const response = await post()
  assert.equal(response.status, 204)
  assert.match(response.headers.get('set-cookie'), /t3_session=valid;.*HttpOnly/)
  const repeat = await post({cookie:'t3_session=valid'})
  assert.equal(repeat.status, 204)
  assert.equal(repeat.headers.get('set-cookie'), null)
  assert.deepEqual(state, {issued:1, exchanges:1})
})

test('HTTPS dashboard session uses a secure cookie', async t => {
  const {post, base} = await setup(t)
  const response = await post({origin:base.replace('http:', 'https:'), 'x-forwarded-proto':'https'})
  assert.match(response.headers.get('set-cookie'), /; Secure/)
})

for (const options of [{auth:false}, {gateway:'127.0.0.2'}]) {
  test('deny disabled gateway auth or a direct caller ' + JSON.stringify(options), async t => {
    const {post, state} = await setup(t, options)
    assert.equal((await post()).status, 403)
    assert.equal(state.issued, 0)
  })
}

test('reject cross-origin and simple POST requests', async t => {
  const {post, state} = await setup(t)
  assert.equal((await post({origin:'https://example.org'})).status, 403)
  assert.equal((await post({'x-t3-dashboard':''})).status, 403)
  assert.equal(state.issued, 0)
})

test('never send a pairing credential or error detail to the browser', async t => {
  const {post} = await setup(t, {reject:true})
  const res = await post()
  assert.equal(res.status, 503)
  assert.equal(await res.text(), '')
  assert.equal(res.headers.get('set-cookie'), null)
})

test('pass through native credentials, query strings and WebSocket rejection', async t => {
  const {base, state} = await setup(t)
  const res = await fetch(base + '/api/projects?q=1', {headers:{authorization:'Bearer test'}})
  assert.equal(await res.text(), 'Bearer test /api/projects?q=1')
  const socket = new WebSocket(base.replace('http:', 'ws:') + '/ws')
  await once(socket, 'error')
  assert.equal(state.issued, 0)
})
