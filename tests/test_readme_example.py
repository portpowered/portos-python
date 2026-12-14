import json

import httpx

import portos

LAMP = {"id": "e1", "name": {"type": "PLAIN", "value": "Lamp"}, "type": "LIGHT", "interfaces": [],
        "ownerId": "port1/principals/p", "enablement": "ENABLED", "etag": "\"v1\""}


def test_find_lights_sends_the_expected_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/endpoint-query"
        assert request.headers["authorization"] == "Bearer test-token"
        assert json.loads(request.content)["query"] == {"match": {"key": "type", "value": "LIGHT"}}
        return httpx.Response(200, json={"results": [LAMP]}, headers={"X-Request-ID": "req-1"})

    with portos.PortOS("test-token", transport=httpx.MockTransport(handler)) as client:
        lights = list(client.find_endpoints(type="LIGHT"))
    assert [light.name.value for light in lights] == ["Lamp"]


def test_retries_use_the_fake_clock_and_never_sleep() -> None:
    answers = [httpx.Response(503, headers={"Retry-After": "2"}), httpx.Response(200, json={"results": []})]
    slept: list[float] = []
    with portos.PortOS(
        "test-token",
        transport=httpx.MockTransport(lambda request: answers.pop(0)),
        sleep=slept.append,   # recorded, not slept
        clock=lambda: 0.0,
    ) as client:
        client.endpoints.list_endpoints()
    assert slept == [2.0]     # waited exactly what Retry-After asked for
