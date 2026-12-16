"""Entry point.

    python main.py                        serve
    python main.py generate-cert --hostname bridge.example.com [--ip 203.0.113.10] [--out-dir tls]

Serves HTTPS on 8443 from BRIDGE_TLS_CERT_FILE / BRIDGE_TLS_KEY_FILE. Plain HTTP on 8080 only with
BRIDGE_PLAIN_HTTP=true, for a load balancer that terminates TLS in front. Refuses to start on any
invalid setting.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

log = logging.getLogger("netskope-ai-guardrails-bridge")


def _truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def generate_cert(argv: list[str]) -> int:
    try:
        from bridge.certs import generate_self_signed, write_pair
    except ImportError:
        print("error: generate-cert needs `pip install -r requirements-tools.txt` (not in the image)", file=sys.stderr)
        return 1

    parser = argparse.ArgumentParser(prog="main.py generate-cert")
    parser.add_argument("--hostname", action="append", default=[], help="public DNS name of the bridge (repeatable)")
    parser.add_argument("--ip", action="append", default=[], help="public IP of the bridge (repeatable)")
    parser.add_argument("--out-dir", default="tls")
    parser.add_argument("--days", type=int, default=825)
    args = parser.parse_args(argv)
    try:
        cert_pem, key_pem = generate_self_signed(args.hostname, args.ip, args.days)
        cert_path, key_path = write_pair(args.out_dir, cert_pem, key_pem)
    except (ValueError, FileExistsError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"wrote {cert_path} and {key_path} (keep the key secret)", file=sys.stderr)
    print("Paste this certificate into the guardrail's CA certificate field:", file=sys.stderr)
    sys.stdout.write(cert_pem.decode())
    return 0


def serve() -> int:
    import uvicorn

    from bridge.app import create_app
    from bridge.settings import ConfigError, load_settings

    try:
        settings = load_settings()
    except ConfigError as exc:
        log.error("invalid configuration: %s", exc)
        return 1

    cert = os.environ.get("BRIDGE_TLS_CERT_FILE", "").strip()
    key = os.environ.get("BRIDGE_TLS_KEY_FILE", "").strip()
    plain = _truthy("BRIDGE_PLAIN_HTTP")
    if bool(cert) != bool(key):
        log.error("invalid configuration: set both BRIDGE_TLS_CERT_FILE and BRIDGE_TLS_KEY_FILE, or neither")
        return 1
    if not cert and not plain:
        log.error(
            "invalid configuration: set BRIDGE_TLS_CERT_FILE and BRIDGE_TLS_KEY_FILE (see `python main.py "
            "generate-cert`), or BRIDGE_PLAIN_HTTP=true when a load balancer terminates TLS in front"
        )
        return 1
    if cert and plain:
        log.error("invalid configuration: BRIDGE_PLAIN_HTTP=true and a TLS certificate are both set")
        return 1

    if not settings.auth_enabled:
        log.warning(
            "bridge tokens are off: any caller that can reach this endpoint can use the appliance. "
            "Restrict the endpoint to your gateway's egress addresses."
        )
    if plain:
        log.warning("serving plain HTTP: only run this behind a load balancer that terminates TLS")

    port = int(os.environ.get("PORT", "8080" if plain else "8443"))
    log.info(
        "starting: port=%d tls=%s auth=%s upstream=%s upstream_ca=%s upstream_timeout_ms=%d",
        port,
        "off (terminated in front)" if plain else "on",
        f"{len(settings.token_digests)} token(s)" if settings.auth_enabled else "off",
        settings.upstream_url,
        settings.ca_source,
        settings.upstream_timeout_ms,
    )
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=port,
        ssl_certfile=cert or None,
        ssl_keyfile=key or None,
        server_header=False,
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )
    return 0


def main(argv: list[str]) -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "info").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if argv and argv[0] == "generate-cert":
        return generate_cert(argv[1:])
    return serve()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
