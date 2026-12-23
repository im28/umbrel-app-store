// Lets an app that speaks the OpenAI "chat completions" API use the owner's ChatGPT plan.
// Takes POST /v1/chat/completions, calls OpenAI's Responses API with the token from login.mjs, and answers
// in the chat completions format, streamed or not. No dependencies.
// The rules it follows: https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations
import crypto from 'node:crypto';
import fs from 'node:fs';
import http from 'node:http';
import { pathToFileURL } from 'node:url';
import { PLAN_SCOPE, RESOURCE, TOKEN_URL, writePrivate } from './login.mjs';

const MAX_BODY = 40 * 1024 * 1024;
const UPSTREAM_TIMEOUT_MS = 280_000; // under the 300 s SparkyFitness and its nginx wait
const TOOLS_NAMESPACE = 'app';
// Refresh errors that only a new sign-in fixes.
const SIGNED_OUT = new Set([
  'invalid_grant', 'invalid_refresh_token', 'token_expired', 'refresh_token_expired',
  'refresh_token_invalidated', 'refresh_token_reused',
]);
const HINTS = {
  subscription_sharing_usage_limit_exceeded: 'ChatGPT plan limit reached. See https://chatgpt.com/settings/usage',
  subscription_sharing_user_not_eligible: 'This ChatGPT account cannot use its plan in other apps',
};

class ApiError extends Error {
  constructor(status, code, message) {
    super(message);
    Object.assign(this, { status, code });
  }
}

// ---- Token -------------------------------------------------------------------------------------

export function createAuth(file, { fetch = globalThis.fetch, now = Date.now } = {}) {
  let cached, cachedAt, refreshing;

  function read() {
    let changed;
    try {
      changed = fs.statSync(file).mtimeMs;
    } catch {
      return null;
    }
    if (changed !== cachedAt) [cached, cachedAt] = [JSON.parse(fs.readFileSync(file, 'utf8')), changed];
    return cached;
  }

  async function refresh() {
    const auth = read();
    const response = await fetch(TOKEN_URL, {
      method: 'POST',
      body: new URLSearchParams({
        grant_type: 'refresh_token',
        client_id: auth.client_id,
        refresh_token: auth.refresh_token,
        resource: RESOURCE,
      }),
      signal: AbortSignal.timeout(30_000),
    });
    const body = await response.json().catch(() => ({}));
    if (!response.ok) {
      const code = body.error?.code ?? body.error ?? body.code;
      if (SIGNED_OUT.has(code)) writePrivate(file, { ...auth, access_token: null, refresh_token: null });
      throw new ApiError(503, 'chatgpt_refresh_failed', `Could not renew the ChatGPT sign-in (${response.status} ${code ?? ''})`);
    }
    // The refresh token changes every time, so all of it is saved together.
    writePrivate(file, {
      ...auth,
      access_token: body.access_token,
      refresh_token: body.refresh_token ?? auth.refresh_token,
      id_token: body.id_token ?? auth.id_token,
      expires_at: Math.floor(now() / 1000) + body.expires_in,
      scopes: body.scope ? body.scope.split(' ') : auth.scopes,
      saved_at: new Date(now()).toISOString(),
    });
  }

  return {
    read,
    refresh: () => (refreshing ??= refresh().finally(() => (refreshing = undefined))),
    async token() {
      if (read()?.refresh_token && read().expires_at - now() / 1000 < 300) await this.refresh();
      const auth = read();
      if (!auth?.access_token) throw new ApiError(503, 'chatgpt_signed_out', 'ChatGPT is not signed in. Run login.mjs again');
      if (!auth.scopes.includes(PLAN_SCOPE)) throw new ApiError(403, 'chatgpt_plan_not_allowed', 'The sign-in does not allow using the ChatGPT plan');
      return auth.access_token;
    },
    // Refresh tokens last 30 days, so an unused bridge still has to renew now and then.
    async keepAlive() {
      const auth = read();
      if (auth?.refresh_token && now() - Date.parse(auth.saved_at) > 24 * 3600_000) await this.refresh();
    },
  };
}

