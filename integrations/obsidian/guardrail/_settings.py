"""Per-request Obsidian settings, parsed from the guardrail's Config JSON.

The gateway sends the whole custom-guardrail config object as ``config``
(``{url, headers, config}``); the dashboard Config JSON is the nested
``config.config``. Direct callers such as curl may send the settings at the top
level instead, so both shapes are accepted.

Obsidian hosts are restricted to ``OBSIDIAN_ALLOWED_HOSTS`` because the wrapper
forwards the caller's gateway token to whatever ``obsidian_url`` the config
names. Entries are exact hostnames, or ``*.domain`` for any subdomain of
``domain``.

The gateway does not send the MCP tool name or server name to custom
guardrails, and the caller-controlled ``context.metadata`` is not a trustworthy
source for them. ``tool_name`` and ``target_service`` therefore come from the
guardrail config, which is why a policy scoped to ``<server>:<tool>`` pairs with
one config per tool.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger("obsidian-guardrails-tfy")

DEFAULT_OBSIDIAN_URL = "https://agent-guard.obsec.io"
EVALUATION_PATH = "/webhook/unified/v1/enforcement"
DEFAULT_ALLOWED_HOSTS = "*.obsec.io"
WILDCARD_PREFIX = "*."
# Plain DNS labels only, so a suffix match can't be satisfied by an encoded or malformed host.
HOSTNAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*")

# Below the gateway's 5000 ms guardrail timeout, so the wrapper answers 504 before the gateway gives up.
DEFAULT_TIMEOUT_MS = 4000
MIN_TIMEOUT_MS = 100
MAX_TIMEOUT_MS = 30000

DEFAULT_CLIENT_PLATFORM = "truefoundry"
CLIENT_PLATFORM_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,64}")
# Obsidian routes these to another platform's policies instead of the `unified` ones.
RESERVED_CLIENT_PLATFORMS = frozenset(
    {"claudecode", "codex", "copilot", "copilot_studio", "cursor", "mcpguard", "mcp_gateway", "n8n"}
)
RESERVED_NAMESPACE_PREFIX = "obsidian."

DEFAULT_TOOL_NAME = "unknown"
DEFAULT_TARGET_SERVICE = "truefoundry-ai-gateway"
SOURCE_CONFIG = "config"
SOURCE_DEFAULT = "default"

ALLOW_UNEVALUATED = "allow"
BLOCK_UNEVALUATED = "block"
DEFAULT_ON_NOT_EVALUATED = ALLOW_UNEVALUATED

PROMPT_SCOPE_LAST_USER = "last_user"
PROMPT_SCOPE_ALL_USER = "all_user"
PROMPT_SCOPES = (PROMPT_SCOPE_LAST_USER, PROMPT_SCOPE_ALL_USER)
DEFAULT_PROMPT_SCOPE = PROMPT_SCOPE_LAST_USER


class ConfigError(Exception):
    """Guardrail misconfiguration. Surfaces as HTTP 500 so the enforcing strategy decides."""


@dataclass(frozen=True)
class RuntimeExtension:
    namespace: str
    version: str
    data: dict = field(default_factory=dict)
    data_from_metadata: tuple = ()


@dataclass(frozen=True)
class ObsidianSettings:
    base_url: str
    timeout_ms: int
    client_platform: str
    on_not_evaluated: str
    prompt_scope: str
    tool_name: Optional[str]
    target_service: Optional[str]
    agent_id: Optional[str]
    agent_name: Optional[str]
    runtime_extension: Optional[RuntimeExtension]

    def resolve_tool_name(self) -> tuple:
        """Return ``(tool_name, source)``; the default only matches policies that don't key on the tool name."""
        if self.tool_name:
            return self.tool_name, SOURCE_CONFIG
        return DEFAULT_TOOL_NAME, SOURCE_DEFAULT

    def resolve_target_service(self, fallback: Optional[str] = None) -> tuple:
        """Return ``(target_service, source)``. ``fallback`` is data from the request, such as the model."""
        if self.target_service:
            return self.target_service, SOURCE_CONFIG
        if fallback:
            return fallback, "request"
        return DEFAULT_TARGET_SERVICE, SOURCE_DEFAULT


def allowed_hosts() -> frozenset:
    raw = os.environ.get("OBSIDIAN_ALLOWED_HOSTS", DEFAULT_ALLOWED_HOSTS)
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
            "obsidian_url host %r (scheme %r) is not allowed; allowed https hosts: %s",
            host,
            parts.scheme,
            ",".join(sorted(allowed_hosts())),
        )
        raise ConfigError("obsidian_url is not an allowed Obsidian host (see OBSIDIAN_ALLOWED_HOSTS)")
    return f"https://{host}"


