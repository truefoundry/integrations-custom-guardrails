# Working dir context — tfy-custom-guardrails

Monorepo for TrueFoundry AI Gateway custom-guardrail integrations. Each `integrations/<vendor>/` is an independently-deployable FastAPI service that conforms to the gateway's [`docs/gateway-contract.md`](docs/gateway-contract.md). Three reference integrations are described below: `integrations/nemo/` (LLM-judged), `integrations/guardrails-ai/` (local heuristic validators), and `integrations/lasso-security/` (Lasso Security SaaS classify + classifix), plus `integrations/bigeye/` and `integrations/infertrail/`.

This file is the **starting point** for any Claude Code session opened in this directory. Inline facts below cover the common questions; cross-refs link to deep material.

## Layout

```
tfy-custom-guardrails/
├── README.md                                    Repo overview, quick start
├── CLAUDE.md                                    (this file)
├── docs/                                        Cross-integration docs
│   ├── gateway-contract.md                      THE TFY custom-guardrail HTTP contract
│   ├── integrations-overview.md                 Concept doc: what custom guardrails are, how they fit
│   ├── guardrail-test-phrases.md                Vendor-agnostic demo / test prompt catalog
│   └── add-a-new-integration.md                 Contributor onboarding flow
├── .claude/skills/truefoundry-custom-guardrail/ The reusable skill (SKILL.md + 4 references)
└── integrations/
    ├── _template/                               Skeleton for new integrations
    ├── nemo/                                    NVIDIA NeMo Guardrails (example: LLM-judged)
    ├── guardrails-ai/                           Guardrails AI Hub validators (example: heuristic)
    ├── bigeye/                                  Bigeye Access Decision API (example: SaaS validate, MCP tool pre-invoke)
    ├── infertrail/                              Infertrail account scoring (example: SaaS validate, metadata only, LLM input)
    └── lasso-security/                          Lasso Security API v3 (example: SaaS validate + mutate)
```

## The custom-guardrail HTTP contract (MEMORIZE)

**Single source of truth**: [`docs/gateway-contract.md`](docs/gateway-contract.md). Summary inline:

| Wrapper response | Gateway interpretation |
|---|---|
| `HTTP 200` + `{"verdict": true}` | Allow — rail did not fire |
| `HTTP 200` + `{"verdict": false, "message": "<reason>"}` | **Block** — gateway propagates as `guardrail_checks_failed` |
| `HTTP 200` + `{"verdict": true, "transformed": true, "result": {<body>}}` | Mutate (only if dashboard `Operation: Mutate`) |
| Any non-2xx (5xx) | Real error. Routed through dashboard's `Fail on error` policy. |

**HTTP status carries only "completed vs errored." Verdict lives in the JSON body.** Never return 4xx for a policy decision.

**`Fail on error: false`** is the correct default on the current gateway (rail-block and outage are distinguishable). Set to `true` only for safety-critical rails where transient outages should fail-closed.

**Pre-`a1c551be` history** (May 2026): older gateways treated any non-2xx as failure (no distinction between deliberate block and transient error). Wrappers using `HTTP 400` blocks must be migrated to `2xx + verdict: false` against current gateways. See `gateway-contract.md` "Pre-`a1c551be` history".

**Selector format in `X-TFY-GUARDRAILS` header**: `<group-name>/<config-name>`. Example:

```python
extra_headers={"X-TFY-GUARDRAILS": json.dumps({
    "llm_input_guardrails":  ["<group>/<input-config>"],
    "llm_output_guardrails": ["<group>/<output-config>"],
})}
```

## Canonical wrapper architecture

For a new custom guardrail, copy `integrations/_template/` and edit. The shape:

```
<vendor>/
├── main.py                       FastAPI app, routes via app.add_api_route(), bearer auth, /debug
├── entities.py                   Pydantic models (PER INTEGRATION — not shared)
├── guardrail/
│   ├── _<vendor>_runner.py       Optional: shared module-import singleton for heavy init
│   ├── _helpers.py               Optional: last_user_text, first_assistant_text
│   ├── <rail>_input.py           One file per input rail
│   └── <rail>_output.py          One file per output rail
├── config/                       Optional: vendor config files (DSL files, prompts, etc.)
├── setup.py                      Optional: build-time vendor installs (private package registries, etc.)
├── tests/test_smoke.py           pytest with FastAPI TestClient, module-scoped fixture
├── deploy.py                     TFY Python SDK manifest
├── Dockerfile, requirements*.txt, .env.example, README.md, docs/
```

