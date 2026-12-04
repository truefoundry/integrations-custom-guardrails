"""Tests for the Infertrail score-input rail. Infertrail is mocked with httpx.MockTransport.

Covers: allow and block, advisory fields never deciding, unusable ``blocked``
values, ``scoring_unavailable``, the exact body sent to Infertrail (account id,
optional request fields, no event_id), the guarantee that no message content
leaves the wrapper, account id resolution (metadata key, subject id or slug,
unusable values, none at all), optional IP and user agent, token estimation,
transient and fatal Infertrail failures under both ``on_error`` settings,
retry safety (nothing the gateway would retry, one Infertrail call per request),
config validation (host allowlist, bounds, key names), both config locations,
payload-log redaction, and a leak matrix asserting that no API key, prompt,
account id, IP or identity value reaches a response or a log line on any path.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterator
from typing import Callable, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from guardrail import _infertrail_client
from guardrail._payload_log import redact_payload

API_KEY = "test-infertrail-key"
AUTH = {"Authorization": f"Bearer {API_KEY}"}
PROMPT_SECRET = "my-ssn-is-123-45-6789"
SYSTEM_SECRET = "internal-codename-zebra-system-prompt"
ACCOUNT_ID = "cust_acct_77"
CLIENT_IP = "203.0.113.9"
CLIENT_UA = "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101"
USER_SLUG = "alice@example.com"
SCORE_URL = "https://api.infertrail.com/v1/score"
SCORE = "/score-input"
USER = {
    "subjectId": "u-123",
    "subjectType": "user",
    "subjectSlug": USER_SLUG,
    "tenantName": "acme",
}
DEFAULT_METADATA = {"end_user_id": ACCOUNT_ID, "tfy_trace_id": "t-1"}
OUTBOUND_TOP_LEVEL_KEYS = {"account_id", "request"}
OUTBOUND_REQUEST_KEYS = {"ip", "user_agent", "model_requested", "estimated_prompt_tokens"}


def gateway_body(
    request_body: dict,
    config: Optional[dict] = None,
    nested: bool = True,
    user: Optional[dict] = None,
    metadata: Optional[dict] = None,
) -> dict:
    cfg = {} if config is None else config
    return {
        "requestBody": request_body,
        "config": {"url": "https://wrapper.example.com/score-input", "config": cfg} if nested else cfg,
        "context": {
            "user": USER if user is None else user,
            "metadata": dict(DEFAULT_METADATA) if metadata is None else metadata,
        },
    }


def chat(prompt: str = "hello", model: str = "openai-main/gpt-4o-mini") -> dict:
    return {"model": model, "messages": [{"role": "user", "content": prompt}]}


def llm_body(prompt: str = "hello", **kwargs: object) -> dict:
    return gateway_body(chat(prompt), **kwargs)


def score_response(blocked: bool = False, **extra: object) -> dict:
    body: dict = {
        "event_id": "echo",
        "score": 0.91,
        "tier": "high",
        "reasons": ["steady_usage"],
        "blocked": blocked,
        "baseline_ready": True,
        "shadow_mode": False,
        "signals_fused": False,
        "deep_mode_active": False,
        "algorithm": "internal-algo",
        "algorithm_version": "v1",
        "service_version": "2026.11",
    }
    body.update(extra)
    return body


class FakeInfertrail:
    def __init__(self) -> None:
        self.requests: list = []
        self.reply: Callable[[httpx.Request], httpx.Response] = lambda _: httpx.Response(200, json=score_response())

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply(request)

    def respond(self, status: int = 200, body: object = None, text: Optional[str] = None) -> None:
        if text is not None:
            self.reply = lambda _: httpx.Response(status, text=text)
        else:
            self.reply = lambda _: httpx.Response(status, json=body)

    def raise_on_call(self, exc: Exception) -> None:
        def reply(_: httpx.Request) -> httpx.Response:
            raise exc

        self.reply = reply

    def last_body(self) -> dict:
        return json.loads(self.requests[-1].content)


@pytest.fixture(autouse=True)
def runtime_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("INFERTRAIL_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("LOG_PAYLOADS", raising=False)
    monkeypatch.delenv("BUILD_REF", raising=False)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    from main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def infertrail(monkeypatch: pytest.MonkeyPatch) -> FakeInfertrail:
    fake = FakeInfertrail()
    monkeypatch.setattr(
        _infertrail_client,
        "_client",
        httpx.AsyncClient(transport=httpx.MockTransport(fake), follow_redirects=False),
    )
    return fake


def post(client: TestClient, body: dict, headers: Optional[dict] = None, path: str = SCORE) -> httpx.Response:
    return client.post(path, json=body, headers=AUTH if headers is None else headers)


# --- basics -----------------------------------------------------------------


def test_health(client: TestClient) -> None:
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_debug_loaded_config_is_non_secret(client: TestClient) -> None:
    r = client.get("/debug/loaded-config")
    assert r.status_code == 200
    body = r.json()
    assert body["routes"] == {"llm_input": ["/score-input"]}
    assert body["allowed_hosts"] == ["api.dev.infertrail.com", "api.infertrail.com"]
    assert body["log_payloads"] is False
    assert body["defaults"]["infertrail_url"] == "https://api.infertrail.com"
    assert body["defaults"]["account_id_metadata_key"] == "end_user_id"
    assert body["defaults"]["account_id_from"] == "subject_id"
    assert body["defaults"]["on_error"] == "allow"
    assert API_KEY not in r.text


def test_build_ref_is_reported(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUILD_REF", "abc1234")
    assert client.get("/debug/loaded-config").json()["wrapper_version"] == "abc1234"


def test_missing_bearer_returns_401_without_calling_infertrail(client: TestClient, infertrail: FakeInfertrail) -> None:
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}):
        assert post(client, llm_body(), headers=headers).status_code == 401
    assert infertrail.requests == []


@pytest.mark.parametrize("path", ["/score-output", "/post-call", "/llm-input", "/mcp-pre-invoke"])
def test_only_the_input_rail_exists(client: TestClient, infertrail: FakeInfertrail, path: str) -> None:
    assert post(client, llm_body(), path=path).status_code == 404
    assert infertrail.requests == []


# --- decisions --------------------------------------------------------------


def test_not_blocked_allows_and_carries_a_trace_summary(client: TestClient, infertrail: FakeInfertrail) -> None:
    r = post(client, llm_body())
    assert r.status_code == 200
    body = r.json()
    assert body["verdict"] is True
    assert body["message"] is None
    assert body["infertrail"] == {
        "scored": True,
        "blocked": False,
        "tier": "high",
        "score": 0.91,
        "reasons": ["steady_usage"],
        "algorithm_version": "v1",
        "latency_ms": body["infertrail"]["latency_ms"],
        "baseline_ready": True,
        "shadow_mode": False,
        "signals_fused": False,
        "deep_mode_active": False,
        "account_id_source": "metadata",
        "subject_type": "user",
    }
    assert len(infertrail.requests) == 1


def test_blocked_true_blocks_with_status_200(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(200, score_response(blocked=True, reasons=["spend_cap_reached"], tier="critical"))
    r = post(client, llm_body())
    assert r.status_code == 200, "a policy decision is never a 4xx"
    body = r.json()
    assert body["verdict"] is False
    assert body["message"].startswith("Infertrail score-input: blocked by an Infertrail hard control")
    assert "tier=critical" in body["message"]
    assert "spend_cap_reached" in body["message"]
    assert body["infertrail"]["blocked"] is True


def test_score_and_tier_are_advisory_and_never_block(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(200, score_response(blocked=False, score=0.999, tier="critical", reasons=["many_signals"]))
    r = post(client, llm_body())
    assert r.json()["verdict"] is True
    assert r.json()["infertrail"]["tier"] == "critical"


def test_scoring_unavailable_is_surfaced_and_still_allows(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(200, score_response(blocked=False, tier="low", reasons=["scoring_unavailable"]))
    body = post(client, llm_body()).json()
    assert body["verdict"] is True
    assert body["infertrail"]["scored"] is False
    assert body["infertrail"]["reasons"] == ["scoring_unavailable"]


def test_scoring_unavailable_does_not_hide_a_block(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(200, score_response(blocked=True, tier="low", reasons=["scoring_unavailable", "manual_block"]))
    body = post(client, llm_body()).json()
    assert body["verdict"] is False
    assert body["infertrail"]["scored"] is False


def test_shadow_mode_and_duplicate_flags_are_surfaced(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(200, score_response(shadow_mode=True, duplicate=True, baseline_ready=False))
    summary = post(client, llm_body()).json()["infertrail"]
    assert summary["shadow_mode"] is True
    assert summary["duplicate"] is True
    assert summary["baseline_ready"] is False


def test_summary_is_sanitised(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(
        200,
        score_response(
            score=True,
            tier=7,
            reasons=["r" * 500, "", 3, None, "a", "b", "c", "d", "e", "f"],
            shadow_mode="yes",
            internal_debug="do-not-echo",
        ),
    )
    summary = post(client, llm_body()).json()["infertrail"]
    assert "score" not in summary, "a boolean is not a score"
    assert "tier" not in summary
    assert "shadow_mode" not in summary
    assert summary["reasons"] == ["r" * 120, "a", "b", "c", "d"]
    assert "internal_debug" not in json.dumps(summary)
    assert "event_id" not in summary
    assert "algorithm" not in summary


@pytest.mark.parametrize(
    "vendor_body",
    [{"score": 0.1}, {"blocked": "true"}, {"blocked": None}, {"blocked": 1}, {"blocked": "false"}, {}],
    ids=["missing", "string-true", "null", "integer", "string-false", "empty"],
)
def test_unusable_blocked_is_a_transient_failure_not_a_guess(
    client: TestClient, infertrail: FakeInfertrail, vendor_body: dict
) -> None:
    infertrail.respond(200, vendor_body)
    default = post(client, llm_body())
    assert default.status_code == 200
    assert default.json()["verdict"] is True
    assert default.json()["infertrail"] == {
        "scored": False,
        "reason": "bad_body",
        "account_id_source": "metadata",
        "subject_type": "user",
    }
    strict = post(client, llm_body(config={"on_error": "error"}))
    assert strict.status_code == 502
    assert strict.json()["code"] == "bad_body"


# --- the request sent to Infertrail -----------------------------------------


def test_the_exact_body_with_every_optional_field(client: TestClient, infertrail: FakeInfertrail) -> None:
    config = {"ip_metadata_key": "client_ip", "user_agent_metadata_key": "client_ua"}
    metadata = {**DEFAULT_METADATA, "client_ip": CLIENT_IP, "client_ua": CLIENT_UA}
    prompt = "p" * 41
    assert post(client, llm_body(prompt, config=config, metadata=metadata)).status_code == 200
    assert infertrail.last_body() == {
        "account_id": ACCOUNT_ID,
        "request": {
            "ip": CLIENT_IP,
            "user_agent": CLIENT_UA,
            "model_requested": "openai-main/gpt-4o-mini",
            "estimated_prompt_tokens": 11,
        },
    }


def test_url_headers_and_user_agent(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body())
    request = infertrail.requests[0]
    assert str(request.url) == SCORE_URL
    assert request.method == "POST"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["content-type"] == "application/json"
    assert request.headers["user-agent"].startswith("truefoundry-gateway/infertrail-guardrail-")
    assert "python-httpx" not in request.headers["user-agent"]


def test_user_agent_carries_the_build_ref(client: TestClient, infertrail: FakeInfertrail, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BUILD_REF", "abc1234")
    post(client, llm_body())
    assert infertrail.requests[0].headers["user-agent"] == "truefoundry-gateway/infertrail-guardrail-abc1234"


def test_event_id_is_never_sent(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body(metadata={**DEFAULT_METADATA, "event_id": "req_1", "request_id": "req_2"}))
    assert "event_id" not in infertrail.last_body()
    assert "event_id" not in infertrail.last_body()["request"]
    assert b"req_1" not in infertrail.requests[0].content
    assert b"req_2" not in infertrail.requests[0].content


MESSAGE_VARIANTS = {
    "string-content": chat(PROMPT_SECRET)
    | {"messages": [
        {"role": "system", "content": SYSTEM_SECRET},
        {"role": "user", "content": PROMPT_SECRET},
        {"role": "assistant", "content": PROMPT_SECRET},
        {"role": "user", "content": PROMPT_SECRET},
    ]},
    "content-parts": chat() | {"messages": [{"role": "user", "content": [
        {"type": "text", "text": PROMPT_SECRET},
        {"type": "image_url", "image_url": {"url": f"https://img.example/{PROMPT_SECRET}.png"}},
    ]}]},
    "tool-calls": chat() | {"messages": [
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": json.dumps({"q": PROMPT_SECRET})}}
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": PROMPT_SECRET},
    ]},
    "extra-top-level-keys": chat() | {
        "tools": [{"type": "function", "function": {"name": "f", "description": PROMPT_SECRET}}],
        "response_format": {"type": "json_schema", "json_schema": {"name": PROMPT_SECRET}},
        "user": PROMPT_SECRET,
        "prompt": PROMPT_SECRET,
        "input": PROMPT_SECRET,
        "instructions": PROMPT_SECRET,
        "metadata": {"note": PROMPT_SECRET},
        "stop": [PROMPT_SECRET],
    },
    "completions-style": {"model": "m", "prompt": PROMPT_SECRET},
    "embeddings-style": {"model": "m", "input": [PROMPT_SECRET]},
}


@pytest.mark.parametrize("request_body", list(MESSAGE_VARIANTS.values()), ids=list(MESSAGE_VARIANTS))
def test_no_message_content_ever_leaves_the_wrapper(
    client: TestClient, infertrail: FakeInfertrail, request_body: dict
) -> None:
    config = {"ip_metadata_key": "client_ip", "user_agent_metadata_key": "client_ua"}
    metadata = {**DEFAULT_METADATA, "client_ip": CLIENT_IP, "client_ua": CLIENT_UA}
    assert post(client, gateway_body(request_body, config=config, metadata=metadata)).status_code == 200

    sent = infertrail.last_body()
    raw = infertrail.requests[0].content.decode()
    assert PROMPT_SECRET not in raw
    assert SYSTEM_SECRET not in raw
    assert set(sent) <= OUTBOUND_TOP_LEVEL_KEYS
    assert set(sent.get("request", {})) <= OUTBOUND_REQUEST_KEYS
    for forbidden in ("messages", "content", "prompt", "input", "response", "text"):
        assert f'"{forbidden}"' not in raw


def test_unrelated_metadata_and_identity_are_not_forwarded(client: TestClient, infertrail: FakeInfertrail) -> None:
    metadata = {**DEFAULT_METADATA, "ip": CLIENT_IP, "user_agent": CLIENT_UA, "note": "internal-note-xyz"}
    post(client, llm_body(metadata=metadata))
    raw = infertrail.requests[0].content.decode()
    for value in (CLIENT_IP, CLIENT_UA, "internal-note-xyz", USER_SLUG, "u-123", "acme"):
        assert value not in raw
    assert infertrail.last_body() == {
        "account_id": ACCOUNT_ID,
        "request": {"model_requested": "openai-main/gpt-4o-mini", "estimated_prompt_tokens": 2},
    }


# --- account id -------------------------------------------------------------


def test_account_id_comes_from_the_metadata_key(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = post(client, llm_body()).json()
    assert infertrail.last_body()["account_id"] == ACCOUNT_ID
    assert body["infertrail"]["account_id_source"] == "metadata"


def test_custom_metadata_key(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body(config={"account_id_metadata_key": "tenant_user"}, metadata={"tenant_user": "tu-1"}))
    assert infertrail.last_body()["account_id"] == "tu-1"


def test_metadata_value_is_stripped(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body(metadata={"end_user_id": f"  {ACCOUNT_ID}\t"}))
    assert infertrail.last_body()["account_id"] == ACCOUNT_ID


def test_falls_back_to_the_subject_id(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = post(client, llm_body(metadata={"tfy_trace_id": "t-1"})).json()
    assert infertrail.last_body()["account_id"] == "u-123"
    assert body["infertrail"]["account_id_source"] == "subject_id"


def test_falls_back_to_the_subject_slug_when_configured(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = post(client, llm_body(config={"account_id_from": "subject_slug"}, metadata={})).json()
    assert infertrail.last_body()["account_id"] == USER_SLUG
    assert body["infertrail"]["account_id_source"] == "subject_slug"


@pytest.mark.parametrize("config", [{"account_id_metadata_key": ""}, {"account_id_metadata_key": None}])
def test_metadata_lookup_can_be_turned_off(client: TestClient, infertrail: FakeInfertrail, config: dict) -> None:
    body = post(client, llm_body(config=config)).json()
    assert infertrail.last_body()["account_id"] == "u-123"
    assert body["infertrail"]["account_id_source"] == "subject_id"


@pytest.mark.parametrize(
    "value",
    ["", "   ", "x" * 257, "bad\nid", "bad\x00id", "tab\there"],
    ids=["empty", "whitespace", "too-long", "newline", "nul", "tab-inside"],
)
def test_unusable_metadata_value_falls_back_to_the_subject(
    client: TestClient, infertrail: FakeInfertrail, value: str
) -> None:
    body = post(client, llm_body(metadata={"end_user_id": value})).json()
    assert infertrail.last_body()["account_id"] == "u-123"
    assert body["infertrail"]["account_id_source"] == "subject_id"


def test_the_longest_allowed_account_id_is_sent(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body(metadata={"end_user_id": "x" * 256}))
    assert infertrail.last_body()["account_id"] == "x" * 256


@pytest.mark.parametrize("subject_type", ["serviceaccount", "virtualaccount", "team"])
def test_shared_subject_types_are_reported_on_the_trace(
    client: TestClient, infertrail: FakeInfertrail, subject_type: str
) -> None:
    user = {"subjectId": "va-1", "subjectType": subject_type, "subjectSlug": "shared-app"}
    summary = post(client, llm_body(user=user, metadata={})).json()["infertrail"]
    assert summary["subject_type"] == subject_type
    assert summary["account_id_source"] == "subject_id"


def test_no_account_id_passes_without_calling_infertrail(client: TestClient, infertrail: FakeInfertrail) -> None:
    r = post(client, llm_body(user={"subjectType": "user"}, metadata={}))
    assert r.status_code == 200
    assert r.json()["verdict"] is True
    assert r.json()["infertrail"] == {"scored": False, "reason": "no_account_id"}
    assert infertrail.requests == []


# --- optional request fields -------------------------------------------------


def test_ip_and_user_agent_are_off_by_default(client: TestClient, infertrail: FakeInfertrail) -> None:
    likely_keys = ("ip", "client_ip", "x_forwarded_for", "remote_addr", "user_agent", "client_ua", "ua", "user-agent")
    metadata = {**DEFAULT_METADATA}
    for key in likely_keys:
        metadata[key] = CLIENT_IP if "ip" in key or key in ("x_forwarded_for", "remote_addr") else CLIENT_UA
    post(client, llm_body(metadata=metadata))
    request = infertrail.last_body()["request"]
    assert "ip" not in request
    assert "user_agent" not in request
    raw = infertrail.requests[0].content.decode()
    assert CLIENT_IP not in raw
    assert CLIENT_UA not in raw


def test_ip_and_user_agent_are_sent_when_their_keys_are_configured(client: TestClient, infertrail: FakeInfertrail) -> None:
    config = {"ip_metadata_key": "client_ip", "user_agent_metadata_key": "client_ua"}
    post(client, llm_body(config=config, metadata={**DEFAULT_METADATA, "client_ip": CLIENT_IP, "client_ua": CLIENT_UA}))
    request = infertrail.last_body()["request"]
    assert request["ip"] == CLIENT_IP
    assert request["user_agent"] == CLIENT_UA


@pytest.mark.parametrize(
    ("raw", "sent"),
    [
        ("2001:db8::1", "2001:db8::1"),
        ("2001:0db8:0000:0000:0000:0000:0000:0001", "2001:db8::1"),
        (f"  {CLIENT_IP} ", CLIENT_IP),
        ("not-an-ip", None),
        ("203.0.113.999", None),
        ("203.0.113.9, 10.0.0.1", None),
        ("", None),
    ],
)
def test_ip_is_validated_and_normalised(client: TestClient, infertrail: FakeInfertrail, raw: str, sent: Optional[str]) -> None:
    post(client, llm_body(config={"ip_metadata_key": "client_ip"}, metadata={**DEFAULT_METADATA, "client_ip": raw}))
    assert infertrail.last_body()["request"].get("ip") == sent


@pytest.mark.parametrize("value", ["u" * 513, "bad\nua", ""])
def test_unusable_user_agent_is_omitted(client: TestClient, infertrail: FakeInfertrail, value: str) -> None:
    post(client, llm_body(config={"user_agent_metadata_key": "client_ua"}, metadata={**DEFAULT_METADATA, "client_ua": value}))
    assert "user_agent" not in infertrail.last_body()["request"]


@pytest.mark.parametrize(
    ("messages", "tokens"),
    [
        ([{"role": "user", "content": "a" * 4}], 1),
        ([{"role": "user", "content": "a" * 5}], 2),
        ([{"role": "system", "content": "a" * 10}, {"role": "user", "content": "b" * 7}], 5),
        ([{"role": "user", "content": [{"type": "text", "text": "a" * 8}, {"type": "image_url", "image_url": {"url": "u"}}]}], 2),
        ([{"role": "user", "content": [{"type": "text", "text": "a" * 3}, {"type": "text", "text": "b" * 6}]}], 3),
        ([{"role": "assistant", "content": None}, {"role": "user", "content": "a" * 4}], 1),
    ],
    ids=["exact", "rounds-up", "all-roles", "image-ignored", "multi-part", "null-content"],
)
def test_prompt_tokens_are_estimated_from_length_alone(
    client: TestClient, infertrail: FakeInfertrail, messages: list, tokens: int
) -> None:
    post(client, gateway_body({"model": "m", "messages": messages}))
    assert infertrail.last_body()["request"]["estimated_prompt_tokens"] == tokens


@pytest.mark.parametrize(
    "request_body",
    [
        {"model": "m", "messages": []},
        {"model": "m", "messages": [{"role": "user", "content": ""}]},
        {"model": "m", "messages": [{"role": "user", "content": None}]},
        {"model": "m", "messages": "not-a-list"},
        {"model": "m", "prompt": "completions style has no messages"},
        {"model": "m"},
    ],
    ids=["empty-list", "empty-text", "null-text", "not-a-list", "no-messages", "bare"],
)
def test_no_measurable_text_omits_the_token_estimate_but_still_scores(
    client: TestClient, infertrail: FakeInfertrail, request_body: dict
) -> None:
    r = post(client, gateway_body(request_body))
    assert r.json()["verdict"] is True
    assert len(infertrail.requests) == 1
    assert "estimated_prompt_tokens" not in infertrail.last_body()["request"]


def test_token_estimate_can_be_turned_off(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body("a" * 100, config={"estimate_prompt_tokens": False}))
    assert "estimated_prompt_tokens" not in infertrail.last_body()["request"]


@pytest.mark.parametrize("model", [None, 7, "", "   ", "m" * 201, ["x"]])
def test_unusable_model_is_omitted(client: TestClient, infertrail: FakeInfertrail, model: object) -> None:
    post(client, gateway_body({"model": model, "messages": [{"role": "user", "content": "hi"}]}))
    assert "model_requested" not in infertrail.last_body()["request"]


def test_a_request_with_nothing_optional_sends_only_the_account_id(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, gateway_body({}))
    assert infertrail.last_body() == {"account_id": ACCOUNT_ID}


# --- both config locations --------------------------------------------------


def test_nested_and_flat_config_behave_the_same(client: TestClient, infertrail: FakeInfertrail) -> None:
    config = {"ip_metadata_key": "client_ip", "infertrail_url": "https://api.dev.infertrail.com"}
    metadata = {**DEFAULT_METADATA, "client_ip": CLIENT_IP}
    post(client, llm_body(config=config, metadata=metadata, nested=True))
    post(client, llm_body(config=config, metadata=metadata, nested=False))
    first, second = infertrail.requests
    assert str(first.url) == str(second.url) == "https://api.dev.infertrail.com/v1/score"
    assert first.content == second.content
    assert json.loads(first.content)["request"]["ip"] == CLIENT_IP


def test_a_gateway_config_without_settings_uses_defaults(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = llm_body()
    body["config"] = {"url": "https://wrapper.example.com/score-input", "headers": {"x": "y"}}
    assert post(client, body).status_code == 200
    assert str(infertrail.requests[0].url) == SCORE_URL


def test_missing_config_uses_defaults(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = llm_body()
    del body["config"]
    assert post(client, body).status_code == 200


# --- Infertrail failures -----------------------------------------------------

TRANSIENT = {
    "http-500": (lambda _: httpx.Response(500, json={"error": "x"}), "server_error", 502),
    "http-502": (lambda _: httpx.Response(502, text="bad gateway"), "server_error", 502),
    "http-503": (lambda _: httpx.Response(503, headers={"Retry-After": "2"}, text="busy"), "server_error", 502),
    "http-504": (lambda _: httpx.Response(504, text="slow"), "server_error", 502),
    "http-429": (lambda _: httpx.Response(429, headers={"Retry-After": "1"}, text="slow down"), "rate_limited", 502),
    "not-json": (lambda _: httpx.Response(200, text="<html>cloudflare</html>"), "bad_body", 502),
    "json-array": (lambda _: httpx.Response(200, json=[1, 2]), "bad_body", 502),
}
RAISING = {
    "timeout": (httpx.ReadTimeout("slow"), "timeout", 504),
    "connect-timeout": (httpx.ConnectTimeout("slow"), "timeout", 504),
    "connect-error": (httpx.ConnectError("refused"), "unreachable", 502),
    "remote-protocol": (httpx.RemoteProtocolError("reset"), "unreachable", 502),
}
FATAL = {
    "401": (lambda _: httpx.Response(401, json={"error": "bad key"}), "key_rejected"),
    "403": (lambda _: httpx.Response(403, json={"error": "forbidden"}), "key_rejected"),
    "403-edge": (lambda _: httpx.Response(403, text="error code: 1010"), "edge_rejected"),
    "400": (lambda _: httpx.Response(400, json={"error": "invalid body"}), "bad_request"),
    "404": (lambda _: httpx.Response(404, text="nope"), "unexpected_status"),
    "302": (lambda _: httpx.Response(302, headers={"Location": "https://evil.example/"}), "unexpected_status"),
}


def arrange_transient(fake: FakeInfertrail, name: str) -> tuple:
    if name in TRANSIENT:
        reply, code, error_status = TRANSIENT[name]
        fake.reply = reply
    else:
        exc, code, error_status = RAISING[name]
        fake.raise_on_call(exc)
    return code, error_status


@pytest.mark.parametrize("name", [*TRANSIENT, *RAISING])
def test_transient_failure_passes_and_says_so_by_default(client: TestClient, infertrail: FakeInfertrail, name: str) -> None:
    code, _ = arrange_transient(infertrail, name)
    r = post(client, llm_body())
    assert r.status_code == 200
    assert r.json()["verdict"] is True
    assert r.json()["infertrail"] == {
        "scored": False,
        "reason": code,
        "account_id_source": "metadata",
        "subject_type": "user",
    }
    assert len(infertrail.requests) == 1


@pytest.mark.parametrize("name", [*TRANSIENT, *RAISING])
def test_transient_failure_is_an_error_when_on_error_is_error(client: TestClient, infertrail: FakeInfertrail, name: str) -> None:
    code, error_status = arrange_transient(infertrail, name)
    r = post(client, llm_body(config={"on_error": "error"}))
    assert r.status_code == error_status
    assert r.json()["error"] == "infertrail_error"
    assert r.json()["code"] == code
    assert len(infertrail.requests) == 1


@pytest.mark.parametrize("on_error", ["allow", "error"])
@pytest.mark.parametrize("name", list(FATAL))
def test_fatal_failures_are_always_errors(client: TestClient, infertrail: FakeInfertrail, name: str, on_error: str) -> None:
    reply, code = FATAL[name]
    infertrail.reply = reply
    r = post(client, llm_body(config={"on_error": on_error}))
    assert r.status_code == 502
    assert r.json()["code"] == code
    assert len(infertrail.requests) == 1, "redirects are not followed and nothing is retried"


def test_a_rejected_key_tells_the_customer_to_fix_it(client: TestClient, infertrail: FakeInfertrail) -> None:
    infertrail.respond(401, {"error": "invalid api key"})
    detail = post(client, llm_body()).json()["detail"]
    assert "API key" in detail
    assert "missing, wrong or revoked" in detail


@pytest.mark.parametrize("on_error", ["allow", "error"])
@pytest.mark.parametrize("name", [*TRANSIENT, *RAISING, *FATAL])
def test_never_returns_a_status_the_gateway_retries(
    client: TestClient, infertrail: FakeInfertrail, name: str, on_error: str
) -> None:
    if name in FATAL:
        infertrail.reply = FATAL[name][0]
    else:
        arrange_transient(infertrail, name)
    r = post(client, llm_body(config={"on_error": on_error}))
    assert r.status_code not in (429, 503)
    assert len(infertrail.requests) == 1


def test_one_infertrail_call_per_request_on_success(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body())
    infertrail.respond(200, score_response(blocked=True))
    post(client, llm_body())
    assert len(infertrail.requests) == 2


def test_the_production_client_never_follows_redirects(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fixture's client is built by the test, so pin the one the service actually builds."""
    monkeypatch.setattr(_infertrail_client, "_client", None)
    production = _infertrail_client.get_client()
    try:
        assert production.follow_redirects is False
    finally:
        asyncio.run(production.aclose())
        monkeypatch.setattr(_infertrail_client, "_client", None)


