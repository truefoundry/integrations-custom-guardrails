"""Entry point. Serves HTTPS when BRIDGE_TLS_CERT_FILE and BRIDGE_TLS_KEY_FILE are set, else plain HTTP for a
TLS-terminating load balancer in front. Refuses to start on any invalid setting."""

from __future__ import annotations

import logging
import os
import sys

import uvicorn

from bridge.app import create_app
from bridge.settings import ConfigError, load_settings

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("netskope-ai-guardrails-bridge")

try:
    settings = load_settings()
except ConfigError as exc:
    log.error("invalid configuration: %s", exc)
    sys.exit(1)

app = create_app(settings)


def main() -> None:
    cert = os.environ.get("BRIDGE_TLS_CERT_FILE", "").strip()
    key = os.environ.get("BRIDGE_TLS_KEY_FILE", "").strip()
    if bool(cert) != bool(key):
        log.error("invalid configuration: set both BRIDGE_TLS_CERT_FILE and BRIDGE_TLS_KEY_FILE, or neither")
        sys.exit(1)
    port = int(os.environ.get("PORT", "8443" if cert else "8080"))
    log.info(
        "starting: port=%d tls=%s upstream=%s upstream_ca=%s tokens=%d upstream_timeout_ms=%d",
        port,
        "on" if cert else "off (TLS terminated in front)",
        settings.upstream_url,
        settings.ca_source,
        len(settings.token_digests),
        settings.upstream_timeout_ms,
    )
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        ssl_certfile=cert or None,
        ssl_keyfile=key or None,
        server_header=False,
        proxy_headers=True,
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
    )


if __name__ == "__main__":
    main()