**Files live at the integration root, NOT under `app/`.** Old `app/main.py` pattern is deprecated.

## TFY SDK deploy gotchas (the six footguns)

Documented in [`.claude/skills/truefoundry-custom-guardrail/references/deployment-playbook.md`](.claude/skills/truefoundry-custom-guardrail/references/deployment-playbook.md). Quick recap:

1. **`load_dotenv(override=True)`** — without it, stale shell vars silently win over `.env`.
2. **Pop `TFY_API_KEY`, `WRAPPER_API_KEY`, and any vendor token env vars from `os.environ`** before SDK init. TFY SDK reserves `TFY_API_KEY` for its own auth.
3. **`Service.image` needs `Build(build_spec=DockerFileBuild(...))`**, not bare `DockerFileBuild`.
4. **`Port(host=...)`** validates against cluster-configured hosts. Shared base domains need a `path`; path regex requires leading AND trailing `/`.
5. **Image build cache can serve stale layers.** After every redeploy: `curl /debug/loaded-config` to verify.
6. **Three-way bearer auth sync**: TFY secret → pod env → dashboard Custom Bearer Auth field. All three must match exactly.

## Reference integrations — vendor-specific quick facts

The `**Deploy**:` line in each quick-fact block is the TFY-hosted example via the included `deploy.py`. The wrapper itself is a plain Docker container — host it wherever you want (ECS, Cloud Run, Kubernetes, on-prem) and register the resulting public URL as a Custom Guardrail in the TFY Gateway dashboard.

### NeMo Guardrails (`integrations/nemo/`)

LLM-judged input + output rails. Catches **jailbreaks, role-play attacks, system-prompt extraction, policy evasion** via NeMo's `self_check_input` / `self_check_output` flows. Judge LLM call routed back through the TFY gateway for unified audit trail.

- **Endpoints**: `/health`, `/debug/loaded-config`, `POST /self-check-input`, `POST /self-check-output`
- **Tests**: 9/9 pytest (live judge LLM tests skip without `TFY_API_KEY` + `TFY_BASE_URL`)
- **Deploy**: `cd integrations/nemo && .venv/bin/python deploy.py --wait`
- **Repo docs**: `integrations/nemo/{README.md, docs/DESIGN.md, docs/blog-*.md, docs/public-docs-*.md}`

Vendor gotchas:
- **NeMo (v0.21.0)**: env vars don't expand in YAML. `model: ${JUDGE_MODEL}` is literal — wrapper's `guardrail/_nemo_runner.py:_materialize_config` copies config to tempdir and runs `os.path.expandvars()`.
- **`is_content_safe` parser is inverted**: yes=block, no=allow. Phrase prompts "Should this be blocked? yes/no" not "Is this safe? yes/no".
- **Output rails want a user message in history.** Wrapper forwards the last user message; empty string if none.
- **Module-import singleton**: `_nemo_runner.py` instantiates `RailsRunner()` at import time. NeMo init (~1-2s) once, all per-rail handlers share.
- **Latency**: ~1.2-1.5s per direction (one judge LLM call).

### Guardrails AI (`integrations/guardrails-ai/`)

7 per-rail endpoints wrapping 4 Guardrails Hub validators. Catches **structured PII (email/SSN/phone/credit-card), code-style secrets (API keys/JWTs), toxic language, profanity**. No LLM judge — all local heuristics/small classifiers, sub-100ms steady-state per rail.

- **Endpoints**: `/health`, `/debug/loaded-config`, plus 7 rails:
  `POST /{detect-pii,secrets-present,toxic-language}-{input,output}` + `POST /profanity-free-output`
- **Tests**: 13/13 pytest (skip if hub validators not installed locally)
- **Deploy**: `cd integrations/guardrails-ai && .venv/bin/python deploy.py --wait`
- **Repo docs**: `integrations/guardrails-ai/{README.md, docs/DESIGN.md, docs/blog-*.md, docs/public-docs-*.md}`

