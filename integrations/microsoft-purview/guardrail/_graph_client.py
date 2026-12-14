"""Async Microsoft Graph client: app-only token, user lookup, protection scopes and processContent.

One pooled httpx client per process. Every call runs against a per-request ``Deadline`` so
the whole evaluation fits inside the gateway's guardrail timeout. Tokens, user ids and
protection scopes are cached in process memory; the token cache is keyed by a hash of the
client secret, so a request with a different secret never reuses another caller's token.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import os
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import quote, urlsplit

import httpx

from guardrail._errors import WrapperError, purview_error, purview_timeout
from guardrail._identity import UserRef
from guardrail._purview import compute_scopes_body
from guardrail._settings import Endpoints, is_guid

log = logging.getLogger("purview-guardrails-tfy")

USER_AGENT = f"tfy-purview-guardrail/{os.environ.get('BUILD_REF', 'unknown')}"
TOKEN_REFRESH_MARGIN_S = 300
USER_CACHE_TTL_S = 3600
USER_MISS_TTL_S = 300
# Microsoft recommends recomputing protection scopes at least hourly, sooner when processContent says they changed.
SCOPE_CACHE_TTL_S = 3600
CACHE_MAX_ENTRIES = 10_000
MAX_DETAIL_CHARS = 300
SCOPE_STATE_MODIFIED = "modified"

_client: Optional[httpx.AsyncClient] = None


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(follow_redirects=False, headers={"User-Agent": USER_AGENT})
    return _client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


class TtlCache:
    def __init__(self, max_entries: int = CACHE_MAX_ENTRIES) -> None:
        self._items: OrderedDict = OrderedDict()
        self._max_entries = max_entries

    def get(self, key: tuple) -> object:
        item = self._items.get(key)
        if item is None:
            return None
        expires_at, value = item
        if time.monotonic() >= expires_at:
            self._items.pop(key, None)
            return None
        self._items.move_to_end(key)
        return value

    def set(self, key: tuple, value: object, ttl_s: float) -> None:
        self._items[key] = (time.monotonic() + ttl_s, value)
        self._items.move_to_end(key)
        while len(self._items) > self._max_entries:
            self._items.popitem(last=False)

    def pop(self, key: tuple) -> None:
        self._items.pop(key, None)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)


_tokens = TtlCache()
_users = TtlCache()
_scopes = TtlCache()


def reset_state() -> None:
    _tokens.clear()
    _users.clear()
    _scopes.clear()


def cache_sizes() -> dict:
    return {"tokens": len(_tokens), "users": len(_users), "protection_scopes": len(_scopes)}


class Deadline:
    def __init__(self, timeout_ms: int) -> None:
        self.timeout_ms = timeout_ms
        self._expires_at = time.monotonic() + timeout_ms / 1000

    def remaining_s(self, operation: str) -> float:
        remaining = self._expires_at - time.monotonic()
        if remaining <= 0:
            raise purview_timeout(f"{operation}: out of time (timeout_ms={self.timeout_ms})")
        return remaining


@dataclass(frozen=True)
class Credentials:
    tenant_id: str
    client_id: str
    client_secret: str = field(repr=False)

    def scope_key(self, endpoints: Endpoints) -> tuple:
        return (endpoints.graph_url, self.tenant_id, self.client_id)

    def token_key(self, endpoints: Endpoints) -> tuple:
        secret_hash = hashlib.sha256(self.client_secret.encode()).hexdigest()
        return (endpoints.login_url, endpoints.graph_url, self.tenant_id, self.client_id, secret_hash)


@dataclass(frozen=True)
class ScopeSet:
    etag: Optional[str]
    scopes: list


@dataclass(frozen=True)
class ProcessResult:
    policy_actions: list
    scope_state: Optional[str]
    deferred: bool
    request_id: Optional[str]


def _trim(text: object) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= MAX_DETAIL_CHARS else flat[: MAX_DETAIL_CHARS - 3] + "..."


def _request_id(response: httpx.Response) -> Optional[str]:
    return (
        response.headers.get("request-id")
        or response.headers.get("x-ms-request-id")
        or response.headers.get("client-request-id")
    )


async def _send(method: str, url: str, deadline: Deadline, *, operation: str, **kwargs: object) -> httpx.Response:
    timeout = deadline.remaining_s(operation)
    try:
        return await asyncio.wait_for(get_client().request(method, url, timeout=timeout, **kwargs), timeout)
    except (asyncio.TimeoutError, httpx.TimeoutException) as exc:
        raise purview_timeout(f"{operation}: no answer within timeout_ms={deadline.timeout_ms}") from exc
    except httpx.HTTPError as exc:
        host = urlsplit(url).netloc
        raise purview_error("unreachable", f"{operation}: could not reach {host} ({type(exc).__name__})") from exc


def _json_dict(response: httpx.Response, operation: str) -> dict:
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise purview_error(
            "bad_response",
            f"{operation}: Graph returned HTTP {response.status_code} with a body that is not a JSON object",
            request_id=_request_id(response),
        )
    return data


def _graph_error_parts(response: httpx.Response) -> tuple[str, str]:
    try:
        body = response.json()
    except ValueError:
        return "", ""
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return "", ""
    return str(error.get("code") or ""), str(error.get("message") or "")


GRAPH_STATUS_ERRORS = {
    401: ("unauthorized", "Graph rejected the app token"),
    402: ("payment_required", "Purview pay-as-you-go billing is not enabled for this tenant"),
    403: ("forbidden", "the app is missing a Graph application permission or admin consent"),
    404: ("not_found", "Graph could not find the user"),
    413: ("too_large", "Graph rejected the request size"),
    429: ("throttled", "Graph throttled the request"),
}


def graph_error(response: httpx.Response, operation: str) -> WrapperError:
    status = response.status_code
    graph_code, message = _graph_error_parts(response)
    graph_detail = f"Graph {status}" + (f" {graph_code}" if graph_code else "") + (f": {_trim(message)}" if message else "")
    if status == 401 and "InsufficientServicePlans" in response.text:
        code, meaning = (
            "insufficient_service_plans",
            "the user has no licence that includes Purview for AI apps (Microsoft 365 E5 or E5 Compliance)",
        )
    elif status in GRAPH_STATUS_ERRORS:
        code, meaning = GRAPH_STATUS_ERRORS[status]
    elif status >= 500:
        code, meaning = "graph_unavailable", "Graph returned a server error"
    else:
        code, meaning = "graph_error", "Graph rejected the request"
    return purview_error(code, f"{operation}: {meaning} ({graph_detail})", request_id=_request_id(response))


def token_roles(token: str) -> list[str]:
    """Application permissions granted to the app, read from the token's ``roles`` claim. Not verified."""
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError, binascii.Error):
        return []
    roles = claims.get("roles") if isinstance(claims, dict) else None
    return sorted(r for r in roles if isinstance(r, str)) if isinstance(roles, list) else []


