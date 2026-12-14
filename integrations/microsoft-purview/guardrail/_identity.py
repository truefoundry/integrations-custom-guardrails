"""Pick the Entra user whose DLP policies Purview evaluates the content against.

Purview's processContent is per user (``/users/{id}``), so every request needs one.
Sources, in order:

1. ``subjectSlug`` when the gateway subject is a human user (TrueFoundry user slugs are emails).
2. ``emailForExternalIdentity``, set when a virtual account or agent acts for an IdP user.
3. A metadata key, only when ``user_id_metadata_key`` is configured. ``X-TFY-METADATA`` is
   caller-controlled, so a human caller's own identity always wins over it.
4. ``default_user_id``, a sponsor user for service traffic with no end user.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from guardrail._settings import Settings, is_guid, is_user_identifier

HUMAN_SUBJECT_TYPE = "user"


@dataclass(frozen=True)
class UserRef:
    value: str
    source: str

    @property
    def is_object_id(self) -> bool:
        return is_guid(self.value)


def resolve_user(user: dict, metadata: Optional[dict], settings: Settings) -> Optional[UserRef]:
    candidates = [
        ("subject_slug", user.get("subjectSlug") if user.get("subjectType") == HUMAN_SUBJECT_TYPE else None),
        ("external_identity", user.get("emailForExternalIdentity")),
        (
            "metadata",
            (metadata or {}).get(settings.user_id_metadata_key) if settings.user_id_metadata_key else None,
        ),
        ("default", settings.default_user_id),
    ]
    for source, value in candidates:
        if is_user_identifier(value):
            return UserRef(value=value, source=source)
    return None
