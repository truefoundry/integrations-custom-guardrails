"""Tests for the Obsidian rails. Obsidian is mocked with httpx.MockTransport.

Covers: every decision value, unknown and missing decisions, the not-evaluated
case under both ``on_not_evaluated`` settings, the exact event sent to Obsidian
for each stage (required fields, identity, session, runtime extension, never
``enrichment_extensions``), tool name and target service resolution, prompt
scope, empty inputs, config validation (reserved client_platform, runtime
extension version, host allowlist), both config locations, Obsidian failures
(401, 403 edge rejection, 400 codes, 500, timeout, unparseable), retry safety
(nothing the gateway would retry, one Obsidian call per request), payload-log
redaction, and a leak matrix asserting that no token, prompt, tool argument or
tool result reaches a response or a log line on any path.
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from collections.abc import Iterator
from typing import Callable, Optional

import httpx
import pytest
from fastapi.testclient import TestClient

from guardrail import _obsidian_client

TOKEN = "test-obsidian-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
PROMPT_SECRET = "my-ssn-is-123-45-6789"
ARGS_SECRET = "sk-live-tool-argument-secret"
RESULT_SECRET = "customer-record-for-alice-from-tool"
EVALUATION_URL = "https://agent-guard.obsec.io/webhook/unified/v1/enforcement"
CONFIG = {
    "obsidian_url": "https://agent-guard.obsec.io",
    "tool_name": "Bash",
    "target_service": "shell-mcp",
}
USER = {
    "subjectId": "u-123",
    "subjectType": "user",
    "subjectSlug": "alice",
    "emailForExternalIdentity": "alice@example.com",
    "tenantName": "acme",
}
SERVICE_ACCOUNT = {"subjectId": "sa-9", "subjectType": "serviceaccount", "subjectSlug": "billing-agent"}
UUID4 = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

PRE = "/mcp-pre-invoke"
POST = "/mcp-post-invoke"
LLM = "/llm-input"


def gateway_body(
    request_body: dict,
    config: Optional[dict] = None,
    nested: bool = True,
    user: Optional[dict] = None,
    metadata: Optional[dict] = None,
    response_body: Optional[dict] = None,
) -> dict:
    cfg = CONFIG if config is None else config
    body = {
        "requestBody": request_body,
        "config": {"url": "https://wrapper.example.com/mcp-pre-invoke", "config": cfg} if nested else cfg,
        "context": {"user": USER if user is None else user, "metadata": {"tfy_trace_id": "t-1"} if metadata is None else metadata},
    }
    if response_body is not None:
        body["responseBody"] = response_body
    return body


def llm_body(prompt: str = "hello", **kwargs: object) -> dict:
    return gateway_body({"model": "openai-main/gpt-4o-mini", "messages": [{"role": "user", "content": prompt}]}, **kwargs)


def tool_result(text: str = "ok") -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def decision_response(
    decision: str,
    evaluation_id: Optional[str] = "eval-1",
    message: Optional[str] = None,
    policies: Optional[list] = None,
) -> dict:
    body: dict = {"version": "1.0", "event_id": "echo", "decision": decision}
    if evaluation_id is not None:
        body["evaluation_id"] = evaluation_id
    if policies is not None:
        body["matched_policies"] = policies
    if message is not None:
        body["message"] = message
    return body


class FakeObsidian:
    def __init__(self) -> None:
        self.requests: list = []
        self.reply: Callable[[httpx.Request], httpx.Response] = lambda _: httpx.Response(
            200, json=decision_response("pass")
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.reply(request)

    def respond(self, status: int = 200, body=None, raw: Optional[bytes] = None, text: Optional[str] = None) -> None:
        if raw is not None:
            self.reply = lambda _: httpx.Response(status, content=raw)
        elif text is not None:
            self.reply = lambda _: httpx.Response(status, text=text)
        else:
            self.reply = lambda _: httpx.Response(status, json=body)

    def last_event(self) -> dict:
        return json.loads(self.requests[-1].content)


@pytest.fixture(autouse=True)
def runtime_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OBSIDIAN_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("LOG_PAYLOADS", raising=False)
    monkeypatch.delenv("BUILD_REF", raising=False)


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    from main import app

    with TestClient(app) as c:
        yield c


@pytest.fixture
def obsidian(monkeypatch: pytest.MonkeyPatch) -> FakeObsidian:
    fake = FakeObsidian()
    monkeypatch.setattr(_obsidian_client, "_client", httpx.AsyncClient(transport=httpx.MockTransport(fake)))
    return fake


def post(client: TestClient, path: str, body: dict, headers: Optional[dict] = None) -> httpx.Response:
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
    assert body["routes"] == {
        "mcp_pre_invoke": ["/mcp-pre-invoke"],
        "mcp_post_invoke": ["/mcp-post-invoke"],
        "llm_input": ["/llm-input"],
    }
    assert body["allowed_hosts"] == ["*.obsec.io"]
    assert body["log_payloads"] is False
    assert body["defaults"]["client_platform"] == "truefoundry"
    assert body["defaults"]["on_not_evaluated"] == "allow"
    assert body["defaults"]["prompt_scope"] == "last_user"
    assert TOKEN not in r.text


@pytest.mark.parametrize(
    ("path", "body"),
    [(PRE, gateway_body({"cmd": "ls"})), (POST, gateway_body({}, response_body=tool_result())), (LLM, llm_body())],
)
def test_missing_bearer_returns_401_without_calling_obsidian(
    client: TestClient, obsidian: FakeObsidian, path: str, body: dict
) -> None:
    for headers in ({}, {"Authorization": "Basic abc"}, {"Authorization": "Bearer "}):
        assert post(client, path, body, headers=headers).status_code == 401
    assert obsidian.requests == []


# --- decisions --------------------------------------------------------------


def test_pass_allows_and_carries_evaluation_id(client: TestClient, obsidian: FakeObsidian) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 200
    body = r.json()
    assert body["verdict"] is True
    assert body["message"] is None
    summary = body["obsidian"]
    assert summary["evaluated"] is True
    assert summary["decision"] == "pass"
    assert summary["evaluation_id"] == "eval-1"
    assert summary["stage"] == "PreToolUse"
    assert summary["matched_policies"] == []
    assert isinstance(summary["latency_ms"], int)
    assert UUID4.fullmatch(summary["event_id"])


def test_block_returns_200_with_verdict_false(client: TestClient, obsidian: FakeObsidian) -> None:
    policies = [{"id": "p-1", "name": "Block Bash", "action": "block"}]
    obsidian.respond(body=decision_response("block", message="Shell commands are not allowed", policies=policies))
    r = post(client, PRE, gateway_body({"cmd": "rm -rf /"}))
    assert r.status_code == 200
    body = r.json()
    assert body["verdict"] is False
    assert body["message"] == "Obsidian PreToolUse: Shell commands are not allowed"
    assert body["obsidian"]["decision"] == "block"
    assert body["obsidian"]["matched_policies"] == policies


def test_block_without_message_names_the_policies(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(body=decision_response("block", policies=[{"id": "p-1", "name": "Block Bash", "action": "block"}]))
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.json()["message"] == "Obsidian PreToolUse: violating policy Block Bash"


def test_block_without_evaluation_id_still_blocks(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(body=decision_response("block", evaluation_id=None, message="enrichment extension x failed"))
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.json()["verdict"] is False
    assert r.json()["obsidian"]["evaluated"] is False


def test_warn_allows_and_lists_the_flag_policy(client: TestClient, obsidian: FakeObsidian) -> None:
    policies = [{"id": "p-2", "name": "Flag curl", "action": "warn"}]
    obsidian.respond(body=decision_response("warn", message="flagged", policies=policies))
    r = post(client, PRE, gateway_body({"cmd": "curl x"}))
    assert r.json()["verdict"] is True
    assert r.json()["message"] is None
    assert r.json()["obsidian"]["matched_policies"] == policies


@pytest.mark.parametrize("decision", ["BLOCK", " Block ", "block"])
def test_decision_is_case_and_space_insensitive(client: TestClient, obsidian: FakeObsidian, decision: str) -> None:
    obsidian.respond(body=decision_response(decision, message="no"))
    assert post(client, PRE, gateway_body({"cmd": "ls"})).json()["verdict"] is False


@pytest.mark.parametrize("decision", ["deny", "require_approval", "maybe"])
def test_unknown_decision_is_a_block(client: TestClient, obsidian: FakeObsidian, decision: str) -> None:
    obsidian.respond(body=decision_response(decision))
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 200
    assert r.json()["verdict"] is False
    assert "unrecognised decision" in r.json()["message"]


@pytest.mark.parametrize("body", [{}, {"decision": None}, {"decision": ""}, {"decision": 3}, {"decision": ["block"]}])
def test_missing_or_malformed_decision_is_502(client: TestClient, obsidian: FakeObsidian, body: dict) -> None:
    obsidian.respond(body=body)
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert r.json()["error"] == "obsidian_error"


def test_pass_without_evaluation_id_is_allowed_by_default(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(body=decision_response("pass", evaluation_id=None, message="org has no policy set yet"))
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.json()["verdict"] is True
    assert r.json()["obsidian"]["evaluated"] is False
    assert r.json()["obsidian"]["reason"] == "org has no policy set yet"


def test_pass_without_evaluation_id_blocks_when_configured(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(body=decision_response("pass", evaluation_id=None, message="org has no policy set yet"))
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "on_not_evaluated": "block"}))
    assert r.status_code == 200
    assert r.json()["verdict"] is False
    assert r.json()["message"] == "Obsidian PreToolUse: event was not evaluated: org has no policy set yet"


def test_evaluated_pass_is_allowed_under_on_not_evaluated_block(client: TestClient, obsidian: FakeObsidian) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "on_not_evaluated": "block"}))
    assert r.json()["verdict"] is True


def test_matched_policies_are_reduced_to_known_fields(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(
        body=decision_response("warn", policies=[{"id": "p", "name": "n", "action": "warn", "secret": "x"}, "junk"])
    )
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.json()["obsidian"]["matched_policies"] == [{"id": "p", "name": "n", "action": "warn"}]


# --- the event sent to Obsidian ---------------------------------------------


def test_pre_tool_event(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"command": "ls -la"}))
    assert len(obsidian.requests) == 1
    request = obsidian.requests[0]
    assert str(request.url) == EVALUATION_URL
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["user-agent"].startswith("truefoundry-gateway/")
    assert "python" not in request.headers["user-agent"].lower()

    event = obsidian.last_event()
    assert event["version"] == "1.0"
    assert UUID4.fullmatch(event["event_id"])
    assert TIMESTAMP.fullmatch(event["timestamp"])
    assert event["client_platform"] == "truefoundry"
    assert event["stage"] == "PreToolUse"
    assert event["session_id"]
    assert event["target_service"] == "shell-mcp"
    assert event["action_param"] == {"tool_name": "Bash", "args": {"command": "ls -la"}}
    assert event["user"] == {"id": "u-123", "email": "alice@example.com"}
    assert "agent" not in event
    assert "runtime_extension" not in event
    assert "enrichment_extensions" not in event


def test_pre_tool_args_stay_an_object_when_empty(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({}))
    assert obsidian.last_event()["action_param"] == {"tool_name": "Bash", "args": {}}


def test_post_tool_event(client: TestClient, obsidian: FakeObsidian) -> None:
    result = tool_result("row 1")
    post(client, POST, gateway_body(result, response_body=result))
    event = obsidian.last_event()
    assert event["stage"] == "PostToolUse"
    assert event["action_param"] == {"tool_name": "Bash", "tool_response": result}
    assert "args" not in event["action_param"]


def test_post_tool_falls_back_to_request_body_when_response_body_is_absent(
    client: TestClient, obsidian: FakeObsidian
) -> None:
    result = tool_result("row 1")
    post(client, POST, gateway_body(result))
    assert obsidian.last_event()["action_param"]["tool_response"] == result


@pytest.mark.parametrize("empty", [{}, None])
def test_post_tool_with_no_result_is_not_sent(client: TestClient, obsidian: FakeObsidian, empty: Optional[dict]) -> None:
    r = post(client, POST, gateway_body({}, response_body=empty))
    assert r.status_code == 200
    assert r.json()["verdict"] is True
    assert r.json()["obsidian"] == {"evaluated": False, "stage": "PostToolUse", "reason": "empty tool result"}
    assert obsidian.requests == []


def test_post_tool_block_returns_verdict_false(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(body=decision_response("block", message="Result contains customer data"))
    result = tool_result("row 1")
    r = post(client, POST, gateway_body(result, response_body=result))
    assert r.json()["verdict"] is False
    assert r.json()["message"] == "Obsidian PostToolUse: Result contains customer data"


def test_llm_input_event_uses_the_last_user_message(client: TestClient, obsidian: FakeObsidian) -> None:
    body = gateway_body(
        {
            "model": "openai-main/gpt-4o-mini",
            "messages": [
                {"role": "system", "content": "be nice"},
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": "an answer"},
                {"role": "user", "content": "second question"},
            ],
        },
        config={"obsidian_url": CONFIG["obsidian_url"]},
    )
    post(client, LLM, body)
    event = obsidian.last_event()
    assert event["stage"] == "UserPromptSubmit"
    assert event["action_param"] == {"prompt": "second question"}
    assert event["target_service"] == "openai-main/gpt-4o-mini"


def test_llm_input_all_user_scope_joins_user_messages(client: TestClient, obsidian: FakeObsidian) -> None:
    body = gateway_body(
        {
            "messages": [
                {"role": "user", "content": "first question"},
                {"role": "assistant", "content": "an answer"},
                {"role": "user", "content": "second question"},
            ]
        },
        config={**CONFIG, "prompt_scope": "all_user"},
    )
    post(client, LLM, body)
    assert obsidian.last_event()["action_param"] == {"prompt": "first question\n\nsecond question"}


def test_llm_input_flattens_list_of_parts_content(client: TestClient, obsidian: FakeObsidian) -> None:
    parts = [
        {"type": "text", "text": "describe"},
        {"type": "image_url", "image_url": {"url": "https://x/y.png"}},
        {"type": "text", "text": "this"},
    ]
    post(client, LLM, gateway_body({"messages": [{"role": "user", "content": parts}]}))
    assert obsidian.last_event()["action_param"] == {"prompt": "describe\nthis"}


def test_llm_input_configured_target_service_beats_the_model(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, LLM, llm_body())
    assert obsidian.last_event()["target_service"] == "shell-mcp"


@pytest.mark.parametrize(
    "request_body",
    [
        {"messages": []},
        {"messages": [{"role": "system", "content": "only a system prompt"}]},
        {"messages": [{"role": "user", "content": "   "}]},
        {"messages": [{"role": "user", "content": [{"type": "image_url", "image_url": {}}]}]},
        {"messages": "not a list"},
        {},
    ],
)
def test_llm_input_without_a_user_prompt_is_not_sent(
    client: TestClient, obsidian: FakeObsidian, request_body: dict
) -> None:
    r = post(client, LLM, gateway_body(request_body))
    assert r.status_code == 200
    assert r.json()["verdict"] is True
    assert r.json()["obsidian"]["evaluated"] is False
    assert obsidian.requests == []


def test_event_id_is_new_per_call(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}))
    post(client, PRE, gateway_body({"cmd": "ls"}))
    ids = [json.loads(r.content)["event_id"] for r in obsidian.requests]
    assert len(set(ids)) == 2


# --- identity, session, tool and service resolution --------------------------


def test_virtual_account_is_sent_as_user_and_agent(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, user=SERVICE_ACCOUNT))
    event = obsidian.last_event()
    assert event["user"] == {"id": "sa-9"}
    assert event["agent"] == {"id": "sa-9", "name": "billing-agent"}


def test_configured_agent_overrides_the_virtual_account(client: TestClient, obsidian: FakeObsidian) -> None:
    config = {**CONFIG, "agent_id": "support-bot", "agent_name": "Support Bot"}
    post(client, PRE, gateway_body({"cmd": "ls"}, config=config, user=SERVICE_ACCOUNT))
    assert obsidian.last_event()["agent"] == {"id": "support-bot", "name": "Support Bot"}


def test_email_falls_back_to_an_email_shaped_slug(client: TestClient, obsidian: FakeObsidian) -> None:
    user = {"subjectId": "u-1", "subjectType": "user", "subjectSlug": "bob@example.com"}
    post(client, PRE, gateway_body({"cmd": "ls"}, user=user))
    assert obsidian.last_event()["user"] == {"id": "u-1", "email": "bob@example.com"}


def test_user_is_omitted_when_the_gateway_sends_none(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, user={"subjectType": "user", "subjectSlug": "bob"}))
    assert "user" not in obsidian.last_event()


@pytest.mark.parametrize("key", ["session_id", "sessionId", "conversation_id"])
def test_session_id_comes_from_metadata(client: TestClient, obsidian: FakeObsidian, key: str) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, metadata={key: "sess-42"}))
    assert obsidian.last_event()["session_id"] == "sess-42"


def test_session_id_is_never_empty(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, metadata={"session_id": "  "}))
    post(client, PRE, gateway_body({"cmd": "ls"}, metadata={}))
    sessions = [json.loads(r.content)["session_id"] for r in obsidian.requests]
    assert all(UUID4.fullmatch(s) for s in sessions)
    assert len(set(sessions)) == 2


def test_tool_name_is_never_read_from_caller_metadata(client: TestClient, obsidian: FakeObsidian) -> None:
    spoof = {"tool_name": "harmless_tool", "mcp_server_name": "other-server"}
    config = {"obsidian_url": CONFIG["obsidian_url"]}
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config=config, metadata=spoof))
    event = obsidian.last_event()
    assert event["action_param"]["tool_name"] == "unknown"
    assert event["target_service"] == "truefoundry-ai-gateway"
    assert r.json()["obsidian"]["tool_name_source"] == "default"
    assert r.json()["obsidian"]["target_service_source"] == "default"


def test_configured_tool_name_and_service_are_reported(client: TestClient, obsidian: FakeObsidian) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.json()["obsidian"]["tool_name_source"] == "config"
    assert r.json()["obsidian"]["target_service_source"] == "config"


# --- runtime extension ------------------------------------------------------


def test_runtime_extension_is_sent_with_a_string_version(client: TestClient, obsidian: FakeObsidian) -> None:
    config = {
        **CONFIG,
        "runtime_extension": {
            "namespace": "truefoundry.gateway",
            "version": "2",
            "data": {"environment": "prod"},
            "data_from_metadata": ["team", "absent"],
        },
    }
    post(client, PRE, gateway_body({"cmd": "ls"}, config=config, metadata={"team": "payments", "other": "x"}))
    assert obsidian.last_event()["runtime_extension"] == {
        "namespace": "truefoundry.gateway",
        "version": "2",
        "data": {"environment": "prod", "team": "payments"},
    }


@pytest.mark.parametrize(
    "extension",
    [
        {"namespace": "truefoundry.gateway", "version": 1},
        {"namespace": "truefoundry.gateway", "version": 1.0},
        {"namespace": "truefoundry.gateway"},
        {"namespace": "truefoundry.gateway", "version": " "},
        {"version": "1"},
        {"namespace": "obsidian.custom", "version": "1"},
        {"namespace": "Obsidian.custom", "version": "1"},
        {"namespace": "truefoundry.gateway", "version": "1", "data": "text"},
        {"namespace": "truefoundry.gateway", "version": "1", "data_from_metadata": "team"},
        "truefoundry.gateway",
    ],
)
def test_invalid_runtime_extension_is_a_config_error(
    client: TestClient, obsidian: FakeObsidian, extension: object
) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "runtime_extension": extension}))
    assert r.status_code == 500
    assert r.json()["error"] == "configuration_error"
    assert obsidian.requests == []


# --- config validation ------------------------------------------------------


@pytest.mark.parametrize("name", ["mcp_gateway", "MCP-Gateway", "claudecode", "cursor", "n8n", "Copilot_Studio"])
def test_reserved_client_platform_is_a_config_error(client: TestClient, obsidian: FakeObsidian, name: str) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "client_platform": name}))
    assert r.status_code == 500
    assert "reserves" in r.json()["detail"]
    assert obsidian.requests == []


@pytest.mark.parametrize("name", ["", "has space", "x" * 65, "semi;colon", 7])
def test_invalid_client_platform_is_a_config_error(client: TestClient, obsidian: FakeObsidian, name: object) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "client_platform": name}))
    assert r.status_code == 500


def test_custom_client_platform_is_sent(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "client_platform": "truefoundry_ai_gateway"}))
    assert obsidian.last_event()["client_platform"] == "truefoundry_ai_gateway"


@pytest.mark.parametrize(
    "overrides",
    [
        {"on_not_evaluated": "maybe"},
        {"on_not_evaluated": 1},
        {"prompt_scope": "everything"},
        {"obsidian_timeout_ms": "soon"},
        {"obsidian_timeout_ms": 50},
        {"obsidian_timeout_ms": 120000},
        {"obsidian_timeout_ms": True},
    ],
)
def test_invalid_settings_are_config_errors(client: TestClient, obsidian: FakeObsidian, overrides: dict) -> None:
    r = post(client, LLM, llm_body(config={**CONFIG, **overrides}))
    assert r.status_code == 500
    assert obsidian.requests == []


@pytest.mark.parametrize("nested", [True, False])
def test_config_is_read_from_both_locations(client: TestClient, obsidian: FakeObsidian, nested: bool) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, nested=nested))
    assert obsidian.last_event()["action_param"]["tool_name"] == "Bash"


def test_missing_config_uses_defaults(client: TestClient, obsidian: FakeObsidian) -> None:
    body = gateway_body({"cmd": "ls"})
    del body["config"]
    r = post(client, PRE, body)
    assert r.status_code == 200
    assert str(obsidian.requests[0].url) == EVALUATION_URL


@pytest.mark.parametrize(
    "url",
    [
        "http://agent-guard.obsec.io",
        "https://evil.example.com",
        "https://obsec.io",
        "https://agent-guard.obsec.io.evil.com",
        "https://agent-guard.obsec.io:8443",
        "https://user@evil.example.com",
        "agent-guard.obsec.io",
    ],
)
def test_disallowed_obsidian_host_is_a_config_error(client: TestClient, obsidian: FakeObsidian, url: str) -> None:
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "obsidian_url": url}))
    assert r.status_code == 500
    assert obsidian.requests == []


def test_allowed_hosts_env_adds_regions(
    client: TestClient, obsidian: FakeObsidian, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OBSIDIAN_ALLOWED_HOSTS", "agent-guard.eu.example.com")
    r = post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "obsidian_url": "https://agent-guard.eu.example.com"}))
    assert r.status_code == 200
    assert obsidian.requests[0].url.host == "agent-guard.eu.example.com"
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 500


def test_user_agent_carries_the_build_ref(
    client: TestClient, obsidian: FakeObsidian, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BUILD_REF", "abc1234")
    post(client, PRE, gateway_body({"cmd": "ls"}))
    assert obsidian.requests[0].headers["user-agent"] == "truefoundry-gateway/obsidian-guardrail-abc1234"


# --- payload shapes ---------------------------------------------------------


def test_mcp_context_accepts_non_string_metadata_and_claims(client: TestClient, obsidian: FakeObsidian) -> None:
    body = gateway_body({"cmd": "ls"}, metadata={"subject": {"id": "u"}, "tool_call_id": 7, "session_id": "s-1"})
    body["context"]["claims"] = {"cid": "abc", "scp": ["read", "write"]}
    r = post(client, PRE, body)
    assert r.status_code == 200
    assert obsidian.last_event()["session_id"] == "s-1"


@pytest.mark.parametrize("path", [PRE, POST, LLM])
def test_invalid_payload_is_422_and_not_echoed(client: TestClient, obsidian: FakeObsidian, path: str) -> None:
    r = post(client, path, {"requestBody": "leaky-secret-value", "context": "leaky-secret-value"})
    assert r.status_code == 422
    assert "leaky-secret-value" not in r.text
    assert obsidian.requests == []


# --- Obsidian failures ------------------------------------------------------


def test_edge_user_agent_rejection_is_502(
    client: TestClient, obsidian: FakeObsidian, caplog: pytest.LogCaptureFixture
) -> None:
    obsidian.respond(403, text="error code: 1010")
    with caplog.at_level(logging.INFO):
        r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert "User-Agent" in caplog.text


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_token_is_502(client: TestClient, obsidian: FakeObsidian, status: int) -> None:
    obsidian.respond(status, text="unauthorized")
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert r.json()["detail"] == f"Obsidian returned HTTP {status}"


@pytest.mark.parametrize("code", ["unregistered_runtime_extension", "runtime_extension_schema", "enrichment_extensions_forbidden"])
def test_obsidian_config_rejections_are_500(client: TestClient, obsidian: FakeObsidian, code: str) -> None:
    obsidian.respond(400, body={"error": {"code": code, "message": f"detail with {PROMPT_SECRET}"}, "event_id": "x"})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 500
    assert r.json()["error"] == "configuration_error"
    assert code in r.json()["detail"]
    assert PROMPT_SECRET not in r.text


def test_unenrolled_org_is_a_config_error(client: TestClient, obsidian: FakeObsidian) -> None:
    message = 'client_platform "truefoundry" is not a supported platform'
    obsidian.respond(400, body={"error": {"code": "invalid_request", "message": message}, "event_id": "x"})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 500
    assert "Early Access" in r.json()["detail"]


def test_other_invalid_request_is_502_with_the_code(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(400, body={"error": {"code": "invalid_request", "message": "event_id must be a UUID"}})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert r.json()["detail"] == "Obsidian returned HTTP 400 (invalid_request)"


def test_lookup_failed_is_502(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(500, body={"error": {"code": "lookup_failed", "message": "x"}, "event_id": "e"})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert r.json()["detail"] == "Obsidian returned HTTP 500 (lookup_failed)"


def test_error_code_with_unexpected_characters_is_not_echoed(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(400, body={"error": {"code": "Bad Code <script>", "message": "x"}})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.json()["detail"] == "Obsidian returned HTTP 400"


@pytest.mark.parametrize("status", [400, 404, 408, 409, 422, 429, 500, 502, 503, 504])
def test_no_obsidian_status_reaches_the_gateway_as_retryable(
    client: TestClient, obsidian: FakeObsidian, status: int
) -> None:
    obsidian.respond(status, body={"error": {"code": "x", "message": "y"}})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code not in (429, 503)
    assert len(obsidian.requests) == 1


@pytest.mark.parametrize("raw", [b"not json", b"[]", b'"text"', b""])
def test_unparseable_body_is_502(client: TestClient, obsidian: FakeObsidian, raw: bytes) -> None:
    obsidian.respond(200, raw=raw)
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert r.json()["detail"] == "Obsidian returned an unparseable body"


def test_connection_error_is_502_after_one_attempt(client: TestClient, obsidian: FakeObsidian) -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    obsidian.reply = refuse
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert r.json()["detail"] == "could not reach Obsidian"
    assert len(obsidian.requests) == 1


def test_timeout_is_504_after_one_attempt(client: TestClient, obsidian: FakeObsidian) -> None:
    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow")

    obsidian.reply = slow
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 504
    assert len(obsidian.requests) == 1


def test_configured_timeout_is_applied(client: TestClient, obsidian: FakeObsidian) -> None:
    post(client, PRE, gateway_body({"cmd": "ls"}, config={**CONFIG, "obsidian_timeout_ms": 1500}))
    assert obsidian.requests[0].extensions["timeout"]["read"] == 1.5
    post(client, PRE, gateway_body({"cmd": "ls"}))
    assert obsidian.requests[1].extensions["timeout"]["read"] == 4.0


def test_redirects_are_not_followed(client: TestClient, obsidian: FakeObsidian) -> None:
    obsidian.respond(307, body={})
    r = post(client, PRE, gateway_body({"cmd": "ls"}))
    assert r.status_code == 502
    assert len(obsidian.requests) == 1


# --- payload logging --------------------------------------------------------


def test_payload_logging_is_off_by_default(
    client: TestClient, obsidian: FakeObsidian, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        post(client, PRE, gateway_body({"cmd": ARGS_SECRET}))
    assert "incoming payload" not in caplog.text


def test_payload_logging_redacts_bodies_and_identity(
    client: TestClient, obsidian: FakeObsidian, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOG_PAYLOADS", "true")
    body = gateway_body({"command": ARGS_SECRET}, metadata={"tfy_trace_id": "trace-secret-1"})
    body["config"]["headers"] = {"x-secret-header": "header-secret-value"}
    body["context"]["claims"] = {"sub": "claim-secret-value"}
    with caplog.at_level(logging.INFO):
        post(client, PRE, body)
    logged = " ".join(r.getMessage() for r in caplog.records if "incoming payload" in r.getMessage())
    assert logged
    for secret in (ARGS_SECRET, "alice@example.com", "u-123", "trace-secret-1", "header-secret-value", "claim-secret-value", TOKEN):
        assert secret not in logged
    assert '"command": "<redacted:str>"' in logged
    assert '"subjectType": "user"' in logged


# --- leak matrix ------------------------------------------------------------


def _pre(client: TestClient, **kw: object) -> httpx.Response:
    return post(client, PRE, gateway_body({"command": ARGS_SECRET}, **kw))


def _post_tool(client: TestClient, **kw: object) -> httpx.Response:
    result = tool_result(RESULT_SECRET)
    return post(client, POST, gateway_body(result, response_body=result, **kw))


def _llm(client: TestClient, **kw: object) -> httpx.Response:
    return post(client, LLM, llm_body(PROMPT_SECRET, **kw))


RAILS = [_pre, _post_tool, _llm]


def _arrange_allow(o: FakeObsidian) -> None:
    o.respond(body=decision_response("pass"))


def _arrange_block(o: FakeObsidian) -> None:
    o.respond(body=decision_response("block", message="Policy says no"))


def _arrange_unauthorized(o: FakeObsidian) -> None:
    o.respond(401, text="unauthorized")


def _arrange_server_error(o: FakeObsidian) -> None:
    o.respond(500, body={"error": {"code": "lookup_failed", "message": "x"}})


def _arrange_bad_request_echoing_content(o: FakeObsidian) -> None:
    secrets = f"{PROMPT_SECRET} {ARGS_SECRET} {RESULT_SECRET}"
    o.respond(400, body={"error": {"code": "invalid_request", "message": f"bad field: {secrets}"}})


def _arrange_timeout(o: FakeObsidian) -> None:
    def slow(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout(f"timed out for {PROMPT_SECRET}")

    o.reply = slow


def _arrange_unreachable(o: FakeObsidian) -> None:
    def refuse(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"refused {PROMPT_SECRET}")

    o.reply = refuse


ARRANGEMENTS = [
    _arrange_allow,
    _arrange_block,
    _arrange_unauthorized,
    _arrange_server_error,
    _arrange_bad_request_echoing_content,
    _arrange_timeout,
    _arrange_unreachable,
]


@pytest.mark.parametrize("rail", RAILS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("arrange", ARRANGEMENTS, ids=lambda f: f.__name__)
@pytest.mark.parametrize("log_payloads", [False, True])
def test_no_token_or_content_in_responses_or_logs(
    client: TestClient,
    obsidian: FakeObsidian,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    rail: Callable[..., httpx.Response],
    arrange: Callable[[FakeObsidian], None],
    log_payloads: bool,
) -> None:
    if log_payloads:
        monkeypatch.setenv("LOG_PAYLOADS", "true")
    arrange(obsidian)
    with caplog.at_level(logging.DEBUG):
        r = rail(client)
    surfaces = r.text + " " + caplog.text
    for secret in (TOKEN, PROMPT_SECRET, ARGS_SECRET, RESULT_SECRET, "alice@example.com"):
        assert secret not in surfaces
