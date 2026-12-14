"""OAuth flows over a fake transport and a fake clock: PKCE, code exchange, client credentials,
device code polling, revocation, discovery, and the credentials built on them."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import urllib.parse

import httpx
import pytest

import portos
from portos import AuthError, ClientCredentialsAuth, OAuthClient, RefreshTokenAuth, TokenSet

ISSUER = "https://auth.test"
CLIENT = "port1/systems/zero/oauth-clients/app"


def form(request: httpx.Request) -> dict[str, str]:
    return dict(urllib.parse.parse_qsl(request.content.decode()))


def token(n: int = 1, **extra: object) -> httpx.Response:
    return httpx.Response(200, json={"access_token": f"at-{n}", "refresh_token": f"rt-{n}", "expires_in": 3600, "token_type": "Bearer", **extra})


def oauth(handler, clock, **kw) -> tuple[OAuthClient, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = OAuthClient(CLIENT, issuer=ISSUER, transport=httpx.MockTransport(record), clock=clock, sleep=clock.sleep, **kw)
    return client, seen


def test_pkce_request_challenge_is_s256_of_verifier_and_state_is_checked(clock) -> None:
    client, seen = oauth(lambda r: token(), clock)
    req = client.create_authorization_request("https://app.test/cb", scope=["endpoint:read", "message:send"], resource="https://api.test")
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(req.url).query))
    expected = base64.urlsafe_b64encode(hashlib.sha256(req.code_verifier.encode()).digest()).rstrip(b"=").decode()
    assert req.url.startswith(ISSUER + "/oauth/authorize?")
    assert q == {
        "response_type": "code", "client_id": CLIENT, "redirect_uri": "https://app.test/cb", "code_challenge": expected,
        "code_challenge_method": "S256", "state": req.state, "scope": "endpoint:read message:send", "resource": "https://api.test",
    }
    assert 43 <= len(req.code_verifier) <= 128 and req.code_verifier not in repr(req)

    with pytest.raises(AuthError) as info:
        client.complete_authorization(f"https://app.test/cb?code=c1&state=forged", req)
    assert info.value.error == "invalid_state" and seen == []  # nothing sent on a state mismatch
    with pytest.raises(AuthError) as info:
        client.complete_authorization(f"https://app.test/cb?error=access_denied&state={req.state}", req)
    assert info.value.error == "access_denied"


def test_code_exchange_body_public_client(clock) -> None:
    client, seen = oauth(lambda r: token(), clock)
    req = client.create_authorization_request("https://app.test/cb")
    tokens = client.complete_authorization(f"https://app.test/cb?code=c1&state={req.state}&iss={ISSUER}", req)
    assert tokens.access_token == "at-1" and tokens.refresh_token == "rt-1" and tokens.expires_at == clock.now + 3600
    r = seen[0]
    assert (r.method, str(r.url)) == ("POST", ISSUER + "/auth/token")
    assert r.headers["content-type"] == "application/x-www-form-urlencoded" and "authorization" not in r.headers
    assert form(r) == {
        "grant_type": "authorization_code", "code": "c1", "redirect_uri": "https://app.test/cb",
        "code_verifier": req.code_verifier, "client_id": CLIENT,
    }
    # The explicit form takes the returned state and the expected one.
    client.exchange_code("c2", state="s", expected_state="s", code_verifier=req.code_verifier, redirect_uri=req.redirect_uri)
    assert form(seen[1])["code"] == "c2"


def test_client_credentials_basic_and_post(clock) -> None:
    client, seen = oauth(lambda r: token(), clock, client_secret="s/e cret")
    client.client_credentials(scope="endpoint:read")
    basic = base64.b64decode(seen[0].headers["authorization"].removeprefix("Basic ")).decode()
    assert basic == "port1%2Fsystems%2Fzero%2Foauth-clients%2Fapp:s%2Fe+cret"  # RFC 6749 2.3.1 form-encoding
    assert form(seen[0]) == {"grant_type": "client_credentials", "scope": "endpoint:read"}

    client, seen = oauth(lambda r: token(), clock, client_secret="sec", client_auth_method="client_secret_post")
    client.client_credentials()
    assert "authorization" not in seen[0].headers
    assert form(seen[0]) == {"grant_type": "client_credentials", "client_id": CLIENT, "client_secret": "sec"}


def test_device_code_polls_with_slow_down_on_the_fake_sleeper(clock) -> None:
    answers = [
        httpx.Response(200, json={"device_code": "dc", "user_code": "ABCD-1234", "verification_uri": "https://v.test", "expires_in": 600, "interval": 5}),
        httpx.Response(400, json={"error": "authorization_pending"}),
        httpx.Response(400, json={"error": "slow_down"}),
        token(),
    ]
    client, seen = oauth(lambda r: answers.pop(0), clock)
    device = client.start_device_authorization(scope="endpoint:read")
    assert device.user_code == "ABCD-1234" and "dc" not in repr(device)
    tokens = client.poll_device_token(device)
    assert tokens.access_token == "at-1"
    assert clock.slept == [5.0, 5.0, 10.0]  # interval, interval, interval + 5 after slow_down
    assert str(seen[0].url) == ISSUER + "/auth/device-authorization"
    assert form(seen[0]) == {"scope": "endpoint:read", "client_id": CLIENT}
    assert form(seen[1]) == {"grant_type": "urn:ietf:params:oauth:grant-type:device_code", "device_code": "dc", "client_id": CLIENT}
    assert all("dpop" in r.headers for r in seen)  # Port OS requires a proof on every device request


def test_device_code_expired_and_denied(clock) -> None:
    start = httpx.Response(200, json={"device_code": "dc", "user_code": "U", "verification_uri": "v", "expires_in": 12, "interval": 5})
    answers = [start, httpx.Response(400, json={"error": "authorization_pending"})]
    client, _ = oauth(lambda r: answers.pop(0) if answers else httpx.Response(400, json={"error": "authorization_pending"}), clock)
    with pytest.raises(AuthError) as info:
        client.poll_device_token(client.start_device_authorization())
    assert info.value.error == "expired_token" and clock.slept == [5.0, 5.0]
    answers = [start, httpx.Response(400, json={"error": "access_denied", "error_description": "no"})]
    client, _ = oauth(lambda r: answers.pop(0), clock)
    with pytest.raises(AuthError) as info:
        client.poll_device_token(client.start_device_authorization())
    assert info.value.error == "access_denied"


def test_revoke_and_discovery(clock) -> None:
    meta = {
        "issuer": ISSUER, "authorization_endpoint": ISSUER + "/a", "token_endpoint": ISSUER + "/t",
        "device_authorization_endpoint": ISSUER + "/d", "revocation_endpoint": ISSUER + "/r",
    }
    seen: list[httpx.Request] = []

    def handler(r: httpx.Request) -> httpx.Response:
        seen.append(r)
        return httpx.Response(200, json=meta) if r.method == "GET" else httpx.Response(200)

    client = OAuthClient.discover(CLIENT, issuer=ISSUER, transport=httpx.MockTransport(handler))
    assert str(seen[0].url) == ISSUER + "/.well-known/oauth-authorization-server"
    assert (client.token_url, client.revocation_url, client.device_authorization_url) == (ISSUER + "/t", ISSUER + "/r", ISSUER + "/d")
    client.revoke("rt-9")
    assert str(seen[1].url) == ISSUER + "/r"
    assert form(seen[1]) == {"token": "rt-9", "token_type_hint": "refresh_token", "client_id": CLIENT}


def test_refresh_from_exchanged_tokens_rotates_and_uses_the_injected_transport(make_client, clock) -> None:
    """The client's injected transport carries the token requests too."""
    issued = {"n": 1}

    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/auth/token":
            issued["n"] += 1
            return token(issued["n"])
        return httpx.Response(200, json={"results": []})

    core = OAuthClient(CLIENT, issuer=ISSUER, clock=clock)  # endpoints only; never sends here
    saved: list[TokenSet] = []
    start = TokenSet(access_token="at-1", refresh_token="rt-1", expires_at=clock.now + 30)  # inside the 60 s leeway
    client, rec = make_client(handler, access_token=None, auth=RefreshTokenAuth.from_tokens(start, core, on_tokens=saved.append))
    client.endpoints.list_endpoints()
    assert [r.url.path for r in rec.requests] == ["/auth/token", "/endpoints"]
    assert form(rec.requests[0])["refresh_token"] == "rt-1"
    assert rec.requests[1].headers["authorization"] == "Bearer at-2" and saved[-1].refresh_token == "rt-2"


