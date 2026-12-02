"""MCP tool post-invoke rail: ask Obsidian whether the tool result may reach the agent (stage ``PostToolUse``).

Operation: Validate. ``verdict: false`` makes the gateway drop the tool's output.

On this hook the gateway puts the tool result in both ``requestBody`` and
``responseBody`` and sends no arguments, so ``args`` is omitted (Obsidian marks
it optional) and policies on ``tool.params`` don't match ``PostToolUse``. Obsidian
requires a non-empty ``tool_response``, so an empty result is not sent.
"""

from __future__ import annotations

import logging

from fastapi import Depends

from guardrail._auth import obsidian_token
from guardrail._event import STAGE_POST_TOOL
from guardrail._evaluate import evaluate, nothing_to_check
from guardrail._payload_log import log_payload, payload_logging_enabled
from guardrail._settings import parse_settings
from mcp_entities import McpPostInvokeRequest, ObsidianValidateResponse

log = logging.getLogger("obsidian-guardrails-tfy")

NOTHING_TO_CHECK = "empty tool result"


async def mcp_post_invoke(
    payload: McpPostInvokeRequest,
    token: str = Depends(obsidian_token),
) -> ObsidianValidateResponse:
    if payload_logging_enabled():
        log_payload(payload.model_dump(exclude_unset=True))

    tool_response = payload.responseBody or payload.requestBody
    if not tool_response:
        return nothing_to_check(STAGE_POST_TOOL, NOTHING_TO_CHECK)

    settings = parse_settings(payload.config)
    tool_name, tool_source = settings.resolve_tool_name()
    target_service, service_source = settings.resolve_target_service()
    return await evaluate(
        stage=STAGE_POST_TOOL,
        action_param={"tool_name": tool_name, "tool_response": tool_response},
        settings=settings,
        token=token,
        target_service=target_service,
        user=payload.context.user,
        metadata=payload.context.metadata,
        summary_extra={"tool_name_source": tool_source, "target_service_source": service_source},
    )
