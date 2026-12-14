# `purview-guardrails-tfy`

TrueFoundry AI Gateway custom guardrail that runs prompts and model responses through **Microsoft Purview Data Loss Prevention**, using Purview's API for custom AI apps (Microsoft Graph `processContent`). Purview's DLP policies decide; the wrapper turns Purview's policy actions into a gateway verdict.

- Prompts are evaluated as Purview activity `uploadText`, responses as `downloadText`.
- A block is `restrictAccess` with `restrictionAction: block`, or `blockAccess`. `restrictAccess` with audit or warn is reported on the trace and allowed.
- Purview says *that* a policy matched, not *what* matched, so the block message is generic (`block_message`).
- Text only. Tool-call arguments count as text; images, audio and files are skipped.

Status: **tested against a fake Entra/Graph only** (`devtools/fake_graph.py`). Not yet run against a real tenant. See [`docs/DESIGN.md`](docs/DESIGN.md) for what still needs a live check.

## Endpoints

| Route | Hook | Operation |
|---|---|---|
| `POST /dlp-input` | `llm_input_guardrails` | Validate |
| `POST /dlp-output` | `llm_output_guardrails` | Validate |
| `GET /health`, `GET /` | | |
| `GET /debug/loaded-config` | | Non-secret runtime summary |

## How a call is evaluated

