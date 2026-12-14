# Microsoft Purview DLP guardrail: design

## What it is

A FastAPI wrapper between the TrueFoundry gateway's custom-guardrail hook and Microsoft Graph's Data Security and Governance APIs (`protectionScopes/compute`, `processContent`). Purview evaluates the text against the tenant's DLP policies for custom AI apps; the wrapper maps the policy actions to a verdict.

## Why a wrapper and not a gateway plugin

Purview needs per-user evaluation, a client-credentials token, scope caching with ETags and Microsoft-specific error handling. That is a lot of vendor logic to put in the gateway before anyone has run it against a tenant. As a wrapper it can be proven in devtest first and moved into a native plugin later.

## Decisions

- **Credentials in the guardrail, not the service.** The Bearer token is the client secret and the ids are in the Config JSON. One wrapper serves any number of tenants, and the secret lives in TrueFoundry's secret store like other guardrail credentials. The login and Graph URLs come only from the service environment, so a dashboard edit cannot send the secret elsewhere.
- **Microsoft's evaluation flow.** Scope caching, the parallel compute on a cold cache, offline handling and "unknown `executionMode` means inline" all follow `agent-framework-purview`, which Microsoft maintains as the reference client.
- **One content entry per call.** All prompt text (system, history, tool-call arguments) is joined into one `processConversationMetadata` entry, as LiteLLM's Purview guardrail does. `scan: last_user` narrows it.
- **`processingErrors` is an error, never an allow.** Graph returns HTTP 200 with `processingErrors` for some bad requests (for example a missing `name`), and an empty `policyActions` list alongside them. Treating that as allow would silently disable DLP.
- **Identity precedence protects against spoofing.** Metadata identity is opt-in and loses to a human caller's own subject.
- **No `contentActivities` audit call** when no scope applies. Microsoft's client sends one for audit, but its body shape is not documented clearly enough to send blind.
- **No partial evaluation.** Content over `max_content_chars` is blocked (or 413), never truncated and approved on a prefix.
- **httpx request logging is off**, because the user lookup URL contains the UPN.
- **A cached token Graph rejects is dropped.** On 401 the wrapper fetches a new token and retries once. On 403 it drops the token and returns `forbidden`, so admin consent granted after the token was issued works on the next request instead of after the token's hour.
- **No setuptools in the image.** It is only needed to install packages and carries its own CVEs. The build also upgrades Debian packages so fixed CVEs in the base image are picked up.

## Failure modes

| Failure | Result |
|---|---|
| Wrong secret, tenant or client id | 502 `token_rejected` with the `AADSTS` code |
| Missing permission or consent | 502 `forbidden` |
| User not licensed | 502 `insufficient_service_plans` |
| Billing off | 502 `payment_required` |
| Graph 429 / 5xx / unreachable / slow | 502 / 502 / 502 / 504; never 429 or 503 to the gateway |
| `protectionScopes/compute` fails on a cold cache | Request still evaluated by processContent; scopes retried next call |
| processContent returns 202/204 despite `Prefer: evaluateInline` | Allow with `reason: deferred`, logged as a warning |

## Verified

- Gateway payload shape and `context.user` fields, from `tfy-llm-gateway` (`plugins/custom/guard.ts`, `createCustomGuardrailCheck`).
- Graph request and response shapes, from Microsoft Learn and the `agent-framework-purview` and LiteLLM source.
- Wrapper behaviour: 77 unit tests and 31 end-to-end cases against the fake Graph, as local processes, as Docker containers and through a Cloudflare tunnel.
- Infra, on colima with the hardened run flags in the README: security checks (`devtools/public_url_check.py`) through the tunnel; 2000 requests at concurrency 50 with p99 under 200 ms and about 45 MiB of memory; no dropped requests on `docker stop`; restart after a crash and a 0.2 s gap when swapping containers behind the tunnel; 502 `unreachable` in under 100 ms when Graph is down, with `/health` still up. Egress from the hardened container to real Entra was confirmed (AADSTS90002 for a random tenant).
- Image scan (Trivy, HIGH and CRITICAL): no findings in Python packages; the remaining Debian findings have no fixed version yet.

## Not yet proven against a real tenant

1. That processContent blocks `uploadText` for an app-only token on a user's behalf with this request body (the documented path, but not observed).
2. Whether `downloadText` (responses) is enforced for this workload, or only audited.
3. The exact 401 body for an unlicensed user. The wrapper looks for `InsufficientServicePlans` anywhere in the body.
4. Real latency. Purview publishes no latency or throttling figures; the 4000 ms budget needs a live measurement.
5. Whether a newly created DLP policy shows up in protection scopes within the hour Microsoft quotes.
6. Billing per processContent call under pay-as-you-go.

`devtools/check_purview.py` answers 1, 3 and 5 in one run; 2 needs a response containing a test card number through the output rail.

## Future work

- `contentActivities` audit for unscoped traffic once its body is confirmed.
- Per-prompt and per-response correlation without a metadata key, if the gateway exposes a request id to custom guardrails.
- A native gateway plugin once the wrapper has run against a real tenant.
