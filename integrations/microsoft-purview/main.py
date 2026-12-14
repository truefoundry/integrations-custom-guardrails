"""FastAPI app for the Microsoft Purview DLP custom guardrail.

Endpoints:
    GET  /                       health check (open)
    GET  /health                 health check (open)
    GET  /debug/loaded-config    non-secret runtime summary (open)
    POST /dlp-input              LLM input rail  -> Purview processContent, activity uploadText    (Operation: Validate)
    POST /dlp-output             LLM output rail -> Purview processContent, activity downloadText  (Operation: Validate)

Response contract: HTTP 200 with a verdict for both allow and block. Non-2xx is
reserved for real errors: 401 missing secret, 413 content over max_content_chars
(only with on_oversize: error), 422 malformed payload, 500 misconfiguration or no
Entra user, 502 Entra/Graph/Purview error, 504 timeout. Never 429 or 503, which
the gateway retries. See docs/gateway-contract.md.

Auth: the guardrail's Bearer token is the Entra app registration's client secret.
Tenant and client ids come from the guardrail Config JSON. The wrapper exchanges
them for an app-only Graph token and stores nothing on disk.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from guardrail._errors import WrapperError
from guardrail._evaluate import cancel_background
from guardrail._graph_client import cache_sizes, close_client, get_client
from guardrail._payload_log import payload_logging_enabled
from guardrail._settings import (
    DEFAULT_APP_NAME,
    DEFAULT_MAX_CONTENT_CHARS,
    DEFAULT_ON_OVERSIZE,
    DEFAULT_ON_UNRESOLVED_USER,
    DEFAULT_SCAN,
    DEFAULT_TIMEOUT_MS,
    ConfigError,
    endpoints,
    insecure_urls_allowed,
)
from guardrail.dlp_input import dlp_input
from guardrail.dlp_output import dlp_output

load_dotenv()

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("purview-guardrails-tfy")
# httpx logs each request URL at INFO, and the user lookup URL carries the user's UPN.
logging.getLogger("httpx").setLevel(logging.WARNING)


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_client()
    yield
    await cancel_background()
    await close_client()


app = FastAPI(
    title="purview-guardrails-tfy",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's default 422 echoes the offending input; the gateway logs error bodies, so drop it."""
    problems = [{"loc": list(err.get("loc", ())), "msg": err.get("msg", "")} for err in exc.errors()]
    return JSONResponse(status_code=422, content={"error": "invalid_payload", "detail": problems})


@app.exception_handler(ConfigError)
async def config_error_handler(request: Request, exc: ConfigError) -> JSONResponse:
    log.warning("%s error status=500 code=configuration_error detail=%s", request.url.path, exc)
    return JSONResponse(status_code=500, content={"error": "configuration_error", "detail": str(exc)})


@app.exception_handler(WrapperError)
async def wrapper_error_handler(request: Request, exc: WrapperError) -> JSONResponse:
    log.warning(
        "%s error status=%s code=%s detail=%s graph_request_id=%s",
        request.url.path,
        exc.status_code,
        exc.code,
        exc.detail,
        exc.request_id or "-",
    )
    return JSONResponse(status_code=exc.status_code, content=exc.body())


@app.get("/")
@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


RAIL_ROUTES: dict[str, object] = {
    "/dlp-input": dlp_input,
    "/dlp-output": dlp_output,
}

for path, fn in RAIL_ROUTES.items():
    app.add_api_route(path, endpoint=fn, methods=["POST"])


def _endpoint_summary() -> dict:
    try:
        resolved = endpoints()
    except ConfigError as exc:
        return {"error": str(exc)}
    return {"login_url": resolved.login_url, "graph_url": resolved.graph_url}


@app.get("/debug/loaded-config")
async def debug_loaded_config() -> dict:
    """What the running pod has loaded. Non-secret values only."""
    return {
        "routes": {"llm_input": ["/dlp-input"], "llm_output": ["/dlp-output"]},
        "wrapper_version": os.environ.get("BUILD_REF", "unknown"),
        "endpoints": _endpoint_summary(),
        "insecure_urls_allowed": insecure_urls_allowed(),
        "log_payloads": payload_logging_enabled(),
        "cache_sizes": cache_sizes(),
        "defaults": {
            "app_name": DEFAULT_APP_NAME,
            "timeout_ms": DEFAULT_TIMEOUT_MS,
            "max_content_chars": DEFAULT_MAX_CONTENT_CHARS,
            "on_oversize": DEFAULT_ON_OVERSIZE,
            "on_unresolved_user": DEFAULT_ON_UNRESOLVED_USER,
            "scan": DEFAULT_SCAN,
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
