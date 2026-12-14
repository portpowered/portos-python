"""Credentials: static token, token provider, refresh-token grant, client credentials; Bearer or DPoP.

Every class is an ``httpx.Auth``: the client asks it for the ``Authorization`` header before
each request and shows it the response, so it can refresh once after a 401 or retry once with
a fresh DPoP nonce. Token requests are yielded through the same ``httpx`` client, so they use
your injected transport. Works with the sync and the async client alike. Tokens are never
logged and never appear in ``repr``.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
import typing as _t

import httpx

from portos._dpop import DPoP, needs_nonce
from portos._oauth import ClientAuthMethod, TokenSet, _OAuthCore

__all__ = ["BearerAuth", "TokenProviderAuth", "RefreshTokenAuth", "ClientCredentialsAuth", "TokenSet"]


def _authorize(request: httpx.Request, token: str, token_type: str, dpop: DPoP | None) -> None:
    """Set ``Authorization`` (and ``DPoP``) for a resource request.

    A ``DPoP`` token type sends ``Authorization: DPoP <token>`` plus a proof with ``ath``; a
    ``Bearer`` token is unbound (RFC 9449 section 5) and is sent without a proof.
    """
    if token_type.lower() == "dpop":
        if dpop is None:
            raise ValueError("a DPoP-bound token needs dpop=DPoP(...)")
        request.headers["Authorization"] = f"DPoP {token}"
        request.headers["DPoP"] = dpop.proof(request.method, request.url, access_token=token)
    else:
        request.headers["Authorization"] = f"Bearer {token}"
        if "DPoP" in request.headers:
            del request.headers["DPoP"]


def _wants_nonce(response: httpx.Response, token_type: str, dpop: DPoP | None) -> bool:
    if dpop is None or token_type.lower() != "dpop":
        return False
    changed = dpop.update_nonce(response)
    return needs_nonce(response) and changed


class BearerAuth(httpx.Auth):
    """A static access token (``port auth token``, ``PORTOS_ACCESS_TOKEN``).

    Pass ``token_type="DPoP"`` and ``dpop=`` for a DPoP-bound token.
    """

    def __init__(self, access_token: str, *, token_type: str = "Bearer", dpop: DPoP | None = None) -> None:
        if not access_token:
            raise ValueError("access_token is empty")
        self._token = access_token
        self._type = token_type
        self._dpop = dpop

    def auth_flow(self, request: httpx.Request) -> _t.Generator[httpx.Request, httpx.Response, None]:
        _authorize(request, self._token, self._type, self._dpop)
        response = yield request
        if _wants_nonce(response, self._type, self._dpop):
            _authorize(request, self._token, self._type, self._dpop)
            yield request

    def __repr__(self) -> str:
        return f"BearerAuth(<redacted>, token_type={self._type!r})"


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


TokenFlow = _t.Generator[httpx.Request, httpx.Response, TokenSet]


class _OAuthTokenAuth(httpx.Auth):
    """Caches a :class:`TokenSet`, renews it ``leeway`` seconds before expiry and once after a 401.

    Concurrent requests share one renewal (a lock per client kind; later callers reuse the
    first caller's new token).
    """

    requires_response_body = True

    def __init__(
        self,
        oauth: _OAuthCore,
        *,
        tokens: TokenSet | None,
        on_tokens: _t.Callable[[TokenSet], None] | None,
        leeway: float,
        dpop: DPoP | None,
    ) -> None:
        self._oauth = oauth
        self._tokens = tokens
        self._on_tokens = on_tokens
        self._leeway = leeway
        self._dpop = dpop if dpop is not None else oauth.dpop
        self._generation = 0
        self._sync_lock = threading.Lock()
        self._async_lock: asyncio.Lock | None = None

    @property
    def tokens(self) -> TokenSet | None:
        """The current tokens (store ``tokens.refresh_token`` if you did not pass ``on_tokens``)."""
        return self._tokens

    def _obtain(self) -> TokenFlow:  # pragma: no cover - abstract
        raise NotImplementedError

    def _valid(self) -> TokenSet | None:
        t = self._tokens
        if t is None:
            return None
        if t.expires_at is not None and self._oauth.clock() >= t.expires_at - self._leeway:
            return None
        return t

    def _store(self, tokens: TokenSet) -> TokenSet:
        self._tokens = tokens
        self._generation += 1
        if self._on_tokens is not None:
            self._on_tokens(tokens)
        return tokens

    def _apply(self, request: httpx.Request, tokens: TokenSet) -> None:
        _authorize(request, tokens.access_token, tokens.token_type, self._dpop)

    def _sync_obtain(self) -> TokenFlow:
        flow = self._obtain()
        try:
            step = next(flow)
            while True:
                got = yield step
                got.read()
                step = flow.send(got)
        except StopIteration as done:
            return _t.cast(TokenSet, done.value)

    def sync_auth_flow(self, request: httpx.Request) -> _t.Generator[httpx.Request, httpx.Response, None]:
        generation = self._generation
        tokens = self._valid()
        if tokens is None:
            with self._sync_lock:
                tokens = self._valid()
                if tokens is None:
                    tokens = self._store((yield from self._sync_obtain()))
                generation = self._generation
        self._apply(request, tokens)
        response = yield request
        if _wants_nonce(response, tokens.token_type, self._dpop):
            self._apply(request, tokens)
            response = yield request
        if response.status_code == 401:
            with self._sync_lock:
                if self._generation == generation:
                    self._store((yield from self._sync_obtain()))
                tokens = _t.cast(TokenSet, self._tokens)
            self._apply(request, tokens)
            yield request

    async def async_auth_flow(self, request: httpx.Request) -> _t.AsyncGenerator[httpx.Request, httpx.Response]:
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
        lock = self._async_lock
        generation = self._generation
        tokens = self._valid()
        if tokens is None:
            async with lock:
                tokens = self._valid()
                if tokens is None:
                    flow = self._obtain()
                    try:
                        step = next(flow)
                        while True:
                            got = yield step
                            await got.aread()
                            step = flow.send(got)
                    except StopIteration as done:
                        tokens = self._store(done.value)
                generation = self._generation
        self._apply(request, tokens)
        response = yield request
        if _wants_nonce(response, tokens.token_type, self._dpop):
            self._apply(request, tokens)
            response = yield request
        if response.status_code == 401:
            async with lock:
                if self._generation == generation:
                    flow = self._obtain()
                    try:
                        step = next(flow)
                        while True:
                            got = yield step
                            await got.aread()
                            step = flow.send(got)
                    except StopIteration as done:
                        self._store(done.value)
                tokens = _t.cast(TokenSet, self._tokens)
            self._apply(request, tokens)
            yield request


class RefreshTokenAuth(_OAuthTokenAuth):
    """OAuth 2.0 refresh-token grant.

    Gets an access token on first use (or uses ``access_token`` until ``expires_at``),
    refreshes it ``leeway`` seconds (default 60) before it expires and once more when the API
    answers 401. Port OS rotates refresh tokens: ``on_tokens`` is called with every new
    :class:`TokenSet` so you can persist ``refresh_token``. With ``dpop=`` every refresh
    carries a proof (a DPoP-bound refresh token requires one from the same key).

    Pass either ``client_id`` (+ ``client_secret`` for confidential clients) or ``oauth=``,
    an :class:`OAuthClient` / :class:`AsyncOAuthClient` whose endpoints and settings to use.
    """

    def __init__(
        self,
        refresh_token: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        client_auth_method: ClientAuthMethod | None = None,
        token_url: str | None = None,
        scope: str | None = None,
        resource: str | None = None,
        access_token: str | None = None,
        expires_at: float | None = None,
        token_type: str = "Bearer",
        on_tokens: _t.Callable[[TokenSet], None] | None = None,
        dpop: DPoP | None = None,
        oauth: _OAuthCore | None = None,
        clock: _t.Callable[[], float] = time.time,
        leeway: float = 60.0,
    ) -> None:
        if oauth is None:
            if not client_id:
                raise ValueError("RefreshTokenAuth needs client_id (or oauth=)")
            oauth = _OAuthCore(
                client_id, client_secret, client_auth_method=client_auth_method, token_url=token_url, dpop=dpop, clock=clock
            )
        tokens = (
            TokenSet(access_token=access_token, expires_at=expires_at, refresh_token=refresh_token, token_type=token_type)
            if access_token
            else None
        )
        super().__init__(oauth, tokens=tokens, on_tokens=on_tokens, leeway=leeway, dpop=dpop)
        self._refresh_token = refresh_token
        self._scope = scope
        self._resource = resource

    @classmethod
    def from_tokens(
        cls,
        tokens: TokenSet,
        oauth: _OAuthCore,
        *,
        on_tokens: _t.Callable[[TokenSet], None] | None = None,
        leeway: float = 60.0,
    ) -> RefreshTokenAuth:
        """Continue from tokens you already have (for example the result of ``exchange_code``)."""
        if not tokens.refresh_token:
            raise ValueError("these tokens have no refresh_token")
        return cls(
            tokens.refresh_token,
            oauth=oauth,
            access_token=tokens.access_token,
            expires_at=tokens.expires_at,
            token_type=tokens.token_type,
            on_tokens=on_tokens,
            leeway=leeway,
        )

    def __repr__(self) -> str:
        return f"RefreshTokenAuth(client_id={self._oauth.client_id!r}, token_url={self._oauth.token_url!r})"

    def _obtain(self) -> TokenFlow:
        tokens = yield from self._oauth._refresh_flow(self._refresh_token, self._scope, self._resource, self._dpop)
        if tokens.refresh_token:
            self._refresh_token = tokens.refresh_token
        return tokens


class ClientCredentialsAuth(_OAuthTokenAuth):
    """OAuth 2.0 client credentials grant, for servers and automation (never in a browser or an app).

    Fetches a token on first use, again ``leeway`` seconds before it expires and once after a 401.
    ``client_auth_method`` is ``client_secret_basic`` (default) or ``client_secret_post``.
    """

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        *,
        scope: str | _t.Sequence[str] | None = None,
        resource: str | None = None,
        client_auth_method: ClientAuthMethod | None = None,
        token_url: str | None = None,
        on_tokens: _t.Callable[[TokenSet], None] | None = None,
        dpop: DPoP | None = None,
        oauth: _OAuthCore | None = None,
        clock: _t.Callable[[], float] = time.time,
        leeway: float = 60.0,
    ) -> None:
        if oauth is None:
            if not client_id or not client_secret:
                raise ValueError("ClientCredentialsAuth needs client_id and client_secret (or oauth=)")
            oauth = _OAuthCore(
                client_id, client_secret, client_auth_method=client_auth_method, token_url=token_url, dpop=dpop, clock=clock
            )
        super().__init__(oauth, tokens=None, on_tokens=on_tokens, leeway=leeway, dpop=dpop)
        self._scope = scope if isinstance(scope, str) or scope is None else " ".join(scope)
        self._resource = resource

    def __repr__(self) -> str:
        return f"ClientCredentialsAuth(client_id={self._oauth.client_id!r}, token_url={self._oauth.token_url!r})"

    def _obtain(self) -> TokenFlow:
        return (yield from self._oauth._client_credentials_flow(self._scope, self._resource, self._dpop))
