"""One Obsidian evaluation, shared by every rail: build the event, call Obsidian, map the decision."""

from __future__ import annotations

import logging
from typing import Any, Optional

from guardrail._decision import blocking_reason, parse_response, summary, unchecked_summary
from guardrail._event import build_event
from guardrail._obsidian_client import post_evaluation
from guardrail._settings import ObsidianSettings
from mcp_entities import ObsidianValidateResponse

log = logging.getLogger("obsidian-guardrails-tfy")


def nothing_to_check(stage: str, reason: str) -> ObsidianValidateResponse:
    log.info("obsidian skipped stage=%s: %s", stage, reason)
    return ObsidianValidateResponse(verdict=True, obsidian=unchecked_summary(stage, reason))


async def evaluate(
    *,
    stage: str,
    action_param: dict[str, Any],
    settings: ObsidianSettings,
    token: str,
    target_service: str,
    user: Optional[dict],
    metadata: Optional[dict],
    summary_extra: Optional[dict] = None,
) -> ObsidianValidateResponse:
    event = build_event(
        stage=stage,
        action_param=action_param,
        settings=settings,
        target_service=target_service,
        user=user,
        metadata=metadata,
    )
    data, latency_ms = await post_evaluation(settings, event, token)
    evaluation = parse_response(data)
    reason = blocking_reason(evaluation, settings.on_not_evaluated)

    log.info(
        "obsidian stage=%s decision=%s verdict=%s evaluated=%s policies=%d latency_ms=%d evaluation_id=%s event=%s",
        stage,
        evaluation.decision,
        reason is None,
        evaluation.evaluated,
        len(evaluation.matched_policies),
        latency_ms,
        evaluation.evaluation_id,
        event["event_id"],
    )
    return ObsidianValidateResponse(
        verdict=reason is None,
        message=f"Obsidian {stage}: {reason}" if reason else None,
        obsidian=summary(evaluation, stage, event["event_id"], latency_ms, summary_extra),
    )
