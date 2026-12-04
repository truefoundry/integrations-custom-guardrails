"""The guardrail's Bearer token is the Infertrail API key; the wrapper forwards it and stores nothing."""

from __future__ import annotations

from fastapi import HTTPException, Request

MISSING_KEY_DETAIL = "missing bearer token: set the guardrail's Bearer token to an Infertrail API key"


def infertrail_api_key(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail=MISSING_KEY_DETAIL)
    return token.strip()
