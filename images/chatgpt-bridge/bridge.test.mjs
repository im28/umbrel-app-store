import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { after, beforeEach, test } from 'node:test';
import { createAuth, createBridge, toResponses } from './bridge.mjs';
import { finish, ISSUER, PLAN_SCOPE, start } from './login.mjs';

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'bridge-test-'));
const file = path.join(dir, 'auth.json');
const soon = () => Math.floor(Date.now() / 1000) + 3600;
const save = (extra = {}) =>
  fs.writeFileSync(file, JSON.stringify({
    bridge_key: 'key', client_id: 'oaiapp_1', access_token: 'token-1', refresh_token: 'refresh-1',
    expires_at: soon(), scopes: [PLAN_SCOPE], saved_at: new Date().toISOString(), ...extra,
  }));
const json = (status, value) => new Response(JSON.stringify(value), { status });
const servers = [];
let calls, reply, tokenReply;

// Stands in for OpenAI, with the rules from its preview-limitations page.
const REFUSED = ['temperature', 'max_output_tokens', 'top_p', 'metadata', 'user', 'messages', 'response_format', 'previous_response_id'];
async function openai(url, options) {
  if (String(url).endsWith('/oauth/token')) {
    calls.push({ refresh: Object.fromEntries(options.body) });
    return tokenReply();
  }
  const body = options.body && JSON.parse(options.body);
  calls.push({ token: options.headers.authorization, body });
  if (body) {
    const wrong = REFUSED.filter((name) => name in body);
    if (wrong.length || body.store !== false || body.stream !== true || !Array.isArray(body.input))
      return json(400, { error: { code: 'subscription_sharing_unsupported_capability', message: `bad ${wrong}` } });
    if (body.input.some((i) => i.role === 'system') || body.tools?.some((t) => t.type !== 'namespace'))
      return json(400, { error: { code: 'subscription_sharing_unsupported_capability', message: 'bad item' } });
  }
  return reply(options);
}
const events = (...list) => {
  const bytes = Buffer.from(list.map((e) => `event: ${e.type}\r\ndata: ${JSON.stringify(e)}\r\n\r\n`).join(''));
  // Seven bytes at a time, so events and accented letters are cut in the middle.
  return new Response(new ReadableStream({
    start(c) {
      for (let i = 0; i < bytes.length; i += 7) c.enqueue(bytes.subarray(i, i + 7));
      c.close();
    },
  }));
};
const text = (delta) => ({ type: 'response.output_text.delta', delta });
const done = { type: 'response.completed', response: { usage: { input_tokens: 3, output_tokens: 4 } } };

async function bridge() {
  const server = createBridge({ auth: createAuth(file, { fetch: openai }), fetch: openai, model: 'default', log() {} });
  servers.push(server);
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  return (body, key = 'key', route = '/v1/chat/completions') =>
    fetch(base + route, { method: body ? 'POST' : 'GET', headers: { authorization: `Bearer ${key}` }, body: body && JSON.stringify(body) });
}
const ask = { model: 'm', messages: [{ role: 'user', content: 'hi' }] };

beforeEach(() => {
  calls = [];
  save();
  reply = () => events(text('Crème '), text('brûlée 🍮'), done);
  tokenReply = () => json(200, { access_token: 'token-2', refresh_token: 'refresh-2', expires_in: 3600, scope: PLAN_SCOPE });
});
after(() => {
  servers.forEach((s) => (s.closeAllConnections(), s.close()));
  fs.rmSync(dir, { recursive: true });
});

test('a food photo request becomes a valid plan request and a normal answer', async () => {
  const post = await bridge();
  const schema = { type: 'object', properties: {}, additionalProperties: false };
  const response = await post({
    model: 'm', temperature: 0.2, max_tokens: 5,
    messages: [
      { role: 'system', content: 'rules' },
      { role: 'user', content: [{ type: 'image_url', image_url: { url: 'data:image/jpeg;base64,AA' } }, { type: 'text', text: 'what' }] },
    ],
    response_format: { type: 'json_schema', json_schema: { name: 'food', strict: true, schema } },
  });
  const answer = await response.json();
  assert.equal(answer.choices[0].message.content, 'Crème brûlée 🍮');
  assert.equal(answer.choices[0].finish_reason, 'stop');
  assert.deepEqual(answer.usage, { prompt_tokens: 3, completion_tokens: 4, total_tokens: 7 });
  assert.equal(calls[0].token, 'Bearer token-1');
  assert.deepEqual(calls[0].body.input[1].content[0], { type: 'input_image', image_url: 'data:image/jpeg;base64,AA', detail: 'auto' });
  assert.deepEqual(calls[0].body.text.format, { type: 'json_schema', name: 'food', schema, strict: true });
});

