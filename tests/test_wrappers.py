"""Wrappers: control, find_endpoints, read_attributes, subscriptions."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from conftest import endpoint

import portos
from portos import models as m
from portos.capabilities import power


def message_request(status: str, **kw: object) -> dict:
    return {
        "id": "mr1",
        "status": status,
        "results": [],
        "errors": [],
        "deadline": "2026-12-11T00:00:30Z",
        "syncDeadlineSeconds": 30,
        **kw,
    }


def test_control_sends_capability_message(make_client) -> None:
    client, rec = make_client(lambda r: httpx.Response(200, json=message_request("QUEUED")))
    resp = client.control("port1/principals/p/endpoints/e1", power.turn_off(), response_type="SYNC")
    assert isinstance(resp, m.MessageRequest) and resp.status == "QUEUED"
    req = rec.requests[0]
    assert (req.method, req.url.path) == ("POST", "/message-requests")
    assert req.headers["idempotency-key"]
    assert rec.body() == {
        "target": {"type": "ENDPOINT", "id": "port1/principals/p/endpoints/e1"},
        "message": {"header": {"namespace": power.NAMESPACE, "name": "turn-off", "version": "1.0"}, "body": {}},
        "responseType": "SYNC",
    }
    client.control(m.Endpoint.model_validate(endpoint(2)), {"header": {"name": "x"}, "body": {}}, route_id="r")
    assert rec.body()["target"] == {"type": "ENDPOINT", "id": "port1/principals/p/endpoints/e2", "routeId": "r"}


def test_control_wait_long_polls_until_final(make_client, clock) -> None:
    responses = [
        httpx.Response(200, json=message_request("QUEUED"), headers={"ETag": '"v1"'}),
        httpx.Response(304),  # held poll ended with no change
        httpx.Response(200, json=message_request("IN_PROGRESS"), headers={"ETag": '"v2"'}),
        httpx.Response(200, json=message_request("SUCCEEDED"), headers={"ETag": '"v3"'}),
    ]

    def handler(r: httpx.Request) -> httpx.Response:
        if r.method == "GET":
            clock.now += 5  # the server held the poll
        return responses.pop(0)

    client, rec = make_client(handler)
    done = client.control("e", power.turn_on(), wait=True)
    assert done.status == "SUCCEEDED" and not responses
    polls = rec.requests[1:]
    assert [r.url.path for r in polls] == ["/message-requests/mr1"] * 3
    assert [r.headers["if-none-match"] for r in polls] == ['"v1"', '"v1"', '"v2"']
    assert all(r.headers["prefer"] == "wait=30" for r in polls)
    assert clock.slept == []


def test_wait_for_result_times_out_with_latest(make_client, clock) -> None:
    def handler(r: httpx.Request) -> httpx.Response:
        clock.now += 4
        return httpx.Response(304)

    client, rec = make_client(handler)
    pending = m.MessageRequest.model_validate(message_request("QUEUED", etag="x"))
    pending._portos_headers = {"etag": '"v1"'}
    assert client.wait_for_result(pending, timeout=10).status == "QUEUED"
    assert len(rec.requests) == 3 and rec.requests[-1].headers["prefer"] == "wait=2"


def test_async_control_and_wait(make_async_client) -> None:
    responses = [
        httpx.Response(200, json=message_request("QUEUED"), headers={"ETag": '"v1"'}),
        httpx.Response(200, json=message_request("FAILED")),
    ]
    client, rec = make_async_client(lambda r: responses.pop(0))
    resp = asyncio.run(client.control("e", power.turn_on(), wait=5))
    assert resp.status == "FAILED" and rec.body(0)["message"]["header"]["name"] == "turn-on"


def test_find_endpoints_builds_query_and_pages(make_client) -> None:
    pages = [
        {"results": [endpoint(1)], "paginationContext": {"nextToken": "t1"}},
        {"results": [endpoint(2)]},
    ]
    client, rec = make_client(lambda r: httpx.Response(200, json=pages.pop(0)))
    found = list(client.find_endpoints(name="Lamp", type="LIGHT", attributes=True, page_size=5))
    assert [e.name.value for e in found] == ["Lamp 1", "Lamp 2"]
    first, second = (json.loads(r.content) for r in rec.requests)
    assert first == {
        "query": {"and": [{"match": {"key": "name", "value": "Lamp"}}, {"match": {"key": "type", "value": "LIGHT"}}]},
        "expand": ["interfaces.attributes"],
        "paginationContext": {"maxResults": 5},
    }
    assert second["paginationContext"] == {"maxResults": 5, "nextToken": "t1"}


def test_read_attributes_and_decode(make_client) -> None:
    attr = {
        "namespace": power.NAMESPACE,
        "name": "power",
        "version": "1.0",
        "retrievability": "RETRIEVABLE",
        "autoUpdateFrequency": "NEVER",
        "value": {"value": "OFF"},
    }
    client, rec = make_client(lambda r: httpx.Response(200, json={"results": [endpoint(1, attributes=[attr])]}))
    states = client.read_attributes("port1/principals/p/endpoints/e1")
    assert rec.requests[0].url.params["expand"] == "interfaces.attributes"
    assert portos.decode_attribute(states[0]).to_wire() == {"value": "OFF"}


def test_read_attributes_missing_endpoint(make_client) -> None:
    client, _ = make_client(lambda r: httpx.Response(200, json={"results": []}))
    with pytest.raises(portos.ApiError):
        client.read_attributes("port1/principals/p/endpoints/none")


def test_subscription_wrappers(make_client) -> None:
    sub = {"id": "port1/principals/p/subscriptions/s1", "etag": "e1", "query": {}, "target": {"type": "ENDPOINT", "id": "e"}}

    def handler(r: httpx.Request) -> httpx.Response:
        return httpx.Response(204) if r.method == "DELETE" else httpx.Response(200, json=sub)

    client, rec = make_client(handler)
    created = client.upsert_subscription({"query": {}, "target": {"type": "ENDPOINT", "id": "e"}})
    assert rec.body() == {"subscription": {"query": {}, "target": {"type": "ENDPOINT", "id": "e"}}}
    assert rec.requests[-1].headers["idempotency-key"] and portos.etag_of(created) == '"e1"'
    rec.requests.clear()
    client.delete_subscription(created.id)  # reads the entity tag first
    assert [(r.method, r.url.path) for r in rec.requests] == [
        ("GET", "/port1/principals/p/subscriptions/s1"),
        ("DELETE", "/port1/principals/p/subscriptions/s1"),
    ]
    assert rec.requests[1].headers["if-match"] == '"e1"'
    with pytest.raises(ValueError):
        client.delete_subscription("not-an-id")
