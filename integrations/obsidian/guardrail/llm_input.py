"""LLM input rail: ask Obsidian whether the user prompt may reach the model (stage ``UserPromptSubmit``).

Operation: Validate. ``prompt_scope`` picks the latest user message (default) or
every user message. Obsidian has no stage for model output, so there is no
output rail.
"""

from __future__ import annotations

import logging

from fastapi import Depends

from entities import InputGuardrailRequest
from guardrail._auth import obsidian_token
from guardrail._evaluate import evaluate, nothing_to_check
from guardrail._event import STAGE_USER_PROMPT
from guardrail._helpers import user_prompt
from guardrail._payload_log import log_payload, payload_logging_enabled
from guardrail._settings import parse_settings
from mcp_entities import ObsidianValidateResponse

log = logging.getLogger("obsidian-guardrails-tfy")

NOTHING_TO_CHECK = "no user message"


async def llm_input(
    payload: InputGuardrailRequest,
    token: str = Depends(obsidian_token),
) -> ObsidianValidateResponse:
    if payload_logging_enabled():
        log_payload(payload.model_dump(exclude_unset=True))

    settings = parse_settings(payload.config)
    messages = payload.requestBody.get("messages")
    prompt = user_prompt(messages if isinstance(messages, list) else [], settings.prompt_scope)
    if prompt is None:
        return nothing_to_check(STAGE_USER_PROMPT, NOTHING_TO_CHECK)

    model = payload.requestBody.get("model")
    target_service, service_source = settings.resolve_target_service(model if isinstance(model, str) else None)
    return await evaluate(
        stage=STAGE_USER_PROMPT,
        action_param={"prompt": prompt},
        settings=settings,
        token=token,
        target_service=target_service,
        user=payload.context.user,
        metadata=payload.context.metadata,
        summary_extra={"target_service_source": service_source},
    )
