"""Shared message-extraction helpers (per integration; not cross-integration)."""

from __future__ import annotations

from typing import Optional

from guardrail._settings import PROMPT_SCOPE_ALL_USER

PROMPT_SEPARATOR = "\n\n"


def message_text(message: dict) -> Optional[str]:
    """Flatten a message's content (a string, or vision-style list-of-parts) to text."""
    content = message.get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        text = "\n".join(
            part.get("text", "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
        )
    else:
        return None
    return text if text.strip() else None


def user_prompt(messages: list, scope: str) -> Optional[str]:
    """The latest user message, or every user message joined when ``scope`` is ``all_user``."""
    texts = [
        text
        for message in messages
        if isinstance(message, dict) and message.get("role") == "user"
        for text in [message_text(message)]
        if text
    ]
    if not texts:
        return None
    return PROMPT_SEPARATOR.join(texts) if scope == PROMPT_SCOPE_ALL_USER else texts[-1]
