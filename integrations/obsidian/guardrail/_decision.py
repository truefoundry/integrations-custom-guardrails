"""Read Obsidian's answer: ``decision`` decides, never the HTTP status.

``block`` stops the action. ``warn`` and ``pass`` let it run. Any other value is
treated as a block. No ``evaluation_id`` means Obsidian did not evaluate the
event (it answers ``pass`` with an explanatory ``message``), which
``on_not_evaluated`` decides.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from guardrail._settings import BLOCK_UNEVALUATED

DECISION_BLOCK = "block"
DECISION_WARN = "warn"
DECISION_PASS = "pass"
ALLOWING_DECISIONS = (DECISION_PASS, DECISION_WARN)
MAX_MESSAGE_CHARS = 300
MAX_FIELD_CHARS = 200


class DecisionError(Exception):
    """Obsidian answered 200 with a body that has no usable ``decision``. Surfaces as 502."""


@dataclass(frozen=True)
class Evaluation:
    decision: str
    evaluation_id: Optional[str]
    message: Optional[str]
    matched_policies: list = field(default_factory=list)

    @property
    def evaluated(self) -> bool:
        return self.evaluation_id is not None


def _text(value: object, limit: int) -> Optional[str]:
    return value.strip()[:limit] if isinstance(value, str) and value.strip() else None


def _matched_policies(value: object) -> list:
    policies = []
    for entry in value if isinstance(value, list) else []:
        if not isinstance(entry, dict):
            continue
        summary = {k: _text(entry.get(k), MAX_FIELD_CHARS) for k in ("id", "name", "action")}
        policies.append({k: v for k, v in summary.items() if v})
    return policies


def parse_response(data: dict) -> Evaluation:
    decision = data.get("decision")
    if not isinstance(decision, str) or not decision.strip():
        raise DecisionError("Obsidian response has no decision")
    return Evaluation(
        decision=decision.strip().lower(),
        evaluation_id=_text(data.get("evaluation_id"), MAX_FIELD_CHARS),
        message=_text(data.get("message"), MAX_MESSAGE_CHARS),
        matched_policies=_matched_policies(data.get("matched_policies")),
    )


def blocking_reason(evaluation: Evaluation, on_not_evaluated: str) -> Optional[str]:
    """Why the action must be blocked, or None to let it run."""
    if evaluation.decision == DECISION_BLOCK:
        return evaluation.message or _policy_names(evaluation) or "blocked by a Realtime Enforcement policy"
    if evaluation.decision not in ALLOWING_DECISIONS:
        return f"unrecognised decision {evaluation.decision[:MAX_FIELD_CHARS]!r}"
    if not evaluation.evaluated and on_not_evaluated == BLOCK_UNEVALUATED:
        return f"event was not evaluated: {evaluation.message or 'no reason given'}"
    return None


def _policy_names(evaluation: Evaluation) -> Optional[str]:
    names = [p["name"] for p in evaluation.matched_policies if p.get("name")]
    return f"violating policy {', '.join(names)}" if names else None


def summary(evaluation: Evaluation, stage: str, event_id: str, latency_ms: int, extra: Optional[dict] = None) -> dict:
    """Non-sensitive decision summary for the gateway trace. No prompt, argument or result content."""
    result = {
        "evaluated": evaluation.evaluated,
        "stage": stage,
        "decision": evaluation.decision,
        "evaluation_id": evaluation.evaluation_id,
        "event_id": event_id,
        "matched_policies": evaluation.matched_policies,
        "latency_ms": latency_ms,
    }
    if not evaluation.evaluated and evaluation.message:
        result["reason"] = evaluation.message
    result.update(extra or {})
    return result


def unchecked_summary(stage: str, reason: str) -> dict:
    return {"evaluated": False, "stage": stage, "reason": reason}
