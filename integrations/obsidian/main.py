"""FastAPI app for the Obsidian Unified Evaluation custom guardrail.

Endpoints:
    GET  /                            health check (open)
    GET  /health                      health check (open)
    GET  /debug/loaded-config         non-secret runtime summary (open)
    POST /mcp-pre-invoke              MCP tool pre-invoke rail   -> PreToolUse        (Operation: Validate)
    POST /mcp-post-invoke             MCP tool post-invoke rail  -> PostToolUse       (Operation: Validate)
    POST /llm-input                   LLM input rail             -> UserPromptSubmit  (Operation: Validate)

There is no output rail: Obsidian has no stage for model output.

Response contract: HTTP 200 with a verdict for both allow and block. Non-2xx is
reserved for real errors: 401 missing token, 422 malformed payload, 500
misconfiguration, 502 Obsidian error, 504 Obsidian timeout. Never 429 or 503,
which the gateway retries. See docs/gateway-contract.md.

Auth: the guardrail's Bearer token is the Obsidian gateway token, forwarded to
Obsidian as ``Authorization: Bearer <token>``. There is no separate wrapper key.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from guardrail._decision import DecisionError
from guardrail._obsidian_client import ObsidianCallError, close_client, get_client
from guardrail._payload_log import payload_logging_enabled
from guardrail._settings import (
    DEFAULT_CLIENT_PLATFORM,
    DEFAULT_OBSIDIAN_URL,
    DEFAULT_ON_NOT_EVALUATED,
    DEFAULT_PROMPT_SCOPE,
    DEFAULT_TARGET_SERVICE,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_TOOL_NAME,
    ConfigError,
    allowed_hosts,
)
from guardrail.llm_input import llm_input
from guardrail.mcp_post_invoke import mcp_post_invoke
from guardrail.mcp_pre_invoke import mcp_pre_invoke

load_dotenv()

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "info").upper(),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("obsidian-guardrails-tfy")


@asynccontextmanager
async def lifespan(_: FastAPI):
    get_client()
    yield
    await close_client()


app = FastAPI(
    title="obsidian-guardrails-tfy",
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


@app.exception_handler(ObsidianCallError)
async def obsidian_call_error_handler(_: Request, exc: ObsidianCallError) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"error": "obsidian_error", "detail": exc.detail})


@app.exception_handler(DecisionError)
async def decision_error_handler(_: Request, exc: DecisionError) -> JSONResponse:
    log.error("%s", exc)
    return JSONResponse(status_code=502, content={"error": "obsidian_error", "detail": str(exc)})


@app.get("/")
@app.get("/health")
async def health_check() -> dict[str, str]:
    return {"status": "ok"}


RAIL_ROUTES: dict[str, object] = {
    "/mcp-pre-invoke": mcp_pre_invoke,
    "/mcp-post-invoke": mcp_post_invoke,
    "/llm-input": llm_input,
}

for path, fn in RAIL_ROUTES.items():
    app.add_api_route(path, endpoint=fn, methods=["POST"])


@app.get("/debug/loaded-config")
async def debug_loaded_config() -> dict:
    """What the running pod has loaded. Non-secret values only."""
    return {
        "routes": {
            "mcp_pre_invoke": ["/mcp-pre-invoke"],
            "mcp_post_invoke": ["/mcp-post-invoke"],
            "llm_input": ["/llm-input"],
        },
        "wrapper_version": os.environ.get("BUILD_REF", "unknown"),
        "allowed_hosts": sorted(allowed_hosts()),
        "log_payloads": payload_logging_enabled(),
        "defaults": {
            "obsidian_url": DEFAULT_OBSIDIAN_URL,
            "obsidian_timeout_ms": DEFAULT_TIMEOUT_MS,
            "client_platform": DEFAULT_CLIENT_PLATFORM,
            "on_not_evaluated": DEFAULT_ON_NOT_EVALUATED,
            "prompt_scope": DEFAULT_PROMPT_SCOPE,
            "tool_name": DEFAULT_TOOL_NAME,
            "target_service": DEFAULT_TARGET_SERVICE,
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
