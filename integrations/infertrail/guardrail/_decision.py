"""Read Infertrail's score: only ``blocked`` decides, never the HTTP status or the score.

``blocked: true`` blocks. Anything else passes. Infertrail sets ``blocked`` only
from the customer's hard controls (a manual account block or a spend cap), plus
automatic blocking by score when a customer opts in on Infertrail's side. The
``score``, ``tier`` and ``reasons`` are advisory: they go on the trace and in the
log, and the wrapper applies no threshold of its own.

A body whose ``blocked`` isn't a boolean is unusable, so it is a transient
failure (``bad_body``) and ``on_error`` decides, not a guess.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Optional

from guardrail._infertrail_client import CODE_BAD_BODY, UPSTREAM_ERROR_STATUS, ScoringError
from guardrail._request import Account

MAX_REASONS = 5
MAX_REASON_CHARS = 120
MAX_FIELD_CHARS = 64
SCORE_PRECISION = 4
SCORING_UNAVAILABLE = "scoring_unavailable"
BOOLEAN_FIELDS = ("baseline_ready", "shadow_mode", "signals_fused", "deep_mode_active", "duplicate")
REASON_UNSCORED_NO_ACCOUNT = "no_account_id"


@dataclass(frozen=True)
class Score:
    blocked: bool
    score: Optional[float]
    tier: Optional[str]
    reasons: list = field(default_factory=list)
    flags: dict = field(default_factory=dict)
    algorithm_version: Optional[str] = None

    @property
    def scored(self) -> bool:
        """False when Infertrail answered but couldn't read its data (it then returns tier low, blocked false)."""
        return SCORING_UNAVAILABLE not in (reason.lower() for reason in self.reasons)


def _text(value: object, limit: int) -> Optional[str]:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _number(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return round(float(value), SCORE_PRECISION)


def _reasons(value: object) -> list:
    entries = value if isinstance(value, list) else []
    texts = (_text(entry, MAX_REASON_CHARS) for entry in entries)
    return [text for text in texts if text][:MAX_REASONS]


def parse_response(data: dict) -> Score:
    blocked = data.get("blocked")
    if not isinstance(blocked, bool):
        raise ScoringError(
            UPSTREAM_ERROR_STATUS, "Infertrail response has no boolean 'blocked'", code=CODE_BAD_BODY, transient=True
        )
    return Score(
        blocked=blocked,
        score=_number(data.get("score")),
        tier=_text(data.get("tier"), MAX_FIELD_CHARS),
        reasons=_reasons(data.get("reasons")),
        flags={name: data[name] for name in BOOLEAN_FIELDS if isinstance(data.get(name), bool)},
        algorithm_version=_text(data.get("algorithm_version"), MAX_FIELD_CHARS),
    )


def blocking_reason(score: Score) -> Optional[str]:
    """Why the request must be blocked, or None to let it run."""
    if not score.blocked:
        return None
    reasons = "; ".join(score.reasons) or "none given"
    return f"blocked by an Infertrail hard control (tier={score.tier or 'unknown'}; reasons: {reasons})"


def _account_fields(account: Optional[Account]) -> dict:
    if account is None:
        return {}
    fields = {"account_id_source": account.source}
    if account.subject_type:
        fields["subject_type"] = account.subject_type
    return fields


def summary(score: Score, account: Account, latency_ms: int) -> dict:
    """Non-sensitive decision summary for the gateway trace. No prompt content and no account id."""
    result = {
        "scored": score.scored,
        "blocked": score.blocked,
        "tier": score.tier,
        "score": score.score,
        "reasons": score.reasons,
        "algorithm_version": score.algorithm_version,
        "latency_ms": latency_ms,
        **score.flags,
        **_account_fields(account),
    }
    return {key: value for key, value in result.items() if value is not None}


def unscored_summary(reason: str, account: Optional[Account] = None, latency_ms: Optional[int] = None) -> dict:
    result = {"scored": False, "reason": reason, "latency_ms": latency_ms, **_account_fields(account)}
    return {key: value for key, value in result.items() if value is not None}