// ---- Chat completions -> Responses ---------------------------------------------------------------

const textOf = (content) =>
  typeof content === 'string' ? content : (content ?? []).map((part) => part.text ?? '').join('');

function userPart(part) {
  if (part.type === 'text') return { type: 'input_text', text: part.text };
  if (part.type === 'image_url')
    return { type: 'input_image', image_url: part.image_url.url, detail: part.image_url.detail ?? 'auto' };
  if (part.type === 'file' && part.file?.file_data)
    return { type: 'input_file', filename: part.file.filename ?? 'file', file_data: part.file.file_data };
  throw new ApiError(400, 'unsupported_input', `The ChatGPT plan does not accept "${part.type}" input`);
}

function inputItems(message) {
  if (message.role === 'tool')
    return [{ type: 'function_call_output', call_id: message.tool_call_id, output: textOf(message.content) }];
  if (message.role === 'assistant') {
    const text = textOf(message.content);
    return [
      ...(text ? [{ type: 'message', role: 'assistant', content: [{ type: 'output_text', text }] }] : []),
      ...(message.tool_calls ?? []).map((call) => ({
        type: 'function_call',
        call_id: call.id,
        namespace: TOOLS_NAMESPACE,
        name: call.function.name,
        arguments: call.function.arguments,
      })),
    ];
  }
  if (message.role === 'system' || message.role === 'developer')
    return [{ type: 'message', role: 'developer', content: [{ type: 'input_text', text: textOf(message.content) }] }];
  const parts = typeof message.content === 'string' ? [{ type: 'text', text: message.content }] : message.content;
  return [{ type: 'message', role: 'user', content: parts.map(userPart) }];
}

export function toResponses(body, defaults = {}) {
  if (!Array.isArray(body.messages)) throw new ApiError(400, 'invalid_request', '"messages" is missing');
  // Only fields the plan accepts are copied. Others, such as temperature, make OpenAI refuse the request.
  const request = {
    model: body.model || defaults.model,
    input: body.messages.flatMap(inputItems),
    store: false,
    stream: true,
  };
  const effort = body.reasoning_effort ?? defaults.effort;
  if (effort) request.reasoning = { effort };
  const format = body.response_format;
  if (format?.type === 'json_schema') {
    const { name, schema, strict = true, description } = format.json_schema;
    request.text = { format: { type: 'json_schema', name, schema, strict, ...(description && { description }) } };
  } else if (format?.type === 'json_object') {
    request.text = { format: { type: 'json_object' } };
  }
  if (body.tools?.length) {
    request.tools = [{
      type: 'namespace',
      name: TOOLS_NAMESPACE,
      description: 'Functions of the app the user is talking to.',
      tools: body.tools.map(({ function: f }) => ({
        type: 'function',
        name: f.name,
        description: f.description ?? '',
        parameters: f.parameters ?? { type: 'object', properties: {} },
        strict: f.strict ?? false,
      })),
    }];
    if (typeof body.tool_choice === 'string') request.tool_choice = body.tool_choice;
    if (typeof body.parallel_tool_calls === 'boolean') request.parallel_tool_calls = body.parallel_tool_calls;
  }
  return request;
}

// ---- Responses events -> chat completions ----------------------------------------------------------

export async function* sseEvents(stream) {
  const decoder = new TextDecoder();
  let buffer = '';
  for await (const chunk of stream) {
    buffer += decoder.decode(chunk, { stream: true });
    const events = buffer.split(/\r?\n\r?\n/);
    buffer = events.pop();
    for (const event of events) {
      const data = event.split(/\r?\n/).filter((l) => l.startsWith('data:')).map((l) => l.slice(5).trim()).join('\n');
      if (data && data !== '[DONE]') yield JSON.parse(data);
    }
  }
}