def test_timeout_setting_reaches_the_client(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body())
    assert infertrail.requests[0].extensions["timeout"]["read"] == 2.0
    post(client, llm_body(config={"infertrail_timeout_ms": 500}))
    assert infertrail.requests[1].extensions["timeout"]["read"] == 0.5


# --- config validation -------------------------------------------------------


@pytest.mark.parametrize(
    "config",
    [
        {"infertrail_timeout_ms": "fast"},
        {"infertrail_timeout_ms": True},
        {"infertrail_timeout_ms": 99},
        {"infertrail_timeout_ms": 30001},
        {"infertrail_timeout_ms": [1]},
        {"on_error": "ignore"},
        {"on_error": 1},
        {"account_id_from": "email"},
        {"account_id_from": 3},
        {"account_id_metadata_key": "has space"},
        {"account_id_metadata_key": "k" * 65},
        {"account_id_metadata_key": 5},
        {"ip_metadata_key": "bad key!"},
        {"user_agent_metadata_key": {"a": 1}},
        {"estimate_prompt_tokens": "yes"},
        {"estimate_prompt_tokens": 1},
    ],
)
def test_invalid_config_is_a_500_and_calls_nothing(client: TestClient, infertrail: FakeInfertrail, config: dict) -> None:
    r = post(client, llm_body(config=config))
    assert r.status_code == 500
    assert r.json()["error"] == "configuration_error"
    assert infertrail.requests == []


