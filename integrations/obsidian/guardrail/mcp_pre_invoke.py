"""MCP tool pre-invoke rail: ask Obsidian whether the tool call may run (stage ``PreToolUse``).

Operation: Validate. The gateway awaits this verdict before running the tool, so
``verdict: false`` means the tool never executes. ``requestBody`` is the raw tool
arguments. The tool and server names come from the guardrail config because the
gateway doesn't send them (see ``_settings.py``).
"""

from __future__ import annotations

import logging

from fastapi import Depends

from guardrail._auth import obsidian_token
from guardrail._event import STAGE_PRE_TOOL
from guardrail._evaluate import evaluate
from guardrail._payload_log import log_payload, payload_logging_enabled
from guardrail._settings import parse_settings
from mcp_entities import McpPreInvokeRequest, ObsidianValidateResponse

log = logging.getLogger("obsidian-guardrails-tfy")


async def mcp_pre_invoke(
    payload: McpPreInvokeRequest,
    token: str = Depends(obsidian_token),
) -> ObsidianValidateResponse:
    if payload_logging_enabled():
        log_payload(payload.model_dump(exclude_unset=True))

    settings = parse_settings(payload.config)
    tool_name, tool_source = settings.resolve_tool_name()
    target_service, service_source = settings.resolve_target_service()
    return await evaluate(
        stage=STAGE_PRE_TOOL,
        action_param={"tool_name": tool_name, "args": payload.requestBody},
        settings=settings,
        token=token,
        target_service=target_service,
        user=payload.context.user,
        metadata=payload.context.metadata,
        summary_extra={"tool_name_source": tool_source, "target_service_source": service_source},
    )
