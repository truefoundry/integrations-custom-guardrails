"""The guardrail's Bearer token is the Entra app's client secret; the wrapper uses it per request and stores nothing."""

from __future__ import annotations

from fastapi import HTTPException, Request

MISSING_SECRET_DETAIL = "missing bearer token: set the guardrail's Bearer token to the Entra app's client secret"


def client_secret(request: Request) -> str:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail=MISSING_SECRET_DETAIL)
    return token.strip()
