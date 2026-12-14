"""Graph request bodies and policy logic for Purview's Data Security and Governance APIs.

Shapes follow Microsoft's docs for ``protectionScopes/compute`` and ``processContent`` and
Microsoft's agent-framework-purview client, which is the reference consumer of these APIs.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Optional

ACTIVITIES = {"input": "uploadText", "output": "downloadText"}
SCOPE_ACTIVITIES = "uploadText,downloadText"
APPLICATION_LOCATION_TYPE = "microsoft.graph.policyLocationApplication"
OFFLINE_EXECUTION_MODE = "evaluateoffline"
BLOCK_ACCESS_ACTION = "blockaccess"
BLOCK_RESTRICTION = "block"
APP_VERSION = "1.0"
UNKNOWN = "Unknown"


def application_location(client_id: str) -> dict:
    return {"@odata.type": APPLICATION_LOCATION_TYPE, "value": client_id}


def compute_scopes_body(client_id: str) -> dict:
    return {"activities": SCOPE_ACTIVITIES, "locations": [application_location(client_id)]}


def process_content_body(
    *,
    text: str,
    direction: str,
    app_name: str,
    client_id: str,
    correlation_id: Optional[str],
) -> dict:
    """One conversation entry per guardrail call. ``name`` is required: without it Graph
    reports a processing error instead of evaluating, which would otherwise look like an allow."""
    entry_name = f"{app_name} {'prompt' if direction == 'input' else 'response'}"
    return {
        "contentToProcess": {
            "contentEntries": [
                {
                    "@odata.type": "microsoft.graph.processConversationMetadata",
                    "identifier": str(uuid.uuid4()),
                    "content": {"@odata.type": "microsoft.graph.textContent", "data": text},
                    "name": entry_name,
                    "correlationId": correlation_id or str(uuid.uuid4()),
                    "sequenceNumber": 0,
                    "isTruncated": False,
                }
            ],
            "activityMetadata": {"activity": ACTIVITIES[direction]},
            "deviceMetadata": {
                "operatingSystemSpecifications": {
                    "operatingSystemPlatform": UNKNOWN,
                    "operatingSystemVersion": UNKNOWN,
                }
            },
            "protectedAppMetadata": {
                "name": app_name,
                "version": APP_VERSION,
                "applicationLocation": application_location(client_id),
            },
            "integratedAppMetadata": {"name": app_name, "version": APP_VERSION},
        }
    }


@dataclass(frozen=True)
class ScopeMatch:
    applies: bool
    offline: bool
    policy_actions: list = field(default_factory=list)


def _activity_listed(scope: dict, activity: str) -> bool:
    listed = scope.get("activities")
    if not isinstance(listed, str):
        return False
    return activity.lower() in {a.strip().lower() for a in listed.split(",")}


def _location_matches(scope: dict, client_id: str) -> bool:
    """Microsoft's docs show scope locations both with and without ``@odata.type``; the value must match."""
    locations = scope.get("locations")
    if not isinstance(locations, list):
        return False
    for location in locations:
        if not isinstance(location, dict) or not isinstance(location.get("value"), str):
            continue
        data_type = location.get("@odata.type")
        type_ok = data_type is None or (
            isinstance(data_type, str) and data_type.lower().endswith("policylocationapplication")
        )
        if type_ok and location["value"].strip().lower() == client_id.lower():
            return True
    return False


def match_scopes(scopes: list, activity: str, client_id: str) -> ScopeMatch:
    """Whether any policy scope covers this activity in this app, and how to evaluate it.

    Only an explicitly offline scope skips inline evaluation. ``executionMode`` is an evolvable
    enum, so a missing or unknown value is treated as inline (fail closed), as Microsoft does.
    """
    applies = False
    any_inline = False
    actions: list = []
    for scope in scopes:
        if not isinstance(scope, dict):
            continue
        if not (_activity_listed(scope, activity) and _location_matches(scope, client_id)):
            continue
        applies = True
        mode = scope.get("executionMode")
        if not (isinstance(mode, str) and mode.lower() == OFFLINE_EXECUTION_MODE):
            any_inline = True
        actions.extend(a for a in scope.get("policyActions") or [] if isinstance(a, dict))
    return ScopeMatch(applies=applies, offline=applies and not any_inline, policy_actions=actions)


def is_blocking(action: dict) -> bool:
    """``restrictAccess`` alone is not a block: its ``restrictionAction`` may be audit, warn or allow."""
    name = action.get("action")
    restriction = action.get("restrictionAction")
    return (isinstance(name, str) and name.lower() == BLOCK_ACCESS_ACTION) or (
        isinstance(restriction, str) and restriction.lower() == BLOCK_RESTRICTION
    )


def combine_actions(*action_lists: list) -> list:
    combined: dict[tuple, dict] = {}
    for actions in action_lists:
        for action in actions:
            combined.setdefault((action.get("action"), action.get("restrictionAction")), action)
    return list(combined.values())


def describe_action(action: dict) -> str:
    name = str(action.get("action") or "unknown")
    restriction = action.get("restrictionAction")
    return f"{name}:{restriction}" if restriction else name
