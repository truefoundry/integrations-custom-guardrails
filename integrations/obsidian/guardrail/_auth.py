"""The guardrail's Bearer token is the Obsidian gateway token; the wrapper forwards it and stores nothing."""

from __future__ import annotations

from fastapi import HTTPException, Request

MISSING_TOKEN_DETAIL = "missing bearer token: set the guardrail's Bearer token to an Obsidian gateway token"


def obsidian_token(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail=MISSING_TOKEN_DETAIL)
    return token.strip()
