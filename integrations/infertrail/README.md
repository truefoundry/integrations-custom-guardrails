# `infertrail-guardrails-tfy`

**Status:** built against Infertrail's written scoring spec and tested against a mocked Infertrail (237 pytest cases, outbound network blocked). **Not yet run against live Infertrail or through a TrueFoundry gateway.** The first live check is `devtools/smoke_test.py` with a dev API key; see "Before the first live run".

Custom guardrail that asks [Infertrail](https://infertrail.com) to score the **calling account** before an LLM request runs. Infertrail scores abuse from account behaviour (stolen keys, free-trial abuse, spend spikes, inference resale), not from prompt text, so the wrapper sends metadata only and never forwards a prompt. Infertrail answers `blocked: true` or `blocked: false`; the wrapper turns that into the gateway's `verdict`.

It is one half of the integration. This wrapper scores each request on the **LLM input** hook. Usage (tokens, cost, latency, streamed and failed requests) reaches Infertrail through a separate OTEL converter that Infertrail builds and runs, which is why the wrapper has no post-call rail and nothing is counted twice.

| TrueFoundry hook | Route | Infertrail call | Sent as |
|---|---|---|---|
| LLM input | `POST /score-input` | `POST /v1/score` | `{account_id, request: {ip?, user_agent?, model_requested?, estimated_prompt_tokens?}}` |
| LLM output | none | none | Usage comes from the OTEL converter |
| MCP tool hooks | none | none | Not in scope |

It is a **Validate** guardrail on the **Request** target. It runs for streaming and non-streaming requests alike.

## What leaves the wrapper

Infertrail answers 400 to specific prompt and response content fields and drops most other unknown ones, so it can't be relied on to strip a payload, and the wrapper builds the body from an allowlist. It does not filter the gateway payload.

| Field | Source | Default |
|---|---|---|
| `account_id` | The `end_user_id` key of `X-TFY-METADATA`, else the gateway subject (`subjectId`) | Always sent. Required by Infertrail |
| `request.model_requested` | `requestBody.model` | Sent when present |
| `request.estimated_prompt_tokens` | Message length divided by 4, rounded up. Characters are counted; no text is read out | Sent when there is text. `estimate_prompt_tokens: false` turns it off |
| `request.ip` | The metadata key named by `ip_metadata_key` | **Off.** The gateway doesn't know the client IP; only the customer's app can supply it |
| `request.user_agent` | The metadata key named by `user_agent_metadata_key` | **Off**, same reason |
| `event_id` | never | Not sent for now |

Nothing else is sent: no messages, no system prompt, no tool definitions, no response, no other metadata, no email, no tenant. Tests send a secret in every part of the payload and assert it never appears in the outbound body, the response or any log line.

An IP address is personal data, so IP and user agent are opt-in.

## One account id for both halves

Infertrail's scoring and its OTEL converter have to agree on the account, or behavioural history splits across two ids and scores quietly degrade. The wrapper picks the id in this order:

1. **The metadata key** (`account_id_metadata_key`, default `end_user_id`). A stable end-user id that the customer's app sets in `X-TFY-METADATA`. It reaches OTLP as well, in the `tfy.request.metadata` span attribute.
2. **The gateway subject**, chosen by `account_id_from`: `subject_id` (default, an opaque principal id) or `subject_slug` (an email for users). It reaches OTLP in the `tfy.request.created_by_subject` span attribute, which is a **JSON string** `{subjectId, subjectSlug, subjectType, tenantName}`. The converter has to parse it and read the same field.

Things to settle with Infertrail before going live: the metadata key name, which subject field the converter reads, and whether it changes case.

- **Metadata is caller-controlled.** `X-TFY-METADATA` is whatever the caller sends. If end users can set it, they can dodge their own block or get someone else's account scored. Use the metadata key only when the customer's backend sets it, or enforce it with the gateway's metadata validation.
- **A shared subject is one account.** A virtual account or service account used by many people is a single `account_id`, and blocking it blocks everyone behind it. When the fallback is used, the trace summary carries `subject_type`, so a shared account is visible.
- No usable id at all (no metadata value, no subject) passes with `infertrail: {scored: false, reason: "no_account_id"}` and no call.

The account id itself is never logged and never returned. The trace carries `account_id_source` (`metadata`, `subject_id` or `subject_slug`).

## Response contract

Per [`docs/gateway-contract.md`](../../docs/gateway-contract.md):

| Status | Body | Meaning |
|---|---|---|
| `200` | `{"verdict": true, "infertrail": {...}}` | Allow: `blocked` is `false`; or Infertrail couldn't answer and `on_error` is `allow`; or there is no account id |
| `200` | `{"verdict": false, "message": "Infertrail score-input: ...", "infertrail": {...}}` | Block: `blocked: true` |
| `401` | error JSON | No Bearer token (the Infertrail API key) |
| `422` | error JSON | Payload has the wrong shape. Field locations only; the input is not echoed |
| `500` | error JSON | Misconfiguration: bad Config JSON or a disallowed `infertrail_url` host |
| `502` | error JSON | Infertrail rejected the key or the body, or (with `on_error: error`) failed or sent an unusable answer |
| `504` | error JSON | (With `on_error: error`) Infertrail did not answer within `infertrail_timeout_ms` |

The wrapper never returns 429 or 503, because the gateway retries those; any 429 or 503 from Infertrail becomes 502. It makes one Infertrail call per request and never retries.

**Only `blocked` decides.** Infertrail sets it from the customer's hard controls: a manual account block or a spend cap, plus automatic blocking by score if the customer opted in on Infertrail's side (off by default). `score`, `tier` and `reasons` are advisory. The wrapper applies no threshold of its own and puts them on the trace and in the log.

### When Infertrail can't answer

Infertrail's spec says to pass and log when scoring errors or is slow. The failures split in two:

| Failure | Default (`on_error: allow`) | `on_error: error` |
|---|---|---|
| Timeout, unreachable, 5xx, 429, a 200 without a boolean `blocked` | `200` allow, `infertrail: {scored: false, reason: <code>}`, a warning in the log | `502` or `504`; the enforcing strategy decides |
| **Rejected key** (401, 403), the edge's `1010`, a rejected body (400), any other status | **`502`, always** | `502`, always |

Codes: `timeout`, `unreachable`, `server_error`, `rate_limited`, `bad_body`. A rejected key is never passed silently: under `enforce_but_ignore_on_error` the request still runs, but the trace shows `ignored_error` with "the Infertrail API key is missing, wrong or revoked", which is the customer's cue to fix it.

When Infertrail answers 200 but couldn't read its own data, it returns tier `low` with the reason `scoring_unavailable` and `blocked: false`, so blocks and caps may not apply on that call. The wrapper reports `scored: false` on the trace for it.

The `infertrail` summary lands on the gateway trace span: `{scored, blocked, tier, score, reasons, algorithm_version, latency_ms, baseline_ready, shadow_mode, signals_fused, deep_mode_active, duplicate, account_id_source, subject_type}` (fields Infertrail didn't send are omitted), or `{scored: false, reason, ...}` when there was no score. It never includes the account id or any prompt content.

## Endpoints

```
GET  /health                  health check
GET  /debug/loaded-config     non-secret runtime summary
POST /score-input             LLM input rail (Operation: Validate)
```

## Auth

The guardrail config's Bearer token is the **Infertrail API key**. The wrapper forwards it as `Authorization: Bearer <key>` and stores nothing, so there is no separate wrapper key, and a customer who runs the wrapper in their own environment keeps the key in their own gateway config. A rejected key (401) is reported, never hidden.

The wrapper only calls https hosts that `INFERTRAIL_ALLOWED_HOSTS` allows, because it forwards a caller's key. The default is `api.infertrail.com,api.dev.infertrail.com`. It doesn't follow redirects. Infertrail sits behind Cloudflare, which can answer 403 (`1010`) to default client user agents, so every call sends `User-Agent: truefoundry-gateway/infertrail-guardrail-<BUILD_REF>`.

## Config JSON

Read from `config.config` (dashboard Config JSON), falling back to top-level `config`.

| Key | Default | Notes |
|---|---|---|
| `infertrail_url` | `https://api.infertrail.com` | Host only; the path is fixed. Host must be allowed by `INFERTRAIL_ALLOWED_HOSTS`. Use `https://api.dev.infertrail.com` while piloting |
| `infertrail_timeout_ms` | `2000` | 100 to 30000. Keep below the gateway's 5000 ms guardrail timeout. A guess until latency is measured from the customer's region |
| `account_id_metadata_key` | `end_user_id` | 1 to 64 characters: letters, digits, `.`, `_`, `-`. `""` or `null` turns the metadata lookup off |
| `account_id_from` | `subject_id` | `subject_id` or `subject_slug`. Used when the metadata key is absent or unusable |
| `ip_metadata_key` | none | Metadata key holding the client IP. Validated as an IP address and normalised |
| `user_agent_metadata_key` | none | Metadata key holding the client user agent. No control characters. The gateway limits metadata values to 128 characters, so the app has to send a trimmed user agent |
| `estimate_prompt_tokens` | `true` | Turn off to omit `estimated_prompt_tokens` |
| `on_error` | `allow` | `allow` or `error`. See "When Infertrail can't answer" |

An unusable metadata value (empty, longer than 256 characters, or with control characters) falls back to the subject with a log warning, rather than blocking the request.

## Before the first live run

1. **Get a dev API key** from Infertrail for `https://api.dev.infertrail.com`. Put it in `.env` as `INFERTRAIL_API_KEY` (and `INFERTRAIL_URL`).
2. **Agree the account id** with Infertrail: the metadata key, the subject field, and the casing, so scoring and the OTEL converter see the same account.
3. **Run the smoke test.** `devtools/smoke_test.py` sends one score request, with no prompt text, and prints `blocked`, `tier`, `score`, `reasons` and latency. With a block set on an account in Infertrail (a manual block or a spend cap), `--account-id <id> --expect-block` should print `blocked=True`.
4. **Check the first calls for `scoring_unavailable`.** A new or cold account may be scored with Infertrail's default rules.

## Runtime env

| Var | Default | |
|---|---|---|
| `INFERTRAIL_ALLOWED_HOSTS` | `api.infertrail.com,api.dev.infertrail.com` | Comma-separated, https only. Exact hostnames, or `*.domain` for any subdomain of `domain` (not `domain` itself) |
| `LOG_PAYLOADS` | `false` | Log incoming payloads with prompt, identity and metadata values redacted |
| `LOG_LEVEL` | `info` | |

## Local run and tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/uvicorn main:app --reload --port 8000
```

`pytest` runs the full suite with Infertrail mocked and outbound network blocked. It covers allow and block, advisory fields never deciding, every failure mode under both `on_error` settings, the exact body sent, the guarantee that no message content leaves the wrapper, account id resolution, config validation, retry safety, and a leak matrix that asserts no API key, prompt, account id, IP or identity value reaches a response or a log line.

## Register in TrueFoundry

1. Deploy the wrapper where the gateway can reach it over HTTPS, normally inside the customer's own environment (see Deploy).
2. Add a guardrails group with one **Custom** guardrail config:
   - **URL**: `https://<wrapper-host>/score-input`
   - **Auth Data**: Custom Bearer Auth, with the Infertrail API key as the token
   - **Operation**: Validate. **Target**: Request
   - **Enforcing strategy**: `audit` first, so a score never blocks while you watch the traces. Then `enforce_but_ignore_on_error`.
   - **Config**: see "Config JSON"
3. Add a guardrail policy with a `model` condition and `llm_input_guardrails: [infertrail/score-input]`.
4. **Turn off parallel execution** before enforcing. By default input guardrails run in parallel with the model request, so a block can arrive after the model has started. In the tenant's guardrail settings, switch off **Run Guardrails in Parallel with Model Request** (`enable_parallel_execution`). With it off, the decision completes before the model is called, at the cost of the scoring latency on every request.

`devtools/gateway-examples/` has the YAML for the group and the policy. Apply each with `tfy apply -f <file>`.

## Deploy

```bash
.venv/bin/pip install -U truefoundry
tfy login
.venv/bin/python deploy.py --wait
```

The wrapper is a plain Docker container on port 8000. Any host the gateway can reach over HTTPS works, including the customer's own cluster. Running it there means prompts never leave the customer's environment for Infertrail: only the metadata above does.
