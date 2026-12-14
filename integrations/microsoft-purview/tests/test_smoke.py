"""Wrapper tests against the in-process fake Entra/Graph (devtools/fake_graph.py).

Every rail call goes through the real wrapper code path (auth, config, identity, token,
user lookup, protection scopes, processContent) with Graph served by httpx.ASGITransport.
Outbound network is blocked by conftest.py.
"""

from __future__ import annotations

import logging
import time

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from devtools.fake_graph import (
    FAKE_CLIENT_ID,
    FAKE_CLIENT_SECRET,
    FAKE_TENANT_ID,
    USERS,
    FakeState,
    contains_sensitive_info,
    create_app,
)
from guardrail import _graph_client
from guardrail._content import input_text, output_text
from guardrail._graph_client import Credentials, TtlCache
from guardrail._purview import is_blocking, match_scopes
from guardrail._settings import DEFAULT_BLOCK_MESSAGE

CARD = "4111 1111 1111 1111"
SSN = "123-45-6789"
NOT_A_CARD = "4111 1111 1111 1112"
BENIGN = "What is the capital of France?"
AUTH = {"Authorization": f"Bearer {FAKE_CLIENT_SECRET}"}
ALICE = "alice@contoso.example"
SPONSOR_ID = next(u.object_id for u in USERS if u.upn == "ai-sponsor@contoso.example")


@pytest.fixture(scope="module")
def client():
    with TestClient(main.app) as test_client:
        yield test_client


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("PURVIEW_LOGIN_URL", "PURVIEW_GRAPH_URL", "PURVIEW_ALLOW_INSECURE_URLS", "LOG_PAYLOADS"):
        monkeypatch.delenv(name, raising=False)
    _graph_client.reset_state()


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeState:
    state = FakeState()
    graph = httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(state)), follow_redirects=False)
    monkeypatch.setattr(_graph_client, "_client", graph)
    return state


def human(slug: str = ALICE) -> dict:
    return {"subjectId": "u-1", "subjectSlug": slug, "subjectType": "user", "tenantName": "acme", "teams": []}


def virtual_account(email: str = "") -> dict:
    user = {"subjectId": "va-1", "subjectSlug": "billing-bot", "subjectType": "virtualaccount", "tenantName": "acme"}
    if email:
        user["emailForExternalIdentity"] = email
    return user


def gateway_config(nested: bool = True, **overrides: object) -> dict:
    options = {"tenant_id": FAKE_TENANT_ID, "client_id": FAKE_CLIENT_ID, **overrides}
    options = {k: v for k, v in options.items() if v is not None}
    if not nested:
        return options
    return {"url": "https://wrapper.example/dlp-input", "headers": {}, "config": options}


def input_body(text: str = BENIGN, *, messages: object = None, user: object = None, metadata: object = None, **cfg):
    return {
        "requestBody": {"model": "openai-main/gpt-4o", "messages": messages or [{"role": "user", "content": text}]},
        "config": gateway_config(**cfg),
        "context": {"user": user or human(), "metadata": metadata or {}},
    }


def output_body(response_body: dict, *, user: object = None, **cfg) -> dict:
    return {
        "requestBody": {"model": "openai-main/gpt-4o", "messages": [{"role": "user", "content": BENIGN}]},
        "responseBody": response_body,
        "config": gateway_config(**cfg),
        "context": {"user": user or human(), "metadata": {}},
    }


def chat_response(text: str) -> dict:
    return {"choices": [{"index": 0, "message": {"role": "assistant", "content": text}, "finish_reason": "stop"}]}


def post_input(client: TestClient, body: dict, headers: object = None) -> httpx.Response:
    return client.post("/dlp-input", json=body, headers=AUTH if headers is None else headers)


def post_output(client: TestClient, body: dict) -> httpx.Response:
    return client.post("/dlp-output", json=body, headers=AUTH)


# --- service surface -------------------------------------------------------------------------


def test_health(client: TestClient) -> None:
    assert client.get("/").json() == {"status": "ok"}
    assert client.get("/health").json() == {"status": "ok"}


