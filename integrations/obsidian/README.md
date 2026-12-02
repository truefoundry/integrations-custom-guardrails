# `obsidian-guardrails-tfy`

**Status:** built and tested against a mocked Obsidian (171 pytest cases, outbound network blocked). **Not yet run against live Obsidian or through a TrueFoundry gateway.** The first live check is `devtools/smoke_test.py` with a current gateway token; see "Before the first live run". Obsidian's Unified Evaluation is Early Access, US region only, and the customer's org has to be enrolled.

Custom guardrail that asks [Obsidian Security's Unified Evaluation](https://docs.obsidiansecurity.com/obsidian/agent-security/realtime-enforcement) endpoint whether one agent event may proceed, under the customer's Realtime Enforcement policies. Obsidian answers `pass`, `warn` or `block`; the wrapper turns that into the gateway's `verdict`.

It is a guardrail and not the MCP proxy: one synchronous HTTP call per event, nothing in the MCP data path. It works for any MCP server (including ones Obsidian's proxy doesn't front), and it also checks tool results and prompts, which the proxy doesn't.

| TrueFoundry hook | Route | Obsidian stage | Sent as |
|---|---|---|---|
| MCP tool pre-invoke | `POST /mcp-pre-invoke` | `PreToolUse` | `{tool_name, args}` |
| MCP tool post-invoke | `POST /mcp-post-invoke` | `PostToolUse` | `{tool_name, tool_response}` |
| LLM input | `POST /llm-input` | `UserPromptSubmit` | `{prompt}` |
| LLM output | none | none | Obsidian has no stage for model output |

All three are **Validate** guardrails. A block on pre-invoke means the tool never runs; a block on post-invoke makes the gateway drop the tool's output.

## The tool name comes from config

Obsidian requires `tool_name` and `target_service` (policy fields `tool.tool_name` and `tool.service`). The gateway doesn't send either to a custom guardrail: on MCP hooks `requestBody` is only the tool arguments (pre) or the tool result (post). The span metadata that holds `tool_name` and `mcp_server_name` isn't forwarded by the custom guardrail plugin, and `context.metadata` is just the caller's `X-TFY-METADATA` headers, which a caller can set to anything, so the wrapper never reads a tool name from it.

So both values come from the guardrail's Config JSON:

- **One tool**: a config with `tool_name` and `target_service`, attached by a policy scoped to `<mcp-server-name>:<tool-name>`. Obsidian policies keyed on `tool.tool_name` work.
- **A whole server**: a config with `target_service` only. `tool_name` is sent as `unknown`, so policies keyed on `tool.tool_name` don't match. Policies on `tool.service`, `tool.params`, `tool.tool_response`, the user and `runtime_extension` still do.

The trace summary reports `tool_name_source` and `target_service_source` (`config`, `request` or `default`), so a whole-server rail that is quietly sending `unknown` is visible. A gateway change that forwards the tool name would remove this limit; the wrapper doesn't depend on one.

## Response contract

Per [`docs/gateway-contract.md`](../../docs/gateway-contract.md):

| Status | Body | Meaning |
|---|---|---|
| `200` | `{"verdict": true, "obsidian": {...}}` | Allow: `pass` or `warn`; or nothing to check (no user prompt, empty tool result); or `pass` without an `evaluation_id` while `on_not_evaluated` is `allow` |
| `200` | `{"verdict": false, "message": "Obsidian <stage>: ...", "obsidian": {...}}` | Block: `block`, any unrecognised decision, or `pass` without an `evaluation_id` while `on_not_evaluated` is `block` |
| `401` | error JSON | No Bearer token (the Obsidian gateway token) |
| `422` | error JSON | Payload has the wrong shape. Field locations only; the input is not echoed |
| `500` | error JSON | Misconfiguration: bad Config JSON, a reserved `client_platform`, a disallowed `obsidian_url` host, a runtime extension Obsidian rejected, or an org that isn't enrolled |
| `502` | error JSON | Obsidian non-2xx (including a rejected token or the edge's `1010`), a non-JSON body, or a 200 with no `decision` |
| `504` | error JSON | Obsidian did not answer within `obsidian_timeout_ms` |

The wrapper never returns 429 or 503, because the gateway retries those; any 429 or 503 from Obsidian becomes 502. It makes one Obsidian call per request and never retries.

Reading Obsidian's answer, per its doc: the `decision` decides, never the HTTP status.

- `block` stops the action. Its `message` is the deciding policy's `reason`, or `violating policy <name> (<id>)`.
- `warn` lets it run. A Flag policy matched and is listed in `matched_policies`.
- `pass` lets it run.
- Any other value is treated as a block.
- No `evaluation_id` means Obsidian did not evaluate the event: it answers `pass` with a `message` such as "org has no policy set yet". `on_not_evaluated` decides what that means.

The `obsidian` summary lands on the gateway trace span: `{evaluated, stage, decision, evaluation_id, event_id, matched_policies: [{id, name, action}], latency_ms, tool_name_source, target_service_source}`, or `{evaluated: false, stage, reason}` when there was nothing to send. `evaluation_id` is the event's id in Obsidian's event log. Prompt, argument and result content is never included.

## Endpoints

```
GET  /health                  health check
GET  /debug/loaded-config     non-secret runtime summary
POST /mcp-pre-invoke          MCP tool pre-invoke rail   (Operation: Validate)
POST /mcp-post-invoke         MCP tool post-invoke rail  (Operation: Validate)
POST /llm-input               LLM input rail             (Operation: Validate)
```

## Auth

There are two Obsidian tokens. Keep them apart.

- **Gateway token**: sent as `Authorization: Bearer <token>` on every evaluation call. An agent telemetry API token is enough. It is the guardrail config's Bearer token; the wrapper forwards it and stores nothing, so there is no separate wrapper key. Obsidian identifies the org from it, never from the request body.
- **Setup token**: an Obsidian API token with a custom role that includes **Manage agentic AI data**. It registers sources, runtime extensions and policies. It doesn't belong on gateway hosts, and nothing in this wrapper takes it.

The wrapper only calls https hosts that `OBSIDIAN_ALLOWED_HOSTS` allows, because it forwards a caller's token. The default, `*.obsec.io`, covers `agent-guard.obsec.io`. It doesn't follow redirects. Obsidian's edge answers 403 (body `1010`) to default client user agents, so every call sends `User-Agent: truefoundry-gateway/obsidian-guardrail-<BUILD_REF>`.

## Config JSON

Read from `config.config` (dashboard Config JSON), falling back to top-level `config`.

| Key | Default | Notes |
|---|---|---|
| `obsidian_url` | `https://agent-guard.obsec.io` | Host only; the path is fixed. Host must be allowed by `OBSIDIAN_ALLOWED_HOSTS`. EU and AU aren't enabled yet |
| `obsidian_timeout_ms` | `4000` | 100 to 30000. Keep below the gateway's 5000 ms guardrail timeout, and above the sum of any Obsidian enrichers' `timeout_ms` (each 1 to 2000 ms, run one after another) plus network time |
| `client_platform` | `truefoundry` | 1 to 64 characters: letters, digits, `.`, `_`, `-`. Reserved names are a config error: `claudecode`, `codex`, `copilot`, `copilot_studio`, `cursor`, `mcpguard`, `mcp_gateway`, `n8n` (case-insensitive, `-` equals `_`), because Obsidian would send the event to that platform's policies instead of the `unified` ones |
| `tool_name` | `unknown` | MCP rails. See "The tool name comes from config" |
| `target_service` | MCP rails: `truefoundry-ai-gateway`. `/llm-input`: the request's model, then `truefoundry-ai-gateway` | Becomes `tool.service`. For MCP rails, set it to the MCP server's name |
| `on_not_evaluated` | `allow` | `allow` or `block` when Obsidian answers `pass` without an `evaluation_id` |
| `prompt_scope` | `last_user` | `/llm-input` only. `last_user` or `all_user` (every user message, joined by a blank line) |
| `agent_id`, `agent_name` | none | Sent as `agent.id` and `agent.name`. Without them, a virtual account caller is sent as the agent |
| `runtime_extension` | none | `{namespace, version, data, data_from_metadata}`. See below |

### Identity and session

- `user`: `id` from the gateway's `subjectId`; `email` from `emailForExternalIdentity`, or the subject slug when it looks like an email. Obsidian's per-user rules use `user.email`. Omitted when the gateway sends neither.
- `agent`: from `agent_id` and `agent_name`, else the caller when it is a virtual account (`subjectType: serviceaccount`).
- `session_id`: `session_id`, `sessionId` or `conversation_id` from `context.metadata` (the caller's `X-TFY-METADATA`), else a new UUID per call. Obsidian requires a non-empty value. Without a stable id from the caller, events of one conversation aren't tied together.
- `event_id`: a new UUID v4 per evaluation. Never the TrueFoundry request id, because one request can produce several events.

### Runtime extension

Use it only if Obsidian policies need context outside the fixed fields. Register it once with the setup token (see below), then:

```json
{"runtime_extension": {"namespace": "truefoundry.gateway", "version": "1", "data": {"environment": "prod"}, "data_from_metadata": ["team"]}}
```

- `version` must be a **string** exactly as Obsidian returned it. The number `1` is rejected (`400 invalid_request`) and `"1.0"` is `400 unregistered_runtime_extension`. The wrapper rejects a non-string version as a config error before calling Obsidian.
- A schema can't be edited. A change is a new registration with the next version, and requests that still send the old version fail with `400 unregistered_runtime_extension`, which the wrapper reports as a 500 config error. Update `version` in the Config JSON when you register a new one.
- `namespace` can't start with `obsidian.`.
- `data_from_metadata` copies those keys from `context.metadata` into `data`. Anything in `data` must match the registered `json_schema`, or Obsidian answers `400 runtime_extension_schema`.
- The wrapper never sends `enrichment_extensions`: Obsidian answers it with 400. Enrichers are configured in Obsidian only; they matter here only for the timeout budget.

### Post-invoke has no arguments

On the post-invoke hook the gateway puts the tool result in both `requestBody` and `responseBody` and sends no arguments. `args` is omitted (Obsidian marks it optional), so policies on `tool.params` don't match `PostToolUse`. An empty result isn't sent, because Obsidian requires a non-empty `tool_response`.

## Before the first live run

1. **Register the gateway as a source** (setup token). Without it, policy saves fail with `404 org not setup`. Repeating the call is safe:

   ```bash
   curl -sS -X POST https://api.obsec.io/v1/agent-guard/agent-sources \
     -H "Authorization: Bearer $OBSIDIAN_SETUP_TOKEN" -H "Content-Type: application/json" \
     -H "User-Agent: truefoundry-gateway/setup" \
     -d '{"platformId": "unified", "monitoringMethod": "unified_evaluate", "tokenName": "<gateway token name>"}'
   ```

   Console equivalent: Connections → Agent Telemetry → Add source → Policy Engine Unified API.
2. **Create a gateway token** (an agent telemetry API token). Put it in `.env` as `OBSIDIAN_GATEWAY_TOKEN`.
3. **Write a `unified` policy** in the console (Realtime Enforcement → Policies, App = Policy Engine Unified API) or `POST /policy` with `app: "unified"`. The existing MCP Security proxy policies use app `mcpguard` and don't apply to `unified` events. Field ids come from `GET /filter-config?platform=unified&event=PreToolUse`.
4. **Run the smoke test.** The first call, with no matching policy, must answer `pass` **with** an `evaluation_id`. A `400 ... not a supported platform` means the org isn't enrolled; ask Obsidian to enroll it.

## Runtime env

| Var | Default | |
|---|---|---|
| `OBSIDIAN_ALLOWED_HOSTS` | `*.obsec.io` | Comma-separated, https only. Exact hostnames, or `*.domain` for any subdomain of `domain` (not `domain` itself) |
| `LOG_PAYLOADS` | `false` | Log incoming payloads with prompt, argument, result and identity values redacted |
| `LOG_LEVEL` | `info` | |

## Local run and tests

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q
.venv/bin/uvicorn main:app --reload --port 8000
```

`pytest` runs the full suite with Obsidian mocked and outbound network blocked. It covers every decision value, the exact event sent for each stage, config validation, every error status, retry safety, and a leak matrix that asserts no token, prompt, tool argument or tool result reaches a response or a log line.

`devtools/smoke_test.py` sends one event per stage to the live endpoint through the wrapper's request builder and prints each decision, `evaluation_id` and latency. `--expect-block` uses the tool name `obsidian_smoke_block`, for use with a block policy on that name. It exits 2 without `OBSIDIAN_GATEWAY_TOKEN`.

## Register in TrueFoundry

1. Deploy the wrapper where the gateway can reach it over HTTPS (see Deploy).
2. Add a guardrails group with **Custom** guardrail configs, one per rail. For each:
   - **URL**: `https://<wrapper-host>/mcp-pre-invoke`, `/mcp-post-invoke` or `/llm-input`
   - **Auth Data**: Custom Bearer Auth, with the Obsidian gateway token as the token
   - **Operation**: Validate
   - **Enforcing strategy**: `enforce_but_ignore_on_error` while you pilot, so an Obsidian outage doesn't block tool calls. For production use `enforce` to block when the check can't run, and set `on_not_evaluated: block` if an unevaluated event should block too
   - **Config**: see "Config JSON". For MCP rails set `target_service`, and `tool_name` on per-tool configs.
3. Add guardrail policies with an `mcpServers` condition (`<server>` or `<server>:<tool>`), `mcp_tool_pre_invoke_guardrails` and `mcp_tool_post_invoke_guardrails`. For `/llm-input`, a `model` condition and `llm_input_guardrails`.

`devtools/gateway-examples/` has the full YAML: the group, a whole-server policy, a per-tool policy and a prompt policy. Apply each with `tfy apply -f <file>`.

If a customer also runs Obsidian's MCP proxy, a tool call is evaluated twice (once by `mcpguard`, once by `unified`). Pick one route per MCP server.

## Deploy

```bash
.venv/bin/pip install -U truefoundry
tfy login
.venv/bin/python deploy.py --wait
```

The wrapper is a plain Docker container on port 8000. Any host the gateway can reach over HTTPS works.
