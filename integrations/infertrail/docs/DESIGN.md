# Infertrail guardrail: design

Internal design doc for `integrations/infertrail/`. Read the README first for the contract and config. This file records why the wrapper looks the way it does, what was verified against the gateway source, and what is still unproven.

## What it is

A FastAPI wrapper that asks Infertrail to score the calling account on the LLM input hook, then maps Infertrail's `blocked` flag to the gateway's custom-guardrail `verdict`. One rail, one route:

```
gateway hook        wrapper route     Infertrail call
llm_input       ->  /score-input  ->  POST /v1/score
```

Source of the Infertrail side: Infertrail's written scoring spec and its later corrections (Nov 2026). Nothing in this repo has called the live endpoint yet.

## Why a self-hosted wrapper

The gateway's custom-guardrail request carries the full request body, so the prompt. Infertrail doesn't want prompts: it answers 400 to specific content fields and drops most other unknown ones, so the stripping has to happen before the call. Two ways to bridge that:

- Infertrail accepts the gateway's contract directly and discards bodies on receipt. The prompt would still leave the customer's environment.
- A wrapper strips the payload to metadata and calls the scoring API. **Chosen**, and run inside the customer's environment, so prompts never reach Infertrail. The customer's gateway is the only thing that ever sends the wrapper a prompt.

## Why input only, and why no post-call rail

The first sketch had a post-call rail in audit mode to feed usage back to Infertrail. The gateway's post-call hook fires only for successful non-streaming requests, so streamed responses and upstream errors never reach it, and Infertrail needs both: caps undercount streamed spend, and error bursts such as key testing go unseen. Infertrail instead builds an OTEL converter that consumes the gateway's trace export, which covers streaming and errors and counts usage once. So this wrapper does scoring only.

## Request flow

```
gateway llm_input hook
  POST /score-input   Authorization: Bearer <Infertrail API key>
      {requestBody, context: {user, metadata}, config: {url, headers, config}}
      |
      v
parse_settings(config.config)           500 on bad config or a disallowed host
resolve_account(user, metadata)         no id -> allow, scored: false, no call
build_score_request(...)                allowlist only; message text is counted, never copied
post_score(...)                         one call, no retry, no redirects
parse_response(...)                     blocked must be a bool
      |
      +-- blocked true   -> 200 {verdict: false, message, infertrail: {...}}
      +-- blocked false  -> 200 {verdict: true,  infertrail: {...}}
      +-- transient fail -> on_error=allow: 200 allow, scored: false | error: 502 / 504
      +-- fatal fail     -> 502 (rejected key, rejected body, unexpected status)
```

## Decisions

| Decision | Why |
|---|---|
| Only `blocked: true` blocks; no threshold on `score` or `tier` | Infertrail sets `blocked` from the customer's hard controls (a manual block or a spend cap) and, if the customer opts in, automatic blocking by score on its side. Score, tier and reasons are advisory. The first sketch mapped a score of 0.5 or more to a block; that would second-guess a customer's own setting |
| Body built from an allowlist, not filtered | Filtering a payload leaks whatever a new gateway field adds. An allowlist can only send what the code names, and tests check every part of the payload |
| Token estimate from character count | `estimated_prompt_tokens` is an optional field in Infertrail's request. Length is not content, and no tokenizer dependency is needed. It is rough on non-English text and ignores tool-call arguments; it is a signal, not billing |
| IP and user agent are opt-in | The gateway doesn't know the client IP or user agent; only the customer's app can pass them, through metadata. IP is personal data, so sending it should be a deliberate choice |
| `event_id` is never sent | Agreed with Infertrail for now. It would only matter for idempotent retries, and the wrapper never retries. The gateway doesn't forward its request id to custom guardrails anyway |
| Account id: metadata key first, then subject | Infertrail wants a stable end-user id when the app sets one, else the user or virtual account. Both halves must use the same value, so the key name and the subject field are config and a thing to agree with Infertrail |
| `subject_id` is the default fallback | It is an opaque id. `subjectSlug` is an email for users, and sending an email to a third party as an account id is avoidable. Both are in the OTLP `created_by_subject` JSON, so the converter can read either |
| The account id is never logged or returned | It can be an email or a customer id. The trace carries its source instead |
| `on_error` defaults to `allow` | Infertrail's spec asks the wrapper to pass and log when scoring errors or is slow, and a risk score that stalls every request would be worse than a missed score. `error` is there for customers who want the enforcing strategy to decide |
| A rejected key or body is never passed silently | A revoked key (401) or a rejected body (400) fails every call until someone fixes it. Passing quietly would hide that. They are 502s, so the trace shows `ignored_error` under `enforce_but_ignore_on_error`, which gives the customer a visible cue to fix the key |
| A body without a boolean `blocked` is transient | Infertrail's rule is "`blocked: true` blocks, anything else passes", but a body with no `blocked` is not a decision at all. It follows `on_error` and says `bad_body` instead of guessing |
| 429 and 503 from Infertrail become 502 | The gateway retries 429 and 503 with backoff, so returning them fans one request out into several scoring calls |
| Timeout default 2000 ms | Well under the gateway's 5000 ms guardrail timeout, so a slow score costs the request at most this long. Latency from a customer's region is unmeasured; the figure is a guess |
| Bearer token is the Infertrail API key | A customer running the wrapper in their own environment keeps the key in their own gateway config, and the wrapper stores nothing. The cost is that anyone who can reach the wrapper with some Infertrail key can use it as a proxy to Infertrail, hence the host allowlist |
| Own `User-Agent` | Infertrail runs on Cloudflare, whose edge can answer 403 (`1010`) to default client agents. The same defence is cheap |

