"""Request building, errors, retries and pagination over a fake transport and a fake clock."""

from __future__ import annotations

import asyncio
import email.utils

import httpx
import pytest
from conftest import BASE, endpoint

import portos
from portos import ApiError, ErrorCodes, PortOSConnectionError, RequestOptions
from portos import models as m


def ok(json: object = None, status: int = 200, **kw: object) -> httpx.Response:
    return httpx.Response(status, json=json, **kw)  # type: ignore[arg-type]


def page(items: list[dict], token: str | None = None) -> dict:
    out: dict = {"results": items}
    if token:
        out["paginationContext"] = {"nextToken": token}
    return out


def test_request_shape_query_auth_and_user_agent(make_client) -> None:
    client, rec = make_client(lambda r: ok(page([endpoint(1)])))
    resp = client.endpoints.list_endpoints(type="LIGHT", expand=["interfaces.attributes", "x"], force_device_attribute_query=True)
    assert isinstance(resp, m.EndpointQueryResponse)
    assert resp.results[0].name.value == "Lamp 1"
    req = rec.requests[0]
    assert req.url.path == "/endpoints"
    assert req.url.params.multi_items() == [
        ("type", "LIGHT"),
        ("expand", "interfaces.attributes,x"),  # explode=false: comma-joined
        ("forceDeviceAttributeQuery", "true"),
    ]
    assert req.headers["authorization"] == "Bearer test-token"
    assert req.headers["user-agent"].startswith(f"portos-python/{portos.__version__} contract/{portos.CONTRACT_VERSION}")


def test_path_params_are_escaped_and_no_auth_ops_send_no_token(make_client) -> None:
    client, rec = make_client(lambda r: httpx.Response(200))
    client.subscriptions.delete_subscription(
        namespace="port1", principal_type="principals", principal_id="a/b", subscription_id="s 1", if_match='"e1"'
    )
    assert rec.requests[0].url.raw_path == b"/port1/principals/a%2Fb/subscriptions/s%201"
    assert rec.requests[0].headers["if-match"] == '"e1"'
    client.oauth_flows.get_jwks()
    assert "authorization" not in rec.requests[1].headers


def test_api_error_decodes_error_schema(make_client) -> None:
    body = {"code": "NOT_FOUND", "family": "NOT_FOUND", "message": "no such endpoint", "details": {"id": "x"}}
    client, _ = make_client(lambda r: ok(body, status=404, headers={"x-request-id": "req-1"}))
    with pytest.raises(ApiError) as info:
        client.endpoints.list_endpoints(id="x")
    err = info.value
    assert (err.status, err.code, err.family, err.message) == (404, ErrorCodes.NOT_FOUND, "NOT_FOUND", "no such endpoint")
    assert err.details == {"id": "x"} and err.request_id == "req-1"
    assert "listEndpoints" in str(err) and "test-token" not in str(err)


def test_api_error_with_non_json_body(make_client) -> None:
    client, _ = make_client(lambda r: httpx.Response(502, text="bad gateway"))
    with pytest.raises(ApiError) as info:
        client.messages.upsert_message_request(body={"target": {}, "message": {}})
    assert info.value.status == 502 and info.value.code is None and info.value.message == "bad gateway"


def test_idempotent_retry_honors_retry_after_seconds_and_date(make_client, clock) -> None:
    later = email.utils.formatdate(clock.now + 7, usegmt=True)
    responses = [ok({}, 429, headers={"Retry-After": "3"}), ok({}, 503, headers={"Retry-After": later}), ok(page([]))]
    client, rec = make_client(lambda r: responses.pop(0))
    client.endpoints.list_endpoints()
    assert len(rec.requests) == 3
    assert clock.slept[0] == 3.0 and abs(clock.slept[1] - 4.0) < 1.01  # 7 s after start, 3 s already slept


def test_backoff_without_retry_after_and_budget(make_client, clock) -> None:
    client, rec = make_client(lambda r: ok({"code": "X", "family": "BAD_GATEWAY", "message": "m"}, 502))
    with pytest.raises(ApiError):
        client.endpoints.list_endpoints()
    assert len(rec.requests) == 3 and clock.slept == [0.5, 1.0]  # 3 attempts by default
    rec.requests.clear()
    with pytest.raises(ApiError):
        client.endpoints.list_endpoints(options=RequestOptions(max_retries=0))
    assert len(rec.requests) == 1
    client, rec = make_client(lambda r: ok({}, 500))  # 500 is not retryable by default
    with pytest.raises(ApiError):
        client.endpoints.list_endpoints()
    assert len(rec.requests) == 1
    client, rec = make_client(lambda r: ok({}, 500), retry=portos.RetryPolicy(retryable_statuses={500}, jitter=False))
    with pytest.raises(ApiError):
        client.endpoints.list_endpoints()
    assert len(rec.requests) == 3


QUERY = {"query": {}}