Vendor gotchas:
- **Guardrails AI (v0.9.3, pinned from GitHub)**: PyPI package quarantined. Pin to GitHub tag in `requirements.txt`: `guardrails-ai @ git+https://github.com/guardrails-ai/guardrails.git@v0.9.3`.
- **`Guard.use()` takes validator INSTANCES, not class+kwargs.** Right: `Guard().use(DetectPII(on_fail="exception"))`. Wrong: `Guard().use(DetectPII, on_fail="exception")`.
- **Chained `.use().use().use()` REPLACES** (only last validator runs). Spread `.use(a, b, c)` is flaky in v0.9.3. **One Guard per validator** — chain in Python code, not at the Guard level.
- **`DetectPII` default `pii_entities='pii'` is too aggressive.** Flags benign prompts. Use a tight allowlist — see `integrations/guardrails-ai/guardrail/_pii_entities.py`.
- **Hub validators install at Docker build time** via `setup.py` (build arg for the Hub token). Token not present at runtime.
- **Context-sensitive accuracy gaps**: Presidio's SSN needs context-word boosting; detect-secrets is tuned for code, not prose. See `integrations/guardrails-ai/docs/DESIGN.md` "Known accuracy gaps".

### Lasso Security (`integrations/lasso-security/`)

Four per-rail endpoints wrapping Lasso API v3 `classify` (validate) and `classifix` (mutate). Forwards gateway traffic to Lasso's hosted deputies for policy enforcement and PII masking. SaaS round-trip per request; default timeout 10s.

- **Endpoints**: `/health`, `/debug/runtime-config`, plus 4 rails:
  `POST /lasso-classify`, `POST /lasso-classify-output`, `POST /lasso-classifix`, `POST /lasso-classifix-output`
- **Operations**: classify rails → dashboard `Operation: Validate`; classifix rails → `Operation: Mutate`
- **Deploy**: `cd integrations/lasso-security && .venv/bin/python deploy.py --wait`
- **Repo docs**: `integrations/lasso-security/{README.md, docs/DESIGN.md, docs/public-docs-lasso-security.md}`

Vendor gotchas:
- **Lasso API key** via deploy secret `LASSO_API_KEY` or per-request `config.credentials.apiKey` in the dashboard Config JSON.
- **Session continuity**: wrapper forwards `sessionId` from `config.sessionId` or `context.metadata` (`session_id`, `sessionId`, `lasso-conversation-id`); otherwise generates a UUID per call.
- **Validate verdict**: only `action: BLOCK` findings block; `WARN`-only violations pass through.
- **Mutate path**: classifix applies Lasso-returned masked messages or span masks from findings; BLOCK findings without mask metadata still deny even on mutate rails.
- **Debug endpoint** is `/debug/runtime-config` (not `/debug/loaded-config`).

### Bigeye (`integrations/bigeye/`)

One MCP tool pre-invoke rail that asks Bigeye's Access Decision API whether a tool call may touch the warehouse data it names (SQL, tables and columns in the tool arguments). Validate only; blocks on Bigeye `DENY` or `REQUIRE_CONFIRMATION` by default. One SaaS round-trip per call; default timeout 3.5s.

- **Endpoints**: `/health`, `/debug/loaded-config`, `POST /mcp-pre-invoke`
- **Hook**: `mcp_tool_pre_invoke_guardrails`, scoped by a policy `mcpServers` condition (`<server>` or `<server>:<tool>`)
- **Tests**: 217/217 pytest with Bigeye mocked; `devtools/smoke_test.py` and `devtools/local_wrapper_check.py` run against live Bigeye without a TFY tenant
- **Deploy**: `cd integrations/bigeye && .venv/bin/python deploy.py --wait`
- **Repo docs**: `integrations/bigeye/README.md`; gateway YAML in `integrations/bigeye/devtools/gateway-examples/`

Vendor gotchas:
- **Auth**: the guardrail's Bearer token is the Bigeye API key, forwarded as `Authorization: apikey <key>`. A personal API key sent as Bearer gets a Bigeye 500 mentioning base64, not a 401.
- **proto3 JSON omits default enums**: a missing `accessDecision` is UNSPECIFIED; a missing `overallDecision` is the most severe asset decision.
- **Argument names are config** (`sql_keys`, `table_keys`, `column_keys`), top level only. Calls with nothing to check are allowed unless `on_nothing_to_check: block`, which belongs only on `<server>:<tool>` policies.
- **Host allowlist**: `BIGEYE_ALLOWED_HOSTS` (default `*.bigeye.com`), because the wrapper forwards the caller's key to `bigeye_url`.
- **Never 429 or 503**: the gateway retries those, so Bigeye errors become 502 or 504.
- **Policy mode** (`evaluate_policy: true`): Bigeye decides from policies only.

