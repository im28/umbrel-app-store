# chatgpt-bridge

Lets an app that can talk to an "OpenAI compatible" AI provider use the owner's ChatGPT plan instead of an API
key. Made for food photos and chat in `im28-sparkyfitness`. It follows OpenAI's
[Sign in with ChatGPT flow for open-source apps](https://developers.openai.com/siwc/token-sharing-open-source),
which is a preview and works with a Plus plan. Use counts towards that plan's limits.

## Set up

1. On any computer with Node 24, in this folder: `node login.mjs start .` Open the link, choose the account and
   allow the use of your plan. The browser ends on a `127.0.0.1` page that does not load.
2. Copy that page's address straight away, because its code expires quickly, and run
   `node login.mjs finish . <<< 'the address'`. This writes `auth.json`.
3. Move `auth.json` to `data/chatgpt/` in the app's folder on the Umbrel (Files, then Apps). Do not keep a copy:
   the bridge replaces the token inside it, and a second user of the old one ends the sign-in.
4. In SparkyFitness, as an administrator, add an AI provider of the type "OpenAI compatible":
   - URL: `http://im28-sparkyfitness_chatgpt_1:8080/v1`
   - API key: the `bridge_key` from `auth.json`
   - Model: one your plan has, such as `gpt-6.1-terra`

`auth.json` gives access to your ChatGPT plan. Treat it like a password. To end the access, disconnect the app in
ChatGPT under Settings, Security and login.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `AUTH_FILE` | `/data/auth.json` | The sign-in. Its folder must be writable by user 1000. |
| `DEFAULT_MODEL` | none | Used when a request names no model. |
| `DEFAULT_EFFORT` | the model's own | Reasoning effort when a request sets none: `none`, `low`, `medium`, … |

Tests: `node --test`.