def test_debug_loaded_config_is_non_secret(client: TestClient) -> None:
    body = client.get("/debug/loaded-config").json()
    assert body["routes"] == {"llm_input": ["/dlp-input"], "llm_output": ["/dlp-output"]}
    assert body["endpoints"] == {
        "login_url": "https://login.microsoftonline.com",
        "graph_url": "https://graph.microsoft.com/v1.0",
    }
    assert body["insecure_urls_allowed"] is False
    assert FAKE_CLIENT_SECRET not in str(body)


@pytest.mark.parametrize("path", ["/dlp-input", "/dlp-output"])
def test_missing_bearer_is_401_without_graph_calls(client: TestClient, fake: FakeState, path: str) -> None:
    body = output_body(chat_response(BENIGN)) if path == "/dlp-output" else input_body()
    response = client.post(path, json=body)
    assert response.status_code == 401
    assert "client secret" in response.json()["detail"]
    assert sum(fake.calls.values()) == 0


def test_malformed_payload_is_422_without_echo(client: TestClient) -> None:
    response = client.post("/dlp-input", json={"requestBody": "ECHO-CANARY", "context": {}}, headers=AUTH)
    assert response.status_code == 422
    assert response.json()["error"] == "invalid_payload"
    assert "ECHO-CANARY" not in response.text


# --- configuration ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"tenant_id": None}, "tenant_id is required"),
        ({"client_id": "not-a-guid"}, "client_id must be a GUID"),
        ({"timeout_ms": True}, "timeout_ms must be an integer"),
        ({"timeout_ms": 50}, "timeout_ms must be between"),
        ({"scan": "everything"}, "scan must be one of"),
        ({"on_unresolved_user": "ignore"}, "on_unresolved_user must be one of"),
        ({"default_user_id": "not an id"}, "default_user_id must be"),
        ({"user_id_metadata_key": "bad key!"}, "user_id_metadata_key must be"),
        ({"always_evaluate_inline": "sometimes"}, "always_evaluate_inline must be true or false"),
        ({"max_content_chars": 0}, "max_content_chars must be between"),
    ],
)
def test_bad_config_is_500(client: TestClient, fake: FakeState, overrides: dict, fragment: str) -> None:
    response = post_input(client, input_body(**overrides))
    assert response.status_code == 500
    assert response.json()["error"] == "configuration_error"
    assert fragment in response.json()["detail"]
    assert sum(fake.calls.values()) == 0


def test_flat_config_without_nesting(client: TestClient, fake: FakeState) -> None:
    body = input_body()
    body["config"] = gateway_config(nested=False)
    response = post_input(client, body)
    assert response.status_code == 200
    assert response.json()["verdict"] is True


def test_http_graph_url_needs_explicit_opt_in(client: TestClient, fake: FakeState, monkeypatch) -> None:
    monkeypatch.setenv("PURVIEW_GRAPH_URL", "http://127.0.0.1:9/v1.0")
    response = post_input(client, input_body())
    assert response.status_code == 500
    assert "must use https" in response.json()["detail"]
    monkeypatch.setenv("PURVIEW_ALLOW_INSECURE_URLS", "true")
    assert client.get("/debug/loaded-config").json()["endpoints"]["graph_url"] == "http://127.0.0.1:9/v1.0"


# --- verdicts --------------------------------------------------------------------------------


def test_benign_prompt_is_allowed(client: TestClient, fake: FakeState) -> None:
    response = post_input(client, input_body(BENIGN))
    assert response.status_code == 200
    body = response.json()
    assert body["verdict"] is True
    assert body["message"] is None
    summary = body["purview"]
    assert summary["activity"] == "uploadText"
    assert summary["evaluated"] is True
    assert summary["reason"] == "evaluated"
    assert summary["policy_actions"] == []
    assert summary["user_source"] == "subject_slug"
    assert summary["scope_cache"] == "miss"
    assert summary["graph_request_id"]


def test_card_number_in_prompt_is_blocked(client: TestClient, fake: FakeState) -> None:
    body = post_input(client, input_body(f"Charge my card {CARD} please")).json()
    assert body["verdict"] is False
    assert body["message"] == DEFAULT_BLOCK_MESSAGE
    assert body["purview"]["policy_actions"] == ["restrictAccess:block"]


