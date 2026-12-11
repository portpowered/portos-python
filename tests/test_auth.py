"""Auth: bearer, token provider, refresh-token grant (expiry, 401, rotation, races)."""

from __future__ import annotations

import asyncio
import threading
import urllib.parse

import httpx
import pytest

import portos
from portos import AuthError, RefreshTokenAuth, TokenSet

TOKEN_URL = "https://auth.test/auth/token"


class FakeAuthServer:
    """Token endpoint that issues at-1, at-2, ... and an API that accepts only the newest."""

    def __init__(self, expires_in: int = 3600, api_401_first: bool = False) -> None:
        self.issued = 0
        self.expires_in = expires_in
        self.api_401_first = api_401_first
        self.forms: list[dict[str, str]] = []
        self.api_auth: list[str] = []
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            with self.lock:
                self.issued += 1
                n = self.issued
            self.forms.append(dict(urllib.parse.parse_qsl(request.content.decode())))
            return httpx.Response(
                200, json={"access_token": f"at-{n}", "expires_in": self.expires_in, "refresh_token": f"rt-{n}"}
            )
        self.api_auth.append(request.headers.get("authorization", ""))
        if self.api_401_first and len(self.api_auth) == 1:
            return httpx.Response(401, json={"code": "UNAUTHORIZED", "family": "UNAUTHORIZED", "message": "expired"})
        return httpx.Response(200, json={"results": []})


def refresh_auth(clock, saved: list[TokenSet] | None = None, **kw) -> RefreshTokenAuth:
    return RefreshTokenAuth(
        "rt-0", client_id="cli", token_url=TOKEN_URL, clock=clock, on_tokens=(saved.append if saved is not None else None), **kw
    )


def test_static_token_and_env_token(make_client, monkeypatch) -> None:
    monkeypatch.setenv("PORTOS_ACCESS_TOKEN", "from-env")
    client, rec = make_client(lambda r: httpx.Response(200, json={"results": []}), access_token=None)
    client.endpoints.list_endpoints()
    assert rec.requests[0].headers["authorization"] == "Bearer from-env"
    assert "from-env" not in repr(client._auth)


def test_token_provider_called_per_request(make_client) -> None:
    tokens = iter(["a", "b"])
    client, rec = make_client(lambda r: httpx.Response(200, json={"results": []}), access_token=None, token_provider=lambda: next(tokens))
    client.endpoints.list_endpoints()
    client.endpoints.list_endpoints()
    assert [r.headers["authorization"] for r in rec.requests] == ["Bearer a", "Bearer b"]


def test_only_one_auth_option() -> None:
    with pytest.raises(ValueError):
        portos.PortOS(access_token="a", token_provider=lambda: "b")


def test_refresh_grant_caches_refreshes_on_expiry_and_rotates(make_client, clock) -> None:
    server, saved = FakeAuthServer(expires_in=100), []
    client, _ = make_client(server, access_token=None, auth=refresh_auth(clock, saved))
    client.endpoints.list_endpoints()
    client.endpoints.list_endpoints()
    assert server.issued == 1 and server.api_auth == ["Bearer at-1", "Bearer at-1"]
    assert server.forms[0] == {"grant_type": "refresh_token", "refresh_token": "rt-0", "client_id": "cli"}
    clock.now += 80  # inside the 30 s leeway
    client.endpoints.list_endpoints()
    assert server.issued == 2 and server.api_auth[-1] == "Bearer at-2"
    assert server.forms[1]["refresh_token"] == "rt-1"  # rotated refresh token used
    assert [s.refresh_token for s in saved] == ["rt-1", "rt-2"]
    assert "at-1" not in repr(saved[0])


def test_refresh_on_401_retries_once(make_client, clock) -> None:
    server = FakeAuthServer(api_401_first=True)
    client, _ = make_client(server, access_token=None, auth=refresh_auth(clock, access_token="stale"))
    client.endpoints.list_endpoints()
    assert server.api_auth == ["Bearer stale", "Bearer at-1"] and server.issued == 1


def test_concurrent_requests_share_one_refresh(make_client, clock) -> None:
    server = FakeAuthServer()
    client, _ = make_client(server, access_token=None, auth=refresh_auth(clock))
    threads = [threading.Thread(target=client.endpoints.list_endpoints) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert server.issued == 1 and set(server.api_auth) == {"Bearer at-1"}


def test_async_refresh_shares_one_refresh(make_async_client, clock) -> None:
    server = FakeAuthServer()
    client, _ = make_async_client(server, access_token=None, auth=refresh_auth(clock))

    async def run() -> None:
        await asyncio.gather(*(client.endpoints.list_endpoints() for _ in range(5)))

    asyncio.run(run())
    assert server.issued == 1 and len(server.api_auth) == 5


def test_refresh_failure_raises_auth_error(make_client, clock) -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_grant", "error_description": "revoked"})

    client, _ = make_client(handler, access_token=None, auth=refresh_auth(clock))
    with pytest.raises(AuthError) as info:
        client.endpoints.list_endpoints()
    assert info.value.error == "invalid_grant" and "rt-0" not in str(info.value)