// Yields {text}, {refusal} and {call} as they arrive, then one {finish, usage}.
export async function* answer(events) {
  let called = false;
  for await (const event of events) {
    if (event.type === 'response.output_text.delta') yield { text: event.delta };
    else if (event.type === 'response.refusal.delta') yield { refusal: event.delta };
    else if (event.type === 'response.output_item.done' && event.item.type === 'function_call') {
      called = true;
      const { call_id, name, arguments: args } = event.item;
      yield { call: { id: call_id, type: 'function', function: { name, arguments: args } } };
    } else if (event.type === 'response.completed' || event.type === 'response.incomplete') {
      const reason = event.response.incomplete_details?.reason;
      const stopped = reason === 'content_filter' ? 'content_filter' : 'length';
      const { input_tokens: prompt_tokens = 0, output_tokens: completion_tokens = 0 } = event.response.usage ?? {};
      yield {
        finish: event.type === 'response.incomplete' ? stopped : called ? 'tool_calls' : 'stop',
        usage: { prompt_tokens, completion_tokens, total_tokens: prompt_tokens + completion_tokens },
      };
      return;
    } else if (event.type === 'response.failed' || event.type === 'error') {
      const error = event.response?.error ?? event.error ?? event;
      throw new ApiError(502, error.code ?? 'upstream_failed', error.message ?? 'OpenAI could not answer');
    }
  }
  throw new ApiError(502, 'upstream_cut', "OpenAI's answer ended early");
}

// ---- Server ------------------------------------------------------------------------------------

async function readBody(request) {
  const chunks = [];
  let size = 0;
  for await (const chunk of request) {
    if ((size += chunk.length) > MAX_BODY) throw new ApiError(413, 'too_large', 'The request is too large');
    chunks.push(chunk);
  }
  try {
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } catch {
    throw new ApiError(400, 'invalid_json', 'The request is not JSON');
  }
}

const digest = (value) => crypto.createHash('sha256').update(value).digest();

