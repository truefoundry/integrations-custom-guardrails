"""LLM output rail: the model response is evaluated as Purview activity ``downloadText``."""

from __future__ import annotations

from fastapi import Request

from entities import OutputGuardrailRequest
from guardrail._auth import client_secret
from guardrail._content import output_text
from guardrail._evaluate import evaluate, log_outcome
from guardrail._payload_log import log_payload, payload_logging_enabled
from guardrail._settings import parse_settings
from purview_entities import PurviewValidateResponse


async def dlp_output(req: OutputGuardrailRequest, request: Request) -> PurviewValidateResponse:
    secret = client_secret(request)
    if payload_logging_enabled():
        log_payload(req.model_dump())
    settings = parse_settings(req.config)
    outcome = await evaluate(
        direction="output",
        text=output_text(req.responseBody),
        user=req.context.user,
        metadata=req.context.metadata,
        settings=settings,
        client_secret=secret,
    )
    log_outcome("dlp-output", outcome)
    return PurviewValidateResponse(verdict=outcome.verdict, message=outcome.message, purview=outcome.summary)
