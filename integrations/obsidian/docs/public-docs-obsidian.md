# Obsidian Security

> **Draft.** Publish after the first live run against an enrolled Obsidian org. Obsidian's Unified Evaluation is Early Access and US region only.

[Obsidian Security](https://www.obsidiansecurity.com/) Realtime Enforcement checks each agent event against your policies and returns a verdict. This integration sends three kinds of event from the TrueFoundry AI Gateway to Obsidian, as custom guardrails, and enforces the answer:

- **A tool call before it runs** (MCP tool pre-invoke), using Obsidian stage `PreToolUse`
- **A tool result before the agent sees it** (MCP tool post-invoke), using `PostToolUse`
- **A user prompt before it reaches the model** (LLM input), using `UserPromptSubmit`

Obsidian has no stage for model output, so there is no output guardrail.

Each check is one synchronous call from a small service you host. Nothing sits in the MCP data path, and it works for any MCP server registered in the gateway.

## Prerequisites

- An Obsidian org enrolled in **Unified Evaluation Early Access**. Ask your Obsidian team to enroll it.
- An Obsidian **setup token**: an API token with a custom role that includes **Manage agentic AI data**. You use it for the one-time setup and never give it to the gateway.
- An Obsidian **gateway token**: an agent telemetry API token. This is the only secret the gateway needs.
- A place to host a container with a public HTTPS URL the gateway can reach. The examples use a TrueFoundry Service.
- A TrueFoundry AI Gateway where you can create a guardrails group and a guardrail policy.

## Step 1: Register the gateway in Obsidian

Register the gateway as a source. This creates the org's policy set, and without it policy saves fail with `404 org not setup`. Repeating the call is safe.

```bash
curl -sS -X POST https://api.obsec.io/v1/agent-guard/agent-sources \
  -H "Authorization: Bearer $OBSIDIAN_SETUP_TOKEN" \
  -H "Content-Type: application/json" \
  -H "User-Agent: truefoundry-gateway/setup" \
  -d '{"platformId": "unified", "monitoringMethod": "unified_evaluate", "tokenName": "truefoundry-gateway"}'
```

In the console: **Connections → Agent Telemetry → Add source → Policy Engine Unified API**.

## Step 2: Write a policy

In the console, go to **Realtime Enforcement → Policies** and create a policy with **App = Policy Engine Unified API**. Set the action to **Block** or **Flag**. Fields you can match on include `tool.tool_name`, `tool.service`, `tool.params`, `tool.tool_response`, `user_prompt`, `user.email` and `event`.

Policies you already have for Obsidian's MCP proxy use a different app and don't apply here.

## Step 3: Deploy the wrapper

The wrapper is a Docker container listening on port 8000. Deploy it anywhere that serves HTTPS. To deploy it as a TrueFoundry Service, from the `integrations/obsidian` directory of the integrations repository:

```bash
pip install -U truefoundry
tfy login
cp .env.example .env     # set TFY_WORKSPACE_FQN and TFY_PUBLIC_HOST
python deploy.py --wait
```

Check it is up:

```bash
curl -sS https://<wrapper-host>/<path>/health
curl -sS https://<wrapper-host>/<path>/debug/loaded-config
```

The service stores no Obsidian credentials.

## Step 4: Register the guardrails in the gateway

Create a guardrails group named `obsidian` with one **Custom** guardrail config per rail. For every config:

| Field | Value |
|---|---|
| URL | `https://<wrapper-host>/<path>/mcp-pre-invoke`, `/mcp-post-invoke` or `/llm-input` |
| Auth | Custom Bearer Auth, with your Obsidian **gateway token** |
| Operation | Validate |
| Enforcing strategy | `enforce_but_ignore_on_error` while you pilot |

Add this Config JSON, adjusting per rail:

```json
{
  "target_service": "<mcp-server-name>",
  "tool_name": "<tool-name>"
}
```

- `target_service` is the MCP server's name. It becomes `tool.service` in Obsidian.
- `tool_name` becomes `tool.tool_name`. Set it on a config that you attach to one tool.

### Why the tool name is in the config

The gateway doesn't tell a custom guardrail which tool is being called, so the name has to come from the guardrail config. That gives two setups:

- **One tool.** A config with `tool_name` and `target_service`, attached by a policy scoped to `<mcp-server-name>:<tool-name>`. Obsidian policies on `tool.tool_name` work.
- **A whole server.** A config with `target_service` only, attached by a policy scoped to `<mcp-server-name>`. The tool name is sent as `unknown`, so Obsidian policies that match on `tool.tool_name` don't apply. Policies on `tool.service`, `tool.params`, `tool.tool_response` and the user still do.

## Step 5: Attach the guardrails with a policy

For MCP tools, create a guardrail policy with an `mcpServers` condition:

```yaml
type: gateway-guardrails-config
name: obsidian-unified-evaluation
when:
  target:
    operator: or
    conditions:
      mcpServers:
        condition: in
        values: [<mcp-server-name>]   # or <mcp-server-name>:<tool-name> for one tool
mcp_tool_pre_invoke_guardrails: [obsidian/pre-tool]
mcp_tool_post_invoke_guardrails: [obsidian/post-tool]
```

For prompts, use a `model` condition and `llm_input_guardrails: [obsidian/prompt]`.

## Step 6: Test

1. Send a tool call that no policy matches. It should run, and the trace for the guardrail check should show `decision: pass` and an `evaluation_id`. An allow without an `evaluation_id` means Obsidian did not evaluate the call.
2. Send a call that a **Block** policy matches. The tool should not run, and the caller gets an MCP guardrail error. In the console, the event appears under **AI Security → Realtime Enforcement → Events** (App = Policy Engine Unified API) within about a minute.
3. Stop the wrapper. Under `enforce_but_ignore_on_error`, the tool call should still run.

Use the `evaluation_id` on the trace to find the event in Obsidian.

## Behavior

| Obsidian decision | Result |
|---|---|
| `pass` | Allowed |
| `warn` | Allowed. The Flag policy is listed in the trace summary |
| `block` | Blocked. The tool doesn't run (pre-invoke), or its output is dropped (post-invoke) |
| any other value | Blocked |
| `pass` without an `evaluation_id` | Not evaluated. Allowed by default; set `on_not_evaluated` to `block` to block |

The caller doesn't see Obsidian's message. It is on the trace under the guardrail response.

## Config reference

| Key | Default | Notes |
|---|---|---|
| `obsidian_url` | `https://agent-guard.obsec.io` | US region. The host must be allowed by the wrapper's `OBSIDIAN_ALLOWED_HOSTS` |
| `obsidian_timeout_ms` | `4000` | Keep below the gateway's guardrail timeout (5000 ms by default) |
| `client_platform` | `truefoundry` | Don't use `mcp_gateway`, `cursor`, `claudecode`, `codex`, `copilot`, `copilot_studio`, `mcpguard` or `n8n`: Obsidian would use that platform's policies instead |
| `tool_name` | `unknown` | MCP rails |
| `target_service` | `truefoundry-ai-gateway` (the model name on prompts) | |
| `on_not_evaluated` | `allow` | `allow` or `block` |
| `prompt_scope` | `last_user` | `/llm-input`. `last_user` or `all_user` |
| `agent_id`, `agent_name` | none | Identify the calling agent in Obsidian |
| `runtime_extension` | none | `{namespace, version, data}`; `version` is a string such as `"1"` |

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Wrapper returns 500 mentioning "not enrolled" | Your org isn't in Early Access | Ask Obsidian to enroll it |
| Wrapper returns 502, log says the edge rejected the User-Agent | Obsidian's edge blocked the request | Run the wrapper from this repository, which sends its own User-Agent |
| Wrapper returns 502, log says the token was rejected | The gateway token is missing, expired or revoked | Create a current token and update the guardrail's Bearer token |
| Wrapper returns 500 mentioning the runtime extension | The version is out of date or the data doesn't match the schema | Use the current version as a string, and fix `data` |
| Everything is allowed and the trace has no `evaluation_id` | No policy set, or Obsidian didn't evaluate | Register the source (Step 1) and save a `unified` policy |
| Policies on `tool.tool_name` never match | The whole-server config sends `unknown` | Add a per-tool config and policy |
| Tool calls are checked twice | The same MCP server is also behind Obsidian's proxy | Use one route per server |

## Known limitations

- Early Access, US region only.
- The tool name comes from guardrail config, not from the call (see Step 4).
- `PostToolUse` carries the tool result but not the tool's arguments, so policies on `tool.params` don't match it.
- Events in one conversation are only tied together when the caller sends a session id in its `X-TFY-METADATA` header.
- Obsidian has no stage for model output.