### Infertrail (`integrations/infertrail/`)

One LLM input rail that asks Infertrail's Scoring API (`POST /v1/score`) whether the calling account is abusing the gateway (stolen keys, trial abuse, spend spikes, resale). Validate only. Scores account behaviour from metadata, so **no prompt text ever leaves the wrapper**. Usage reaches Infertrail through an Infertrail-owned OTEL converter, not through this wrapper (there is no output rail). One SaaS round-trip per request; default timeout 2s.

- **Endpoints**: `/health`, `/debug/loaded-config`, `POST /score-input`
- **Hook**: `llm_input_guardrails`
- **Tests**: 237 pytest with Infertrail mocked and outbound network blocked. **Not yet run against live Infertrail or a gateway** (no dev API key yet).
- **Deploy**: `cd integrations/infertrail && .venv/bin/python deploy.py --wait`
- **Repo docs**: `integrations/infertrail/{README.md, docs/DESIGN.md, docs/public-docs-infertrail.md}`; gateway YAML in `integrations/infertrail/devtools/gateway-examples/`

Vendor gotchas:
- **Auth**: the guardrail's Bearer token is the Infertrail API key, forwarded as `Authorization: Bearer <key>`. Host allowlist `INFERTRAIL_ALLOWED_HOSTS` (default `api.infertrail.com,api.dev.infertrail.com`).
- **Only `blocked: true` blocks.** `score`, `tier` and `reasons` are advisory and go on the trace; the wrapper applies no threshold.
- **The request body is an allowlist**: `account_id` plus optional `request.{ip, user_agent, model_requested, estimated_prompt_tokens}`. Infertrail 400s on specific content fields, so never forward the gateway payload. IP and user agent are opt-in (metadata keys): the gateway doesn't know them, and an IP address is personal data.
- **Account id has to match Infertrail's OTEL converter.** Metadata key `end_user_id` first, else gateway `subjectId`. OTLP `tfy.request.created_by_subject` is a JSON **string**. `X-TFY-METADATA` is caller-controlled, so set it from the backend.
- **Pass and log on errors**: timeout, unreachable, 5xx, 429 and an unusable body allow with `scored: false` (`on_error: allow`). A rejected key or body (401, 403, 400) always returns 502 so it is visible.
- **Never 429 or 503**: the gateway retries those, so Infertrail errors become 502 or 504.
- **Parallel execution must be off to enforce.** `enable_parallel_execution` is on by default; run `audit` first, then `enforce_but_ignore_on_error` with it off.

## Reusable skill

`.claude/skills/truefoundry-custom-guardrail/` is the **full playbook** for adding a new custom-guardrail integration end-to-end:

- `SKILL.md` — 7-phase workflow (validate vendor → build wrapper → tests → deploy → register in gateway → verify → document)
- `references/wrapper-architecture.md` — canonical file layout + code templates
- `references/gateway-contract.md` — verbatim HTTP contract with `guard.ts` code excerpts
- `references/deployment-playbook.md` — full `deploy.py` template + the six footguns
- `references/gotchas.md` — distilled lessons across contract/deployment/vendor/debugging

Packaged zip at `.claude/skills/truefoundry-custom-guardrail.skill` for claude.ai/customize/skills upload.

## Open / unresolved

Don't accidentally redo these:

- **Mutation mode** (PII redaction-in-place) is implemented in `integrations/lasso-security/` via Lasso `classifix` rails (`Operation: Mutate`). NeMo and Guardrails AI remain validate-only.
- **Per-tenant config via `req.config.config_id`** is a v2 candidate — not built.
- **Tenant gateway version dependency**: the 2xx+verdict contract requires `tfy-llm-gateway` commit `a1c551be` or later. Smoke-test on a new tenant before relying on the new shape; older gateways need `Fail on error: true` and the wrapper must use the legacy 4xx-block path.
