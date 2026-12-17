"""Authenticated pass-through to a private Netskope AI Guardrails On Demand appliance.

One route, ``POST /api/v2/aiguardrails/evaluation``, forwarded unchanged. When
bridge tokens are configured the caller must present one; no Authorization
header ever reaches the appliance.
Netskope's status and body come back as they are, so the gateway's native
Netskope plugin cannot tell the bridge from a direct connection.

Statuses the bridge writes itself: 401 bad token, 405 wrong method, 413 body
too large, 502 appliance unreachable, untrusted or redirecting, 504 appliance
timeout. Never 429 or 503, which callers retry; those only pass through when
the appliance sends them.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import ssl
import time
from contextlib import asynccontextmanager
from typing import Optional

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

from bridge.settings import EVALUATION_PATH, Settings

log = logging.getLogger("netskope-ai-guardrails-bridge")

# Only these request headers reach the appliance.
FORWARDED_HEADERS = ("content-type", "accept", "x-netskope-request-id", "x-netskope-transaction-id")
REQUEST_ID_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
BEARER_PREFIX = "bearer "
NO_STORE = {"Cache-Control": "no-store"}


def _error(status: int, code: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse(status_code=status, content={"error": code}, headers={**NO_STORE, **(headers or {})})


def _authorized(header: str, digests: tuple[bytes, ...]) -> bool:
    """Compares SHA-256 digests in constant time against every token, so timing shows neither which nor how long."""
    if len(header) <= len(BEARER_PREFIX) or header[: len(BEARER_PREFIX)].lower() != BEARER_PREFIX:
        return False
    got = hashlib.sha256(header[len(BEARER_PREFIX) :].strip().encode()).digest()
    matched = False
    for digest in digests:
        matched |= hmac.compare_digest(got, digest)
    return matched


def _error_kind(exc: BaseException) -> str:
    """The failure class without its text, which can carry addresses."""
    cause: Optional[BaseException] = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLCertVerificationError):
            return "tls_certificate_not_trusted"
        if isinstance(cause, ssl.SSLError):
            return "tls_error"
        cause = cause.__cause__ or cause.__context__
    if isinstance(exc, httpx.ConnectError):
        return "connection_failed"
    return type(exc).__name__


async def _read_limited(request: Request, limit: int) -> Optional[bytes]:
    """The body, or None if it is larger than ``limit``."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        return None
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > limit:
            return None
    return bytes(body)


def create_app(settings: Settings, transport: Optional[httpx.AsyncBaseTransport] = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.client = httpx.AsyncClient(
            verify=settings.tls_context(),
            follow_redirects=False,
            timeout=settings.upstream_timeout_ms / 1000,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            transport=transport,
            trust_env=True,
        )
        yield
        await app.state.client.aclose()

    app = FastAPI(
        title="netskope-ai-guardrails-bridge",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        return JSONResponse({"status": "ok"}, headers=NO_STORE)

    @app.api_route(EVALUATION_PATH, methods=["GET", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"])
    async def wrong_method() -> JSONResponse:
        return _error(405, "method_not_allowed", {"Allow": "POST"})

    @app.post(EVALUATION_PATH)
    async def evaluate(request: Request) -> Response:
        started = time.perf_counter()
        request_id = request.headers.get("x-netskope-request-id", "")
        if not REQUEST_ID_PATTERN.fullmatch(request_id):
            request_id = ""
        response, upstream_status = await _forward(request)
        log.info(
            "evaluation status=%d upstream_status=%s duration_ms=%d request_id=%s",
            response.status_code,
            upstream_status if upstream_status is not None else "-",
            round((time.perf_counter() - started) * 1000),
            request_id or "-",
        )
        return response

    async def _forward(request: Request) -> tuple[Response, Optional[int]]:
        if settings.auth_enabled and not _authorized(request.headers.get("authorization", ""), settings.token_digests):
            client_host = request.client.host if request.client else "-"
            log.warning("rejected a request without a valid bridge token from %s", client_host)
            return _error(401, "unauthorized", {"WWW-Authenticate": 'Bearer realm="netskope-ai-guardrails-bridge"'}), None

        body = await _read_limited(request, settings.max_body_bytes)
        if body is None:
            return _error(413, "request_too_large"), None

        headers = {name: request.headers[name] for name in FORWARDED_HEADERS if name in request.headers}
        client: httpx.AsyncClient = request.app.state.client
        try:
            upstream = await client.post(settings.upstream_url, content=body, headers=headers)
        except httpx.TimeoutException:
            log.error("the appliance did not answer within %d ms", settings.upstream_timeout_ms)
            return _error(504, "upstream_timeout"), None
        except httpx.HTTPError as exc:
            log.error("cannot reach the appliance: %s", _error_kind(exc))
            return _error(502, "upstream_unavailable"), None

        if upstream.is_redirect:
            log.error("the appliance answered with a redirect (HTTP %d), which the bridge does not follow", upstream.status_code)
            return _error(502, "upstream_redirect"), upstream.status_code
        if len(upstream.content) > MAX_RESPONSE_BYTES:
            return _error(502, "upstream_response_too_large"), upstream.status_code

        passthrough = dict(NO_STORE)
        if "content-type" in upstream.headers:
            passthrough["Content-Type"] = upstream.headers["content-type"]
        return Response(content=upstream.content, status_code=upstream.status_code, headers=passthrough), upstream.status_code

    return app