def _token_error(response: httpx.Response) -> WrapperError:
    try:
        body = response.json()
    except ValueError:
        body = {}
    body = body if isinstance(body, dict) else {}
    error = str(body.get("error") or "unknown_error")
    description_lines = str(body.get("error_description") or "").splitlines()
    description = description_lines[0] if description_lines else ""
    code = "token_rejected" if response.status_code in (400, 401, 403) else "token_unavailable"
    return purview_error(
        code,
        f"token: Entra rejected the client credentials (HTTP {response.status_code} {error}: {_trim(description)})",
        request_id=_request_id(response),
    )


def _expires_in(value: object) -> int:
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return 0


async def access_token(creds: Credentials, endpoints: Endpoints, deadline: Deadline) -> str:
    key = creds.token_key(endpoints)
    cached = _tokens.get(key)
    if isinstance(cached, str):
        return cached
    response = await _send(
        "POST",
        f"{endpoints.login_url}/{creds.tenant_id}/oauth2/v2.0/token",
        deadline,
        operation="token",
        data={
            "grant_type": "client_credentials",
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "scope": endpoints.graph_scope,
        },
    )
    if response.status_code != 200:
        raise _token_error(response)
    body = _json_dict(response, "token")
    token = body.get("access_token")
    if not isinstance(token, str) or not token:
        raise purview_error("bad_response", "token: Entra returned no access_token", request_id=_request_id(response))
    expires_in = _expires_in(body.get("expires_in"))
    if expires_in > TOKEN_REFRESH_MARGIN_S:
        _tokens.set(key, token, expires_in - TOKEN_REFRESH_MARGIN_S)
    log.info("graph token acquired: expires_in=%s roles=%s", expires_in, ",".join(token_roles(token)) or "none")
    return token


def forget_token(creds: Credentials, endpoints: Endpoints) -> None:
    _tokens.pop(creds.token_key(endpoints))


def _graph_headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}", "client-request-id": str(uuid.uuid4())}


async def _lookup_by_upn(upn: str, token: str, endpoints: Endpoints, deadline: Deadline) -> Optional[str]:
    response = await _send(
        "GET",
        f"{endpoints.graph_url}/users/{quote(upn, safe='@')}",
        deadline,
        operation="user lookup",
        params={"$select": "id"},
        headers=_graph_headers(token),
    )
    if response.status_code in (400, 404):
        return None
    if response.status_code != 200:
        raise graph_error(response, "user lookup")
    object_id = _json_dict(response, "user lookup").get("id")
    return object_id.lower() if is_guid(object_id) else None