def test_non_idempotent_requests_retry_only_with_an_idempotency_key(make_client) -> None:
    client, rec = make_client(lambda r: ok({}, 429), idempotency_keys=False)
    with pytest.raises(ApiError):
        client.endpoints.endpoint_query(body=QUERY)  # POST, not idempotent, no key
    assert len(rec.requests) == 1
    responses = [ok({}, 429), ok(page([endpoint(1)]))]
    client, rec = make_client(lambda r: responses.pop(0), idempotency_keys=False)
    opts = RequestOptions(idempotency_key="k1")
    assert len(client.endpoints.endpoint_query(body=QUERY, options=opts).results) == 1
    assert len(rec.requests) == 2 and rec.body(0) == rec.body(1)
    assert [r.headers["idempotency-key"] for r in rec.requests] == ["k1", "k1"]


def test_network_errors_retry_when_idempotent(make_client) -> None:
    calls = {"n": 0}

    def handler(r: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadTimeout("slow", request=r)
        return ok(page([]))

    client, _ = make_client(handler)
    client.endpoints.list_endpoints()
    assert calls["n"] == 2

    def always(r: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset", request=r)

    client, rec = make_client(always, idempotency_keys=False)
    with pytest.raises(PortOSConnectionError):
        client.endpoints.endpoint_query(body=QUERY)
    assert len(rec.requests) == 1


def test_pagination_follows_container_token_across_pages(make_client) -> None:
    pages = {None: page([endpoint(1), endpoint(2)], "t1"), "t1": page([], "t2"), "t2": page([endpoint(3)])}
    client, rec = make_client(lambda r: ok(pages[r.url.params.get("nextToken")]))
    ids = [ep.id.rsplit("/", 1)[1] for ep in client.endpoints.iter(type="LIGHT", max_results=2)]
    assert ids == ["e1", "e2", "e3"]
    assert [r.url.params.get("nextToken") for r in rec.requests] == [None, "t1", "t2"]
    assert all(r.url.params["maxResults"] == "2" for r in rec.requests)


def test_pagination_stops_on_repeated_token(make_client) -> None:
    client, _ = make_client(lambda r: ok(page([endpoint(1)], "same")))
    with pytest.raises(portos.PortOSError):
        list(client.iter_endpoints())


def test_async_client_retries_and_paginates(make_async_client, clock) -> None:
    responses = [ok({}, 503), ok(page([endpoint(1)], "t1")), ok(page([endpoint(2)]))]
    client, rec = make_async_client(lambda r: responses.pop(0))

    async def run() -> list[str]:
        async with client:
            return [ep.id async for ep in client.iter_endpoints()]

    assert len(asyncio.run(run())) == 2
    assert len(rec.requests) == 3 and clock.slept == [0.5]


def test_base_url_env_and_default(monkeypatch) -> None:
    monkeypatch.setenv("PORTOS_BASE_URL", "https://env.test/")
    assert portos.PortOS(access_token="t").base_url == "https://env.test"
    monkeypatch.delenv("PORTOS_BASE_URL")
    assert portos.PortOS(access_token="t").base_url == portos.DEFAULT_BASE_URL == "https://api.portoperatingsystem.com"
    assert BASE


MESSAGE_REQUEST = {
    "id": "mr1",
    "status": "QUEUED",
    "results": [],
    "errors": [],
    "deadline": "2026-12-11T00:00:30Z",
    "syncDeadlineSeconds": 30,
}


def test_writes_get_one_idempotency_key_reused_on_retry(make_client) -> None:
    responses = [ok({}, 503), ok(MESSAGE_REQUEST), ok(MESSAGE_REQUEST), ok(page([]))]
    client, rec = make_client(lambda r: responses.pop(0))
    client.messages.upsert_message_request(body={"target": {}, "message": {}})
    keys = [r.headers.get("idempotency-key") for r in rec.requests]
    assert keys[0] and keys[0] == keys[1]
    client.messages.upsert_message_request(body={}, idempotency_key="mine")
    assert rec.requests[-1].headers["idempotency-key"] == "mine"
    client.endpoints.list_endpoints()
    assert "idempotency-key" not in rec.requests[-1].headers


def test_models_expose_response_etag_and_304_returns_none(make_client) -> None:
    responses = [ok(MESSAGE_REQUEST, headers={"ETag": '"t1"'}), httpx.Response(304)]
    client, rec = make_client(lambda r: responses.pop(0))
    current = client.messages.get_message_request(id="mr1")
    assert portos.etag_of(current) == '"t1"' and portos.response_headers(current)["etag"] == '"t1"'
    assert client.messages.get_message_request(id="mr1", if_none_match='"t1"') is None
    assert rec.requests[-1].headers["if-none-match"] == '"t1"'
    sim = m.Simulator.model_validate({"id": "s", "etag": "abc", "name": {"type": "PLAIN", "value": "x"}, "device_type": "LIGHT"})
    assert portos.etag_of(sim) == '"abc"'  # body field, quoted as a strong tag
