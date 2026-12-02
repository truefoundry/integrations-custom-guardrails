"""Shared async HTTP client for Obsidian's Unified Evaluation endpoint.

One keep-alive client per process. Redirects are not followed, so the gateway
token only goes to the allowlisted host. The Authorization header is never
logged. No retries here: the gateway owns retries, and only for 429/503, which
this module never returns.

Obsidian's edge answers 403 (body ``1010``) to default client user agents such
as ``python-httpx``, so every call sends its own ``User-Agent``.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Optional

import httpx

from guardrail._settings import EVALUATION_PATH, ConfigError, ObsidianSettings

log = logging.getLogger("obsidian-guardrails-tfy")

USER_AGENT_PREFIX = "truefoundry-gateway/obsidian-guardrail"
MAX_CONNECTIONS = 100
MAX_KEEPALIVE_CONNECTIONS = 20
KEEPALIVE_EXPIRY_S = 60
MAX_SCANNED_ERROR_CHARS = 2000
EDGE_USER_AGENT_REJECTION = "1010"
TOKEN_REJECTED_STATUSES = (401, 403)
BAD_REQUEST_STATUS = 400
ERROR_CODE_PATTERN = re.compile(r"[a-z][a-z_]{0,63}")
# The wrapper's request or the guardrail config is wrong, which an operator fixes in the dashboard.
CONFIG_REJECTION_CODES = frozenset(
    {"unregistered_runtime_extension", "runtime_extension_schema", "enrichment_extensions_forbidden"}
)
UNSUPPORTED_PLATFORM_MARKER = "not a supported platform"
UPSTREAM_ERROR_STATUS = 502
UPSTREAM_TIMEOUT_STATUS = 504

_client: Optional[httpx.AsyncClient] = None


class ObsidianCallError(Exception):
    """Obsidian could not give a decision. Only 502 or 504: the gateway retries 429 and 503."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def user_agent() -> str:
    return f"{USER_AGENT_PREFIX}-{os.environ.get('BUILD_REF', 'dev')}"


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            limits=httpx.Limits(
                max_connections=MAX_CONNECTIONS,
                max_keepalive_connections=MAX_KEEPALIVE_CONNECTIONS,
                keepalive_expiry=KEEPALIVE_EXPIRY_S,
            ),
            follow_redirects=False,
        )
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


def _error_body(response: httpx.Response) -> dict:
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


def _error_code(body: dict) -> Optional[str]:
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) and ERROR_CODE_PATTERN.fullmatch(code) else None


def _error_message(body: dict) -> str:
    error = body.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    return message.lower() if isinstance(message, str) else ""


def _raise_for_rejection(response: httpx.Response) -> None:
    """Map a non-2xx answer to a ConfigError (500) or ObsidianCallError (502). Never returns."""
    status = response.status_code
    if status == 403 and EDGE_USER_AGENT_REJECTION in response.text[:MAX_SCANNED_ERROR_CHARS]:
        log.error("Obsidian's edge rejected the User-Agent (403, error 1010): the wrapper must send its own")
        raise ObsidianCallError(UPSTREAM_ERROR_STATUS, f"Obsidian returned HTTP {status}")
    if status in TOKEN_REJECTED_STATUSES:
        log.error("Obsidian rejected the gateway token (HTTP %d): check it is current and not revoked", status)
        raise ObsidianCallError(UPSTREAM_ERROR_STATUS, f"Obsidian returned HTTP {status}")

    body = _error_body(response)
    code = _error_code(body)
    if status == BAD_REQUEST_STATUS:
        if code in CONFIG_REJECTION_CODES:
            log.error("Obsidian rejected the request with %s: check the runtime_extension config", code)
            raise ConfigError(f"Obsidian rejected the request ({code}): check the runtime_extension config")
        if UNSUPPORTED_PLATFORM_MARKER in _error_message(body):
            log.error("Obsidian does not support this client_platform: the org is not enrolled in Early Access")
            raise ConfigError(
                "Obsidian does not support this client_platform for the org: "
                "ask Obsidian to enroll it in Unified Evaluation Early Access"
            )
    detail = f"Obsidian returned HTTP {status}" + (f" ({code})" if code else "")
    log.error("%s", detail)
    raise ObsidianCallError(UPSTREAM_ERROR_STATUS, detail)


async def post_evaluation(settings: ObsidianSettings, event: dict, token: str) -> tuple:
    """POST the event. Returns ``(response_json, latency_ms)`` or raises ObsidianCallError / ConfigError."""
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": user_agent(),
    }
    started = time.perf_counter()
    try:
        response = await get_client().post(
            settings.base_url + EVALUATION_PATH,
            json=event,
            headers=headers,
            timeout=settings.timeout_ms / 1000,
        )
    except httpx.TimeoutException:
        log.warning("Obsidian did not answer within %d ms", settings.timeout_ms)
        raise ObsidianCallError(UPSTREAM_TIMEOUT_STATUS, f"Obsidian timed out after {settings.timeout_ms} ms") from None
    except httpx.HTTPError as exc:
        log.error("Obsidian request failed: %s", type(exc).__name__)
        raise ObsidianCallError(UPSTREAM_ERROR_STATUS, "could not reach Obsidian") from None
    latency_ms = round((time.perf_counter() - started) * 1000)

    if not response.is_success:
        _raise_for_rejection(response)
    try:
        data = response.json()
    except ValueError:
        log.error("Obsidian returned a body that is not JSON (HTTP %d)", response.status_code)
        raise ObsidianCallError(UPSTREAM_ERROR_STATUS, "Obsidian returned an unparseable body") from None
    if not isinstance(data, dict):
        log.error("Obsidian returned JSON that is not an object")
        raise ObsidianCallError(UPSTREAM_ERROR_STATUS, "Obsidian returned an unparseable body")
    return data, latency_ms
