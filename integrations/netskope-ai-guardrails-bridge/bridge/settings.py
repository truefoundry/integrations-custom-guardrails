"""Bridge settings, read from the environment only.

Nothing a caller sends can change where the bridge connects or which
certificate it trusts.
"""

from __future__ import annotations

import hashlib
import os
import ssl
from dataclasses import dataclass
from typing import Callable, Optional
from urllib.parse import urlsplit

EVALUATION_PATH = "/api/v2/aiguardrails/evaluation"
DEFAULT_UPSTREAM_TIMEOUT_MS = 9000
MIN_UPSTREAM_TIMEOUT_MS = 100
MAX_UPSTREAM_TIMEOUT_MS = 60000
DEFAULT_MAX_BODY_BYTES = 10 * 1024 * 1024
MIN_MAX_BODY_BYTES = 1024
MAX_MAX_BODY_BYTES = 100 * 1024 * 1024
MIN_TOKEN_LENGTH = 32


class ConfigError(Exception):
    """The bridge refuses to start with an invalid or missing setting."""


@dataclass(frozen=True)
class Settings:
    upstream_url: str
    ca_source: str
    ca_pem: Optional[str]
    # Empty when the operator opted out of tokens with BRIDGE_ALLOW_UNAUTHENTICATED=true.
    token_digests: tuple[bytes, ...]
    upstream_timeout_ms: int
    max_body_bytes: int

    @property
    def auth_enabled(self) -> bool:
        return bool(self.token_digests)

    def tls_context(self) -> ssl.SSLContext:
        """Trusts only the configured CA when one is set, else the system roots. Hostname checks stay on."""
        context = ssl.create_default_context(cadata=self.ca_pem) if self.ca_pem else ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        return context


def evaluation_url(raw: str) -> str:
    raw = raw.strip()
    if not raw:
        raise ConfigError("NETSKOPE_APPLIANCE_URL is not set")
    parts = urlsplit(raw)
    if parts.scheme != "https" or not parts.hostname:
        raise ConfigError("NETSKOPE_APPLIANCE_URL must be an https URL, e.g. https://guardrails.example.internal")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ConfigError("NETSKOPE_APPLIANCE_URL must not contain credentials, a query or a fragment")
    return f"https://{parts.netloc}{parts.path.rstrip('/')}{EVALUATION_PATH}"


def _read_file(path: str, name: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError as exc:
        raise ConfigError(f"cannot read {name}: {exc.strerror}") from None


def load_ca(pem: str, path: str) -> tuple[str, Optional[str]]:
    if pem.strip():
        source, data = "NETSKOPE_CA_CERT", pem.strip()
    elif path.strip():
        source, data = "NETSKOPE_CA_FILE", _read_file(path.strip(), "NETSKOPE_CA_FILE").strip()
    else:
        return "system", None
    try:
        ssl.create_default_context(cadata=data)
    except (ssl.SSLError, ValueError):
        raise ConfigError(f"{source} does not contain a valid PEM certificate") from None
    return source, data


def _truthy(raw: str) -> bool:
    return raw.strip().lower() in ("1", "true", "yes")


def load_token_digests(inline: str, path: str, allow_unauthenticated: bool = False) -> tuple[bytes, ...]:
    """Tokens are separated by commas or newlines, so two can be active during a rotation.

    Without tokens the bridge accepts any caller, so it only starts that way when the operator says so.
    """
    raw = _read_file(path.strip(), "BRIDGE_TOKENS_FILE") if path.strip() else inline
    digests = []
    for token in raw.replace("\r", "\n").replace(",", "\n").split("\n"):
        token = token.strip()
        if not token:
            continue
        if len(token) < MIN_TOKEN_LENGTH:
            raise ConfigError(f"every bridge token must be at least {MIN_TOKEN_LENGTH} characters")
        digests.append(hashlib.sha256(token.encode()).digest())
    if not digests and not allow_unauthenticated:
        raise ConfigError(
            "set BRIDGE_TOKENS or BRIDGE_TOKENS_FILE, or BRIDGE_ALLOW_UNAUTHENTICATED=true to accept any caller"
        )
    return tuple(digests)


def _bounded_int(raw: str, name: str, default: int, low: int, high: int) -> int:
    if not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer") from None
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}")
    return value


def load_settings(getenv: Callable[[str], Optional[str]] = os.environ.get) -> Settings:
    def env(name: str) -> str:
        return getenv(name) or ""

    ca_source, ca_pem = load_ca(env("NETSKOPE_CA_CERT"), env("NETSKOPE_CA_FILE"))
    return Settings(
        upstream_url=evaluation_url(env("NETSKOPE_APPLIANCE_URL")),
        ca_source=ca_source,
        ca_pem=ca_pem,
        token_digests=load_token_digests(
            env("BRIDGE_TOKENS"), env("BRIDGE_TOKENS_FILE"), _truthy(env("BRIDGE_ALLOW_UNAUTHENTICATED"))
        ),
        upstream_timeout_ms=_bounded_int(
            env("BRIDGE_UPSTREAM_TIMEOUT_MS"),
            "BRIDGE_UPSTREAM_TIMEOUT_MS",
            DEFAULT_UPSTREAM_TIMEOUT_MS,
            MIN_UPSTREAM_TIMEOUT_MS,
            MAX_UPSTREAM_TIMEOUT_MS,
        ),
        max_body_bytes=_bounded_int(
            env("BRIDGE_MAX_BODY_BYTES"),
            "BRIDGE_MAX_BODY_BYTES",
            DEFAULT_MAX_BODY_BYTES,
            MIN_MAX_BODY_BYTES,
            MAX_MAX_BODY_BYTES,
        ),
    )
