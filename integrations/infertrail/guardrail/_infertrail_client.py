"""Shared async HTTP client for Infertrail's scoring endpoint.

One keep-alive client per process. Redirects are not followed, so the API key
only goes to the allowlisted host. The Authorization header is never logged. No
retries here: the gateway owns retries, and only for 429/503, which this module
never returns (Infertrail's own 429/503 become 502).

Infertrail sits behind Cloudflare, which can answer 403 (body ``1010``) to
default client user agents such as ``python-httpx``, so every call sends its own
``User-Agent``.

Failures split in two:
  * ``transient``: Infertrail couldn't answer (timeout, unreachable, 5xx, 429, a
    body that isn't a usable score). ``on_error`` decides whether the request
    passes or the gateway's enforcing strategy sees an error.
  * not transient: something a person has to fix (key rejected, request body
    rejected). Always an error, so the trace says so instead of passing quietly.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

import httpx

from guardrail._settings import SCORE_PATH, InfertrailSettings

log = logging.getLogger("infertrail-guardrails-tfy")

USER_AGENT_PREFIX = "truefoundry-gateway/infertrail-guardrail"
MAX_CONNECTIONS = 100
MAX_KEEPALIVE_CONNECTIONS = 20
KEEPALIVE_EXPIRY_S = 60
MAX_SCANNED_ERROR_CHARS = 2000
EDGE_USER_AGENT_REJECTION = "1010"
KEY_REJECTED_STATUSES = (401, 403)
BAD_REQUEST_STATUS = 400
RATE_LIMITED_STATUS = 429
SERVER_ERROR_FLOOR = 500
UPSTREAM_ERROR_STATUS = 502
UPSTREAM_TIMEOUT_STATUS = 504

CODE_TIMEOUT = "timeout"
CODE_UNREACHABLE = "unreachable"
CODE_SERVER_ERROR = "server_error"
CODE_RATE_LIMITED = "rate_limited"
CODE_BAD_BODY = "bad_body"
CODE_KEY_REJECTED = "key_rejected"
CODE_EDGE_REJECTED = "edge_rejected"
CODE_BAD_REQUEST = "bad_request"
CODE_UNEXPECTED_STATUS = "unexpected_status"

_client: Optional[httpx.AsyncClient] = None


class ScoringError(Exception):
    """Infertrail could not give a usable score. ``status_code`` is only ever 502 or 504."""

    def __init__(self, status_code: int, detail: str, *, code: str, transient: bool) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.code = code
        self.transient = transient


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


def _raise_for_status(response: httpx.Response) -> None:
    """Map a non-2xx answer to a ScoringError. Branches on the status code only: Infertrail's error text isn't stable."""
    status = response.status_code
    detail = f"Infertrail returned HTTP {status}"
    if status == 403 and EDGE_USER_AGENT_REJECTION in response.text[:MAX_SCANNED_ERROR_CHARS]:
        log.error("Infertrail's edge rejected the User-Agent (403, error 1010): the wrapper must send its own")
        raise ScoringError(UPSTREAM_ERROR_STATUS, detail, code=CODE_EDGE_REJECTED, transient=False)
    if status in KEY_REJECTED_STATUSES:
        log.error("Infertrail rejected the API key (HTTP %d): the customer's key needs fixing", status)
        raise ScoringError(
            UPSTREAM_ERROR_STATUS,
            f"{detail}: the Infertrail API key is missing, wrong or revoked",
            code=CODE_KEY_REJECTED,
            transient=False,
        )
    if status == BAD_REQUEST_STATUS:
        log.error("Infertrail rejected the score request body (HTTP 400)")
        raise ScoringError(UPSTREAM_ERROR_STATUS, detail, code=CODE_BAD_REQUEST, transient=False)
    if status == RATE_LIMITED_STATUS:
        log.warning("Infertrail rate limited the score call (HTTP 429)")
        raise ScoringError(UPSTREAM_ERROR_STATUS, detail, code=CODE_RATE_LIMITED, transient=True)
    if status >= SERVER_ERROR_FLOOR:
        log.warning("Infertrail failed the score call (HTTP %d)", status)
        raise ScoringError(UPSTREAM_ERROR_STATUS, detail, code=CODE_SERVER_ERROR, transient=True)
    log.error("Infertrail returned an unexpected status (HTTP %d)", status)
    raise ScoringError(UPSTREAM_ERROR_STATUS, detail, code=CODE_UNEXPECTED_STATUS, transient=False)


async def post_score(settings: InfertrailSettings, body: dict, api_key: str) -> tuple:
    """POST the score request. Returns ``(response_json, latency_ms)`` or raises ScoringError."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": user_agent(),
    }
    started = time.perf_counter()
    try:
        response = await get_client().post(
            settings.base_url + SCORE_PATH,
            json=body,
            headers=headers,
            timeout=settings.timeout_ms / 1000,
        )
    except httpx.TimeoutException:
        log.warning("Infertrail did not answer within %d ms", settings.timeout_ms)
        raise ScoringError(
            UPSTREAM_TIMEOUT_STATUS,
            f"Infertrail timed out after {settings.timeout_ms} ms",
            code=CODE_TIMEOUT,
            transient=True,
        ) from None
    except httpx.HTTPError as exc:
        log.warning("Infertrail request failed: %s", type(exc).__name__)
        raise ScoringError(UPSTREAM_ERROR_STATUS, "could not reach Infertrail", code=CODE_UNREACHABLE, transient=True) from None
    latency_ms = round((time.perf_counter() - started) * 1000)

    if not response.is_success:
        _raise_for_status(response)
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        log.warning("Infertrail returned a body that is not a JSON object (HTTP %d)", response.status_code)
        raise ScoringError(
            UPSTREAM_ERROR_STATUS, "Infertrail returned an unparseable body", code=CODE_BAD_BODY, transient=True
        )
    return data, latency_ms
