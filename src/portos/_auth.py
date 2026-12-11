"""Authentication: static bearer token, token provider callback, OAuth refresh-token grant.

Every class is an ``httpx.Auth``, so it works with the sync and the async client alike.
Tokens are never logged and never appear in ``repr``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import threading
import time
import typing as _t
import urllib.parse

import httpx

from portos._errors import AuthError

__all__ = ["BearerAuth", "TokenProviderAuth", "RefreshTokenAuth", "TokenSet"]


class BearerAuth(httpx.Auth):
    """A static access token."""

    def __init__(self, access_token: str) -> None:
        if not access_token:
            raise ValueError("access_token is empty")
        self._token = access_token

    def auth_flow(self, request: httpx.Request) -> _t.Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request

    def __repr__(self) -> str:
        return "BearerAuth(<redacted>)"


class TokenProviderAuth(httpx.Auth):
    """Calls ``provider()`` for a token on every request.

    The provider may be a plain function or, with the async client, a coroutine function.
    It owns caching and refresh (for example a secrets manager or an existing auth library).
    """

    def __init__(self, provider: _t.Callable[[], _t.Union[str, _t.Awaitable[str]]]) -> None:
        self._provider = provider

    def sync_auth_flow(self, request: httpx.Request) -> _t.Generator[httpx.Request, httpx.Response, None]:
        token = self._provider()
        if inspect.isawaitable(token):
            raise TypeError("an async token provider needs AsyncPortOS")
        request.headers["Authorization"] = f"Bearer {token}"
        yield request

    async def async_auth_flow(self, request: httpx.Request) -> _t.AsyncGenerator[httpx.Request, httpx.Response]:
        token = self._provider()
        if inspect.isawaitable(token):
            token = await token
        request.headers["Authorization"] = f"Bearer {token}"
        yield request

    def __repr__(self) -> str:
        return "TokenProviderAuth(<provider>)"


@dataclasses.dataclass(frozen=True)
class TokenSet:
    """Tokens returned by the token endpoint. ``repr`` hides the secrets."""

    access_token: str = dataclasses.field(repr=False)
    expires_at: float | None
    refresh_token: str | None = dataclasses.field(default=None, repr=False)
    scope: str | None = None
    token_type: str = "Bearer"


class RefreshTokenAuth(httpx.Auth):
    """OAuth 2.0 refresh-token grant against the contract's token URL.

    Gets an access token on first use, refreshes it ``leeway`` seconds before it expires
    and once more when the API answers 401. A rotated refresh token replaces the old one;
    ``on_tokens`` is called with every new :class:`TokenSet` so the caller can persist it.
    Concurrent requests share one refresh (a lock per client kind; the second caller reuses
    the first caller's new token).
    """

    requires_response_body = True

    def __init__(
        self,
        refresh_token: str,
        *,
        client_id: str,
        client_secret: str | None = None,
        token_url: str | None = None,
        scope: str | None = None,
        access_token: str | None = None,
        expires_at: float | None = None,
        on_tokens: _t.Callable[[TokenSet], None] | None = None,
        clock: _t.Callable[[], float] = time.time,
        leeway: float = 30.0,
    ) -> None:
        if token_url is None:
            from portos._generated import TOKEN_URL

            token_url = TOKEN_URL
        self._refresh_token = refresh_token
        self._client_id = client_id
        self._client_secret = client_secret
        self._token_url = token_url
        self._scope = scope
        self._access = access_token
        self._expires_at = expires_at
        self._on_tokens = on_tokens
        self._clock = clock
        self._leeway = leeway
        self._generation = 0
        self._sync_lock = threading.Lock()
        self._async_lock: asyncio.Lock | None = None

    def __repr__(self) -> str:
        return f"RefreshTokenAuth(client_id={self._client_id!r}, token_url={self._token_url!r})"

    # -- state ---------------------------------------------------------------

    def _valid(self) -> str | None:
        if self._access is None:
            return None
        if self._expires_at is not None and self._clock() >= self._expires_at - self._leeway:
            return None
        return self._access

    def _refresh_request(self) -> httpx.Request:
        form = {"grant_type": "refresh_token", "refresh_token": self._refresh_token, "client_id": self._client_id}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        if self._scope:
            form["scope"] = self._scope
        return httpx.Request(
            "POST",
            self._token_url,
            content=urllib.parse.urlencode(form).encode(),
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        )

    def _store(self, response: httpx.Response) -> str:
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
            error = data.get("error") if isinstance(data, dict) else None
            desc = data.get("error_description") if isinstance(data, dict) else None
            raise AuthError(
                f"token refresh failed: HTTP {response.status_code} {error or ''} {desc or ''}".strip(),
                status=response.status_code,
                error=error,
            )
        self._access = str(data["access_token"])
        expires_in = data.get("expires_in")
        self._expires_at = self._clock() + float(expires_in) if expires_in is not None else None
        if data.get("refresh_token"):
            self._refresh_token = str(data["refresh_token"])
        self._generation += 1
        if self._on_tokens is not None:
            self._on_tokens(
                TokenSet(
                    access_token=self._access,
                    expires_at=self._expires_at,
                    refresh_token=self._refresh_token,
                    scope=data.get("scope"),
                    token_type=str(data.get("token_type") or "Bearer"),
                )
            )
        return self._access

    # -- flows -----------------------------------------------------------------

    def sync_auth_flow(self, request: httpx.Request) -> _t.Generator[httpx.Request, httpx.Response, None]:
        generation = self._generation
        token = self._valid()
        if token is None:
            with self._sync_lock:
                token = self._valid()
                if token is None:
                    response = yield self._refresh_request()
                    response.read()
                    token = self._store(response)
                generation = self._generation
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            with self._sync_lock:
                if self._generation == generation:
                    refresh = yield self._refresh_request()
                    refresh.read()
                    self._store(refresh)
                token = self._access or ""
            request.headers["Authorization"] = f"Bearer {token}"
            yield request

    async def async_auth_flow(self, request: httpx.Request) -> _t.AsyncGenerator[httpx.Request, httpx.Response]:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        lock = self._async_lock
        generation = self._generation
        token = self._valid()
        if token is None:
            async with lock:
                token = self._valid()
                if token is None:
                    response = yield self._refresh_request()
                    await response.aread()
                    token = self._store(response)
                generation = self._generation
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        if response.status_code == 401:
            async with lock:
                if self._generation == generation:
                    refresh = yield self._refresh_request()
                    await refresh.aread()
                    self._store(refresh)
                token = self._access or ""
            request.headers["Authorization"] = f"Bearer {token}"
            yield request