test('chat streams text and tool calls', async () => {
  const post = await bridge();
  reply = () => events(text('ok'), { type: 'response.output_item.done', item: { type: 'function_call', call_id: 'c1', name: 'add', arguments: '{"a":1}' } }, done);
  const tools = [{ type: 'function', function: { name: 'add', parameters: { type: 'object', properties: {} } } }];
  const body = await (await post({ ...ask, stream: true, stream_options: { include_usage: true }, tools, tool_choice: 'auto' })).text();
  assert.ok(body.endsWith('data: [DONE]\n\n'));
  const chunks = body.trim().split('\n\n').slice(0, -1).map((c) => JSON.parse(c.slice(6)));
  assert.equal(chunks[1].choices[0].delta.content, 'ok');
  assert.deepEqual(chunks[2].choices[0].delta.tool_calls, [{ index: 0, id: 'c1', type: 'function', function: { name: 'add', arguments: '{"a":1}' } }]);
  assert.equal(chunks[3].choices[0].finish_reason, 'tool_calls');
  assert.equal(chunks[4].usage.total_tokens, 7);
});

test('tool results go back with their call', () => {
  const call = { id: 'c1', type: 'function', function: { name: 'add', arguments: '{}' } };
  const { input } = toResponses({ messages: [{ role: 'assistant', content: null, tool_calls: [call] }, { role: 'tool', tool_call_id: 'c1', content: '3' }] });
  assert.deepEqual(input, [
    { type: 'function_call', call_id: 'c1', namespace: 'app', name: 'add', arguments: '{}' },
    { type: 'function_call_output', call_id: 'c1', output: '3' },
  ]);
});

test('a missing or wrong key is refused before OpenAI is called', async () => {
  const post = await bridge();
  assert.equal((await post(ask, 'nope')).status, 401);
  assert.equal((await post(ask, '')).status, 401);
  fs.rmSync(file);
  assert.equal((await post(ask, 'undefined')).status, 503);
  assert.equal(calls.length, 0);
});

test('an old token is renewed once for requests that arrive together, and saved privately', async () => {
  save({ expires_at: 1 });
  const post = await bridge();
  const results = await Promise.all([post(ask), post(ask), post(ask)]);
  assert.deepEqual(results.map((r) => r.status), [200, 200, 200]);
  const refreshes = calls.filter((c) => c.refresh);
  assert.equal(refreshes.length, 1);
  assert.equal(refreshes[0].refresh.refresh_token, 'refresh-1');
  assert.equal(refreshes[0].refresh.client_id, 'oaiapp_1');
  const saved = JSON.parse(fs.readFileSync(file));
  assert.deepEqual([saved.access_token, saved.refresh_token, saved.bridge_key], ['token-2', 'refresh-2', 'key']);
  assert.equal(fs.statSync(file).mode & 0o777, 0o600);
});

test('a token OpenAI rejects is renewed and the request is repeated once', async () => {
  const post = await bridge();
  reply = (o) => (o.headers.authorization === 'Bearer token-1' ? json(401, { detail: 'expired' }) : events(text('x'), done));
  assert.equal((await post(ask)).status, 200);
  reply = () => json(401, { detail: 'no' });
  assert.equal((await post(ask)).status, 502);
});

test('a dead sign-in is cleared, a network fault is not', async () => {
  save({ expires_at: 1 });
  const post = await bridge();
  tokenReply = () => json(503, {});
  assert.equal((await post(ask)).status, 503);
  assert.equal(JSON.parse(fs.readFileSync(file)).refresh_token, 'refresh-1');
  tokenReply = () => json(400, { error: 'invalid_grant' });
  assert.equal((await post(ask)).status, 503);
  const saved = JSON.parse(fs.readFileSync(file));
  assert.deepEqual([saved.refresh_token, saved.client_id], [null, 'oaiapp_1']);
  const count = calls.length;
  assert.equal((await (await post(ask)).json()).error.code, 'chatgpt_signed_out');
  assert.equal(calls.length, count);
});

test('an unused bridge renews once a day', async () => {
  const auth = createAuth(file, { fetch: openai });
  await auth.keepAlive();
  assert.equal(calls.length, 0);
  save({ saved_at: new Date(Date.now() - 25 * 3600_000).toISOString() });
  await createAuth(file, { fetch: openai }).keepAlive();
  assert.equal(calls.length, 1);
});

