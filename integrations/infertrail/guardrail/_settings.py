"""Per-request Infertrail settings, parsed from the guardrail's Config JSON.

The gateway sends the whole custom-guardrail config object as ``config``
(``{url, headers, config}``); the dashboard Config JSON is the nested
``config.config``. Direct callers such as curl may send the settings at the top
level instead, so both shapes are accepted.

Infertrail hosts are restricted to ``INFERTRAIL_ALLOWED_HOSTS`` because the
wrapper forwards the caller's Infertrail API key to whatever ``infertrail_url``
the config names. Entries are exact hostnames, or ``*.domain`` for any subdomain
of ``domain``.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger("infertrail-guardrails-tfy")

DEFAULT_INFERTRAIL_URL = "https://api.infertrail.com"
SCORE_PATH = "/v1/score"
# Exact hosts, not *.infertrail.com: the dashboard host would also match and never needs the API key.
DEFAULT_ALLOWED_HOSTS = "api.infertrail.com,api.dev.infertrail.com"
WILDCARD_PREFIX = "*."
# Plain DNS labels only, so a suffix match can't be satisfied by an encoded or malformed host.
HOSTNAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")

# Well below the gateway's 5000 ms guardrail timeout, so a slow score never costs the request more
# than this. Not yet measured from a customer region.
DEFAULT_TIMEOUT_MS = 2000
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 30000

# The key the customer's app sets in X-TFY-METADATA for a stable end-user id. Must match the key
# Infertrail's OTEL converter reads, or the scoring and usage halves see different accounts.
DEFAULT_ACCOUNT_ID_METADATA_KEY = "end_user_id"
METADATA_KEY_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")

ACCOUNT_FROM_SUBJECT_ID = "subject_id"
ACCOUNT_FROM_SUBJECT_SLUG = "subject_slug"
ACCOUNT_FROM_CHOICES = (ACCOUNT_FROM_SUBJECT_ID, ACCOUNT_FROM_SUBJECT_SLUG)
DEFAULT_ACCOUNT_ID_FROM = ACCOUNT_FROM_SUBJECT_ID

# What a transient Infertrail failure (timeout, unreachable, 5xx, 429, bad body) means.
ON_ERROR_ALLOW = "allow"
ON_ERROR_ERROR = "error"
ON_ERROR_CHOICES = (ON_ERROR_ALLOW, ON_ERROR_ERROR)
DEFAULT_ON_ERROR = ON_ERROR_ALLOW


class ConfigError(Exception):
    """Guardrail misconfiguration. Surfaces as HTTP 500 so the enforcing strategy decides."""


@dataclass(frozen=True)
class InfertrailSettings:
    base_url: str
    timeout_ms: int
    account_id_metadata_key: Optional[str]
    account_id_from: str
    ip_metadata_key: Optional[str]
    user_agent_metadata_key: Optional[str]
    estimate_prompt_tokens: bool
    on_error: str


def allowed_hosts() -> frozenset:
    raw = os.environ.get("INFERTRAIL_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS)
    return frozenset(h.strip().lower() for h in raw.split(",") if h.strip())


def _entry_matches(host: str, entry: str) -> bool:
    """``*.domain`` matches subdomains on a dot boundary, never ``domain`` itself; other entries match exactly."""
    if entry.startswith(WILDCARD_PREFIX):
        return host.endswith("." + entry[len(WILDCARD_PREFIX):])
    return host == entry


def host_allowed(host: str, entries: frozenset) -> bool:
    return bool(HOSTNAME_PATTERN.fullmatch(host)) and any(_entry_matches(host, entry) for entry in entries)


def resolve_base_url(url: str) -> str:
    """Return ``https://<host>`` if ``url`` is https on an allowlisted host; raise otherwise."""
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or parts.port not in (None, 443) or not host_allowed(host, allowed_hosts()):
        log.error(
            "infertrail_url host %r (scheme %r) is not allowed; allowed https hosts: %s",
            host,
            parts.scheme,
            ",".join(sorted(allowed_hosts())),
        )
        raise ConfigError("infertrail_url is not an allowed Infertrail host (see INFERTRAIL_ALLOWED_HOSTS)")
    return f"https://{host}"


def dashboard_config(raw: Optional[dict]) -> dict:
    if not raw:
        return {}
    inner = raw.get("config")
    return inner if isinstance(inner, dict) else raw


def _as_int(value: object) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _timeout_ms(value: object) -> int:
    if value is None:
        return DEFAULT_TIMEOUT_MS
    timeout = _as_int(value)
    if timeout is None:
        raise ConfigError("infertrail_timeout_ms must be an integer")
    if not MIN_TIMEOUT_MS <= timeout <= MAX_TIMEOUT_MS:
        raise ConfigError(f"infertrail_timeout_ms must be between {MIN_TIMEOUT_MS} and {MAX_TIMEOUT_MS}")
    return timeout


def _metadata_key(cfg: dict, name: str, default: Optional[str]) -> Optional[str]:
    """A metadata key name. Absent uses ``default``; an empty string or null turns the lookup off."""
    if name not in cfg:
        return default
    value = cfg[name]
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not METADATA_KEY_PATTERN.fullmatch(value.strip()):
        raise ConfigError(f"{name} must be 1 to 64 characters: letters, digits, '.', '_' or '-'")
    return value.strip()


def _choice(value: object, name: str, choices: tuple, default: str) -> str:
    if value is None:
        return default
    choice = value.strip().lower() if isinstance(value, str) else None
    if choice not in choices:
        raise ConfigError(f"{name} must be one of {', '.join(choices)}")
    return choice


def _flag(value: object, name: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false")
    return value


def parse_settings(raw: Optional[dict]) -> InfertrailSettings:
    cfg = dashboard_config(raw)
    return InfertrailSettings(
        base_url=resolve_base_url(str(cfg.get("infertrail_url") or DEFAULT_INFERTRAIL_URL)),
        timeout_ms=_timeout_ms(cfg.get("infertrail_timeout_ms")),
        account_id_metadata_key=_metadata_key(cfg, "account_id_metadata_key", DEFAULT_ACCOUNT_ID_METADATA_KEY),
        account_id_from=_choice(cfg.get("account_id_from"), "account_id_from", ACCOUNT_FROM_CHOICES, DEFAULT_ACCOUNT_ID_FROM),
        ip_metadata_key=_metadata_key(cfg, "ip_metadata_key", None),
        user_agent_metadata_key=_metadata_key(cfg, "user_agent_metadata_key", None),
        estimate_prompt_tokens=_flag(cfg.get("estimate_prompt_tokens"), "estimate_prompt_tokens", True),
        on_error=_choice(cfg.get("on_error"), "on_error", ON_ERROR_CHOICES, DEFAULT_ON_ERROR),
    )
