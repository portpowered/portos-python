"""Request/response observers for logging and metrics. Secret headers are always redacted."""

from __future__ import annotations

import dataclasses
import typing as _t

import httpx

__all__ = ["RequestInfo", "ResponseInfo", "redact_headers", "REDACTED_HEADERS"]

REDACTED_HEADERS = frozenset({"authorization", "dpop", "cookie", "set-cookie", "proxy-authorization"})


def redact_headers(headers: _t.Mapping[str, str] | httpx.Headers) -> dict[str, str]:
    """A copy of ``headers`` with Authorization, DPoP, Cookie, Set-Cookie and Proxy-Authorization hidden."""
    items = headers.multi_items() if isinstance(headers, httpx.Headers) else list(headers.items())
    return {k.lower(): ("<redacted>" if k.lower() in REDACTED_HEADERS else v) for k, v in items}


@dataclasses.dataclass(frozen=True)
class RequestInfo:
    """One HTTP request about to be sent (API calls, token requests, retries)."""

    method: str
    url: str
    headers: _t.Mapping[str, str]


@dataclasses.dataclass(frozen=True)
class ResponseInfo:
    """The status and headers of one HTTP response (the body is not read here)."""

    method: str
    url: str
    status: int
    headers: _t.Mapping[str, str]
    request_id: str | None


def request_info(request: httpx.Request) -> RequestInfo:
    return RequestInfo(method=request.method, url=str(request.url.copy_with(query=None)), headers=redact_headers(request.headers))


def response_info(response: httpx.Response) -> ResponseInfo:
    request = response.request
    return ResponseInfo(
        method=request.method,
        url=str(request.url.copy_with(query=None)),
        status=response.status_code,
        headers=redact_headers(response.headers),
        request_id=response.headers.get("x-request-id"),
    )
