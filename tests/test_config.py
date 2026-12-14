"""Configuration: throttle, hooks with redaction, default headers, request ids, retry policy."""

from __future__ import annotations

import asyncio

import httpx

import portos
from portos import RequestInfo, ResponseInfo, RetryPolicy, Throttle


def test_throttle_caps_concurrent_requests(make_async_client) -> None:
    state = {"active": 0, "peak": 0}

    async def handler(r: httpx.Request) -> httpx.Response:
        state["active"] += 1
        state["peak"] = max(state["peak"], state["active"])
        for _ in range(3):
            await asyncio.sleep(0)  # yield to the other requests; no real waiting
        state["active"] -= 1
        return httpx.Response(200, json={"results": []})

    client, rec = make_async_client(handler, throttle=Throttle(max_concurrent=2))  # type: ignore[arg-type]

    async def run() -> None:
        await asyncio.gather(*(client.endpoints.list_endpoints() for _ in range(6)))

    asyncio.run(run())
    assert len(rec.requests) == 6 and state["peak"] == 2


def test_throttle_requests_per_second_waits_on_the_fake_clock(make_client, clock) -> None:
    client, rec = make_client(lambda r: httpx.Response(200, json={"results": []}), throttle=Throttle(requests_per_second=2, burst=2))
    for _ in range(4):
        client.endpoints.list_endpoints()
    assert len(rec.requests) == 4 and clock.slept == [0.5, 0.5]  # two back to back, then one every 0.5 s


def test_hooks_redact_secrets_and_see_token_requests(make_client, clock) -> None:
    seen_req: list[RequestInfo] = []
    seen_resp: list[ResponseInfo] = []

    def handler(r: httpx.Request) -> httpx.Response:
        if r.url.path == "/auth/token":
            return httpx.Response(200, json={"access_token": "secret-at", "expires_in": 60})
        return httpx.Response(200, json={"results": []}, headers={"X-Request-ID": "rid-1", "Set-Cookie": "s=1"})

    auth = portos.ClientCredentialsAuth("cli", "secret-cs", token_url="https://auth.test/auth/token", clock=clock)
    client, _ = make_client(
        handler, access_token=None, auth=auth, headers={"X-Team": "lights"}, on_request=seen_req.append, on_response=seen_resp.append
    )
    page = client.endpoints.list_endpoints()
    assert [i.url for i in seen_req] == ["https://auth.test/auth/token", "https://api.test/endpoints"]
    assert all(i.headers.get("authorization") == "<redacted>" for i in seen_req)
    assert seen_req[1].headers["x-team"] == "lights"
    assert seen_resp[1].status == 200 and seen_resp[1].request_id == "rid-1" and seen_resp[1].headers["set-cookie"] == "<redacted>"
    assert "secret" not in repr(seen_req) + repr(seen_resp)
    assert portos.request_id_of(page) == "rid-1"


def test_retry_policy_defaults_and_alias() -> None:
    p = RetryPolicy()
    assert (p.max_attempts, p.initial_backoff, p.max_backoff, p.multiplier) == (3, 0.5, 8.0, 2.0)
    assert p.retryable_statuses == {429, 502, 503, 504} and p.jitter is True
    assert RetryPolicy(max_retries=5).max_attempts == 6
    assert RetryPolicy(jitter=False).delay(3, None, 0) == 4.0 and RetryPolicy(jitter=False).delay(9, None, 0) == 8.0
    assert portos.PortOS(access_token="t", max_retries=0).retry.max_attempts == 1
