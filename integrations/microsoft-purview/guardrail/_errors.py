"""Errors that become a non-2xx response. Never 429 or 503: the gateway retries those."""

from __future__ import annotations

from typing import Optional


class WrapperError(Exception):
    def __init__(
        self,
        status_code: int,
        error: str,
        code: str,
        detail: str,
        *,
        request_id: Optional[str] = None,
    ) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.error = error
        self.code = code
        self.detail = detail
        self.request_id = request_id

    def body(self) -> dict:
        body = {"error": self.error, "code": self.code, "detail": self.detail}
        if self.request_id:
            body["graph_request_id"] = self.request_id
        return body


def purview_error(code: str, detail: str, *, request_id: Optional[str] = None) -> WrapperError:
    return WrapperError(502, "purview_error", code, detail, request_id=request_id)


def purview_timeout(detail: str) -> WrapperError:
    return WrapperError(504, "purview_error", "timeout", detail)