def test_timeout_bounds_are_inclusive(client: TestClient, infertrail: FakeInfertrail) -> None:
    for timeout in (100, 30000, "750"):
        assert post(client, llm_body(config={"infertrail_timeout_ms": timeout})).status_code == 200


@pytest.mark.parametrize(
    "url",
    [
        "http://api.infertrail.com",
        "https://api.infertrail.com.evil.io",
        "https://evilapi.infertrail.com",
        "https://x.api.infertrail.com",
        "https://infertrail.com",
        "https://app.infertrail.com",
        "https://api.infertrail.com@evil.io",
        "https://evil.io#api.infertrail.com",
        "https://api.infertrail.com:8443",
        "https://localhost",
        "https://127.0.0.1",
        "ftp://api.infertrail.com",
        "api.infertrail.com",
    ],
)
def test_disallowed_hosts_are_rejected_and_the_key_is_never_sent(
    client: TestClient, infertrail: FakeInfertrail, url: str
) -> None:
    r = post(client, llm_body(config={"infertrail_url": url}))
    assert r.status_code == 500
    assert "INFERTRAIL_ALLOWED_HOSTS" in r.json()["detail"]
    assert infertrail.requests == []


@pytest.mark.parametrize("url", ["https://api.infertrail.com", "https://API.Infertrail.com", "https://api.infertrail.com:443/"])
def test_allowed_hosts_are_accepted(client: TestClient, infertrail: FakeInfertrail, url: str) -> None:
    assert post(client, llm_body(config={"infertrail_url": url})).status_code == 200
    assert str(infertrail.requests[0].url) == SCORE_URL