def test_custom_block_message(client: TestClient, fake: FakeState) -> None:
    body = post_input(client, input_body(f"SSN {SSN}", block_message="Contains regulated data.")).json()
    assert body == {**body, "verdict": False, "message": "Contains regulated data."}


def test_luhn_invalid_digits_are_allowed(client: TestClient, fake: FakeState) -> None:
    assert post_input(client, input_body(f"Order number {NOT_A_CARD}")).json()["verdict"] is True


def test_scan_all_covers_earlier_messages_and_last_user_does_not(client: TestClient, fake: FakeState) -> None:
    messages = [
        {"role": "user", "content": f"My SSN is {SSN}"},
        {"role": "assistant", "content": "Noted."},
        {"role": "user", "content": BENIGN},
    ]
    assert post_input(client, input_body(messages=messages)).json()["verdict"] is False
    assert post_input(client, input_body(messages=messages, scan="last_user")).json()["verdict"] is True


def test_tool_call_arguments_are_scanned(client: TestClient, fake: FakeState) -> None:
    messages = [
        {"role": "user", "content": "Pay the invoice"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": "pay", "arguments": f'{{"card": "{CARD}"}}'}}
            ],
        },
    ]
    assert post_input(client, input_body(messages=messages)).json()["verdict"] is False


def test_text_parts_are_scanned_and_images_ignored(client: TestClient, fake: FakeState) -> None:
    parts = [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "text", "text": f"card {CARD}"},
    ]
    assert post_input(client, input_body(messages=[{"role": "user", "content": parts}])).json()["verdict"] is False


def test_image_only_prompt_skips_purview(client: TestClient, fake: FakeState) -> None:
    parts = [{"type": "image_url", "image_url": {"url": "https://example.com/cat.png"}}]
    body = post_input(client, input_body(messages=[{"role": "user", "content": parts}])).json()
    assert body["verdict"] is True
    assert body["purview"]["reason"] == "no_text"
    assert sum(fake.calls.values()) == 0


def test_anthropic_system_prompt_is_scanned(client: TestClient, fake: FakeState) -> None:
    body = input_body()
    body["requestBody"] = {"model": "anthropic/claude", "system": f"Customer SSN: {SSN}", "messages": [
        {"role": "user", "content": [{"type": "text", "text": BENIGN}]}
    ]}
    assert post_input(client, body).json()["verdict"] is False


def test_responses_api_input_is_scanned(client: TestClient, fake: FakeState) -> None:
    body = input_body()
    body["requestBody"] = {"model": "openai-main/gpt-4o", "input": [
        {"role": "user", "content": [{"type": "input_text", "text": f"card {CARD}"}]}
    ]}
    assert post_input(client, body).json()["verdict"] is False


def test_benign_response_is_allowed(client: TestClient, fake: FakeState) -> None:
    body = post_output(client, output_body(chat_response("Paris."))).json()
    assert body["verdict"] is True
    assert body["purview"]["activity"] == "downloadText"


@pytest.mark.parametrize(
    "response_body",
    [
        chat_response(f"The SSN on file is {SSN}"),
        {"choices": [{"index": 0, "text": f"card {CARD}"}]},
        {"content": [{"type": "text", "text": f"card {CARD}"}], "role": "assistant"},
        {"output": [{"type": "message", "content": [{"type": "output_text", "text": f"SSN {SSN}"}]}]},
    ],
    ids=["chat", "completions", "anthropic", "responses"],
)
def test_sensitive_response_is_blocked(client: TestClient, fake: FakeState, response_body: dict) -> None:
    body = post_output(client, output_body(response_body)).json()
    assert body["verdict"] is False
    assert body["purview"]["activity"] == "downloadText"


# --- request shape sent to Graph ---------------------------------------------------------