def test_client_credentials_auth_single_flight_and_401(make_async_client, clock) -> None:
    hits = {"token": 0, "api": 0}

    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/auth/token":
            hits["token"] += 1
            return token(hits["token"])
        hits["api"] += 1
        if r.headers["authorization"] == "Bearer at-1" and hits["api"] == 6:
            return httpx.Response(401, json={"code": "UNAUTHORIZED", "family": "UNAUTHORIZED", "message": "x"})
        return httpx.Response(200, json={"results": []})

    auth = ClientCredentialsAuth(CLIENT, "sec", token_url=ISSUER + "/auth/token", clock=clock)
    client, _ = make_async_client(handler, access_token=None, auth=auth)

    async def run() -> None:
        await asyncio.gather(*(client.endpoints.list_endpoints() for _ in range(5)))
        await client.endpoints.list_endpoints()  # 401 -> one new token, one retry

    asyncio.run(run())
    assert hits == {"token": 2, "api": 7}


def test_portos_client_id_and_secret_mean_client_credentials() -> None:
    assert isinstance(portos.PortOS(client_id=CLIENT, client_secret="s")._auth, ClientCredentialsAuth)


def test_authorize_in_browser_catches_the_loopback_redirect(clock) -> None:
    client, seen = oauth(lambda r: token(), clock)

    def browser(url: str) -> None:  # stands in for the user approving in a browser
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        assert q["redirect_uri"].startswith("http://127.0.0.1:") and q["redirect_uri"].endswith("/callback")
        httpx.get(f"{q['redirect_uri']}?code=c9&state={q['state']}", timeout=5, trust_env=False)

    tokens = client.authorize_in_browser(scope="endpoint:read", timeout=5, open_browser=browser)
    assert tokens.access_token == "at-1" and form(seen[0])["code"] == "c9"
