# Netskope AI Guardrails bridge

An HTTPS pass-through to a private Netskope AI Guardrails On Demand appliance, for gateways that cannot
call the appliance directly.

This is not a custom guardrail. The TrueFoundry gateway's native **Netskope AI Guardrails** integration
already speaks Netskope's API; the bridge only adds a connection. It forwards
`POST /api/v2/aiguardrails/evaluation` to the appliance unchanged and returns Netskope's status and body
unchanged.

## When to use it

| Gateway | Path to the appliance |
|---|---|
| Self-hosted gateway in the appliance's VPC (or a peered one), default SSRF settings | **Direct.** Base URL = the appliance's private hostname. No bridge. |
| Self-hosted gateway with `ENFORCE_SSRF=true` | **Bridge on a public address.** |
| TrueFoundry SaaS gateway | **Bridge on a public address, with a token.** |

### Why a public address

With `ENFORCE_SSRF=true` the gateway refuses any destination that resolves to a private or reserved
address, whatever the protocol. HTTPS alone does not change that: a bridge on a private IP is blocked just
like the appliance. Expose the bridge on a hostname that resolves to a public IP (an internet-facing load
balancer, an ingress, or a public IP on the host). A gateway in the same VPC then reaches it through its
NAT gateway.

The appliance itself has no authentication and no hardened public interface. The bridge is that
interface: one route, TLS, optional tokens, and TLS to the appliance with a pinned CA.

```
gateway ──HTTPS──► bridge (public address) ──HTTPS, pinned CA──► appliance (private)
```

### Authentication: optional, but decide deliberately

- **Tokens on** (`BRIDGE_TOKENS`): the gateway sends `Authorization: Bearer <token>`. Required for
  TrueFoundry SaaS gateways, whose egress addresses are shared across tenants.
- **Tokens off** (`BRIDGE_ALLOW_UNAUTHENTICATED=true`): any caller that can reach the bridge can use the
  appliance. Only do this when the public endpoint is firewalled to your own gateway's egress addresses
  (its NAT IPs), for example with a security group or an ingress allowlist. The bridge logs a warning at
  startup.

## Behavior

- Accepts only `POST /api/v2/aiguardrails/evaluation` (`405` for other methods, `404` for other paths).
  `GET /healthz` is open for probes. No API docs are served.
- With tokens, requires `Authorization: Bearer <token>` matching one of `BRIDGE_TOKENS`, compared in
  constant time. Several tokens can be active, so rotation needs no downtime. Tokens are at least 32
  characters.
- Forwards the body byte for byte and only these headers: `Content-Type`, `Accept`,
  `X-Netskope-Request-Id`, `X-Netskope-Transaction-Id`. No `Authorization` header reaches the appliance.
- Verifies the appliance certificate against `NETSKOPE_CA_CERT` / `NETSKOPE_CA_FILE` (only that CA is
  trusted) or the system roots. Hostname checks are always on. Redirects are never followed.
- Statuses it writes itself: `401` bad token, `405`, `413` body over `BRIDGE_MAX_BODY_BYTES`,
  `502` appliance unreachable, untrusted or redirecting, `504` appliance timeout. Everything else,
  including Netskope's own `400`, `501` and `503`, passes through unchanged.
- Logs one line per evaluation (status, appliance status, duration, `X-Netskope-Request-Id`). Never the
  body, never a token.
- Refuses to start on any invalid setting.

## HTTPS

The bridge serves HTTPS on `8443` by default, from `BRIDGE_TLS_CERT_FILE` and `BRIDGE_TLS_KEY_FILE`.

- **Publicly trusted certificate** (your own, or ACM/Let's Encrypt on a load balancer in front): the
  guardrail's CA certificate field stays empty.
- **Self-signed**: generate one pair for the bridge's public hostname, once, on your machine, and mount
  the same files into every replica. Put the certificate in the guardrail's CA certificate field.

  ```bash
  pip install -r requirements-tools.txt
  python main.py generate-cert --hostname netskope-bridge.example.com --out-dir tls
  ```

  Or with `openssl` alone:

  ```bash
  mkdir -p tls && openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -days 825 \
    -subj "/CN=netskope-bridge.example.com" \
    -addext "subjectAltName=DNS:netskope-bridge.example.com" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,digitalSignature,keyCertSign" -addext "extendedKeyUsage=serverAuth" \
    -keyout tls/tls.key -out tls/tls.crt && chmod 600 tls/tls.key
  ```

Plain HTTP on `8080` only with `BRIDGE_PLAIN_HTTP=true`, when a load balancer terminates TLS in front.

## Configuration

See `.env.example`. Required: `NETSKOPE_APPLIANCE_URL`; a certificate pair or `BRIDGE_PLAIN_HTTP=true`;
and `BRIDGE_TOKENS` or `BRIDGE_ALLOW_UNAUTHENTICATED=true`. Set `NETSKOPE_CA_CERT` to the appliance's CA;
for Netskope's standalone AWS template that is the SSM parameter `/<stack>/guardrails-cert`.

## Run

```bash
docker build -t netskope-ai-guardrails-bridge .
docker run --rm -p 8443:8443 -v "$PWD/tls:/tls:ro" \
  -e BRIDGE_TLS_CERT_FILE=/tls/tls.crt -e BRIDGE_TLS_KEY_FILE=/tls/tls.key \
  --env-file .env netskope-ai-guardrails-bridge
```

Kubernetes: `deploy/kubernetes.yaml` (Deployment, Service, Ingress limited to the one path, TLS at the
ingress). Any other container runtime works the same way: ECS/Fargate behind an internet-facing ALB or NLB,
or a VM with a public IP next to an ESXi/KVM appliance.

## Connect the gateway

In the Netskope AI Guardrails guardrail config:

- **Base URL**: the bridge's public URL, e.g. `https://netskope-bridge.example.com`. It must resolve to a
  public address and must not end in `.internal`, `.local` or another reserved suffix.
- **Bridge token**: one of `BRIDGE_TOKENS`, stored as a TrueFoundry secret. Empty when tokens are off.
- **CA certificate**: empty for a publicly trusted certificate, or the output of `generate-cert`.
- **Profile IDs**: as for a direct connection.

## Tests

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q tests
```

The TLS tests run a real HTTPS server (they need `openssl` for the appliance stand-in).

**Status:** unit and TLS tests pass. Tested against a live appliance (Netskope VPE 3.0.65 in AWS, Netskope's
standalone template) through a bridge on a public IP, tokens off and firewalled to the caller: verdicts match
direct calls, and the gateway's native plugin (`ENFORCE_SSRF=true`) passes a clean prompt and blocks a
Weapons prompt through the bridge while a direct call to the appliance's private address is blocked by the
SSRF guard. Not yet tested through a full gateway deployment with a guardrail config on a control plane.
The gateway's bridge token field is not released yet, so token-authenticated use needs that release.