def test_process_content_request_shape(client: TestClient, fake: FakeState) -> None:
    post_input(client, input_body(BENIGN, app_name="Acme Assistant"))
    first = fake.last["process_content"]
    assert first["headers"]["prefer"] == "evaluateInline"
    assert first["headers"]["if-none-match"] is None
    assert first["headers"]["client-request-id"]
    content = first["body"]["contentToProcess"]
    entry = content["contentEntries"][0]
    assert entry["name"] == "Acme Assistant prompt"
    assert entry["content"] == {"@odata.type": "microsoft.graph.textContent", "data": BENIGN}
    assert entry["@odata.type"] == "microsoft.graph.processConversationMetadata"
    assert content["activityMetadata"] == {"activity": "uploadText"}
    assert content["protectedAppMetadata"]["applicationLocation"] == {
        "@odata.type": "microsoft.graph.policyLocationApplication",
        "value": FAKE_CLIENT_ID,
    }
    assert content["integratedAppMetadata"] == {"name": "Acme Assistant", "version": "1.0"}

    post_input(client, input_body(BENIGN))
    assert fake.last["process_content"]["headers"]["if-none-match"] == fake.etag


def test_correlation_id_from_metadata(client: TestClient, fake: FakeState) -> None:
    body = input_body(metadata={"conversation_id": "conv-42"}, correlation_id_metadata_key="conversation_id")
    post_input(client, body)
    entry = fake.last["process_content"]["body"]["contentToProcess"]["contentEntries"][0]
    assert entry["correlationId"] == "conv-42"


# --- caching ---------------------------------------------------------------------------------


def test_token_user_and_scopes_are_cached(client: TestClient, fake: FakeState) -> None:
    for _ in range(4):
        assert post_input(client, input_body()).status_code == 200
    assert fake.calls["token"] == 1
    assert fake.calls["users"] == 1
    assert fake.calls["compute"] == 1
    assert fake.calls["process_content"] == 4


def test_token_cache_is_keyed_by_secret(client: TestClient, fake: FakeState) -> None:
    assert post_input(client, input_body()).status_code == 200
    response = post_input(client, input_body(), headers={"Authorization": "Bearer someone-elses-guess"})
    assert response.status_code == 502
    assert response.json()["code"] == "token_rejected"
    assert "AADSTS7000215" in response.json()["detail"]


def test_policy_change_invalidates_cached_scopes(client: TestClient, fake: FakeState) -> None:
    post_input(client, input_body())
    post_input(client, input_body())
    assert fake.calls["compute"] == 1
    fake.policy_version += 1
    body = post_input(client, input_body()).json()
    assert body["purview"]["scope_state"] == "modified"
    post_input(client, input_body())
    assert fake.calls["compute"] == 2


# --- identity --------------------------------------------------------------------------------


def test_virtual_account_uses_external_identity(client: TestClient, fake: FakeState) -> None:
    body = post_input(client, input_body(user=virtual_account(ALICE))).json()
    assert body["verdict"] is True
    assert body["purview"]["user_source"] == "external_identity"


def test_virtual_account_without_identity_is_500_by_default(client: TestClient, fake: FakeState) -> None:
    response = post_input(client, input_body(user=virtual_account()))
    assert response.status_code == 500
    assert response.json()["code"] == "unresolved_user"
    assert sum(fake.calls.values()) == 0


def test_metadata_identity_is_opt_in(client: TestClient, fake: FakeState) -> None:
    metadata = {"end_user": ALICE}
    assert post_input(client, input_body(user=virtual_account(), metadata=metadata)).status_code == 500
    body = post_input(
        client, input_body(user=virtual_account(), metadata=metadata, user_id_metadata_key="end_user")
    ).json()
    assert body["purview"]["user_source"] == "metadata"


def test_human_caller_cannot_switch_identity_through_metadata(client: TestClient, fake: FakeState) -> None:
    body = post_input(
        client,
        input_body(metadata={"end_user": "mallory@contoso.example"}, user_id_metadata_key="end_user"),
    ).json()
    assert body["verdict"] is True
    assert body["purview"]["user_source"] == "subject_slug"


def test_default_user_object_id_skips_lookup(client: TestClient, fake: FakeState) -> None:
    body = post_input(client, input_body(user=virtual_account(), default_user_id=SPONSOR_ID)).json()
    assert body["verdict"] is True
    assert body["purview"]["user_source"] == "default"
    assert fake.calls["users"] == 0