1. Pick the Entra user (see [Identity](#identity)). processContent is per user, so every call needs one.
2. Get an app-only Graph token with the client credentials (cached until shortly before it expires).
3. Look up the user's object id from their UPN, falling back to a `mail` match for alias domains (cached for 1 hour).
4. Protection scopes not cached for the user yet: call processContent inline and compute scopes in parallel.
5. Scopes cached: if no scope covers this activity in this app, allow without calling processContent. If every matching scope is offline, send processContent in the background and enforce only block actions already known from the scopes. Otherwise call processContent inline with the scopes' ETag.
6. When processContent reports `protectionScopeState: modified`, the cached scopes are dropped and recomputed on the next call.

This is the flow Microsoft's own [agent-framework-purview](https://github.com/microsoft/agent-framework) client uses. Set `always_evaluate_inline: true` to skip the scope shortcuts in step 5 and always call processContent inline.

## Auth

The guardrail's **Bearer token is the Entra app registration's client secret value**. `tenant_id` and `client_id` are in the Config JSON. The wrapper stores nothing. It sends the secret only to the login URL, and that URL comes from the service environment, never from the dashboard. The token cache is keyed by a hash of the secret, so a request with a wrong secret never reuses a cached token.

## Config JSON

Set under `config.config` in the guardrail integration. A flat config also works.

| Key | Default | Meaning |
|---|---|---|
| `tenant_id` | required | Entra directory (tenant) id |
| `client_id` | required | App registration's application (client) id. The DLP policy must target this id. |
| `app_name` | `TrueFoundry AI Gateway` | Name shown in Purview activity explorer |
| `timeout_ms` | `4000` | Budget for all Graph calls in one guardrail call (500 to 30000). The gateway allows 5000 ms in total. |
| `scan` | `all` | Input only. `all`: system prompt, every message and tool-call arguments. `last_user`: newest user message only. |
| `max_content_chars` | `100000` | Larger content is not sent to Purview |
| `on_oversize` | `block` | `block`, or `error` (HTTP 413) |
| `default_user_id` | none | Object id or UPN of a sponsor user for service traffic with no end user |
| `user_id_metadata_key` | none | `X-TFY-METADATA` key holding the end user's UPN or object id. Opt-in, because callers control metadata. |
| `on_unresolved_user` | `error` | No usable user: `error` (HTTP 500), `block` or `allow` |
| `correlation_id_metadata_key` | none | Metadata key whose value groups a prompt and its response in Purview |
| `always_evaluate_inline` | `false` | Always call processContent inline, even when scopes say offline or no policy |
| `block_message` | `Blocked by a Microsoft Purview DLP policy.` | Message returned on block |

## Identity

The first usable value wins. A value can be a UPN/email or an Entra object id.

1. `subjectSlug`, when the gateway subject is a human user (TrueFoundry user slugs are emails).
2. `emailForExternalIdentity`, set when a virtual account or agent acts for an IdP user.
3. Metadata `user_id_metadata_key`, if configured. A human caller's own identity always wins over it, so a user cannot evaluate as someone else by setting a header.
4. `default_user_id`.

Virtual-account traffic with none of these fails with `unresolved_user` unless `default_user_id` or `user_id_metadata_key` is set.

## Response contract

HTTP 200 with a verdict for both allow and block. The `purview` object (reason, actions, cache state, latency, Graph request id) shows on the gateway trace and has no identities or content.

| Status | `code` | Cause |
|---|---|---|
| 401 | | No Bearer token |
| 413 | `content_too_large` | Over `max_content_chars` with `on_oversize: error` |
| 422 | | Malformed gateway payload (field locations only, never values) |
| 500 | `configuration_error` / `unresolved_user` | Bad Config JSON or service env, or no Entra user |
| 502 | `token_rejected` | Wrong tenant, client id or secret (Entra `AADSTS` code in `detail`) |
| 502 | `forbidden` | Missing Graph permission or admin consent |
| 502 | `insufficient_service_plans` | User has no E5 / E5 Compliance licence |
| 502 | `payment_required` | Purview pay-as-you-go billing not enabled |
| 502 | `processing_error` | Purview returned `processingErrors`; never treated as an allow |
| 502 | `throttled`, `graph_unavailable`, `unreachable`, `bad_response` | Graph 429, 5xx, network failure, unusable body |
| 504 | `timeout` | Graph did not answer within `timeout_ms` |

The wrapper never returns 429 or 503, because the gateway retries those. Under `enforce_but_ignore_on_error` a 502/504 lets the request through as `ignored_error`. Use `enforce` to fail closed.

## Tenant prerequisites

1. **App registration** with Graph *application* permissions `Content.Process.All`, `ProtectionScopes.Compute.All`, `User.Read.All`, and admin consent. Create a client secret.
2. **Licence**: every user evaluated needs Microsoft 365 E5 or E5 Compliance.
3. **Billing**: Purview pay-as-you-go must be enabled, or Graph returns 402.
4. **DLP policy** targeting the app's client id, created in Security & Compliance PowerShell (not the portal): `devtools/create-dlp-policy.ps1 -AppId <client-id>`. It can take about an hour to apply.
5. Check it all with `devtools/check_purview.py`, which walks each step and names the one that fails.

## Runtime env

| Var | Default | |
|---|---|---|
| `LOG_LEVEL` | `info` | One INFO line per verdict |
| `LOG_PAYLOADS` | `false` | Log incoming payloads with every content, identity and metadata value redacted |
| `PURVIEW_LOGIN_URL` / `PURVIEW_GRAPH_URL` | public cloud | National clouds only |
| `PURVIEW_ALLOW_INSECURE_URLS` | `false` | Allows `http://` endpoints for the local fake Graph. `deploy.py` refuses to deploy with it set. |

## Local run and tests

```bash
cd integrations/microsoft-purview
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt

.venv/bin/python -m pytest -q tests/                 # wrapper against an in-process fake Graph, network blocked
.venv/bin/python devtools/local_wrapper_check.py      # fake Graph + wrapper as real processes, gateway-shaped requests
```

`local_wrapper_check.py` sends what the gateway sends, injects Graph faults (402, 429, 503, processing errors, slow responses, policy changes) and then checks the wrapper log for the secret, prompt text and emails. Run it against the Docker image too:

```bash
docker build -t purview-guardrails-tfy:local .
docker network create purview-check
docker run -d --name fake-graph --network purview-check -p 19000:9000 -v "$PWD/devtools:/app/devtools:ro" \
  purview-guardrails-tfy:local uvicorn devtools.fake_graph:app --host 0.0.0.0 --port 9000
docker run -d --name purview-wrapper --network purview-check -p 18000:8000 \
  --read-only --tmpfs /tmp:rw,size=16m --cap-drop ALL --security-opt no-new-privileges \
  --memory 512m --cpus 1 --pids-limit 128 --restart unless-stopped \
  -e PURVIEW_LOGIN_URL=http://fake-graph:9000 -e PURVIEW_GRAPH_URL=http://fake-graph:9000/v1.0 \
  -e PURVIEW_ALLOW_INSECURE_URLS=true purview-guardrails-tfy:local
.venv/bin/python devtools/local_wrapper_check.py --wrapper-url http://127.0.0.1:18000 --fake-graph-url http://127.0.0.1:19000
```

The end-to-end cases expect cold caches, so restart both containers before running them a second time.

## Behind a public URL

```bash
cloudflared tunnel --url http://localhost:18000
.venv/bin/python devtools/local_wrapper_check.py --wrapper-url https://<name>.trycloudflare.com --fake-graph-url http://127.0.0.1:19000
.venv/bin/python devtools/public_url_check.py --wrapper-url https://<name>.trycloudflare.com --backend fake
```

`public_url_check.py` checks TLS and the https redirect, bearer handling, that 422s don't echo the body, endpoint and identity injection, the route surface, a 5 MB body and a concurrent load run with verdicts checked. Use `--backend real` for a wrapper pointed at real Microsoft without credentials; it then expects Entra to reject a random tenant.

Cloudflare tunnels replace 502 and 504 bodies with an HTML error page, so the gateway trace shows the status but not the wrapper's `code` or `detail`. Read the wrapper log for those.

## Against a real tenant from a laptop

```bash
cp .env.example .env    # fill PURVIEW_TENANT_ID, PURVIEW_CLIENT_ID, PURVIEW_CLIENT_SECRET, PURVIEW_TEST_USER
.venv/bin/python devtools/check_purview.py            # token, permissions, user, scopes, benign + card probes

.venv/bin/uvicorn main:app --port 8000                # real Graph by default
cloudflared tunnel --url http://localhost:8000        # public https URL for a devtest guardrail config
```

Register the guardrails in devtest with the tunnel URL plus `/dlp-input` and `/dlp-output`.

## Register in TrueFoundry

Example YAML in `devtools/gateway-examples/`: `purview-guardrail-group.yaml` (both rails, `operation: validate`, Bearer token = client secret) and `purview-policy.yaml`. Start with `enforcing_strategy: audit`. For input blocks to stop the request before the model runs, turn off "Run Guardrails in Parallel with Model Request".

## Deploy

```bash
cp .env.example .env    # TFY_* values
.venv/bin/python deploy.py --wait
curl https://<host>/<path>/debug/loaded-config    # check wrapper_version matches the commit
```

The wrapper is a plain container; host it anywhere the gateway can reach over HTTPS.
