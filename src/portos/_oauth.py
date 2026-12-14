"""OAuth 2.0 client: authorization code + PKCE, refresh, client credentials, device code, revocation.

The flows are written once as generators that yield ``httpx.Request`` (and :class:`_Sleep`)
and receive ``httpx.Response``; :class:`OAuthClient` drives them with an ``httpx.Client``,
:class:`AsyncOAuthClient` with an ``httpx.AsyncClient``, and the credential classes in
``portos._auth`` drive the token flows inside ``httpx.Auth``. Every token request therefore
goes through the transport you inject. Secrets, codes and tokens never appear in ``repr``.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import http.server
import secrets
import threading
import time
import typing as _t
import urllib.parse
import webbrowser

import httpx

from portos._dpop import DPoP
from portos._errors import AuthError

__all__ = [
    "AsyncOAuthClient",
    "AuthorizationRequest",
    "AuthorizationResponse",
    "AuthorizationServerMetadata",
    "DeviceAuthorization",
    "LoopbackRedirect",
    "OAuthClient",
    "TokenSet",
]

ClientAuthMethod = _t.Literal["client_secret_basic", "client_secret_post", "none"]
GRANT_DEVICE_CODE = "urn:ietf:params:oauth:grant-type:device_code"
DISCOVERY_PATH = "/.well-known/oauth-authorization-server"
DEVICE_AUTHORIZATION_PATH = "/auth/device-authorization"
REVOCATION_PATH = "/auth/revoke"


def _default_issuer() -> str:
    from portos._generated import TOKEN_URL

    u = httpx.URL(TOKEN_URL)
    return f"{u.scheme}://{u.netloc.decode('ascii')}"


@dataclasses.dataclass(frozen=True)
class TokenSet:
    """Tokens returned by the token endpoint. ``repr`` hides the secrets.

    ``token_type`` is ``"Bearer"`` or ``"DPoP"`` (a DPoP-bound access token).
    """

    access_token: str = dataclasses.field(repr=False)
    expires_at: float | None
    refresh_token: str | None = dataclasses.field(default=None, repr=False)
    scope: str | None = None
    token_type: str = "Bearer"

    @property
    def is_dpop(self) -> bool:
        return self.token_type.lower() == "dpop"


@dataclasses.dataclass(frozen=True)
class AuthorizationServerMetadata:
    """The parts of RFC 8414 discovery the SDK uses; ``raw`` has the whole document."""

    issuer: str
    authorization_endpoint: str | None
    token_endpoint: str
    device_authorization_endpoint: str | None = None
    revocation_endpoint: str | None = None
    registration_endpoint: str | None = None
    raw: _t.Mapping[str, _t.Any] = dataclasses.field(default_factory=dict, repr=False)


@dataclasses.dataclass(frozen=True)
class AuthorizationRequest:
    """Where to send the user, plus what to keep until the redirect comes back.

    Keep ``state`` and ``code_verifier`` server-side (or in the session); never put them in a URL.
    """

    url: str
    state: str
    code_verifier: str = dataclasses.field(repr=False)
    redirect_uri: str
    code_challenge: str = dataclasses.field(repr=False, default="")


@dataclasses.dataclass(frozen=True)
class AuthorizationResponse:
    """The query of the redirect back to your ``redirect_uri``."""

    code: str | None = dataclasses.field(repr=False)
    state: str | None
    iss: str | None = None
    error: str | None = None
    error_description: str | None = None


@dataclasses.dataclass(frozen=True)
class DeviceAuthorization:
    """RFC 8628 device authorization: show ``user_code`` and ``verification_uri`` to the user."""

    device_code: str = dataclasses.field(repr=False)
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    expires_in: float
    interval: float
    expires_at: float


@dataclasses.dataclass(frozen=True)
class _Sleep:
    seconds: float


Flow = _t.Generator[_t.Union[httpx.Request, _Sleep], httpx.Response, _t.Any]


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _form_body(form: _t.Mapping[str, str | None]) -> bytes:
    return urllib.parse.urlencode([(k, v) for k, v in form.items() if v is not None]).encode()


def _json(response: httpx.Response) -> dict[str, _t.Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _auth_error(what: str, response: httpx.Response) -> AuthError:
    data = _json(response)
    error = data.get("error") if isinstance(data.get("error"), str) else None
    desc = data.get("error_description") if isinstance(data.get("error_description"), str) else None
    detail = " ".join(x for x in (error, desc) if x)
    return AuthError(
        f"{what} failed: HTTP {response.status_code}" + (f" {detail}" if detail else ""),
        status=response.status_code,
        error=error,
        error_description=desc,
        headers=response.headers,
    )


def parse_token_response(response: httpx.Response, clock: _t.Callable[[], float], what: str = "token request") -> TokenSet:
    """Decode a token endpoint response (``expires_in`` may be a number or a numeric string)."""
    data = _json(response)
    if response.status_code != 200 or not data.get("access_token"):
        raise _auth_error(what, response)
    expires_in = data.get("expires_in")
    expires_at = None
    if expires_in is not None and str(expires_in).strip() != "":
        expires_at = clock() + float(expires_in)
    return TokenSet(
        access_token=str(data["access_token"]),
        expires_at=expires_at,
        refresh_token=str(data["refresh_token"]) if data.get("refresh_token") else None,
        scope=data.get("scope") if isinstance(data.get("scope"), str) else None,
        token_type=str(data.get("token_type") or "Bearer"),
    )


class _OAuthCore:
    """Configuration and the I/O-free flows shared by the sync and async clients."""

    def __init__(
        self,
        client_id: str,
        client_secret: str | None = None,
        *,
        client_auth_method: ClientAuthMethod | None = None,
        issuer: str | None = None,
        authorization_url: str | None = None,
        token_url: str | None = None,
        device_authorization_url: str | None = None,
        revocation_url: str | None = None,
        dpop: DPoP | None = None,
        clock: _t.Callable[[], float] = time.time,
        user_agent: str | None = None,
    ) -> None:
        from portos._generated import AUTHORIZATION_URL, TOKEN_URL

        if not client_id:
            raise ValueError("client_id is required")
        self.client_id = client_id
        self._client_secret = client_secret
        if client_auth_method is None:
            client_auth_method = "client_secret_basic" if client_secret else "none"
        if client_auth_method != "none" and not client_secret:
            raise ValueError(f"{client_auth_method} needs client_secret")
        self.client_auth_method: ClientAuthMethod = client_auth_method
        self.issuer = (issuer or _default_issuer()).rstrip("/")
        self.authorization_url = authorization_url or (AUTHORIZATION_URL if issuer is None else self.issuer + "/oauth/authorize")
        self.token_url = token_url or (TOKEN_URL if issuer is None else self.issuer + "/auth/token")
        self.device_authorization_url = device_authorization_url or self.issuer + DEVICE_AUTHORIZATION_PATH
        self.revocation_url = revocation_url or self.issuer + REVOCATION_PATH
        self.dpop = dpop
        self.clock = clock
        self._user_agent = user_agent

    def __repr__(self) -> str:
        return f"{type(self).__name__}(client_id={self.client_id!r}, issuer={self.issuer!r})"

    @classmethod
    def _metadata_kwargs(cls, meta: AuthorizationServerMetadata) -> dict[str, _t.Any]:
        return {
            "issuer": meta.issuer,
            "authorization_url": meta.authorization_endpoint,
            "token_url": meta.token_endpoint,
            "device_authorization_url": meta.device_authorization_endpoint,
            "revocation_url": meta.revocation_endpoint,
        }

    @staticmethod
    def _metadata_request(issuer: str | None) -> httpx.Request:
        return httpx.Request("GET", (issuer or _default_issuer()).rstrip("/") + DISCOVERY_PATH, headers={"Accept": "application/json"})

    @staticmethod
    def _parse_metadata(response: httpx.Response) -> AuthorizationServerMetadata:
        data = _json(response)
        if response.status_code != 200 or not data.get("token_endpoint") or not data.get("issuer"):
            raise _auth_error("authorization server discovery", response)
        return AuthorizationServerMetadata(
            issuer=str(data["issuer"]),
            authorization_endpoint=data.get("authorization_endpoint"),
            token_endpoint=str(data["token_endpoint"]),
            device_authorization_endpoint=data.get("device_authorization_endpoint"),
            revocation_endpoint=data.get("revocation_endpoint"),
            registration_endpoint=data.get("registration_endpoint"),
            raw=data,
        )

    # -- requests ---------------------------------------------------------------

    def _post(self, url: str, form: dict[str, str | None], *, client_id_in_body: bool = False) -> httpx.Request:
        headers = {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}
        if self._user_agent:
            headers["User-Agent"] = self._user_agent
        form = dict(form)
        if self.client_auth_method == "client_secret_basic":
            # RFC 6749 2.3.1: form-urlencode id and secret, then base64.
            pair = f"{urllib.parse.quote_plus(self.client_id)}:{urllib.parse.quote_plus(self._client_secret or '')}"
            headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode("ascii")
            if client_id_in_body:
                form["client_id"] = self.client_id
        else:
            form["client_id"] = self.client_id
            if self.client_auth_method == "client_secret_post":
                form["client_secret"] = self._client_secret
        return httpx.Request("POST", url, content=_form_body(form), headers=headers)

    def _with_proof(self, request: httpx.Request, dpop: DPoP | None) -> httpx.Request:
        if dpop is not None:
            request.headers["DPoP"] = dpop.proof(request.method, request.url)
        return request

    def _send_form(
        self, url: str, form: dict[str, str | None], what: str, dpop: DPoP | None, *, client_id_in_body: bool = False
    ) -> _t.Generator[httpx.Request, httpx.Response, httpx.Response]:
        """POST a form (with a fresh DPoP proof); retry once when the server asks for a DPoP nonce."""
        response = yield self._with_proof(self._post(url, form, client_id_in_body=client_id_in_body), dpop)
        if dpop is not None:
            changed = dpop.update_nonce(response)
            if response.status_code in (400, 401) and _json(response).get("error") == "use_dpop_nonce" and changed:
                response = yield self._with_proof(self._post(url, form, client_id_in_body=client_id_in_body), dpop)
                dpop.update_nonce(response)
        return response

    def _token_flow(
        self, form: dict[str, str | None], what: str = "token request", dpop: DPoP | None = None
    ) -> _t.Generator[httpx.Request, httpx.Response, TokenSet]:
        response = yield from self._send_form(self.token_url, form, what, dpop if dpop is not None else self.dpop)
        return parse_token_response(response, self.clock, what)

    # -- authorization code + PKCE -----------------------------------------------

    def create_authorization_request(
        self,
        redirect_uri: str,
        *,
        scope: str | _t.Sequence[str] | None = None,
        resource: str | None = None,
        state: str | None = None,
        code_verifier: str | None = None,
        extra_params: _t.Mapping[str, str] | None = None,
    ) -> AuthorizationRequest:
        """Build the authorization URL (PKCE S256) and the state and verifier to keep."""
        verifier = code_verifier or secrets.token_urlsafe(32)  # 43 chars, RFC 7636 4.1
        if not 43 <= len(verifier) <= 128:
            raise ValueError("code_verifier must be 43-128 characters")
        state = state or secrets.token_urlsafe(16)
        challenge = _s256(verifier)
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        if scope:
            params["scope"] = scope if isinstance(scope, str) else " ".join(scope)
        if resource:
            params["resource"] = resource
        params.update(extra_params or {})
        sep = "&" if "?" in self.authorization_url else "?"
        url = self.authorization_url + sep + urllib.parse.urlencode(params)
        return AuthorizationRequest(url=url, state=state, code_verifier=verifier, redirect_uri=redirect_uri, code_challenge=challenge)

    @staticmethod
    def parse_authorization_response(url: str) -> AuthorizationResponse:
        """Read ``code``, ``state``, ``iss`` and ``error`` from the redirect URL (or its query string)."""
        query = urllib.parse.urlsplit(url).query if "://" in url or url.startswith("/") else url.lstrip("?")
        q = dict(urllib.parse.parse_qsl(query))
        return AuthorizationResponse(
            code=q.get("code"), state=q.get("state"), iss=q.get("iss"), error=q.get("error"), error_description=q.get("error_description")
        )

    def _check_response(self, response: AuthorizationResponse, expected_state: str) -> str:
        if response.error:
            raise AuthError(
                f"authorization failed: {response.error}" + (f" {response.error_description}" if response.error_description else ""),
                error=response.error,
                error_description=response.error_description,
            )
        if not response.state or not secrets.compare_digest(response.state, expected_state):
            raise AuthError("authorization response state does not match the request", error="invalid_state")
        if response.iss is not None and response.iss.rstrip("/") != self.issuer:
            raise AuthError("authorization response comes from another issuer", error="invalid_issuer")
        if not response.code:
            raise AuthError("authorization response has no code", error="invalid_request")
        return response.code

    def _exchange_flow(
        self,
        code: str,
        *,
        state: str | None,
        expected_state: str | None,
        code_verifier: str | None,
        redirect_uri: str | None,
        request: AuthorizationRequest | None,
        resource: str | None,
    ) -> _t.Generator[httpx.Request, httpx.Response, TokenSet]:
        if request is not None:
            expected_state = expected_state or request.state
            code_verifier = code_verifier or request.code_verifier
            redirect_uri = redirect_uri or request.redirect_uri
        if expected_state is None or code_verifier is None or redirect_uri is None:
            raise ValueError("exchange_code needs expected_state, code_verifier and redirect_uri (or request=)")
        self._check_response(AuthorizationResponse(code=code, state=state), expected_state)
        form: dict[str, str | None] = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "resource": resource,
        }
        return (yield from self._token_flow(form, "code exchange"))

    def _refresh_flow(
        self, refresh_token: str, scope: str | None = None, resource: str | None = None, dpop: DPoP | None = None
    ) -> _t.Generator[httpx.Request, httpx.Response, TokenSet]:
        form: dict[str, str | None] = {"grant_type": "refresh_token", "refresh_token": refresh_token, "scope": scope, "resource": resource}
        tokens = yield from self._token_flow(form, "token refresh", dpop)
        if tokens.refresh_token is None:  # not rotated: keep using the old one
            tokens = dataclasses.replace(tokens, refresh_token=refresh_token)
        return tokens

    def _client_credentials_flow(
        self, scope: str | None = None, resource: str | None = None, dpop: DPoP | None = None
    ) -> _t.Generator[httpx.Request, httpx.Response, TokenSet]:
        if self.client_auth_method == "none":
            raise ValueError("client credentials need client_secret")
        form: dict[str, str | None] = {"grant_type": "client_credentials", "scope": scope, "resource": resource}
        return (yield from self._token_flow(form, "client credentials", dpop))

    # -- device code (RFC 8628) ---------------------------------------------------

    def _device_dpop(self) -> DPoP:
        # Port OS requires a DPoP proof on device authorization and on every device_code poll.
        if self.dpop is None:
            self.dpop = DPoP(clock=self.clock)
        return self.dpop

    def _device_start_flow(
        self, scope: str | _t.Sequence[str] | None = None
    ) -> _t.Generator[httpx.Request, httpx.Response, DeviceAuthorization]:
        scope_s = scope if isinstance(scope, str) or scope is None else " ".join(scope)
        response = yield from self._send_form(
            self.device_authorization_url, {"scope": scope_s}, "device authorization", self._device_dpop(), client_id_in_body=True
        )
        data = _json(response)
        if response.status_code != 200 or not data.get("device_code"):
            raise _auth_error("device authorization", response)
        expires_in = float(data.get("expires_in") or 1800)
        return DeviceAuthorization(
            device_code=str(data["device_code"]),
            user_code=str(data.get("user_code") or ""),
            verification_uri=str(data.get("verification_uri") or ""),
            verification_uri_complete=data.get("verification_uri_complete"),
            expires_in=expires_in,
            interval=float(data.get("interval") or 5),
            expires_at=self.clock() + expires_in,
        )

    def _device_poll_flow(self, device: DeviceAuthorization) -> Flow:
        interval = device.interval
        dpop = self._device_dpop()
        form: dict[str, str | None] = {"grant_type": GRANT_DEVICE_CODE, "device_code": device.device_code}
        while True:
            if self.clock() + interval > device.expires_at:
                raise AuthError("device code expired before the user authorized", error="expired_token")
            yield _Sleep(interval)
            response = yield from self._send_form(self.token_url, form, "device token", dpop, client_id_in_body=True)
            if response.status_code == 200:
                return parse_token_response(response, self.clock, "device token")
            error = _json(response).get("error")
            if error == "authorization_pending":
                continue
            if error == "slow_down":
                interval += 5.0  # RFC 8628 3.5
                continue
            raise _auth_error("device token", response)

    # -- revocation (RFC 7009) ----------------------------------------------------

    def _revoke_flow(self, token: str, token_type_hint: str | None) -> _t.Generator[httpx.Request, httpx.Response, None]:
        # The server reads client_id from the form even when the client authenticates with Basic.
        response = yield from self._send_form(
            self.revocation_url, {"token": token, "token_type_hint": token_type_hint}, "revocation", None, client_id_in_body=True
        )
        if response.status_code != 200:
            raise _auth_error("revocation", response)


def _drive_sync(http: httpx.Client, sleep: _t.Callable[[float], None], flow: Flow) -> _t.Any:
    try:
        step = next(flow)
        while True:
            if isinstance(step, _Sleep):
                sleep(step.seconds)
                step = flow.send(_t.cast(httpx.Response, None))
                continue
            response = http.send(step)
            response.read()
            step = flow.send(response)
    except StopIteration as done:
        return done.value


async def _drive_async(http: httpx.AsyncClient, sleep: _t.Callable[[float], _t.Awaitable[None]], flow: Flow) -> _t.Any:
    try:
        step = next(flow)
        while True:
            if isinstance(step, _Sleep):
                await sleep(step.seconds)
                step = flow.send(_t.cast(httpx.Response, None))
                continue
            response = await http.send(step)
            await response.aread()
            step = flow.send(response)
    except StopIteration as done:
        return done.value


class OAuthClient(_OAuthCore):
    """Synchronous OAuth client for one registered client id.

    Args:
        client_id: the OAuth client id (``port1/systems/zero/oauth-clients/...``).
        client_secret: only for confidential (server-side) clients; never ship it to a browser or an app.
        client_auth_method: ``client_secret_basic`` (default with a secret), ``client_secret_post`` or ``none``.
        issuer / authorization_url / token_url / device_authorization_url / revocation_url: endpoints;
            defaults are Port OS production (see :meth:`discover`).
        dpop: a :class:`portos.DPoP`; token requests then carry proofs (device code always does).
        http_client / transport: the ``httpx.Client`` (or transport) token requests go through.
        clock / sleep: injectable, so device polling never sleeps in tests.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str | None = None,
        *,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float | httpx.Timeout = 30.0,
        sleep: _t.Callable[[float], None] = time.sleep,
        **kwargs: _t.Any,
    ) -> None:
        super().__init__(client_id, client_secret, **kwargs)
        self._http = http_client or httpx.Client(transport=transport, timeout=timeout)
        self._owns_http = http_client is None
        self._sleep = sleep

    @classmethod
    def discover(
        cls,
        client_id: str,
        client_secret: str | None = None,
        *,
        issuer: str | None = None,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        **kwargs: _t.Any,
    ) -> OAuthClient:
        """Read ``/.well-known/oauth-authorization-server`` on ``issuer`` and use its endpoints."""
        http = http_client or httpx.Client(transport=transport)
        response = http.send(cls._metadata_request(issuer))
        response.read()
        meta = cls._parse_metadata(response)
        client = cls(client_id, client_secret, http_client=http, **cls._metadata_kwargs(meta), **kwargs)
        client._owns_http = http_client is None
        client.metadata = meta
        return client

    metadata: AuthorizationServerMetadata | None = None

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> OAuthClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _run(self, flow: Flow) -> _t.Any:
        return _drive_sync(self._http, self._sleep, flow)

    def exchange_code(
        self,
        code: str,
        *,
        state: str | None,
        expected_state: str | None = None,
        code_verifier: str | None = None,
        redirect_uri: str | None = None,
        request: AuthorizationRequest | None = None,
        resource: str | None = None,
    ) -> TokenSet:
        """Exchange the authorization code for tokens after checking ``state`` against the request."""
        return _t.cast(
            TokenSet,
            self._run(
                self._exchange_flow(
                    code, state=state, expected_state=expected_state, code_verifier=code_verifier,
                    redirect_uri=redirect_uri, request=request, resource=resource,
                )
            ),
        )

    def complete_authorization(self, callback_url: str, request: AuthorizationRequest, *, resource: str | None = None) -> TokenSet:
        """Parse the redirect URL, check error/state/issuer, and exchange the code."""
        response = self.parse_authorization_response(callback_url)
        code = self._check_response(response, request.state)
        return self.exchange_code(code, state=response.state, request=request, resource=resource)

    def authorize_in_browser(
        self,
        *,
        scope: str | _t.Sequence[str] | None = None,
        resource: str | None = None,
        port: int = 0,
        timeout: float = 300.0,
        open_browser: _t.Callable[[str], _t.Any] = webbrowser.open,
    ) -> TokenSet:
        """Desktop/CLI login: open the browser, catch the redirect on a loopback port, exchange the code."""
        with LoopbackRedirect(port=port) as loopback:
            request = self.create_authorization_request(loopback.redirect_uri, scope=scope, resource=resource)
            open_browser(request.url)
            return self.complete_authorization(loopback.wait(timeout), request, resource=resource)

    def refresh(self, refresh_token: str, *, scope: str | None = None, resource: str | None = None) -> TokenSet:
        """Redeem a refresh token. The result carries the rotated refresh token: store it."""
        return _t.cast(TokenSet, self._run(self._refresh_flow(refresh_token, scope, resource)))

    def client_credentials(self, *, scope: str | _t.Sequence[str] | None = None, resource: str | None = None) -> TokenSet:
        """Client credentials grant (server-side only: needs the client secret)."""
        scope_s = scope if isinstance(scope, str) or scope is None else " ".join(scope)
        return _t.cast(TokenSet, self._run(self._client_credentials_flow(scope_s, resource)))

    def start_device_authorization(self, *, scope: str | _t.Sequence[str] | None = None) -> DeviceAuthorization:
        """Start the device code flow; show ``user_code`` / ``verification_uri`` to the user."""
        return _t.cast(DeviceAuthorization, self._run(self._device_start_flow(scope)))

    def poll_device_token(self, device: DeviceAuthorization) -> TokenSet:
        """Poll until the user approves (honours ``interval`` and ``slow_down``; raises on expiry or denial)."""
        return _t.cast(TokenSet, self._run(self._device_poll_flow(device)))

    def revoke(self, token: str, *, token_type_hint: str | None = "refresh_token") -> None:
        """Revoke a refresh token (sign-out). Unknown tokens succeed too (RFC 7009)."""
        self._run(self._revoke_flow(token, token_type_hint))