test('plan limit, cut stream, failure and shortened answers are reported', async () => {
  const post = await bridge();
  reply = () => json(429, { error: { code: 'subscription_sharing_usage_limit_exceeded', message: 'x' } });
  const limited = await post(ask);
  assert.equal(limited.status, 429);
  assert.match((await limited.json()).error.message, /limit reached/);
  reply = () => events(text('half'));
  assert.equal((await post(ask)).status, 502);
  reply = () => events({ type: 'response.failed', response: { error: { code: 'server_error', message: 'boom' } } });
  assert.equal((await (await post(ask)).json()).error.code, 'server_error');
  reply = () => events(text('half'), { type: 'response.incomplete', response: { incomplete_details: { reason: 'max_output_tokens' } } });
  assert.equal((await (await post(ask)).json()).choices[0].finish_reason, 'length');
});

test('models are listed', async () => {
  const post = await bridge();
  reply = () => json(200, { models: [{ slug: 'a', visibility: 'list' }, { slug: 'b', visibility: 'hide' }] });
  assert.deepEqual((await (await post(null, 'key', '/v1/models')).json()).data.map((m) => m.id), ['a']);
});

test('sign-in checks the state, the ID token and the plan permission', async () => {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });
  const part = (value) => Buffer.from(JSON.stringify(value)).toString('base64url');
  const idToken = (claims, key = privateKey) => {
    const head = `${part({ alg: 'RS256', kid: 'k' })}.${part(claims)}`;
    return `${head}.${crypto.sign('sha256', Buffer.from(head), key).toString('base64url')}`;
  };
  const fresh = () => {
    const folder = fs.mkdtempSync(path.join(dir, 'login-'));
    const link = new URL(start(folder)).searchParams;
    return { folder, link, address: `http://127.0.0.1:1455/auth/callback?code=c&client_id=oaiapp_9&state=${link.get('state')}\n` };
  };
  const server = (token, scope = `openid ${PLAN_SCOPE}`) => async (url, options) => {
    if (url.endsWith('/oauth/token')) {
      assert.equal(options.body.get('client_id'), 'oaiapp_9');
      return json(200, { id_token: token, access_token: 'a', refresh_token: 'r', expires_in: 3600, scope });
    }
    if (url.includes('openid-configuration')) return json(200, { jwks_uri: 'https://jwks' });
    return json(200, { keys: [{ ...publicKey.export({ format: 'jwk' }), kid: 'k' }] });
  };
  const good = (link) => ({ iss: ISSUER, aud: 'oaiapp_9', sub: 's', exp: soon(), nonce: link.get('nonce') });

  const ok = fresh();
  assert.equal(ok.link.get('client_id'), 'dynamic_agent_client');
  await finish(ok.folder, ok.address, { fetch: server(idToken(good(ok.link))) });
  const saved = JSON.parse(fs.readFileSync(path.join(ok.folder, 'auth.json')));
  assert.deepEqual([saved.client_id, saved.subject, saved.refresh_token], ['oaiapp_9', 's', 'r']);
  assert.ok(saved.bridge_key.length > 40);
  // A second sign-in keeps the app, the host and the key.
  const again = new URL(start(ok.folder)).searchParams;
  assert.deepEqual([again.get('client_id'), again.get('ext_agent_host_id'), again.get('agent_name_hint')], ['oaiapp_9', saved.ext_agent_host_id, null]);

  // A code that is too old leaves nothing saved, and the retry can use another account.
  const late = fresh();
  await assert.rejects(finish(late.folder, late.address, { fetch: async () => json(400, { error: 'invalid_grant' }) }), /too old/);
  const retry = new URL(start(late.folder)).searchParams;
  assert.deepEqual([retry.get('client_id'), retry.get('ext_agent_host_id')], ['dynamic_agent_client', late.link.get('ext_agent_host_id')]);
  assert.notEqual(retry.get('state'), late.link.get('state'));

  const other = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 }).privateKey;
  const bad = [
    [(l) => idToken(good(l), other), /signature/],
    [(l) => idToken({ ...good(l), aud: 'x' }), /another app/],
    [(l) => idToken({ ...good(l), nonce: 'x' }), /another sign-in/],
    [(l) => idToken({ ...good(l), exp: 1 }), /expired/],
    [(l) => idToken(good(l)), /not allowed/, 'openid'],
  ];
  for (const [token, message, scope] of bad) {
    const attempt = fresh();
    await assert.rejects(finish(attempt.folder, attempt.address, { fetch: server(token(attempt.link), scope) }), message);
    assert.ok(!fs.existsSync(path.join(attempt.folder, 'auth.json')));
  }
  const wrongState = fresh();
  await assert.rejects(finish(wrongState.folder, 'http://127.0.0.1:1455/auth/callback?code=c&state=x'), /another sign-in/);
});