def dashboard_config(raw: Optional[dict]) -> dict:
    if not raw:
        return {}
    inner = raw.get("config")
    return inner if isinstance(inner, dict) else raw


def _optional_str(value: object) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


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
        raise ConfigError("obsidian_timeout_ms must be an integer")
    if not MIN_TIMEOUT_MS <= timeout <= MAX_TIMEOUT_MS:
        raise ConfigError(f"obsidian_timeout_ms must be between {MIN_TIMEOUT_MS} and {MAX_TIMEOUT_MS}")
    return timeout


def _client_platform(value: object) -> str:
    if value is None:
        return DEFAULT_CLIENT_PLATFORM
    name = value.strip() if isinstance(value, str) else ""
    if not CLIENT_PLATFORM_PATTERN.fullmatch(name):
        raise ConfigError("client_platform must be 1 to 64 characters: letters, digits, '.', '_' or '-'")
    if name.lower().replace("-", "_") in RESERVED_CLIENT_PLATFORMS:
        raise ConfigError(
            "client_platform is a name Obsidian reserves for another platform; "
            "use 'truefoundry' or another unreserved name"
        )
    return name


def _on_not_evaluated(value: object) -> str:
    if value is None:
        return DEFAULT_ON_NOT_EVALUATED
    choice = value.strip().lower() if isinstance(value, str) else None
    if choice not in (ALLOW_UNEVALUATED, BLOCK_UNEVALUATED):
        raise ConfigError(f"on_not_evaluated must be '{ALLOW_UNEVALUATED}' or '{BLOCK_UNEVALUATED}'")
    return choice


def _prompt_scope(value: object) -> str:
    if value is None:
        return DEFAULT_PROMPT_SCOPE
    choice = value.strip().lower() if isinstance(value, str) else None
    if choice not in PROMPT_SCOPES:
        raise ConfigError(f"prompt_scope must be one of {', '.join(PROMPT_SCOPES)}")
    return choice


def _runtime_extension(value: object) -> Optional[RuntimeExtension]:
    if value in (None, {}):
        return None
    if not isinstance(value, dict):
        raise ConfigError("runtime_extension must be an object")
    namespace = _optional_str(value.get("namespace"))
    if namespace is None:
        raise ConfigError("runtime_extension.namespace is required")
    if namespace.lower().startswith(RESERVED_NAMESPACE_PREFIX):
        raise ConfigError(f"runtime_extension.namespace can't start with '{RESERVED_NAMESPACE_PREFIX}'")
    version = value.get("version")
    # Obsidian rejects a number (400 invalid_request) and "1.0" (400 unregistered_runtime_extension).
    if not isinstance(version, str) or not version.strip():
        raise ConfigError('runtime_extension.version must be a string exactly as Obsidian returned it, such as "1"')
    data = value.get("data")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigError("runtime_extension.data must be an object")
    keys = value.get("data_from_metadata")
    if keys is None:
        keys = []
    if not isinstance(keys, list) or not all(isinstance(key, str) and key.strip() for key in keys):
        raise ConfigError("runtime_extension.data_from_metadata must be a list of metadata key names")
    return RuntimeExtension(
        namespace=namespace,
        version=version.strip(),
        data=data,
        data_from_metadata=tuple(dict.fromkeys(key.strip() for key in keys)),
    )


def parse_settings(raw: Optional[dict]) -> ObsidianSettings:
    cfg = dashboard_config(raw)
    return ObsidianSettings(
        base_url=resolve_base_url(str(cfg.get("obsidian_url") or DEFAULT_OBSIDIAN_URL)),
        timeout_ms=_timeout_ms(cfg.get("obsidian_timeout_ms")),
        client_platform=_client_platform(cfg.get("client_platform")),
        on_not_evaluated=_on_not_evaluated(cfg.get("on_not_evaluated")),
        prompt_scope=_prompt_scope(cfg.get("prompt_scope")),
        tool_name=_optional_str(cfg.get("tool_name")),
        target_service=_optional_str(cfg.get("target_service")),
        agent_id=_optional_str(cfg.get("agent_id")),
        agent_name=_optional_str(cfg.get("agent_name")),
        runtime_extension=_runtime_extension(cfg.get("runtime_extension")),
    )
