"""FastAPI app for the Infertrail custom guardrail.

Endpoints:
    GET  /                            health check (open)
    GET  /health                      health check (open)
    GET  /debug/loaded-config         non-secret runtime summary (open)
    POST /score-input                 LLM input rail -> Infertrail POST /v1/score   (Operation: Validate)

There is no output rail and no post-call rail: Infertrail's own OTEL converter
reports usage, so nothing is counted twice.

Response contract: HTTP 200 with a verdict for both allow and block. Non-2xx is
reserved for real errors: 401 missing key, 422 malformed payload, 500
misconfiguration, 502 Infertrail error, 504 Infertrail timeout. Never 429 or
503, which the gateway retries. By default a transient Infertrail failure (timeout,
unreachable, 5xx, 429, unusable body) passes with ``infertrail.scored: false`` and
is logged; ``on_error: error`` turns it into 502/504 for the enforcing strategy.
See docs/gateway-contract.md.

Auth: the guardrail's Bearer token is the Infertrail API key, forwarded to
Infertrail as ``Authorization: Bearer <key>``. There is no separate wrapper key,
and nothing is stored in this service.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from guardrail._infertrail_client import ScoringError, close_client, get_client
from guardrail._payload_log import payload_logging_enabled
from guardrail._request import CHARS_PER_TOKEN
from guardrail._settings import (
    DEFAULT_ACCOUNT_ID_FROM,
    DEFAULT_ACCOUNT_ID_METADATA_KEY,
    DEFAULT_INFERTRAIL_URL,
    DEFAULT_ON_ERROR,
    DEFAULT_TIMEOUT_MS,
    ConfigError,
    allowed_hosts,
)
from guardrail.score_input import score_input

load_dotenv()

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("infertrail-guardrails-tfy")


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_client()
    yield
    await close_client()


app = FastAPI(
    title="infertrail-guardrails-tfy",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(RequestValidationError)
async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
    """FastAPI's default 422 echoes the offending input; the gateway logs error bodies, so drop it."""
    problems = [{"loc": list(err.get("loc", ())), "msg": err.get("msg", "")} for err in exc.errors()]
    return JSONResponse(status_code=422, content={"error": "invalid_payload", "detail": problems})


@app.exception_handler(ConfigError)
async def config_error_handler(_: Request, exc: ConfigError) -> JSONResponse:
    return JSONResponse(status_code=500, content={"error": "configuration_error", "detail": str(exc)})


@app.exception_handler(ScoringError)
async def scoring_error_handler(_: Request, exc: ScoringError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": "infertrail_error", "code": exc.code, "detail": exc.detail},
    )


@app.get("/")
@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


RAIL_ROUTES: dict[str, object] = {
    "/score-input": score_input,
}

for path, fn in RAIL_ROUTES.items():
    app.add_api_route(path, endpoint=fn, methods=["POST"])


@app.get("/debug/loaded-config")
async def debug_loaded_config() -> dict:
    """What the running pod has loaded. Non-secret values only."""
    return {
        "routes": {"llm_input": ["/score-input"]},
        "wrapper_version": os.environ.get("BUILD_REF", "unknown"),
        "allowed_hosts": sorted(allowed_hosts()),
        "log_payloads": payload_logging_enabled(),
        "defaults": {
            "infertrail_url": DEFAULT_INFERTRAIL_URL,
            "infertrail_timeout_ms": DEFAULT_TIMEOUT_MS,
            "account_id_metadata_key": DEFAULT_ACCOUNT_ID_METADATA_KEY,
            "account_id_from": DEFAULT_ACCOUNT_ID_FROM,
            "on_error": DEFAULT_ON_ERROR,
            "chars_per_token_estimate": CHARS_PER_TOKEN,
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
