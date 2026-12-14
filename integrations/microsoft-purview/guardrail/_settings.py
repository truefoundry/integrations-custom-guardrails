"""Runtime settings: Microsoft endpoints from the environment, per-guardrail options from the Config JSON.

The client secret arrives as the guardrail's Bearer token and is only sent to the login
URL below. That URL comes from the service environment, never from the dashboard, so
editing a guardrail config cannot redirect the secret to another host.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

DEFAULT_LOGIN_URL = "https://login.microsoftonline.com"
DEFAULT_GRAPH_URL = "https://graph.microsoft.com/v1.0"
DEFAULT_APP_NAME = "TrueFoundry AI Gateway"
DEFAULT_BLOCK_MESSAGE = "Blocked by a Microsoft Purview DLP policy."

# The gateway gives a custom guardrail 5000 ms in total, so leave headroom for the hop to the wrapper.
DEFAULT_TIMEOUT_MS = 4000
MIN_TIMEOUT_MS = 500
MAX_TIMEOUT_MS = 30_000

# Microsoft's own agent-framework guard caps content at 100k characters; Graph rejects bodies over 4 MB.
DEFAULT_MAX_CONTENT_CHARS = 100_000
MAX_CONTENT_CHARS_LIMIT = 1_000_000

MAX_APP_NAME_CHARS = 100
MAX_BLOCK_MESSAGE_CHARS = 500
MAX_USER_ID_CHARS = 256

SCAN_CHOICES = ("all", "last_user")
UNRESOLVED_USER_CHOICES = ("error", "block", "allow")
OVERSIZE_CHOICES = ("block", "error")
DEFAULT_SCAN = "all"
DEFAULT_ON_UNRESOLVED_USER = "error"
DEFAULT_ON_OVERSIZE = "block"

GUID_PATTERN = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
UPN_PATTERN = re.compile(r"^[^@\s/\\]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
METADATA_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
TRUE_STRINGS = ("1", "true", "yes")
FALSE_STRINGS = ("0", "false", "no")


class ConfigError(ValueError):
    """The service environment or the guardrail Config JSON is wrong. Surfaces as HTTP 500."""


def is_guid(value: object) -> bool:
    return isinstance(value, str) and bool(GUID_PATTERN.match(value))


def is_user_identifier(value: object) -> bool:
    """An Entra object id, or something shaped like a UPN or email address."""
    if not isinstance(value, str) or not value or len(value) > MAX_USER_ID_CHARS:
        return False
    return is_guid(value) or bool(UPN_PATTERN.match(value))


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in TRUE_STRINGS


def insecure_urls_allowed() -> bool:
    return _env_flag("PURVIEW_ALLOW_INSECURE_URLS")


@dataclass(frozen=True)
class Endpoints:
    login_url: str
    graph_url: str

    @property
    def graph_scope(self) -> str:
        parts = urlsplit(self.graph_url)
        return f"{parts.scheme}://{parts.netloc}/.default"


def _endpoint_url(env_name: str, default: str) -> str:
    raw = os.environ.get(env_name, "").strip() or default
    parts = urlsplit(raw)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ConfigError(f"{env_name} must be an absolute https URL")
    if parts.scheme == "http" and not insecure_urls_allowed():
        raise ConfigError(
            f"{env_name} must use https; PURVIEW_ALLOW_INSECURE_URLS=true is only for a local fake Graph"
        )
    if parts.query or parts.fragment or parts.username or parts.password:
        raise ConfigError(f"{env_name} must not carry a query, fragment or credentials")
    return raw.rstrip("/")


def endpoints() -> Endpoints:
    return Endpoints(
        login_url=_endpoint_url("PURVIEW_LOGIN_URL", DEFAULT_LOGIN_URL),
        graph_url=_endpoint_url("PURVIEW_GRAPH_URL", DEFAULT_GRAPH_URL),
    )


@dataclass(frozen=True)
class Settings:
    tenant_id: str
    client_id: str
    app_name: str
    user_id_metadata_key: Optional[str]
    default_user_id: Optional[str]
    on_unresolved_user: str
    scan: str
    max_content_chars: int
    on_oversize: str
    timeout_ms: int
    always_evaluate_inline: bool
    block_message: str
    correlation_id_metadata_key: Optional[str]


def dashboard_config(raw: Optional[dict]) -> dict:
    """The gateway sends the whole integration config ({url, headers, config}); options live under ``config``."""
    if not isinstance(raw, dict):
        return {}
    nested = raw.get("config")
    return nested if isinstance(nested, dict) else raw


def _required_guid(cfg: dict, key: str, what: str) -> str:
    value = cfg.get(key)
    if value is None or value == "":
        raise ConfigError(f"{key} is required in the guardrail Config JSON ({what})")
    if not is_guid(value):
        raise ConfigError(f"{key} must be a GUID ({what})")
    return value.lower()


def _int(cfg: dict, key: str, default: int, low: int, high: int) -> int:
    value = cfg.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key} must be an integer")
    if not low <= value <= high:
        raise ConfigError(f"{key} must be between {low} and {high}")
    return value


def _choice(cfg: dict, key: str, default: str, choices: tuple[str, ...]) -> str:
    value = cfg.get(key, default)
    if value not in choices:
        raise ConfigError(f"{key} must be one of {', '.join(choices)}")
    return value


def _flag(cfg: dict, key: str, default: bool) -> bool:
    value = cfg.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in TRUE_STRINGS + FALSE_STRINGS:
        return value.strip().lower() in TRUE_STRINGS
    raise ConfigError(f"{key} must be true or false")


def _text(cfg: dict, key: str, default: str, max_chars: int) -> str:
    value = cfg.get(key, default)
    if not isinstance(value, str) or not value.strip() or len(value) > max_chars:
        raise ConfigError(f"{key} must be a non-empty string of at most {max_chars} characters")
    return value.strip()


def _metadata_key(cfg: dict, key: str) -> Optional[str]:
    value = cfg.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not METADATA_KEY_PATTERN.match(value):
        raise ConfigError(f"{key} must be 1-64 characters of letters, digits, '_', '.' or '-'")
    return value


def _default_user(cfg: dict) -> Optional[str]:
    value = cfg.get("default_user_id")
    if value is None or value == "":
        return None
    if not is_user_identifier(value):
        raise ConfigError("default_user_id must be an Entra user object id (GUID) or a UPN")
    return value


def parse_settings(raw: Optional[dict]) -> Settings:
    cfg = dashboard_config(raw)
    return Settings(
        tenant_id=_required_guid(cfg, "tenant_id", "the Entra directory (tenant) id"),
        client_id=_required_guid(cfg, "client_id", "the Entra app registration's application (client) id"),
        app_name=_text(cfg, "app_name", DEFAULT_APP_NAME, MAX_APP_NAME_CHARS),
        user_id_metadata_key=_metadata_key(cfg, "user_id_metadata_key"),
        default_user_id=_default_user(cfg),
        on_unresolved_user=_choice(cfg, "on_unresolved_user", DEFAULT_ON_UNRESOLVED_USER, UNRESOLVED_USER_CHOICES),
        scan=_choice(cfg, "scan", DEFAULT_SCAN, SCAN_CHOICES),
        max_content_chars=_int(cfg, "max_content_chars", DEFAULT_MAX_CONTENT_CHARS, 1, MAX_CONTENT_CHARS_LIMIT),
        on_oversize=_choice(cfg, "on_oversize", DEFAULT_ON_OVERSIZE, OVERSIZE_CHOICES),
        timeout_ms=_int(cfg, "timeout_ms", DEFAULT_TIMEOUT_MS, MIN_TIMEOUT_MS, MAX_TIMEOUT_MS),
        always_evaluate_inline=_flag(cfg, "always_evaluate_inline", False),
        block_message=_text(cfg, "block_message", DEFAULT_BLOCK_MESSAGE, MAX_BLOCK_MESSAGE_CHARS),
        correlation_id_metadata_key=_metadata_key(cfg, "correlation_id_metadata_key"),
    )
