# Infertrail

> **Draft.** Publish after the first live run against a dev Infertrail account and a gateway.

[Infertrail](https://infertrail.com) scores the account behind each LLM request for abuse: stolen keys, free-trial abuse, spend spikes and inference resale. This integration lets the TrueFoundry AI Gateway ask Infertrail for a decision before a request runs, as a custom guardrail on **LLM input**, and block when Infertrail says to.

Infertrail scores account behaviour, not prompt text, so the guardrail sends metadata only. It never sends a prompt, a message or a response. Each check is one synchronous call from a small service you host, so prompts stay in your environment.

This guardrail covers scoring. Usage (tokens, cost, latency, streamed and failed requests) reaches Infertrail through the OTEL export from your gateway, which Infertrail sets up with you, so there is no output guardrail.

## Prerequisites

- An Infertrail account and an API key. Use a key for the dev environment while you pilot.
- A place to host a container with an HTTPS URL the gateway can reach. The examples use a TrueFoundry Service.
- A TrueFoundry AI Gateway where you can create a guardrails group and a guardrail policy.
- An app that sets a stable end-user id on each request (recommended, see Step 4).

## Step 1: Deploy the wrapper

The wrapper is a Docker container listening on port 8000. Deploy it anywhere that serves HTTPS, ideally inside your own environment. To deploy it as a TrueFoundry Service, from the `integrations/infertrail` directory of the integrations repository:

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

The wrapper only calls the hosts in `INFERTRAIL_ALLOWED_HOSTS` (default `api.infertrail.com,api.dev.infertrail.com`), because it forwards your API key.

## Step 2: Create the guardrail group

In the gateway, create a guardrails group with one **Custom** guardrail:

| Field | Value |
|---|---|
| URL | `https://<wrapper-host>/<path>/score-input` |
| Auth | Custom Bearer Auth, with your Infertrail API key as the token |
| Operation | Validate |
| Target | Request |
| Enforcing strategy | `audit` while you pilot, then `enforce_but_ignore_on_error` |
| Config | See below |

Config, for the dev environment:

```json
{
  "infertrail_url": "https://api.dev.infertrail.com"
}
```

Leave `infertrail_url` out for production. The other settings are in the table at the end.

## Step 3: Add a policy

Create a guardrail policy that applies the group to your models:

```yaml
type: gateway-guardrails-config
name: infertrail-account-scoring
when:
  target:
    operator: or
    conditions:
      model:
        condition: in
        values: [openai-main/gpt-4o]
llm_input_guardrails: [infertrail/score-input]
llm_output_guardrails: []
mcp_tool_pre_invoke_guardrails: []
mcp_tool_post_invoke_guardrails: []
```

Apply it with `tfy apply -f policy.yaml`. In `audit`, a block is recorded on the trace and the request still runs, which is how you check what Infertrail would have done.

## Step 4: Send an account id

Infertrail needs to know whose behaviour it is scoring. The guardrail picks the account in this order:

1. The `end_user_id` key of the `X-TFY-METADATA` header, if your app sets it.
2. The gateway's own identity for the caller (`subject_id` by default, or `subject_slug`).

```python
client.chat.completions.create(
    model="openai-main/gpt-4o",
    messages=[{"role": "user", "content": "Hello"}],
    extra_headers={"X-TFY-METADATA": '{"end_user_id": "cust_123"}'},
)
```

Set it from your backend. A caller who can write `X-TFY-METADATA` can choose their own account id. If many people share one gateway key, that key is a single account, and a block on it blocks all of them.

Your usage export has to use the same id, so scores and usage land on the same account. Agree the metadata key and the subject field with Infertrail.

## Step 5: Test it

Check the first calls on the gateway trace. Each request carries an `infertrail` summary with `scored`, `blocked`, `tier`, `score` and `reasons`. A request that carries `scored: false` was not scored, and its `reason` says why (`no_account_id`, `timeout`, `unreachable` and so on).

To check blocking, block an account in Infertrail (a manual block or a spend cap), send a request with that account id, and expect a block under `enforce_but_ignore_on_error`.

## Go from audit to enforce

1. Change the group's enforcing strategy to `enforce_but_ignore_on_error`.
2. Turn off **Run Guardrails in Parallel with Model Request** in your guardrail settings. By default input guardrails run alongside the model call, so a block can arrive after the model has started. With it off, the decision comes first, at the cost of Infertrail's latency on every request.

## How decisions work

- Only `blocked: true` from Infertrail blocks a request. Infertrail sets it from your hard controls (a manual block or a spend cap), plus automatic blocking by score if you enable it in Infertrail. `score`, `tier` and `reasons` are advisory: they are recorded, and don't decide.
- If Infertrail times out, can't be reached, or answers with an error, the request is allowed and logged (`on_error: allow`). Set `on_error` to `error` to let the enforcing strategy decide instead.
- A rejected API key or a rejected request is never passed silently. It returns a 502, so the trace shows an ignored error under `enforce_but_ignore_on_error`, and you can fix the key.

## What is sent to Infertrail

| Field | Notes |
|---|---|
| `account_id` | Chosen as in Step 4 |
| `request.model_requested` | From the request's `model` |
| `request.estimated_prompt_tokens` | Message length divided by 4. Characters are counted; no text is sent |
| `request.ip` | Only if you set `ip_metadata_key` and your app passes the client IP |
| `request.user_agent` | Only if you set `user_agent_metadata_key`. The gateway limits metadata values to 128 characters |

Nothing else is sent. An IP address is personal data, so turn IP on only if you need it.

## Configuration

Config JSON on the guardrail:

| Key | Default | Description |
|---|---|---|
| `infertrail_url` | `https://api.infertrail.com` | Infertrail host. Must be allowed by `INFERTRAIL_ALLOWED_HOSTS` |
| `infertrail_timeout_ms` | `2000` | Timeout for the scoring call, 100 to 30000. Keep it under the gateway's guardrail timeout |
| `account_id_metadata_key` | `end_user_id` | Metadata key holding your end-user id. `""` turns the lookup off |
| `account_id_from` | `subject_id` | Fallback gateway identity: `subject_id` or `subject_slug` |
| `ip_metadata_key` | none | Metadata key holding the client IP |
| `user_agent_metadata_key` | none | Metadata key holding the client user agent |
| `estimate_prompt_tokens` | `true` | Send the length-based token estimate |
| `on_error` | `allow` | `allow` or `error`, see How decisions work |

## Limits

- Scoring runs on LLM input only. There is no output or tool-call check.
- A request with no usable account id is allowed and not scored.
- Infertrail's scoring is metadata only, so it can't judge what a prompt says. Pair it with a content guardrail if you need that.