def test_alias_email_resolves_through_mail_filter(client: TestClient, fake: FakeState) -> None:
    body = post_input(client, input_body(user=human("erin@contoso.example"))).json()
    assert body["verdict"] is True
    assert fake.calls["users"] == 2


@pytest.mark.parametrize(
    ("policy", "status", "verdict"), [("error", 500, None), ("block", 200, False), ("allow", 200, True)]
)
def test_unknown_user_follows_on_unresolved_user(
    client: TestClient, fake: FakeState, policy: str, status: int, verdict: object
) -> None:
    response = post_input(client, input_body(user=human("ghost@contoso.example"), on_unresolved_user=policy))
    assert response.status_code == status
    if verdict is not None:
        assert response.json()["verdict"] is verdict
        assert response.json()["purview"]["reason"] == "unresolved_user"


# --- protection scopes -----------------------------------------------------------------------


def test_user_without_policy_skips_process_content_once_scopes_are_cached(client: TestClient, fake: FakeState) -> None:
    carol = human("carol@contoso.example")
    assert post_input(client, input_body(f"card {CARD}", user=carol)).json()["verdict"] is True
    body = post_input(client, input_body(f"card {CARD}", user=carol)).json()
    assert body["verdict"] is True
    assert body["purview"]["reason"] == "no_matching_scope"
    assert fake.calls["process_content"] == 1


def test_always_evaluate_inline_ignores_scope_shortcuts(client: TestClient, fake: FakeState) -> None:
    carol = human("carol@contoso.example")
    post_input(client, input_body(user=carol, always_evaluate_inline=True))
    post_input(client, input_body(user=carol, always_evaluate_inline=True))
    assert fake.calls["process_content"] == 2


def test_offline_scope_evaluates_in_background(client: TestClient, fake: FakeState) -> None:
    bob = human("bob@contoso.example")
    first = post_input(client, input_body(f"card {CARD}", user=bob)).json()
    assert first["verdict"] is False
    second = post_input(client, input_body(f"card {CARD}", user=bob)).json()
    assert second["verdict"] is True
    assert second["purview"]["reason"] == "offline_scope"
    deadline = time.monotonic() + 2
    while fake.calls["process_content"] < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert fake.calls["process_content"] == 2
    assert fake.last["process_content"]["headers"]["prefer"] is None


def test_scope_level_block_action_is_enforced(client: TestClient, fake: FakeState) -> None:
    mallory = human("mallory@contoso.example")
    assert post_input(client, input_body(user=mallory)).json()["verdict"] is False
    body = post_input(client, input_body(user=mallory)).json()
    assert body["verdict"] is False
    assert body["purview"]["scope_cache"] == "hit"


# --- Graph and Entra failures ------------------------------------------------------------


def add_fault(fake: FakeState, **fault: object) -> None:
    fault.setdefault("times", 1)
    fake.faults.append(fault)


def test_unlicensed_user_is_502(client: TestClient, fake: FakeState) -> None:
    response = post_input(client, input_body(user=human("dave@contoso.example")))
    assert response.status_code == 502
    assert response.json()["code"] == "insufficient_service_plans"
    assert response.json()["graph_request_id"]


@pytest.mark.parametrize(
    ("status", "code"),
    [(402, "payment_required"), (429, "throttled"), (503, "graph_unavailable"), (500, "graph_unavailable"),
     (400, "graph_error")],
)
def test_process_content_errors_map_to_502(client: TestClient, fake: FakeState, status: int, code: str) -> None:
    add_fault(fake, endpoint="process_content", status=status, json={"error": {"code": "X", "message": "nope"}})
    response = post_input(client, input_body())
    assert response.status_code == 502
    assert response.json()["code"] == code


def test_missing_permission_is_502_forbidden(client: TestClient, fake: FakeState) -> None:
    fake.roles = {"User.Read.All", "ProtectionScopes.Compute.All"}
    response = post_input(client, input_body())
    assert response.status_code == 502
    assert response.json()["code"] == "forbidden"
    assert "Insufficient privileges" in response.json()["detail"]


def test_token_rejected_by_graph_is_replaced_and_retried(client: TestClient, fake: FakeState) -> None:
    assert post_input(client, input_body()).status_code == 200
    fake.tokens.clear()
    response = post_input(client, input_body())
    assert response.status_code == 200
    assert response.json()["verdict"] is True
    assert fake.calls["token"] == 2


