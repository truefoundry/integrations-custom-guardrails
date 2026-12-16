# Netskope AI Guardrails bridge

An authenticated pass-through to a private Netskope AI Guardrails On Demand appliance, for gateways that
cannot reach the appliance directly.

This is not a custom guardrail. The TrueFoundry gateway's native **Netskope AI Guardrails** integration
already speaks Netskope's API; the bridge only adds a connection. It forwards
`POST /api/v2/aiguardrails/evaluation` to the appliance unchanged and returns Netskope's status and body
unchanged.

## When to use it

| Gateway | Path to the appliance |
|---|---|
| Self-hosted gateway in the appliance's VPC (or a peered one), default SSRF settings | **Direct.** Base URL = the appliance's private hostname. No bridge. |
| Self-hosted gateway with `ENFORCE_SSRF=true` | **Bridge.** The guard blocks private addresses; the bridge has a public one. |
| TrueFoundry SaaS gateway | **Bridge.** It cannot route into your network. |

The appliance itself has no authentication (access is network-level only) and no hardened public
interface. The bridge is that interface: one route, a bearer token, TLS to the appliance with a pinned CA.

```
gateway ──HTTPS + bridge token──► your public LB / ingress ──► bridge ──HTTPS (pinned CA)──► appliance
```

## Behavior

- Accepts only `POST /api/v2/aiguardrails/evaluation` (`405` for other methods, `404` for other paths).
  `GET /healthz` is open for probes. No API docs are served.
- Requires `Authorization: Bearer <token>` matching one of `BRIDGE_TOKENS`, compared in constant time.
  Several tokens can be active, so rotation needs no downtime. Tokens are at least 32 characters.
- Forwards the body byte for byte and only these headers: `Content-Type`, `Accept`,
  `X-Netskope-Request-Id`, `X-Netskope-Transaction-Id`. The bridge token never reaches the appliance.
- Verifies the appliance certificate against `NETSKOPE_CA_CERT` / `NETSKOPE_CA_FILE` (only that CA is
  trusted) or the system roots. Hostname checks are always on. Redirects are never followed.
- Statuses it writes itself: `401` bad token, `405`, `413` body over `BRIDGE_MAX_BODY_BYTES`,
  `502` appliance unreachable, untrusted or redirecting, `504` appliance timeout. Everything else,
  including Netskope's own `400`, `501` and `503`, passes through unchanged.
- Logs one line per evaluation (status, appliance status, duration, `X-Netskope-Request-Id`). Never the
  body, never a token.
- Refuses to start on any invalid setting.

## Configuration

See `.env.example`. Required: `NETSKOPE_APPLIANCE_URL` and `BRIDGE_TOKENS` (or `BRIDGE_TOKENS_FILE`).
Set `NETSKOPE_CA_CERT` to the appliance's CA; for Netskope's standalone AWS template that is the SSM
parameter `/<stack>/guardrails-cert`.

The bridge serves plain HTTP on `8080` for a TLS-terminating load balancer in front, or HTTPS on `8443`
when `BRIDGE_TLS_CERT_FILE` and `BRIDGE_TLS_KEY_FILE` are set. Expose it only through HTTPS with a
publicly trusted certificate.

## Run

```bash
docker build -t netskope-ai-guardrails-bridge .
docker run --rm -p 8080:8080 --env-file .env netskope-ai-guardrails-bridge
```

Kubernetes: `deploy/kubernetes.yaml` (Deployment, Service, Ingress limited to the one path). Any other
container runtime works the same way: ECS/Fargate behind an ALB, Cloud Run with a VPC connector, or a VM
next to an ESXi/KVM appliance.

## Connect the gateway

In the Netskope AI Guardrails guardrail config:

- **Base URL**: the bridge's public URL, e.g. `https://netskope-bridge.example.com`.
- **Bridge token**: one of `BRIDGE_TOKENS`, stored as a TrueFoundry secret.
- **CA certificate**: empty (the bridge has a publicly trusted certificate).
- **Profile IDs**: as for a direct connection.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q tests
```

The TLS tests run a real HTTPS server with a self-signed certificate (needs `openssl`).

**Status:** unit and TLS tests pass. Not yet tested end to end against a live appliance or through a gateway.
