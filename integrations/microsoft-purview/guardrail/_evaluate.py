"""One Purview evaluation per guardrail call: user -> token -> protection scopes -> processContent -> verdict.

Follows the flow in Microsoft's agent-framework-purview processor:

* Scopes not cached for the user: call processContent inline straight away and compute
  scopes in parallel to warm the cache, so a cold request costs one round-trip, not two.
* Cached scopes, none covering this activity in this app: no policy applies, allow.
* Cached scopes, all offline: Purview evaluates asynchronously. Send processContent in the
  background and enforce only block actions already known from the scopes.
* Otherwise call processContent inline with the scopes' ETag. ``protectionScopeState:
  modified`` drops the cached scopes so the next request recomputes them.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import Optional

from guardrail._errors import WrapperError
from guardrail._graph_client import (
    SCOPE_STATE_MODIFIED,
    Credentials,
    Deadline,
    ProcessResult,
    access_token,
    cached_scopes,
    compute_scopes,
    forget_scopes,
    process_content,
    resolve_object_id,
    store_scopes,
)
from guardrail._identity import resolve_user
from guardrail._purview import (
    ACTIVITIES,
    combine_actions,
    describe_action,
    is_blocking,
    match_scopes,
    process_content_body,
)
from guardrail._settings import Endpoints, Settings, endpoints

log = logging.getLogger("purview-guardrails-tfy")

BACKGROUND_TIMEOUT_MS = 10_000
_background: set = set()


@dataclass(frozen=True)
class Outcome:
    verdict: bool
    message: Optional[str]
    summary: dict


class _Evaluation:
    def __init__(self, direction: str) -> None:
        self.started = time.monotonic()
        self.summary: dict = {"activity": ACTIVITIES[direction], "evaluated": False}

    def finish(self, verdict: bool, reason: str, message: Optional[str] = None) -> Outcome:
        self.summary["reason"] = reason
        self.summary["latency_ms"] = int((time.monotonic() - self.started) * 1000)
        return Outcome(verdict=verdict, message=None if verdict else message, summary=self.summary)


def _unresolved(run: _Evaluation, settings: Settings, detail: str) -> Outcome:
    if settings.on_unresolved_user == "allow":
        return run.finish(True, "unresolved_user")
    if settings.on_unresolved_user == "block":
        return run.finish(False, "unresolved_user", f"{settings.block_message} No Microsoft Entra user was found for this request.")
    raise WrapperError(
        500,
        "configuration_error",
        "unresolved_user",
        f"{detail}. Set default_user_id, or user_id_metadata_key for service traffic, or on_unresolved_user.",
    )


def _spawn(coro: object) -> None:
    task = asyncio.ensure_future(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def cancel_background() -> None:
    for task in list(_background):
        task.cancel()
    await asyncio.gather(*_background, return_exceptions=True)


async def _offline_process(
    object_id: str, body: dict, token: str, creds: Credentials, endpoints_: Endpoints, etag: Optional[str]
) -> None:
    try:
        result = await process_content(
            object_id, body, token, endpoints_, Deadline(BACKGROUND_TIMEOUT_MS), etag=etag, inline=False
        )
    except WrapperError as exc:
        log.warning("offline processContent failed: code=%s detail=%s", exc.code, exc.detail)
        return
    if result.scope_state == SCOPE_STATE_MODIFIED:
        forget_scopes(creds, endpoints_, object_id)


async def _first_evaluation(
    object_id: str, body: dict, token: str, creds: Credentials, endpoints_: Endpoints, deadline: Deadline
) -> ProcessResult:
    result, scopes = await asyncio.gather(
        process_content(object_id, body, token, endpoints_, deadline, etag=None, inline=True),
        compute_scopes(object_id, creds, token, endpoints_, deadline),
        return_exceptions=True,
    )
    if isinstance(result, BaseException):
        raise result
    if isinstance(scopes, WrapperError):
        log.warning("protectionScopes/compute failed, scopes not cached: code=%s detail=%s", scopes.code, scopes.detail)
    elif isinstance(scopes, BaseException):
        raise scopes
    else:
        store_scopes(creds, endpoints_, object_id, scopes)
    return result


async def evaluate(
    *,
    direction: str,
    text: str,
    user: dict,
    metadata: Optional[dict],
    settings: Settings,
    client_secret: str,
) -> Outcome:
    run = _Evaluation(direction)
    activity = ACTIVITIES[direction]
    if not text:
        return run.finish(True, "no_text")
    run.summary["content_chars"] = len(text)
    if len(text) > settings.max_content_chars:
        if settings.on_oversize == "error":
            raise WrapperError(
                413,
                "content_too_large",
                "content_too_large",
                f"content is {len(text)} characters; max_content_chars is {settings.max_content_chars}",
            )
        return run.finish(
            False, "oversize", f"{settings.block_message} The content exceeds max_content_chars and was not evaluated."
        )

    user_ref = resolve_user(user, metadata, settings)
    if user_ref is None:
        return _unresolved(run, settings, "no usable Microsoft Entra user on this request")
    run.summary["user_source"] = user_ref.source

    endpoints_ = endpoints()
    creds = Credentials(settings.tenant_id, settings.client_id, client_secret)
    deadline = Deadline(settings.timeout_ms)
    token = await access_token(creds, endpoints_, deadline)
    object_id = await resolve_object_id(user_ref, creds, token, endpoints_, deadline)
    if object_id is None:
        return _unresolved(run, settings, f"the {user_ref.source} user was not found in the Entra tenant")

    correlation_id = (metadata or {}).get(settings.correlation_id_metadata_key) if settings.correlation_id_metadata_key else None
    body = process_content_body(
        text=text,
        direction=direction,
        app_name=settings.app_name,
        client_id=settings.client_id,
        correlation_id=correlation_id,
    )

    scopes = cached_scopes(creds, endpoints_, object_id)
    if scopes is None:
        run.summary["scope_cache"] = "miss"
        run.summary["execution"] = "inline"
        result = await _first_evaluation(object_id, body, token, creds, endpoints_, deadline)
        actions = result.policy_actions
    else:
        run.summary["scope_cache"] = "hit"
        match = match_scopes(scopes.scopes, activity, settings.client_id)
        if not match.applies and not settings.always_evaluate_inline:
            return run.finish(True, "no_matching_scope")
        if match.offline and not settings.always_evaluate_inline:
            run.summary["execution"] = "offline"
            _spawn(_offline_process(object_id, body, token, creds, endpoints_, scopes.etag))
            blocking = [a for a in match.policy_actions if is_blocking(a)]
            run.summary["evaluated"] = True
            run.summary["policy_actions"] = [describe_action(a) for a in blocking]
            return run.finish(not blocking, "offline_scope", settings.block_message)
        run.summary["execution"] = "inline"
        result = await process_content(
            object_id, body, token, endpoints_, deadline, etag=scopes.etag, inline=True
        )
        if result.scope_state == SCOPE_STATE_MODIFIED:
            forget_scopes(creds, endpoints_, object_id)
        actions = combine_actions(result.policy_actions, match.policy_actions)

    run.summary["graph_request_id"] = result.request_id
    run.summary["scope_state"] = result.scope_state
    if result.deferred:
        log.warning("processContent deferred evaluation (HTTP 202/204) despite Prefer: evaluateInline")
        run.summary["deferred"] = True
        blocking = [a for a in actions if is_blocking(a)]
        run.summary["policy_actions"] = [describe_action(a) for a in blocking]
        return run.finish(not blocking, "deferred", settings.block_message)

    run.summary["evaluated"] = True
    run.summary["policy_actions"] = [describe_action(a) for a in actions]
    blocking = [a for a in actions if is_blocking(a)]
    return run.finish(not blocking, "evaluated", settings.block_message)


def log_outcome(rail: str, outcome: Outcome) -> None:
    summary = outcome.summary
    log.info(
        "%s verdict=%s reason=%s evaluated=%s actions=%s user_source=%s scope_cache=%s execution=%s "
        "latency_ms=%s graph_request_id=%s",
        rail,
        "allow" if outcome.verdict else "block",
        summary.get("reason"),
        summary.get("evaluated"),
        ",".join(summary.get("policy_actions") or []) or "none",
        summary.get("user_source", "-"),
        summary.get("scope_cache", "-"),
        summary.get("execution", "-"),
        summary.get("latency_ms"),
        summary.get("graph_request_id") or "-",
    )