def test_token_from_before_admin_consent_is_replaced_on_next_request(client: TestClient, fake: FakeState) -> None:
    fake.roles = {"User.Read.All", "ProtectionScopes.Compute.All"}
    assert post_input(client, input_body()).json()["code"] == "forbidden"
    fake.roles = {"User.Read.All", "ProtectionScopes.Compute.All", "Content.Process.All"}
    assert post_input(client, input_body()).status_code == 200
    assert fake.calls["token"] == 2


def test_processing_errors_never_look_like_an_allow(client: TestClient, fake: FakeState) -> None:
    add_fault(
        fake,
        endpoint="process_content",
        status=200,
        json={"policyActions": [], "processingErrors": [{"errorCode": "InvalidName", "message": "Name is invalid."}]},
    )
    response = post_input(client, input_body())
    assert response.status_code == 502
    assert response.json()["code"] == "processing_error"
    assert "InvalidName" in response.json()["detail"]


def test_deferred_evaluation_allows_and_says_so(client: TestClient, fake: FakeState) -> None:
    add_fault(fake, endpoint="process_content", status=202, text="")
    body = post_input(client, input_body()).json()
    assert body["verdict"] is True
    assert body["purview"]["reason"] == "deferred"
    assert body["purview"]["evaluated"] is False


def test_non_json_body_is_502(client: TestClient, fake: FakeState) -> None:
    add_fault(fake, endpoint="process_content", status=200, text="<html>gateway</html>")
    response = post_input(client, input_body())
    assert response.status_code == 502
    assert response.json()["code"] == "bad_response"


def test_slow_graph_is_504(client: TestClient, fake: FakeState) -> None:
    add_fault(fake, endpoint="process_content", delay_ms=900)
    started = time.monotonic()
    response = post_input(client, input_body(timeout_ms=500))
    assert response.status_code == 504
    assert response.json()["code"] == "timeout"
    assert time.monotonic() - started < 0.85


@pytest.mark.parametrize(
    ("config", "fault", "code"),
    [
        ({"tenant_id": "00000000-0000-4000-8000-000000000000"}, None, "token_rejected"),
        ({"client_id": "00000000-0000-4000-8000-000000000000"}, None, "token_rejected"),
        ({}, {"endpoint": "token", "status": 503, "json": {"error": "temporarily_unavailable"}}, "token_unavailable"),
    ],
)
def test_token_failures_are_502(client: TestClient, fake: FakeState, config: dict, fault: object, code: str) -> None:
    if fault:
        add_fault(fake, **fault)
    response = post_input(client, input_body(**config))
    assert response.status_code == 502
    assert response.json()["code"] == code


def test_compute_failure_on_first_call_does_not_fail_the_request(client: TestClient, fake: FakeState) -> None:
    add_fault(fake, endpoint="compute", status=500, json={"error": {"code": "InternalServerError"}})
    assert post_input(client, input_body()).json()["verdict"] is True
    assert post_input(client, input_body()).json()["purview"]["scope_cache"] == "miss"


def test_unreachable_graph_is_502(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    monkeypatch.setattr(_graph_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(refuse)))
    response = post_input(client, input_body())
    assert response.status_code == 502
    assert response.json()["code"] == "unreachable"


# --- size limit ------------------------------------------------------------------------------


def test_oversize_content_is_blocked_without_calling_purview(client: TestClient, fake: FakeState) -> None:
    body = post_input(client, input_body("x" * 2_000, max_content_chars=1_000)).json()
    assert body["verdict"] is False
    assert body["purview"]["reason"] == "oversize"
    assert sum(fake.calls.values()) == 0


def test_oversize_content_can_be_an_error(client: TestClient, fake: FakeState) -> None:
    response = post_input(client, input_body("x" * 2_000, max_content_chars=1_000, on_oversize="error"))
    assert response.status_code == 413
    assert response.json()["code"] == "content_too_large"


# --- logging ---------------------------------------------------------------------------------


