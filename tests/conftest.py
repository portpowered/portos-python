"""Shared fakes: a recording MockTransport, a fake sleep and a fake clock. No real I/O or sleeps."""

from __future__ import annotations

import json
import typing as _t

import httpx
import pytest

import portos

BASE = "https://api.test"


class Recorder:
    """Routes requests to a handler and records them."""

    def __init__(self, handler: _t.Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def body(self, i: int = -1) -> _t.Any:
        return json.loads(self.requests[i].content)


class FakeClock:
    def __init__(self, now: float = 1_700_000_000.0) -> None:
        self.now = now
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds

    async def asleep(self, seconds: float) -> None:
        self.sleep(seconds)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def make_client(clock: FakeClock) -> _t.Callable[..., tuple[portos.PortOS, Recorder]]:
    def make(handler: _t.Callable[[httpx.Request], httpx.Response], **kwargs: _t.Any) -> tuple[portos.PortOS, Recorder]:
        rec = Recorder(handler)
        kwargs.setdefault("access_token", "test-token")
        kwargs.setdefault("retry", portos.RetryPolicy(jitter=lambda: 1.0))
        client = portos.PortOS(
            base_url=BASE, transport=httpx.MockTransport(rec), sleep=clock.sleep, clock=clock, **kwargs
        )
        return client, rec

    return make


@pytest.fixture
def make_async_client(clock: FakeClock) -> _t.Callable[..., tuple[portos.AsyncPortOS, Recorder]]:
    def make(handler: _t.Callable[[httpx.Request], httpx.Response], **kwargs: _t.Any) -> tuple[portos.AsyncPortOS, Recorder]:
        rec = Recorder(handler)
        kwargs.setdefault("access_token", "test-token")
        kwargs.setdefault("retry", portos.RetryPolicy(jitter=lambda: 1.0))
        client = portos.AsyncPortOS(
            base_url=BASE, transport=httpx.MockTransport(rec), sleep=clock.asleep, clock=clock, **kwargs
        )
        return client, rec

    return make


def endpoint(i: int, **extra: _t.Any) -> dict[str, _t.Any]:
    return {
        "id": f"port1/principals/p/endpoints/e{i}",
        "name": {"type": "PLAIN", "value": f"Lamp {i}"},
        "type": "LIGHT",
        "interfaces": [],
        "ownerId": "port1/principals/p",
        "enablement": "ENABLED",
        "etag": f'"v{i}"',
        **extra,
    }