class AsyncOAuthClient(_OAuthCore):
    """Asynchronous :class:`OAuthClient` (``httpx.AsyncClient``); the same methods with ``await``."""

    def __init__(
        self,
        client_id: str,
        client_secret: str | None = None,
        *,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float | httpx.Timeout = 30.0,
        sleep: _t.Callable[[float], _t.Awaitable[None]] = asyncio.sleep,
        **kwargs: _t.Any,
    ) -> None:
        super().__init__(client_id, client_secret, **kwargs)
        self._http = http_client or httpx.AsyncClient(transport=transport, timeout=timeout)
        self._owns_http = http_client is None
        self._sleep = sleep

    metadata: AuthorizationServerMetadata | None = None

    @classmethod
    async def discover(
        cls,
        client_id: str,
        client_secret: str | None = None,
        *,
        issuer: str | None = None,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        **kwargs: _t.Any,
    ) -> AsyncOAuthClient:
        """Read ``/.well-known/oauth-authorization-server`` on ``issuer`` and use its endpoints."""
        http = http_client or httpx.AsyncClient(transport=transport)
        response = await http.send(cls._metadata_request(issuer))
        await response.aread()
        meta = cls._parse_metadata(response)
        client = cls(client_id, client_secret, http_client=http, **cls._metadata_kwargs(meta), **kwargs)
        client._owns_http = http_client is None
        client.metadata = meta
        return client

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncOAuthClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _run(self, flow: Flow) -> _t.Any:
        return await _drive_async(self._http, self._sleep, flow)

    async def exchange_code(
        self,
        code: str,
        *,
        state: str | None,
        expected_state: str | None = None,
        code_verifier: str | None = None,
        redirect_uri: str | None = None,
        request: AuthorizationRequest | None = None,
        resource: str | None = None,
    ) -> TokenSet:
        return _t.cast(
            TokenSet,
            await self._run(
                self._exchange_flow(
                    code, state=state, expected_state=expected_state, code_verifier=code_verifier,
                    redirect_uri=redirect_uri, request=request, resource=resource,
                )
            ),
        )

    async def complete_authorization(self, callback_url: str, request: AuthorizationRequest, *, resource: str | None = None) -> TokenSet:
        response = self.parse_authorization_response(callback_url)
        code = self._check_response(response, request.state)
        return await self.exchange_code(code, state=response.state, request=request, resource=resource)

    async def authorize_in_browser(
        self,
        *,
        scope: str | _t.Sequence[str] | None = None,
        resource: str | None = None,
        port: int = 0,
        timeout: float = 300.0,
        open_browser: _t.Callable[[str], _t.Any] = webbrowser.open,
    ) -> TokenSet:
        with LoopbackRedirect(port=port) as loopback:
            request = self.create_authorization_request(loopback.redirect_uri, scope=scope, resource=resource)
            open_browser(request.url)
            callback = await asyncio.to_thread(loopback.wait, timeout)
            return await self.complete_authorization(callback, request, resource=resource)

    async def refresh(self, refresh_token: str, *, scope: str | None = None, resource: str | None = None) -> TokenSet:
        return _t.cast(TokenSet, await self._run(self._refresh_flow(refresh_token, scope, resource)))

    async def client_credentials(self, *, scope: str | _t.Sequence[str] | None = None, resource: str | None = None) -> TokenSet:
        scope_s = scope if isinstance(scope, str) or scope is None else " ".join(scope)
        return _t.cast(TokenSet, await self._run(self._client_credentials_flow(scope_s, resource)))

    async def start_device_authorization(self, *, scope: str | _t.Sequence[str] | None = None) -> DeviceAuthorization:
        return _t.cast(DeviceAuthorization, await self._run(self._device_start_flow(scope)))

    async def poll_device_token(self, device: DeviceAuthorization) -> TokenSet:
        return _t.cast(TokenSet, await self._run(self._device_poll_flow(device)))

    async def revoke(self, token: str, *, token_type_hint: str | None = "refresh_token") -> None:
        await self._run(self._revoke_flow(token, token_type_hint))


