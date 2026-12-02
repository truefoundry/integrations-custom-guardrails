# Obsidian Unified Evaluation guardrail: design

Internal design doc for `integrations/obsidian/`. Read the README first for the contract and config. This file records why the wrapper looks the way it does, what was verified against the gateway source, and what is still unproven.

## What it is

A FastAPI wrapper that sends one agent event to Obsidian's Unified Evaluation endpoint and maps the decision to the gateway's custom-guardrail verdict. Three rails, one per supported hook:

```
gateway hook              wrapper route        Obsidian stage
mcp_tool_pre_invoke   ->  /mcp-pre-invoke  ->  PreToolUse
mcp_tool_post_invoke  ->  /mcp-post-invoke ->  PostToolUse
llm_input             ->  /llm-input       ->  UserPromptSubmit
llm_output            ->  (none)               Obsidian has no stage for model output
```

Source of the Obsidian side: Obsidian's Unified Evaluation documentation. Nothing in this repo has called the live endpoint yet.

## Why a wrapper, and why not the MCP proxy

Onyx's `/truefoundry` endpoint speaks the gateway contract directly, so Onyx needs no wrapper. Obsidian doesn't, so this follows the Lasso and Bigeye shape: parse the gateway payload, build the vendor request, call the vendor, map the answer.

Obsidian also offers an MCP proxy. This route differs in three ways that matter: it is one synchronous HTTP call per event from the gateway with nothing in the MCP data path; it applies to any MCP server including ones the proxy doesn't front; and it checks tool results and prompts, where the proxy only checks before a tool call.

## Request flow

1. Gateway POSTs `{requestBody, responseBody?, context, config}` with `Authorization: Bearer <gateway token>`.
2. `_auth.obsidian_token` takes the token (401 without one). No wrapper key: the token is Obsidian's.
3. `_settings.parse_settings` reads `config.config` (falling back to top-level `config`) and validates it. Misconfiguration raises `ConfigError`, which is a 500.
4. The rail builds `action_param` for its stage, or returns `verdict: true` with `evaluated: false` when there is nothing to send.
5. `_event.build_event` adds the required fields (`version`, a new `event_id`, `timestamp`, `client_platform`, `stage`, `session_id`, `target_service`) and the optional `user`, `agent` and `runtime_extension`.
6. `_obsidian_client.post_evaluation` POSTs it with the token, a custom `User-Agent` and `obsidian_timeout_ms`. One attempt, no redirects.
7. `_decision.parse_response` reads `decision`, `evaluation_id`, `message` and `matched_policies`. `blocking_reason` maps it to allow or block.
8. The response is `{verdict, message?, obsidian: {...}}` with HTTP 200.

## Verdict mapping

| Obsidian answer | Wrapper response |
|---|---|
| `decision: pass`, `evaluation_id` present | `200`, `verdict: true` |
| `decision: warn` | `200`, `verdict: true`, the Flag policy in `obsidian.matched_policies` |
| `decision: block` | `200`, `verdict: false`, `message: "Obsidian <stage>: <policy reason>"` |
| any other `decision` string | `200`, `verdict: false` (Obsidian's rule: any other value is a block) |
| `pass`, no `evaluation_id`, `on_not_evaluated: allow` (default) | `200`, `verdict: true`, `obsidian.evaluated: false` |
| `pass`, no `evaluation_id`, `on_not_evaluated: block` | `200`, `verdict: false` |
| 200 with no usable `decision` | `502` |
| 401, 403 (including edge `1010`), other non-2xx, non-JSON, timeout | `502` or `504` |
| 400 `unregistered_runtime_extension`, `runtime_extension_schema`, `enrichment_extensions_forbidden`, or "not a supported platform" | `500` (config) |

A missing `decision` is a 502 and an unknown one is a block on purpose. Obsidian defines "any other value" as a block, so an unexpected string fails closed. A body with no `decision` at all isn't an answer, so it is a real error routed through the enforcing strategy.

`warn` allows because a Flag policy exists to record, not to stop. Operators see it on the trace.

## Decisions

### Tool name and target service come from config

Obsidian requires `tool_name` (pre and post) and `target_service`. They aren't on the wire.

What the gateway sends (verified in `tfy-llm-gateway`):

- `guardrailsHook.ts` builds `enrichedMetadata` with `tool_name`, `mcp_server_name` and `tool_call_id` on the span. Noma, Cedar and CrowdStrike read them there.
- `plugins/custom/guard.ts` doesn't. It sends `context = {user: parameters.user, metadata: parameters.metadata, claims}`. `parameters.metadata` is `metadataHeaders` (the caller's `X-TFY-METADATA`), set when the check is built, not the span's enriched metadata.
- `requestBody` on pre-invoke is `params.arguments`. On post-invoke the span's `requestParams` and response are both the tool result.

So no field carries the tool or server name. The only candidate is `context.metadata`, which a caller controls, and reading a security-relevant tool name from it would let a caller dodge a policy keyed on it by labeling a call with another tool. The wrapper therefore reads both values from the guardrail's own Config JSON, the one input the caller can't change. This pairs with the gateway's own scoping: a policy on `<server>:<tool>` selects a config that sets that `tool_name`. A whole-server config sends `unknown` and the trace says so (`tool_name_source: default`).

A test (`test_tool_name_is_never_read_from_caller_metadata`) pins this.

A gateway change that forwards `tool_name` and `mcp_server_name` in `context` would let one config cover a whole server with correct names. It's additive and small, but outside this repo and not needed to ship.

