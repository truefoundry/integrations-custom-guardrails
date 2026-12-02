"""Build the Unified Evaluation request for one agent event.

Obsidian identifies the customer's org from the gateway token, never from this
body. ``enrichment_extensions`` is never sent: Obsidian answers it with 400.
"""

from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from guardrail._settings import ObsidianSettings, RuntimeExtension

EVENT_VERSION = "1.0"
STAGE_USER_PROMPT = "UserPromptSubmit"
STAGE_PRE_TOOL = "PreToolUse"
STAGE_POST_TOOL = "PostToolUse"
# Metadata keys the caller or gateway may set to tie events of one conversation together.
SESSION_METADATA_KEYS = ("session_id", "sessionId", "conversation_id")
EMAIL_PATTERN = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
SERVICE_ACCOUNT_SUBJECT = "serviceaccount"


def _text(value: object) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def resolve_session_id(metadata: Optional[dict]) -> str:
    """Obsidian requires a non-empty session_id, so a call without one gets its own."""
    for key in SESSION_METADATA_KEYS:
        value = _text((metadata or {}).get(key))
        if value:
            return value
    return str(uuid.uuid4())


def _email(user: dict) -> Optional[str]:
    for key in ("emailForExternalIdentity", "subjectSlug"):
        value = _text(user.get(key))
        if value and EMAIL_PATTERN.fullmatch(value):
            return value
    return None


def user_block(user: Optional[dict]) -> Optional[dict]:
    """The calling principal. Policies match per-user rules on ``user.email``, so it is sent when TrueFoundry has one."""
    user = user or {}
    block: dict[str, str] = {}
    subject_id = _text(user.get("subjectId"))
    if subject_id:
        block["id"] = subject_id
    email = _email(user)
    if email:
        block["email"] = email
    return block or None


def agent_block(settings: ObsidianSettings, user: Optional[dict]) -> Optional[dict]:
    """Configured agent identity, else the virtual account when the caller is one."""
    user = user or {}
    if settings.agent_id:
        block = {"id": settings.agent_id}
        if settings.agent_name:
            block["name"] = settings.agent_name
        return block
    subject_type = _text(user.get("subjectType"))
    subject_id = _text(user.get("subjectId"))
    if subject_type and subject_type.lower() == SERVICE_ACCOUNT_SUBJECT and subject_id:
        block = {"id": subject_id}
        slug = _text(user.get("subjectSlug"))
        if slug:
            block["name"] = slug
        return block
    return None


def runtime_extension_block(extension: RuntimeExtension, metadata: Optional[dict]) -> dict:
    data = dict(extension.data)
    for key in extension.data_from_metadata:
        value = (metadata or {}).get(key)
        if value is not None:
            data[key] = value
    return {"namespace": extension.namespace, "version": extension.version, "data": data}


def build_event(
    *,
    stage: str,
    action_param: dict[str, Any],
    settings: ObsidianSettings,
    target_service: str,
    user: Optional[dict],
    metadata: Optional[dict],
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "version": EVENT_VERSION,
        # One TrueFoundry request can produce several events, so this is never the TrueFoundry request id.
        "event_id": str(uuid.uuid4()),
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "client_platform": settings.client_platform,
        "stage": stage,
        "session_id": resolve_session_id(metadata),
        "target_service": target_service,
        "action_param": action_param,
    }
    user_part = user_block(user)
    if user_part:
        event["user"] = user_part
    agent_part = agent_block(settings, user)
    if agent_part:
        event["agent"] = agent_part
    if settings.runtime_extension:
        event["runtime_extension"] = runtime_extension_block(settings.runtime_extension, metadata)
    return event
