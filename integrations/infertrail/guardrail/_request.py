"""Build the ``POST /v1/score`` body: metadata only, never prompt or response content.

Infertrail answers 400 to any content field and drops most unknown ones, so the
wrapper builds the body from an explicit allowlist instead of filtering the
gateway payload. Every field below is either an identifier, a model name, a
length-derived token estimate, or a value the customer's app deliberately put in
``X-TFY-METADATA``. Message text is read only to count characters.
"""

from __future__ import annotations

import ipaddress
import logging
from dataclasses import dataclass
from typing import Optional

from guardrail._settings import ACCOUNT_FROM_SUBJECT_ID, InfertrailSettings

log = logging.getLogger("infertrail-guardrails-tfy")

SOURCE_METADATA = "metadata"
MAX_ACCOUNT_ID_CHARS = 256
MAX_MODEL_CHARS = 200
MAX_USER_AGENT_CHARS = 512
MAX_SUBJECT_TYPE_CHARS = 32
# A rough tokens-per-character ratio for English text. Good enough for a risk signal; not for billing.
CHARS_PER_TOKEN = 4


@dataclass(frozen=True)
class Account:
    id: str
    source: str
    subject_type: Optional[str]


def _clean(value: object, limit: int) -> Optional[str]:
    """A stripped string of 1 to ``limit`` characters with no control characters, or None."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return None
    return text


def resolve_account(settings: InfertrailSettings, user: object, metadata: object) -> Optional[Account]:
    """The ``account_id`` to score: the app's metadata value, else the gateway subject.

    The same value has to reach Infertrail's OTEL converter, or behavioural history splits across two accounts.
    """
    user_fields = user if isinstance(user, dict) else {}
    subject_type = _clean(user_fields.get("subjectType"), MAX_SUBJECT_TYPE_CHARS)

    key = settings.account_id_metadata_key
    if key and isinstance(metadata, dict) and key in metadata:
        from_metadata = _clean(metadata[key], MAX_ACCOUNT_ID_CHARS)
        if from_metadata:
            return Account(from_metadata, SOURCE_METADATA, subject_type)
        log.warning("metadata key %r has no usable account id (empty, too long or control characters)", key)

    field = "subjectId" if settings.account_id_from == ACCOUNT_FROM_SUBJECT_ID else "subjectSlug"
    from_subject = _clean(user_fields.get(field), MAX_ACCOUNT_ID_CHARS)
    if from_subject:
        return Account(from_subject, settings.account_id_from, subject_type)
    return None


def _message_chars(message: object) -> int:
    if not isinstance(message, dict):
        return 0
    content = message.get("content")
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        return sum(
            len(part["text"])
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    return 0


def estimate_prompt_tokens(messages: object) -> Optional[int]:
    """Estimated prompt tokens from message length alone, or None when there is no text to measure."""
    if not isinstance(messages, list):
        return None
    chars = sum(_message_chars(message) for message in messages)
    return (chars + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN if chars else None


def _metadata_value(metadata: object, key: Optional[str]) -> object:
    return metadata.get(key) if key and isinstance(metadata, dict) else None


def _client_ip(metadata: object, key: Optional[str]) -> Optional[str]:
    raw = _clean(_metadata_value(metadata, key), MAX_ACCOUNT_ID_CHARS)
    if raw is None:
        return None
    try:
        return str(ipaddress.ip_address(raw))
    except ValueError:
        log.warning("metadata key %r does not hold an IP address; not sending it", key)
        return None


def build_score_request(account: Account, settings: InfertrailSettings, request_body: dict, metadata: object) -> dict:
    request: dict = {}

    ip = _client_ip(metadata, settings.ip_metadata_key)
    if ip:
        request["ip"] = ip
    user_agent = _clean(_metadata_value(metadata, settings.user_agent_metadata_key), MAX_USER_AGENT_CHARS)
    if user_agent:
        request["user_agent"] = user_agent
    model = _clean(request_body.get("model"), MAX_MODEL_CHARS)
    if model:
        request["model_requested"] = model
    if settings.estimate_prompt_tokens:
        tokens = estimate_prompt_tokens(request_body.get("messages"))
        if tokens:
            request["estimated_prompt_tokens"] = tokens

    body: dict = {"account_id": account.id}
    if request:
        body["request"] = request
    return body