### The gateway token is the guardrail's Bearer token

Same choice as Bigeye: the wrapper stores no credential and each guardrail config carries its own token, so a multi-tenant deployment doesn't need a shared wrapper key. Obsidian identifies the org from the token. Because the wrapper forwards a caller's credential, `obsidian_url` is allowlisted (`OBSIDIAN_ALLOWED_HOSTS`, default `*.obsec.io`) and redirects aren't followed.

The setup token (registrations, policies, runtime extensions) is never accepted by the wrapper. It would let a token stored on the gateway change policies.

### Own `User-Agent`

Obsidian's edge answers 403 with body `1010` to default client user agents, including `Python-urllib` and, to be safe, `python-httpx`. Every call sends `truefoundry-gateway/obsidian-guardrail-<BUILD_REF>`. A test asserts the header isn't a Python default. The 403 `1010` case gets its own log line because it otherwise looks like a bad token.

### One Obsidian event per hook call, no correlation

`event_id` is a new UUID every call, because one TrueFoundry request can produce several events. The gateway's `tool_call_id` would join a pre and post pair but isn't forwarded, so the wrapper can't send it. `session_id` is required by Obsidian: it comes from `session_id`, `sessionId` or `conversation_id` in the caller's metadata, else a fresh UUID.

### `on_not_evaluated` defaults to allow

Obsidian answers `pass` without an `evaluation_id` when it didn't evaluate (no policy set yet, or an internal failure). Blocking by default would make a fresh org's first request fail. The default allows and surfaces `evaluated: false` and Obsidian's `reason` on the trace; `block` is one setting away for orgs that want unevaluated events to fail closed.

### Prompt scope

`UserPromptSubmit` takes one string. `last_user` (default) sends the latest user message, which is what a user just submitted. `all_user` joins every user message, for policies that need the conversation's earlier turns. The whole message array is never sent: system prompts and assistant turns aren't user prompts.

### Post-invoke without arguments

`PostToolUse` needs `tool_response` (required, never an empty string) and takes optional `args`. The gateway sends no arguments on that hook, so `args` is omitted. An empty tool result is allowed locally without a call.

## Gotchas

- **`version` must be a string.** The number `1` is a 400, `"1.0"` is a different 400. Checked in `_settings._runtime_extension`.
- **Reserved `client_platform`.** `mcp_gateway` and friends silently route events to another platform's policies. Matching ignores case and treats `-` as `_`, so `MCP-Gateway` is reserved too.
- **`enrichment_extensions` is never sent.** Obsidian rejects it; the key isn't in the builder at all.
- **401 and 403 bodies are plain text.** Parsing them as JSON would raise; `_error_body` tolerates it.
- **Error codes are allowlisted before echoing.** A code from Obsidian is only repeated in a 502 detail if it matches `[a-z][a-z_]{0,63}`.
- **Obsidian's error `message` is never logged or returned.** Some quote request data (`runtime_extension_schema` carries the validation error). The code is enough to act on.
- **MCP payloads break the canonical models.** `metadata` values may not be strings and `claims` can appear, so MCP rails use `mcp_entities.py`. `/llm-input` uses the canonical `InputGuardrailRequest`.
- **Both bodies on post-invoke.** `responseBody` is preferred, `requestBody` is the fallback, for callers that send a flat config with only one.

## Failure modes

| Failure | Result | With `enforce_but_ignore_on_error` |
|---|---|---|
| Obsidian down or timing out | 502 or 504 | Call proceeds, trace shows `ignored_error` |
| Gateway token expired or revoked | 502 | Call proceeds. This fails open on every call, so alert on it |
| Org not enrolled in Early Access | 500 | Call proceeds |
| Runtime extension version out of date | 500 | Call proceeds |
| No policy set for the org | 200 `evaluated: false` | Allowed (or blocked with `on_not_evaluated: block`) |

Use `enforce` where an outage must fail closed.

A rejected token and an unenrolled org both fail open in the default strategy, so a silent misconfiguration looks like a working rail. Count an allow as passing only when the trace has an `obsidian` summary with `evaluated: true` and an `evaluation_id` (README, "Before the first live run").

## Not yet proven

- Nothing has run against the live endpoint. Latency is unmeasured. The 4000 ms default timeout is a guess.
- Whether the test org is enrolled in Early Access.
- Whether the `post-invoke` hook's `requestBody` equals `responseBody` on a real gateway; this is read from source, not observed.
- `warn` handling on the trace UI.
- The `.skill` package in `.claude/skills/` hasn't been rebuilt with the contract notes added in this change.

## Open questions for Obsidian

- Is per-user evaluation from a multi-tenant gateway (`user.email` set by the gateway) the intended use? Should each customer use its own gateway token?
- Will there be a stage for LLM output?
- EU and AU hosts, and the GA timeline.
- Recommended client timeout and rate limits.
- Is one `client_platform` across all TrueFoundry customers fine, or should it be per customer?
- If a customer runs both the proxy and this guardrail, every tool call is evaluated twice. Is that supported?

## Future work

- Forward `tool_name`, `mcp_server_name` and `tool_call_id` in the custom guardrail's `context` (gateway change), then read them with the config values as a fallback.
- Join pre and post events with `tool_call_id`.
- A script for the one-time setup calls (source registration, runtime extension, policy) for customers who want it automated.
- Per-tenant `client_platform` once Obsidian answers.
