"""Pull the text Purview should see out of gateway request and response bodies.

Covers OpenAI chat completions and legacy completions, the OpenAI Responses API and the
Anthropic Messages API. Tool-call arguments count as text because they can carry the same
data as a prompt. Images, audio and files are skipped: this wrapper only sends text.
"""

from __future__ import annotations

import json

SEPARATOR = "\n\n"
USER_ROLE = "user"


def _json_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return json.dumps(value, ensure_ascii=False)


def _part_texts(content: object) -> list[str]:
    """Text from a message ``content``: a string, or a list of typed parts."""
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for part in content:
        if isinstance(part, str):
            texts.append(part)
        elif isinstance(part, dict):
            texts.extend(_typed_part_texts(part))
    return texts


def _typed_part_texts(part: dict) -> list[str]:
    part_type = part.get("type")
    if isinstance(part.get("text"), str):
        return [part["text"]]
    if part_type == "tool_use":
        return [_json_text(part.get("input"))]
    if part_type == "tool_result":
        return _part_texts(part.get("content"))
    if part_type == "function_call":
        return [_json_text(part.get("arguments"))]
    if part_type == "function_call_output":
        return [_json_text(part.get("output"))]
    return []


def _tool_call_texts(message: dict) -> list[str]:
    texts: list[str] = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") if isinstance(call, dict) else None
        if isinstance(function, dict):
            texts.append(_json_text(function.get("arguments")))
    function_call = message.get("function_call")
    if isinstance(function_call, dict):
        texts.append(_json_text(function_call.get("arguments")))
    return texts


def _message_texts(message: object) -> list[str]:
    if isinstance(message, str):
        return [message]
    if not isinstance(message, dict):
        return []
    if message.get("type") in ("function_call", "function_call_output"):
        return _typed_part_texts(message)
    return _part_texts(message.get("content")) + _tool_call_texts(message)


def _join(texts: list[str]) -> str:
    return SEPARATOR.join(t for t in texts if t and t.strip())


def _last_user(messages: list) -> list[str]:
    for message in reversed(messages):
        if isinstance(message, dict) and message.get("role") == USER_ROLE:
            return _message_texts(message)
    return []


def input_text(request_body: dict, scan: str) -> str:
    messages = request_body.get("messages")
    responses_input = request_body.get("input")
    prompt = request_body.get("prompt")

    if scan == "last_user":
        if isinstance(messages, list):
            return _join(_last_user(messages))
        if isinstance(responses_input, str):
            return _join([responses_input])
        if isinstance(responses_input, list):
            return _join(_last_user(responses_input))
        return _join(_part_texts(prompt))

    texts: list[str] = []
    texts.extend(_part_texts(request_body.get("system")))
    if isinstance(request_body.get("instructions"), str):
        texts.append(request_body["instructions"])
    if isinstance(messages, list):
        for message in messages:
            texts.extend(_message_texts(message))
    if isinstance(responses_input, str):
        texts.append(responses_input)
    elif isinstance(responses_input, list):
        for item in responses_input:
            texts.extend(_message_texts(item))
    texts.extend(_part_texts(prompt))
    return _join(texts)


def output_text(response_body: dict) -> str:
    texts: list[str] = []
    for choice in response_body.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        if isinstance(choice.get("text"), str):
            texts.append(choice["text"])
        message = choice.get("message")
        if isinstance(message, dict):
            texts.extend(_message_texts(message))
    texts.extend(_part_texts(response_body.get("content")))
    for item in response_body.get("output") or []:
        texts.extend(_message_texts(item))
    return _join(texts)
