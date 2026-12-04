"""LLM input rail: score the calling account with Infertrail before the request runs.

Operation: Validate, Target: Request. Infertrail scores the account's behaviour
(abuse, stolen keys, spend spikes, resale), not the prompt, so this rail always
scores when there is an account id, whatever the messages hold, and sends no
prompt content. There is no output rail: Infertrail's own OTEL converter reports
usage, so nothing is counted twice.
"""

from __future__ import annotations

import logging

from fastapi import Depends

from entities import InputGuardrailRequest
from guardrail._auth import infertrail_api_key
from guardrail._decision import REASON_UNSCORED_NO_ACCOUNT, blocking_reason, parse_response, summary, unscored_summary
from guardrail._infertrail_client import ScoringError, post_score
from guardrail._payload_log import log_payload, payload_logging_enabled
from guardrail._request import build_score_request, resolve_account
from guardrail._settings import ON_ERROR_ALLOW, parse_settings
from infertrail_entities import InfertrailValidateResponse

log = logging.getLogger("infertrail-guardrails-tfy")


async def score_input(
    payload: InputGuardrailRequest,
    api_key: str = Depends(infertrail_api_key),
) -> InfertrailValidateResponse:
    if payload_logging_enabled():
        log_payload(payload.model_dump(exclude_unset=True))

    settings = parse_settings(payload.config)
    account = resolve_account(settings, payload.context.user, payload.context.metadata)
    if account is None:
        log.warning("infertrail skipped: no account id in context.user or the %r metadata key", settings.account_id_metadata_key)
        return InfertrailValidateResponse(verdict=True, infertrail=unscored_summary(REASON_UNSCORED_NO_ACCOUNT))

    body = build_score_request(account, settings, payload.requestBody, payload.context.metadata)
    try:
        data, latency_ms = await post_score(settings, body, api_key)
        score = parse_response(data)
    except ScoringError as exc:
        if exc.transient and settings.on_error == ON_ERROR_ALLOW:
            log.warning("infertrail passed without a score code=%s account_id_source=%s", exc.code, account.source)
            return InfertrailValidateResponse(verdict=True, infertrail=unscored_summary(exc.code, account))
        raise

    reason = blocking_reason(score)
    log.info(
        "infertrail verdict=%s blocked=%s scored=%s tier=%s score=%s account_id_source=%s latency_ms=%d",
        reason is None,
        score.blocked,
        score.scored,
        score.tier,
        score.score,
        account.source,
        latency_ms,
    )
    return InfertrailValidateResponse(
        verdict=reason is None,
        message=f"Infertrail score-input: {reason}" if reason else None,
        infertrail=summary(score, account, latency_ms),
    )