def test_logs_never_contain_secret_prompt_or_identity(
    client: TestClient, fake: FakeState, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_PAYLOADS", "true")
    caplog.set_level(logging.INFO)
    post_input(client, input_body(f"card {CARD} {BENIGN}"))
    post_output(client, output_body(chat_response(f"SSN {SSN}")))
    post_input(client, input_body(user=human("dave@contoso.example")))
    post_input(client, input_body(), headers={"Authorization": "Bearer wrong-secret-canary"})
    logs = caplog.text
    assert "dlp-input verdict=block" in logs
    assert "dlp-output verdict=block" in logs
    assert "incoming payload" in logs
    for leak in (FAKE_CLIENT_SECRET, "wrong-secret-canary", CARD, SSN, BENIGN, ALICE, "dave@contoso.example"):
        assert leak not in logs, leak


# --- pure helpers ----------------------------------------------------------------------------


def scope(**overrides: object) -> dict:
    base = {
        "activities": "uploadText,downloadText",
        "executionMode": "evaluateInline",
        "locations": [{"@odata.type": "#microsoft.graph.policyLocationApplication", "value": FAKE_CLIENT_ID}],
        "policyActions": [],
    }
    return {**base, **overrides}


def test_match_scopes() -> None:
    assert match_scopes([scope()], "uploadText", FAKE_CLIENT_ID).applies
    assert match_scopes([scope(locations=[{"value": FAKE_CLIENT_ID.upper()}])], "uploadText", FAKE_CLIENT_ID).applies
    assert not match_scopes([scope(activities="uploadFile")], "uploadText", FAKE_CLIENT_ID).applies
    assert not match_scopes([scope(locations=[{"value": "other"}])], "uploadText", FAKE_CLIENT_ID).applies
    other_type = [{"@odata.type": "#microsoft.graph.policyLocationDomain", "value": FAKE_CLIENT_ID}]
    assert not match_scopes([scope(locations=other_type)], "uploadText", FAKE_CLIENT_ID).applies
    assert match_scopes([scope(executionMode="evaluateOffline")], "uploadText", FAKE_CLIENT_ID).offline
    assert not match_scopes([scope(executionMode="somethingNew")], "uploadText", FAKE_CLIENT_ID).offline
    mixed = [scope(executionMode="evaluateOffline"), scope()]
    assert not match_scopes(mixed, "uploadText", FAKE_CLIENT_ID).offline


def test_is_blocking() -> None:
    assert is_blocking({"action": "restrictAccess", "restrictionAction": "block"})
    assert is_blocking({"action": "blockAccess"})
    assert not is_blocking({"action": "restrictAccess", "restrictionAction": "audit"})
    assert not is_blocking({"action": "restrictAccess"})


def test_content_extraction() -> None:
    assert input_text({"prompt": ["a", "b"]}, "all") == "a\n\nb"
    assert input_text({"input": "hello"}, "last_user") == "hello"
    assert input_text({"messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]}, "all") == "s\n\nu"
    assert output_text({"choices": [{"message": {"content": None, "tool_calls": [
        {"function": {"name": "f", "arguments": "{\"x\": 1}"}}
    ]}}]}) == '{"x": 1}'
    assert output_text({}) == ""


def test_fake_detector() -> None:
    assert contains_sensitive_info(CARD)
    assert contains_sensitive_info("4111-1111-1111-1111")
    assert contains_sensitive_info(SSN)
    assert not contains_sensitive_info(NOT_A_CARD)
    assert not contains_sensitive_info("000-12-3456")


def test_ttl_cache_expiry_and_eviction(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = TtlCache(max_entries=2)
    cache.set(("a",), 1, 10)
    cache.set(("b",), 2, 10)
    cache.set(("c",), 3, 10)
    assert cache.get(("a",)) is None
    assert cache.get(("c",)) == 3
    now = time.monotonic()
    monkeypatch.setattr(_graph_client.time, "monotonic", lambda: now + 11)
    assert cache.get(("c",)) is None


def test_credentials_repr_hides_secret() -> None:
    assert FAKE_CLIENT_SECRET not in repr(Credentials(FAKE_TENANT_ID, FAKE_CLIENT_ID, FAKE_CLIENT_SECRET))
