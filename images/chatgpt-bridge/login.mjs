// Signs a ChatGPT account in for the bridge, with OpenAI's "Sign in with ChatGPT" flow for open-source apps:
// https://developers.openai.com/siwc/token-sharing-open-source/sign-in
//
//   node login.mjs start  <dir>   prints the link to open in a browser
//   node login.mjs finish <dir>   reads the address the browser ended on from stdin, writes <dir>/auth.json
//
// The browser ends on http://127.0.0.1:1455/auth/callback?..., which does not load. That is expected: the
// address holds a one-time code, and only this script, which made the matching secret, can use it.
// Run "start" again in a folder that already has auth.json to sign the same account in again.
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';
import { pathToFileURL } from 'node:url';

export const ISSUER = 'https://auth.openai.com';
export const TOKEN_URL = `${ISSUER}/api/accounts/oauth/token`;
export const RESOURCE = 'https://api.openai.com/v1';
export const PLAN_SCOPE = 'chatgpt.tokens.use.direct';
const SCOPE = `openid profile email offline_access resource.invoke ${PLAN_SCOPE}`;
const REDIRECT = 'http://127.0.0.1:1455/auth/callback';
const APP_NAME = 'SparkyFitness ChatGPT bridge';

const random = () => crypto.randomBytes(32).toString('base64url');
const readJson = (file) => (fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, 'utf8')) : null);

export function writePrivate(file, value) {
  const temp = `${file}.${process.pid}.tmp`;
  fs.writeFileSync(temp, JSON.stringify(value, null, 2), { mode: 0o600 });
  fs.renameSync(temp, file);
}

export function start(dir) {
  const saved = readJson(path.join(dir, 'auth.json'));
  // A sign-in that failed after OpenAI issued an app ID is retried with that ID.
  const failed = readJson(path.join(dir, 'pending.json'));
  const pending = {
    client_id: saved?.client_id ?? failed?.client_id ?? null,
    subject: saved?.subject ?? null,
    host_id: saved?.ext_agent_host_id ?? failed?.host_id ?? `urn:uuid:${crypto.randomUUID()}`,
    verifier: random(),
    state: random(),
    nonce: random(),
  };
  writePrivate(path.join(dir, 'pending.json'), pending);
  const query = new URLSearchParams({
    client_id: pending.client_id ?? 'dynamic_agent_client',
    ext_agent_host_id: pending.host_id,
    response_type: 'code',
    redirect_uri: REDIRECT,
    scope: SCOPE,
    resource: RESOURCE,
    state: pending.state,
    nonce: pending.nonce,
    code_challenge_method: 'S256',
    code_challenge: crypto.createHash('sha256').update(pending.verifier).digest('base64url'),
  });
  if (!pending.client_id) query.set('agent_name_hint', APP_NAME);
  return `${ISSUER}/api/accounts/authorize?${query}`;
}

export async function verifyIdToken(token, { clientId, nonce, jwks, now = Date.now() / 1000 }) {
  const [head, body, signature] = token.split('.');
  const parse = (part) => JSON.parse(Buffer.from(part, 'base64url'));
  const { alg, kid } = parse(head);
  const hash = { RS256: 'sha256', ES256: 'sha256' }[alg];
  const jwk = jwks.keys.find((k) => k.kid === kid);
  if (!hash || !jwk) throw new Error(`ID token uses an unknown key or algorithm (${alg})`);
  const key = { key: crypto.createPublicKey({ key: jwk, format: 'jwk' }), dsaEncoding: 'ieee-p1363' };
  if (!crypto.verify(hash, Buffer.from(`${head}.${body}`), key, Buffer.from(signature, 'base64url')))
    throw new Error('ID token signature is wrong');
  const claims = parse(body);
  if (claims.iss !== ISSUER) throw new Error('ID token has the wrong issuer');
  if (![claims.aud].flat().includes(clientId)) throw new Error('ID token is for another app');
  if (!(claims.exp > now)) throw new Error('ID token has expired');
  if (claims.nonce !== nonce) throw new Error('ID token belongs to another sign-in');
  return claims;
}

export async function finish(dir, address, { fetch = globalThis.fetch } = {}) {
  const pending = readJson(path.join(dir, 'pending.json'));
  if (!pending) throw new Error('Run "start" first');
  const saved = readJson(path.join(dir, 'auth.json'));
  const result = new URL(address.trim()).searchParams;
  if (result.get('state') !== pending.state) throw new Error('This address belongs to another sign-in. Use the newest link');
  if (result.get('error')) throw new Error(`OpenAI refused: ${result.get('error')} ${result.get('error_description') ?? ''}`);
  const clientId = result.get('client_id') ?? pending.client_id;
  if (!clientId || clientId === 'dynamic_agent_client') throw new Error('OpenAI did not issue a client ID');
  if (pending.client_id && clientId !== pending.client_id) throw new Error('OpenAI answered for a different app');
  writePrivate(path.join(dir, 'pending.json'), { ...pending, client_id: clientId });

  const response = await fetch(TOKEN_URL, {
    method: 'POST',
    body: new URLSearchParams({
      grant_type: 'authorization_code',
      client_id: clientId,
      code: result.get('code'),
      code_verifier: pending.verifier,
      redirect_uri: REDIRECT,
      resource: RESOURCE,
    }),
  });
  if (response.status === 400) throw new Error('OpenAI refused the code, probably because it is too old. Run "start" again');
  if (!response.ok) throw new Error(`Code exchange failed (${response.status}): ${(await response.text()).slice(0, 300)}`);
  const tokens = await response.json();

  const { jwks_uri } = await (await fetch(`${ISSUER}/.well-known/openid-configuration`)).json();
  const jwks = await (await fetch(jwks_uri)).json();
  const claims = await verifyIdToken(tokens.id_token, { clientId, nonce: pending.nonce, jwks });
  if (pending.subject && claims.sub !== pending.subject) throw new Error('That is a different ChatGPT account');
  const scopes = (tokens.scope ?? '').split(' ').filter(Boolean);
  if (!scopes.includes(PLAN_SCOPE)) throw new Error('Signed in, but using the ChatGPT plan was not allowed');

  writePrivate(path.join(dir, 'auth.json'), {
    bridge_key: saved?.bridge_key ?? random(),
    issuer: ISSUER,
    subject: claims.sub,
    client_id: clientId,
    ext_agent_host_id: pending.host_id,
    id_token: tokens.id_token,
    access_token: tokens.access_token,
    refresh_token: tokens.refresh_token,
    expires_at: Math.floor(Date.now() / 1000) + tokens.expires_in,
    scopes,
    saved_at: new Date().toISOString(),
  });
  fs.rmSync(path.join(dir, 'pending.json'));
  return scopes;
}

if (import.meta.url === pathToFileURL(process.argv[1] ?? '').href) {
  const [command, dir] = process.argv.slice(2);
  if (!dir || !['start', 'finish'].includes(command)) {
    console.error('usage: node login.mjs start|finish <dir>');
    process.exit(2);
  }
  try {
    if (command === 'start') console.log(start(dir));
    else console.log(`Signed in. Granted: ${(await finish(dir, fs.readFileSync(0, 'utf8'))).join(' ')}`);
  } catch (error) {
    console.error(error.message);
    process.exit(1);
  }
}
