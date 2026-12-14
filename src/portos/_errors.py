"""Exceptions raised by the SDK."""

from __future__ import annotations

import json
import typing as _t

import httpx

__all__ = ["PortOSError", "ApiError", "AuthError", "PortOSConnectionError"]


class PortOSError(Exception):
    """Base of every exception the SDK raises."""


class ApiError(PortOSError):
    """The API answered with an error status.

    ``code`` and ``family`` come from the API's ``Error`` schema; compare them with
    :class:`portos.ErrorCodes` / :class:`portos.ErrorFamilies`. Both are open sets: a
    newer API can return values this SDK version does not list.
    """

    def __init__(
        self,
        status: int,
        *,
        code: str | None = None,
        family: str | None = None,
        message: str = "",
        details: _t.Any = None,
        errors: _t.Any = None,
        body: _t.Any = None,
        headers: httpx.Headers | None = None,
        operation_id: str | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.family = family
        self.message = message
        self.details = details
        self.errors = errors
        self.body = body
        self.headers = headers if headers is not None else httpx.Headers()
        self.operation_id = operation_id
        super().__init__(str(self))

    @property
    def request_id(self) -> str | None:
        """The server's request id, if it sent one (quote it in support requests)."""
        for name in ("x-request-id", "x-amzn-requestid", "x-correlation-id"):
            if name in self.headers:
                return self.headers[name]
        return None

    def __str__(self) -> str:
        kind = "/".join(x for x in (self.family, self.code) if x)
        where = f" ({self.operation_id})" if self.operation_id else ""
        head = f"HTTP {self.status}{where}"
        if kind:
            head += f" {kind}"
        return f"{head}: {self.message}" if self.message else head

    def __repr__(self) -> str:
        return (
            f"ApiError(status={self.status!r}, code={self.code!r}, family={self.family!r}, "
            f"message={self.message!r})"
        )

    @classmethod
    def from_response(cls, response: httpx.Response, operation_id: str | None = None) -> ApiError:
        """Decode an error response. Bodies that are not the Error schema keep their text."""
        body: _t.Any = None
        try:
            body = response.json()
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            body = response.text[:2000] if response.content else None
        code = family = None
        message = ""
        details = errors = None
        if isinstance(body, dict):
            code = _str_or_none(body.get("code"))
            family = _str_or_none(body.get("family"))
            message = str(body.get("message") or body.get("error_description") or body.get("error") or "")
            details = body.get("details")
            errors = body.get("errors")
        elif isinstance(body, str):
            message = body
        if not message:
            message = response.reason_phrase
        return cls(
            response.status_code,
            code=code,
            family=family,
            message=message,
            details=details,
            errors=errors,
            body=body,
            headers=response.headers,
            operation_id=operation_id,
        )


class AuthError(PortOSError):
    """Getting, refreshing or revoking a token failed, or an authorization response was refused.

    ``error`` is the OAuth error code (``invalid_grant``, ``access_denied``, ``expired_token``,
    ``invalid_state`` ...) and ``error_description`` the server's text. Never carries a secret.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        error: str | None = None,
        error_description: str | None = None,
        headers: httpx.Headers | None = None,
    ) -> None:
        self.status = status
        self.error = error
        self.error_description = error_description
        self.headers = headers if headers is not None else httpx.Headers()
        super().__init__(message)

    @property
    def request_id(self) -> str | None:
        """The server's request id, if it sent one."""
        return self.headers.get("x-request-id")


class PortOSConnectionError(PortOSError):
    """The request did not get an HTTP response (network error or timeout), after retries."""


def _str_or_none(value: _t.Any) -> str | None:
    return value if isinstance(value, str) else None