export function createBridge({ auth, fetch = globalThis.fetch, upstream = RESOURCE, model, effort, log = console.log }) {
  function checkKey(request) {
    const key = auth.read()?.bridge_key;
    if (!key) throw new ApiError(503, 'chatgpt_signed_out', 'ChatGPT is not signed in. Run login.mjs');
    const given = (request.headers.authorization ?? '').replace(/^Bearer /, '');
    if (!crypto.timingSafeEqual(digest(given), digest(key))) throw new ApiError(401, 'invalid_api_key', 'Wrong bridge key');
  }

  async function callOpenAi(path, options, retry = true) {
    const token = await auth.token();
    const response = await fetch(upstream + path, {
      ...options,
      headers: { authorization: `Bearer ${token}`, 'content-type': 'application/json' },
    });
    if (response.ok) return response;
    const text = await response.text();
    if (response.status === 401 && retry) {
      await auth.refresh();
      return callOpenAi(path, options, false);
    }
    let body = {};
    try {
      body = JSON.parse(text);
    } catch {}
    const code = body.error?.code ?? 'upstream_refused';
    const message = HINTS[code] ?? body.error?.message ?? (typeof body.detail === 'string' ? body.detail : text.slice(0, 300));
    // 401 would look like a wrong bridge key to the app.
    throw new ApiError(response.status === 401 ? 502 : response.status, code, message);
  }

  async function complete(request, reply, note) {
    const body = await readBody(request);
    const wanted = toResponses(body, { model, effort });
    note.model = wanted.model;
    const gone = new AbortController();
    reply.on('close', () => gone.abort());
    const response = await callOpenAi('/responses', {
      method: 'POST',
      body: JSON.stringify(wanted),
      signal: AbortSignal.any([gone.signal, AbortSignal.timeout(UPSTREAM_TIMEOUT_MS)]),
    });
    const parts = answer(sseEvents(response.body));
    const base = { id: `chatcmpl-${crypto.randomUUID()}`, created: Math.floor(Date.now() / 1000), model: wanted.model };

    if (!body.stream) {
      const message = { role: 'assistant', content: '' };
      let end;
      for await (const part of parts) {
        if (part.text) message.content += part.text;
        if (part.refusal) message.refusal = (message.refusal ?? '') + part.refusal;
        if (part.call) (message.tool_calls ??= []).push(part.call);
        if (part.finish) end = part;
      }
      if (!message.content && (message.tool_calls || message.refusal)) message.content = null;
      note.usage = end.usage;
      const choices = [{ index: 0, message, finish_reason: end.finish }];
      return sendJson(reply, 200, { ...base, object: 'chat.completion', choices, usage: end.usage });
    }

    const send = (extra) => reply.write(`data: ${JSON.stringify({ ...base, object: 'chat.completion.chunk', ...extra })}\n\n`);
    const delta = (value, finish_reason = null) => send({ choices: [{ index: 0, delta: value, finish_reason }] });
    reply.writeHead(200, { 'content-type': 'text/event-stream', 'cache-control': 'no-cache' });
    delta({ role: 'assistant', content: '' });
    let calls = 0;
    for await (const part of parts) {
      if (part.text ?? part.refusal) delta({ content: part.text ?? part.refusal });
      if (part.call) delta({ tool_calls: [{ index: calls++, ...part.call }] });
      if (part.finish) {
        note.usage = part.usage;
        delta({}, part.finish);
        if (body.stream_options?.include_usage) send({ choices: [], usage: part.usage });
      }
    }
    reply.end('data: [DONE]\n\n');
  }

  async function models(reply) {
    const { models: list = [] } = await (await callOpenAi('/models', {})).json();
    const data = list.filter((m) => m.visibility === 'list').map((m) => ({ id: m.slug, object: 'model', owned_by: 'openai' }));
    sendJson(reply, 200, { object: 'list', data });
  }

  function sendJson(reply, status, value) {
    reply.writeHead(status, { 'content-type': 'application/json' });
    reply.end(JSON.stringify(value));
  }

  return http.createServer(async (request, reply) => {
    const route = `${request.method} ${request.url.split('?')[0]}`;
    if (route === 'GET /health') return sendJson(reply, 200, { ok: true, signed_in: Boolean(auth.read()?.access_token) });
    const started = Date.now();
    const note = {};
    let failure;
    try {
      checkKey(request);
      if (route === 'POST /v1/chat/completions') await complete(request, reply, note);
      else if (route === 'GET /v1/models') await models(reply);
      else throw new ApiError(404, 'not_found', 'Not found');
    } catch (error) {
      failure = error instanceof ApiError ? error : new ApiError(502, 'bridge_error', error.message);
      const value = { error: { message: failure.message, type: 'chatgpt_bridge', code: failure.code } };
      if (!reply.headersSent) sendJson(reply, failure.status, value);
      else reply.end(`data: ${JSON.stringify(value)}\n\n`);
    }
    // Never log what was asked or answered.
    const used = note.usage ? ` in=${note.usage.prompt_tokens} out=${note.usage.completion_tokens}` : '';
    const result = failure ? `${failure.status} ${failure.code}: ${failure.message}` : 'ok';
    log(`${route} ${note.model ?? '-'} ${Date.now() - started}ms${used} ${result}`);
  });
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  const auth = createAuth(process.env.AUTH_FILE ?? '/data/auth.json');
  const server = createBridge({ auth, model: process.env.DEFAULT_MODEL, effort: process.env.DEFAULT_EFFORT });
  server.listen(Number(process.env.PORT ?? 8080), () => console.log('chatgpt-bridge is listening'));
  const keepAlive = () => auth.keepAlive().catch((error) => console.log(`keep-alive: ${error.message}`));
  keepAlive();
  setInterval(keepAlive, 3600_000).unref();
  for (const signal of ['SIGTERM', 'SIGINT']) process.on(signal, () => (server.close(() => process.exit(0)), server.closeIdleConnections()));
}