class LoopbackRedirect:
    """A one-shot HTTP listener on ``127.0.0.1`` for desktop and CLI logins (RFC 8252).

    ``redirect_uri`` is ``http://127.0.0.1:<port>/callback``; ``port=0`` picks a free port
    (pass a fixed port when your client registered one). ``wait()`` returns the full
    callback URL; give it to :meth:`OAuthClient.complete_authorization`.
    """

    def __init__(self, *, port: int = 0, path: str = "/callback", host: str = "127.0.0.1") -> None:
        self._path = path
        self._url: str | None = None
        self._done = threading.Event()
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if urllib.parse.urlsplit(self.path).path != owner._path:
                    self.send_error(404)
                    return
                owner._url = f"http://{host}:{owner.port}{self.path}"
                body = b"<html><body><p>Signed in. You can close this window.</p></body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                owner._done.set()

            def log_message(self, format: str, *args: _t.Any) -> None:  # never log codes
                return

        self._server = http.server.HTTPServer((host, port), Handler)
        self.port: int = int(self._server.server_address[1])
        self.redirect_uri = f"http://{host}:{self.port}{path}"
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, name="portos-loopback", daemon=True)
        self._thread.start()

    def wait(self, timeout: float = 300.0) -> str:
        """Block until the browser hits the redirect URI; returns that URL."""
        if not self._done.wait(timeout) or self._url is None:
            raise AuthError("no authorization redirect arrived in time", error="timeout")
        return self._url

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def __enter__(self) -> LoopbackRedirect:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