## Two halves, one account

Scoring (this wrapper) and usage (Infertrail's OTEL converter) have to see the same `account_id`, or each account's behavioural history splits in two and scores silently degrade. Verified against the gateway source:

- `context.user` in the guardrail request carries `subjectId`, `subjectSlug` and `subjectType` (`guardrailProviderHelpers.ts`).
- OTLP `tfy.request.created_by_subject` is a JSON **string** `{subjectId, subjectSlug, subjectType, tenantName}` built from the same session (`createTracingSubjectJsonFromSession`). The converter must parse it, then read the same field.
- `X-TFY-METADATA` reaches the guardrail as `context.metadata` and OTLP as `tfy.request.metadata`. Keys and values are strings, values up to 128 characters.

Two traps. `X-TFY-METADATA` is whatever the caller sends, so a metadata-sourced account id can be spoofed if end users set the header. And a shared virtual account is one `account_id`: blocking it blocks everyone behind it. The trace's `subject_type` makes the second one visible.

## Parallel execution

Input guardrails run in parallel with the model request by default, which hides the guardrail's latency but means a block can arrive after the model has started. The setting is `enable_parallel_execution` on the tenant's guardrail settings (label "Run Guardrails in Parallel with Model Request"), default on, and can be overridden per request through the `x-tfy-guardrails` header. For a real block it has to be off, which puts the scoring latency on every request. That is why the rollout is audit first.

## Failure modes

| Failure | Status | Request |
|---|---|---|
| No Bearer token | 401 | Blocked or ignored per the enforcing strategy |
| Malformed gateway payload | 422 (locations only) | Per the enforcing strategy |
| Bad Config JSON, disallowed `infertrail_url` host | 500 | Per the enforcing strategy |
| Infertrail timeout, unreachable, 5xx, 429, unusable body, `on_error: allow` | 200 allow, `scored: false` | Proceeds. This fails open: watch the `scored: false` rate |
| Same, `on_error: error` | 502 / 504 | Per the enforcing strategy |
| Rejected key (401, 403), edge rejection, rejected body (400) | 502 | Under `enforce_but_ignore_on_error` proceeds with `ignored_error`; under `enforce` blocks. Alert on it |
| `scoring_unavailable` in a 200 | 200, `scored: false` | Infertrail's own fallback: tier low, `blocked: false`, so caps may not apply on that call |
| No account id | 200 allow, `scored: false`, no call | Proceeds |

## Verified (read from gateway source, not observed live)

- The custom guardrail request shape and `config.config` nesting (`guard.ts`, `guardrailProviderHelpers.ts`).
- `context.user` fields and the OTLP subject JSON (above).
- `enable_parallel_execution` and its label.
- `X-TFY-METADATA` limits (docs).

## Not yet proven

- Nothing has run against the live endpoint, so no real response has been parsed. The decision parsing is written from the spec's example.
- Latency from a customer's region, and whether 2000 ms is a sensible timeout.
- That a wrapper 502 under `enforce_but_ignore_on_error` shows as `ignored_error` on a live trace.
- Whether `blocked` can be true while `shadow_mode` is true.
- The per-request `x-tfy-guardrails` override of parallel execution (its format isn't checked here).

## Questions for Infertrail

- Metadata key and subject field the OTEL converter will use as the account, and whether it lowercases.
- What `score` means relative to `tier`, and whether `shadow_mode` ever sets `blocked`.
- Rate limits per key, and what a 429 would look like.
- How IP addresses are retained on the scoring event.

## Future work

- A `block_threshold` setting, if a customer wants the wrapper to block on score instead of relying on Infertrail's own automatic blocking.
- `event_id`, once Infertrail wants idempotent retries and the gateway forwards a request id.
- MCP tool hooks, if Infertrail wants to score agent tool calls (the tool name isn't on the wire; see `gateway-contract.md`).
