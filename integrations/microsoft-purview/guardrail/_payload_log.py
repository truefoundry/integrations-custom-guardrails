"""Opt-in logging of incoming gateway payloads (``LOG_PAYLOADS=true``).

The prompt and response are exactly what a DLP rail must not leak, so ``requestBody``
and ``responseBody`` keep their keys but every value becomes ``<redacted:type>``.
Identity values (``context.user`` except ``subjectType``, ``context.claims``,
``context.metadata``) and ``config.headers`` are redacted the same way. Request
headers, which carry the client secret, are never logged.
"""

from __future__ import annotations

import json
import logging
import os

log = logging.getLogger("purview-guardrails-tfy")

KEPT_USER_KEYS = frozenset({"subjectType"})
REDACTED_BODY_KEYS = ("requestBody", "responseBody")


def payload_logging_enabled() -> bool:
    return os.environ.get("LOG_PAYLOADS", "").strip().lower() in ("1", "true", "yes")


def _redact(value: object) -> object:
    if isinstance(value, dict):
        return {k: _redact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact(v) for v in value]
    if value is None:
        return None
    return f"<redacted:{type(value).__name__}>"


def redact_payload(payload: dict) -> dict:
    redacted = dict(payload)
    for key in REDACTED_BODY_KEYS:
        if key in redacted:
            redacted[key] = _redact(redacted[key])
    context = redacted.get("context")
    if isinstance(context, dict):
        context = dict(context)
        user = context.get("user")
        if isinstance(user, dict):
            context["user"] = {k: (v if k in KEPT_USER_KEYS else _redact(v)) for k, v in user.items()}
        for key in ("claims", "metadata"):
            if key in context:
                context[key] = _redact(context[key])
        redacted["context"] = context
    config = redacted.get("config")
    if isinstance(config, dict) and "headers" in config:
        config = dict(config)
        config["headers"] = _redact(config["headers"])
        redacted["config"] = config
    return redacted


def log_payload(payload: dict) -> None:
    log.info("incoming payload: %s", json.dumps(redact_payload(payload), default=str))
