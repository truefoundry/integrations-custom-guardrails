"""A stand-in for Entra ID and Microsoft Graph's Purview APIs, for tests and local runs without a tenant.

Serves the calls the wrapper makes, with the request validation and error shapes the real
services are documented to return:

    POST /{tenant}/oauth2/v2.0/token                                   client credentials grant
    GET  /v1.0/users/{upn-or-id}?$select=id
    GET  /v1.0/users?$filter=mail eq '<mail>'&$select=id
    POST /v1.0/users/{id}/dataSecurityAndGovernance/protectionScopes/compute
    POST /v1.0/users/{id}/dataSecurityAndGovernance/processContent

The fake "DLP policy" blocks uploadText and downloadText containing a Luhn-valid card number
or a US SSN, and only for the app registration FAKE_CLIENT_ID, like a Purview policy scoped to
one Entra app. Users cover the cases a real tenant produces (licensed, unlicensed, no policy,
offline policy, alias email). Graph permissions are checked against the token's roles.

Test harness controls live under /_fake/: reset, faults (status, body, delay, count),
policy-changed (new ETag), roles (permissions on the next token), stats (call counts and the
last processContent request).

Run from the integration root:  .venv/bin/uvicorn devtools.fake_graph:app --port 9000
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import time
import uuid
from collections import Counter
from dataclasses import dataclass
from typing import Optional
from urllib.parse import parse_qs

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

FAKE_TENANT_ID = "8f3c1a52-6d0e-4b7a-9c21-5e4f0d7b2a10"
FAKE_CLIENT_ID = "0c9d2e71-3b4a-4f58-8e6d-1a2b3c4d5e6f"
FAKE_CLIENT_SECRET = "fake-client-secret-for-local-tests-only"
GRANTED_ROLES = ("Content.Process.All", "ProtectionScopes.Compute.All", "User.Read.All")
TOKEN_LIFETIME_S = 3599
MAX_GRAPH_BODY_BYTES = 4 * 1024 * 1024
UPLOAD_TEXT = "uploadText"
DOWNLOAD_TEXT = "downloadText"
KNOWN_ACTIVITIES = {UPLOAD_TEXT, DOWNLOAD_TEXT, "uploadFile", "downloadFile"}
BLOCK_ACTION = {
    "@odata.type": "#microsoft.graph.restrictAccessAction",
    "action": "restrictAccess",
    "restrictionAction": "block",
}

CARD_CANDIDATE = re.compile(r"(?<!\d)(?:\d[ -]?){12,18}\d(?!\d)")
SSN_PATTERN = re.compile(r"(?<!\d)(?!000|666|9\d\d)\d{3}-(?!00)\d{2}-(?!0000)\d{4}(?!\d)")
MAIL_FILTER = re.compile(r"^mail eq '((?:[^']|'')*)'$")


@dataclass(frozen=True)
class FakeUser:
    object_id: str
    upn: str
    mail: str
    licensed: bool = True
    scope: str = "inline"  # inline | offline | none | block_all


USERS = (
    FakeUser("a1f0c3d2-0001-4c5e-9b7a-111111111111", "alice@contoso.example", "alice@contoso.example"),
    FakeUser("a1f0c3d2-0002-4c5e-9b7a-222222222222", "bob@contoso.example", "bob@contoso.example", scope="offline"),
    FakeUser("a1f0c3d2-0003-4c5e-9b7a-333333333333", "carol@contoso.example", "carol@contoso.example", scope="none"),
    FakeUser(
        "a1f0c3d2-0004-4c5e-9b7a-444444444444", "dave@contoso.example", "dave@contoso.example", licensed=False
    ),
    FakeUser("a1f0c3d2-0005-4c5e-9b7a-555555555555", "erin@contoso.onmicrosoft.example", "erin@contoso.example"),
    FakeUser(
        "a1f0c3d2-0006-4c5e-9b7a-666666666666", "mallory@contoso.example", "mallory@contoso.example", scope="block_all"
    ),
    FakeUser("a1f0c3d2-0007-4c5e-9b7a-777777777777", "ai-sponsor@contoso.example", "ai-sponsor@contoso.example"),
)


def luhn_valid(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        value = int(char)
        if index % 2 == 1:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total % 10 == 0


def contains_sensitive_info(text: str) -> bool:
    if SSN_PATTERN.search(text):
        return True
    for match in CARD_CANDIDATE.finditer(text):
        digits = re.sub(r"\D", "", match.group())
        if 13 <= len(digits) <= 19 and luhn_valid(digits):
            return True
    return False


class FakeState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.roles = set(GRANTED_ROLES)
        self.policy_version = 1
        self.tokens: dict[str, set] = {}
        self.faults: list[dict] = []
        self.calls: Counter = Counter()
        self.last: dict[str, dict] = {}

    @property
    def etag(self) -> str:
        return f'W/"policy-{self.policy_version}"'


def _endpoint_name(path: str) -> Optional[str]:
    if path.endswith("/oauth2/v2.0/token"):
        return "token"
    if path.endswith("/protectionScopes/compute"):
        return "compute"
    if path.endswith("/processContent"):
        return "process_content"
    if path.startswith("/v1.0/users"):
        return "users"
    return None


def _find_user(key: str) -> Optional[FakeUser]:
    lowered = key.lower()
    for user in USERS:
        if lowered in (user.object_id, user.upn.lower()):
            return user
    return None


def _graph_headers(request: Request) -> dict:
    headers = {"request-id": str(uuid.uuid4())}
    if request.headers.get("client-request-id"):
        headers["client-request-id"] = request.headers["client-request-id"]
    return headers


def _graph_error(request: Request, status: int, code: str, message: str) -> JSONResponse:
    headers = _graph_headers(request)
    body = {
        "error": {
            "code": code,
            "message": message,
            "innerError": {
                "date": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "request-id": headers["request-id"],
                "client-request-id": headers.get("client-request-id", ""),
            },
        }
    }
    return JSONResponse(status_code=status, content=body, headers=headers)


def _aad_error(status: int, error: str, description: str) -> JSONResponse:
    body = {
        "error": error,
        "error_description": f"{description}\r\nTrace ID: {uuid.uuid4()}\r\nCorrelation ID: {uuid.uuid4()}",
        "error_codes": [int(description.split(":")[0].replace("AADSTS", ""))],
    }
    return JSONResponse(status_code=status, content=body, headers={"x-ms-request-id": str(uuid.uuid4())})


def _b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).decode().rstrip("=")


def create_app(state: Optional[FakeState] = None) -> FastAPI:
    fake = state or FakeState()
    app = FastAPI(title="fake-graph")
    app.state.fake = fake

    @app.middleware("http")
    async def faults_and_counters(request: Request, call_next):
        endpoint = _endpoint_name(request.url.path)
        if endpoint is None:
            return await call_next(request)
        fake.calls[endpoint] += 1
        for fault in fake.faults:
            if fault.get("endpoint") != endpoint or fault.get("times", 1) == 0:
                continue
            if fault.get("times", 1) > 0:
                fault["times"] = fault.get("times", 1) - 1
            if fault.get("delay_ms"):
                await asyncio.sleep(fault["delay_ms"] / 1000)
            if "status" not in fault:
                break
            headers = {"request-id": str(uuid.uuid4()), **fault.get("headers", {})}
            if "json" in fault:
                return JSONResponse(status_code=fault["status"], content=fault["json"], headers=headers)
            return Response(status_code=fault["status"], content=fault.get("text", ""), headers=headers)
        return await call_next(request)

    def authorize(request: Request, role: str) -> Optional[JSONResponse]:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not token:
            return _graph_error(request, 401, "InvalidAuthenticationToken", "Access token is empty.")
        roles = fake.tokens.get(token)
        if roles is None:
            return _graph_error(request, 401, "InvalidAuthenticationToken", "Access token validation failure.")
        if role not in roles:
            return _graph_error(
                request, 403, "Authorization_RequestDenied", "Insufficient privileges to complete the operation."
            )
        return None

    @app.post("/{tenant_id}/oauth2/v2.0/token")
    async def token(tenant_id: str, request: Request) -> Response:
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        if tenant_id != FAKE_TENANT_ID:
            return _aad_error(400, "invalid_request", f"AADSTS90002: Tenant '{tenant_id}' not found.")
        if form.get("grant_type") != "client_credentials":
            return _aad_error(400, "unsupported_grant_type", "AADSTS70003: The app requested an unsupported grant type.")
        if form.get("client_id") != FAKE_CLIENT_ID:
            return _aad_error(
                400,
                "unauthorized_client",
                f"AADSTS700016: Application with identifier '{form.get('client_id')}' was not found in the directory.",
            )
        if form.get("client_secret") != FAKE_CLIENT_SECRET:
            return _aad_error(
                401,
                "invalid_client",
                "AADSTS7000215: Invalid client secret provided. Ensure the secret being sent in the request is "
                "the client secret value, not the client secret ID.",
            )
        scope = form.get("scope", "")
        if not scope.endswith("/.default"):
            return _aad_error(400, "invalid_scope", "AADSTS1002012: The provided value for scope is not valid.")
        claims = {
            "aud": scope[: -len("/.default")],
            "tid": tenant_id,
            "appid": FAKE_CLIENT_ID,
            "idtyp": "app",
            "roles": sorted(fake.roles),
            "exp": int(time.time()) + TOKEN_LIFETIME_S,
            "jti": str(uuid.uuid4()),
        }
        access_token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64(claims)}.fake-signature"
        fake.tokens[access_token] = set(fake.roles)
        return JSONResponse(
            {
                "token_type": "Bearer",
                "expires_in": TOKEN_LIFETIME_S,
                "ext_expires_in": TOKEN_LIFETIME_S,
                "access_token": access_token,
            },
            headers={"x-ms-request-id": str(uuid.uuid4())},
        )

    @app.get("/v1.0/users/{user_key}")
    async def get_user(user_key: str, request: Request) -> Response:
        denied = authorize(request, "User.Read.All")
        if denied:
            return denied
        user = _find_user(user_key)
        if user is None:
            return _graph_error(
                request,
                404,
                "Request_ResourceNotFound",
                f"Resource '{user_key}' does not exist or one of its queried reference-property objects are not present.",
            )
        return JSONResponse(
            {"@odata.context": "https://graph.microsoft.com/v1.0/$metadata#users(id)/$entity", "id": user.object_id},
            headers=_graph_headers(request),
        )

    @app.get("/v1.0/users")
    async def list_users(request: Request) -> Response:
        denied = authorize(request, "User.Read.All")
        if denied:
            return denied
        match = MAIL_FILTER.match(request.query_params.get("$filter", ""))
        if not match:
            return _graph_error(request, 400, "BadRequest", "Unsupported or invalid query filter clause.")
        mail = match.group(1).replace("''", "'").lower()
        found = [{"id": u.object_id} for u in USERS if u.mail.lower() == mail]
        return JSONResponse(
            {"@odata.context": "https://graph.microsoft.com/v1.0/$metadata#users(id)", "value": found},
            headers=_graph_headers(request),
        )

    def licensed_user(request: Request, user_id: str) -> tuple[Optional[FakeUser], Optional[JSONResponse]]:
        user = _find_user(user_id)
        if user is None:
            return None, _graph_error(request, 404, "Request_ResourceNotFound", f"User '{user_id}' was not found.")
        if not user.licensed:
            return None, _graph_error(
                request,
                401,
                "Unauthorized",
                "InsufficientServicePlans: the user does not have a service plan that includes this feature.",
            )
        return user, None

    def scope_entry(user: FakeUser, activities: list) -> dict:
        return {
            "activities": ",".join(activities),
            "executionMode": "evaluateOffline" if user.scope == "offline" else "evaluateInline",
            "locations": [{"@odata.type": "#microsoft.graph.policyLocationApplication", "value": FAKE_CLIENT_ID}],
            "policyActions": [dict(BLOCK_ACTION)] if user.scope == "block_all" else [],
        }

    @app.post("/v1.0/users/{user_id}/dataSecurityAndGovernance/protectionScopes/compute")
    async def compute(user_id: str, request: Request) -> Response:
        denied = authorize(request, "ProtectionScopes.Compute.All")
        if denied:
            return denied
        user, error = licensed_user(request, user_id)
        if error:
            return error
        try:
            body = json.loads(await request.body())
        except ValueError:
            body = None
        if not isinstance(body, dict) or not isinstance(body.get("activities"), str) or not body["activities"]:
            return _graph_error(request, 400, "BadRequest", "Invalid request body: activities is required.")
        requested = [a.strip() for a in body["activities"].split(",") if a.strip()]
        locations = body.get("locations") or []
        app_ids = {loc.get("value") for loc in locations if isinstance(loc, dict)}
        covered = [a for a in requested if a in (UPLOAD_TEXT, DOWNLOAD_TEXT)]
        scopes = []
        if user.scope != "none" and covered and (not app_ids or FAKE_CLIENT_ID in app_ids):
            scopes.append(scope_entry(user, covered))
        headers = {**_graph_headers(request), "ETag": fake.etag}
        return JSONResponse(
            {"@odata.context": "https://graph.microsoft.com/v1.0/$metadata#Collection(policyUserScope)", "value": scopes},
            headers=headers,
        )

    @app.post("/v1.0/users/{user_id}/dataSecurityAndGovernance/processContent")
    async def process_content(user_id: str, request: Request) -> Response:
        raw = await request.body()
        if len(raw) > MAX_GRAPH_BODY_BYTES:
            return _graph_error(request, 413, "RequestEntityTooLarge", "The request body exceeds 4 MB.")
        denied = authorize(request, "Content.Process.All")
        if denied:
            return denied
        user, error = licensed_user(request, user_id)
        if error:
            return error
        try:
            body = json.loads(raw)
        except ValueError:
            body = None
        content = body.get("contentToProcess") if isinstance(body, dict) else None
        problem = _validate_content_to_process(content)
        if problem:
            return _graph_error(request, 400, "BadRequest", problem)
        fake.last["process_content"] = {
            "headers": {
                "prefer": request.headers.get("prefer"),
                "if-none-match": request.headers.get("if-none-match"),
                "client-request-id": request.headers.get("client-request-id"),
            },
            "body": body,
        }

        processing_errors = [
            {"errorCode": "InvalidName", "message": "The provided data for Name is invalid."}
            for entry in content["contentEntries"]
            if not (isinstance(entry.get("name"), str) and entry["name"].strip())
        ]
        app_id = content["protectedAppMetadata"]["applicationLocation"].get("value")
        activity = content["activityMetadata"]["activity"]
        policy_applies = (
            user.scope != "none" and app_id == FAKE_CLIENT_ID and activity in (UPLOAD_TEXT, DOWNLOAD_TEXT)
        )
        inline = "evaluateinline" in (request.headers.get("prefer") or "").lower()
        if policy_applies and user.scope == "offline" and not inline:
            return Response(status_code=202, headers=_graph_headers(request))

        actions = []
        if policy_applies and not processing_errors:
            texts = [entry["content"]["data"] for entry in content["contentEntries"]]
            if user.scope == "block_all" or any(contains_sensitive_info(t) for t in texts):
                actions.append(dict(BLOCK_ACTION))
        state = "notModified" if request.headers.get("if-none-match") == fake.etag else "modified"
        return JSONResponse(
            {
                "@odata.context": "https://graph.microsoft.com/v1.0/$metadata#microsoft.graph.processContentResponse",
                "protectionScopeState": state,
                "policyActions": actions,
                "processingErrors": processing_errors,
            },
            headers=_graph_headers(request),
        )

    @app.post("/_fake/reset")
    async def reset() -> dict:
        fake.reset()
        return {"ok": True}

    @app.post("/_fake/faults")
    async def add_fault(request: Request) -> dict:
        fault = await request.json()
        fault.setdefault("times", 1)
        fake.faults.append(fault)
        return {"ok": True, "faults": len(fake.faults)}

    @app.post("/_fake/policy-changed")
    async def policy_changed() -> dict:
        fake.policy_version += 1
        return {"etag": fake.etag}

    @app.post("/_fake/roles")
    async def set_roles(request: Request) -> dict:
        fake.roles = set((await request.json()).get("roles", []))
        return {"roles": sorted(fake.roles)}

    @app.get("/_fake/stats")
    async def stats() -> dict:
        return {"calls": dict(fake.calls), "last": fake.last, "etag": fake.etag}

    return app


def _validate_content_to_process(content: object) -> Optional[str]:
    if not isinstance(content, dict):
        return "Invalid request body: contentToProcess is required."
    entries = content.get("contentEntries")
    if not isinstance(entries, list) or not entries:
        return "contentToProcess.contentEntries must be a non-empty collection."
    for entry in entries:
        if not isinstance(entry, dict) or not str(entry.get("@odata.type", "")).endswith("processConversationMetadata"):
            return "Unsupported content entry type."
        text = entry.get("content")
        if not isinstance(text, dict) or not isinstance(text.get("data"), str):
            return "contentEntries.content must be textContent with data."
        if not entry.get("identifier"):
            return "contentEntries.identifier is required."
    activity = (content.get("activityMetadata") or {}).get("activity")
    if activity not in KNOWN_ACTIVITIES:
        return "activityMetadata.activity is required."
    protected = content.get("protectedAppMetadata")
    if not isinstance(protected, dict) or not isinstance(protected.get("applicationLocation"), dict):
        return "protectedAppMetadata.applicationLocation is required."
    integrated = content.get("integratedAppMetadata")
    if not isinstance(integrated, dict) or not integrated.get("name"):
        return "integratedAppMetadata.name is required."
    return None


app = create_app()