def test_the_dev_host_is_allowed_by_default(client: TestClient, infertrail: FakeInfertrail) -> None:
    post(client, llm_body(config={"infertrail_url": "https://api.dev.infertrail.com"}))
    assert str(infertrail.requests[0].url) == "https://api.dev.infertrail.com/v1/score"


def test_the_host_allowlist_comes_from_the_environment(
    client: TestClient, infertrail: FakeInfertrail, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("INFERTRAIL_ALLOWED_HOSTS", "*.example.com, Exact.Host.io")
    assert post(client, llm_body(config={"infertrail_url": "https://api.example.com"})).status_code == 200
    assert post(client, llm_body(config={"infertrail_url": "https://exact.host.io"})).status_code == 200
    for url in ("https://example.com", "https://api.infertrail.com", "https://evilexample.com", "https://api.example.com.evil.io"):
        assert post(client, llm_body(config={"infertrail_url": url})).status_code == 500
    assert len(infertrail.requests) == 2


# --- malformed payloads ------------------------------------------------------


def test_malformed_payload_is_422_and_does_not_echo_input(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = llm_body()
    body["requestBody"] = f"not-an-object-{PROMPT_SECRET}"
    body["context"]["user"] = f"not-an-object-{USER_SLUG}"
    r = post(client, body)
    assert r.status_code == 422
    assert r.json()["error"] == "invalid_payload"
    assert PROMPT_SECRET not in r.text
    assert USER_SLUG not in r.text
    assert infertrail.requests == []


def test_missing_context_is_422(client: TestClient, infertrail: FakeInfertrail) -> None:
    body = llm_body()
    del body["context"]
    assert post(client, body).status_code == 422
    assert infertrail.requests == []


# --- payload logging ---------------------------------------------------------


def test_payload_logging_is_off_by_default(client: TestClient, infertrail: FakeInfertrail, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    post(client, llm_body(PROMPT_SECRET))
    assert "incoming payload" not in caplog.text


def test_payload_logging_redacts_content_identity_and_headers(
    client: TestClient, infertrail: FakeInfertrail, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_PAYLOADS", "true")
    caplog.set_level(logging.DEBUG)
    body = llm_body(PROMPT_SECRET, metadata={**DEFAULT_METADATA, "client_ip": CLIENT_IP})
    body["config"]["headers"] = {"Authorization": "Bearer header-secret"}
    post(client, body)
    assert "incoming payload" in caplog.text
    logged = [r.getMessage() for r in caplog.records if "incoming payload" in r.getMessage()][0]
    for secret in (PROMPT_SECRET, USER_SLUG, "u-123", ACCOUNT_ID, CLIENT_IP, "header-secret", API_KEY):
        assert secret not in logged
    assert "<redacted:str>" in logged
    assert '"subjectType": "user"' in logged


def test_redact_payload_keeps_shape_and_hides_values() -> None:
    payload = {
        "requestBody": {"messages": [{"role": "user", "content": PROMPT_SECRET}], "temperature": 0.2},
        "context": {"user": {"subjectId": "u-1", "subjectType": "user"}, "metadata": {"k": "v"}, "claims": {"sub": "x"}},
        "config": {"url": "https://w", "headers": {"Authorization": "Bearer s"}, "config": {}},
    }
    redacted = redact_payload(payload)
    assert redacted["requestBody"]["messages"][0] == {"role": "<redacted:str>", "content": "<redacted:str>"}
    assert redacted["requestBody"]["temperature"] == "<redacted:float>"
    assert redacted["context"]["user"] == {"subjectId": "<redacted:str>", "subjectType": "user"}
    assert redacted["context"]["metadata"] == {"k": "<redacted:str>"}
    assert redacted["context"]["claims"] == {"sub": "<redacted:str>"}
    assert redacted["config"]["headers"] == {"Authorization": "<redacted:str>"}
    assert payload["requestBody"]["messages"][0]["content"] == PROMPT_SECRET, "the input is not mutated"


# --- leak matrix -------------------------------------------------------------

LEAK_ARRANGEMENTS = {
    "allow": lambda fake: fake.respond(200, score_response()),
    "block": lambda fake: fake.respond(200, score_response(blocked=True, reasons=["manual_block"])),
    "scoring-unavailable": lambda fake: fake.respond(200, score_response(reasons=["scoring_unavailable"])),
    "transient-500": lambda fake: fake.respond(500, text=f"echo {PROMPT_SECRET} {API_KEY} {ACCOUNT_ID}"),
    "key-rejected-quotes-key": lambda fake: fake.respond(401, text=f"bad key {API_KEY}"),
    "bad-request-quotes-prompt": lambda fake: fake.respond(400, text=f"invalid {PROMPT_SECRET} {ACCOUNT_ID}"),
    "bad-body": lambda fake: fake.respond(200, text=f"<html>{PROMPT_SECRET}</html>"),
    "timeout": lambda fake: fake.raise_on_call(httpx.ReadTimeout(f"timed out {API_KEY}")),
    "connect-error": lambda fake: fake.raise_on_call(httpx.ConnectError(f"refused {PROMPT_SECRET} {API_KEY}")),
}
LEAKY_VALUES = (API_KEY, PROMPT_SECRET, SYSTEM_SECRET, ACCOUNT_ID, CLIENT_IP, USER_SLUG, "u-123")


@pytest.mark.parametrize("log_payloads", ["false", "true"])
@pytest.mark.parametrize("on_error", ["allow", "error"])
@pytest.mark.parametrize("arrangement", list(LEAK_ARRANGEMENTS))
def test_no_key_prompt_or_identity_reaches_a_response_or_a_log(
    client: TestClient,
    infertrail: FakeInfertrail,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    arrangement: str,
    on_error: str,
    log_payloads: str,
) -> None:
    monkeypatch.setenv("LOG_PAYLOADS", log_payloads)
    caplog.set_level(logging.DEBUG)
    LEAK_ARRANGEMENTS[arrangement](infertrail)
    request_body = chat(PROMPT_SECRET) | {
        "messages": [
            {"role": "system", "content": SYSTEM_SECRET},
            {"role": "user", "content": PROMPT_SECRET},
        ]
    }
    config = {"on_error": on_error, "ip_metadata_key": "client_ip"}
    metadata = {**DEFAULT_METADATA, "client_ip": CLIENT_IP}
    r = post(client, gateway_body(request_body, config=config, metadata=metadata))

    assert r.status_code in (200, 502, 504)
    for value in LEAKY_VALUES:
        assert value not in r.text, f"{value!r} reached the response on {arrangement}"
        assert value not in caplog.text, f"{value!r} reached a log line on {arrangement}"


def test_no_account_id_path_leaks_nothing(client: TestClient, infertrail: FakeInfertrail, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    r = post(client, gateway_body(chat(PROMPT_SECRET), user={"subjectType": "user"}, metadata={}))
    assert r.status_code == 200
    for value in (API_KEY, PROMPT_SECRET):
        assert value not in r.text
        assert value not in caplog.text


@pytest.mark.parametrize("arrangement", ["allow", "block", "transient-500"])
def test_every_decision_is_logged_at_info_without_content(
    client: TestClient, infertrail: FakeInfertrail, caplog: pytest.LogCaptureFixture, arrangement: str
) -> None:
    caplog.set_level(logging.INFO)
    LEAK_ARRANGEMENTS[arrangement](infertrail)
    post(client, llm_body())
    lines = [r.getMessage() for r in caplog.records if r.name == "infertrail-guardrails-tfy"]
    assert lines, "a silent pass would look the same as a rail that never ran"
    assert any("infertrail " in line for line in lines)