async def _lookup_by_mail(mail: str, token: str, endpoints: Endpoints, deadline: Deadline) -> Optional[str]:
    """Alias domains: a TrueFoundry email can be a user's ``mail`` without being their UPN."""
    escaped = mail.replace("'", "''")
    response = await _send(
        "GET",
        f"{endpoints.graph_url}/users",
        deadline,
        operation="user lookup",
        params={"$filter": f"mail eq '{escaped}'", "$select": "id"},
        headers=_graph_headers(token),
    )
    if response.status_code != 200:
        raise graph_error(response, "user lookup")
    matches = _json_dict(response, "user lookup").get("value")
    if not isinstance(matches, list) or len(matches) != 1 or not isinstance(matches[0], dict):
        return None
    object_id = matches[0].get("id")
    return object_id.lower() if is_guid(object_id) else None


async def resolve_object_id(
    user: UserRef, creds: Credentials, token: str, endpoints: Endpoints, deadline: Deadline
) -> Optional[str]:
    if user.is_object_id:
        return user.value.lower()
    key = creds.scope_key(endpoints) + (user.value.lower(),)
    cached = _users.get(key)
    if isinstance(cached, str):
        return cached or None
    object_id = await _lookup_by_upn(user.value, token, endpoints, deadline)
    if object_id is None:
        object_id = await _lookup_by_mail(user.value, token, endpoints, deadline)
    _users.set(key, object_id or "", USER_CACHE_TTL_S if object_id else USER_MISS_TTL_S)
    return object_id


def cached_scopes(creds: Credentials, endpoints: Endpoints, object_id: str) -> Optional[ScopeSet]:
    cached = _scopes.get(creds.scope_key(endpoints) + (object_id,))
    return cached if isinstance(cached, ScopeSet) else None


def store_scopes(creds: Credentials, endpoints: Endpoints, object_id: str, scopes: ScopeSet) -> None:
    _scopes.set(creds.scope_key(endpoints) + (object_id,), scopes, SCOPE_CACHE_TTL_S)


def forget_scopes(creds: Credentials, endpoints: Endpoints, object_id: str) -> None:
    _scopes.pop(creds.scope_key(endpoints) + (object_id,))


async def compute_scopes(
    object_id: str, creds: Credentials, token: str, endpoints: Endpoints, deadline: Deadline
) -> ScopeSet:
    operation = "protectionScopes/compute"
    response = await _send(
        "POST",
        f"{endpoints.graph_url}/users/{object_id}/dataSecurityAndGovernance/protectionScopes/compute",
        deadline,
        operation=operation,
        json=compute_scopes_body(creds.client_id),
        headers=_graph_headers(token),
    )
    if response.status_code != 200:
        raise graph_error(response, operation)
    scopes = _json_dict(response, operation).get("value")
    if not isinstance(scopes, list):
        raise purview_error("bad_response", f"{operation}: no value list", request_id=_request_id(response))
    return ScopeSet(etag=response.headers.get("etag"), scopes=scopes)


def _describe_processing_errors(errors: list) -> str:
    parts = []
    for error in errors[:3]:
        if isinstance(error, dict):
            code = error.get("errorCode") or error.get("code") or error.get("type") or "error"
            parts.append(f"{code}: {_trim(error.get('message'))}")
        else:
            parts.append(_trim(error))
    return "; ".join(parts)


async def process_content(
    object_id: str,
    body: dict,
    token: str,
    endpoints: Endpoints,
    deadline: Deadline,
    *,
    etag: Optional[str],
    inline: bool,
) -> ProcessResult:
    operation = "processContent"
    headers = _graph_headers(token)
    if etag:
        headers["If-None-Match"] = etag
    if inline:
        headers["Prefer"] = "evaluateInline"
    response = await _send(
        "POST",
        f"{endpoints.graph_url}/users/{object_id}/dataSecurityAndGovernance/processContent",
        deadline,
        operation=operation,
        json=body,
        headers=headers,
    )
    request_id = _request_id(response)
    if response.status_code in (202, 204):
        return ProcessResult(policy_actions=[], scope_state=None, deferred=True, request_id=request_id)
    if response.status_code not in (200, 201):
        raise graph_error(response, operation)
    data = _json_dict(response, operation)
    errors = data.get("processingErrors") or []
    if errors and not isinstance(errors, list):
        errors = [errors]
    if errors:
        raise purview_error(
            "processing_error",
            f"{operation}: Purview could not evaluate the content ({_describe_processing_errors(errors)})",
            request_id=request_id,
        )
    actions = [a for a in data.get("policyActions") or [] if isinstance(a, dict)]
    state = data.get("protectionScopeState")
    return ProcessResult(
        policy_actions=actions,
        scope_state=state if isinstance(state, str) else None,
        deferred=False,
        request_id=request_id,
    )
