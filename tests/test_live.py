"""Live tests against the production API. Skipped unless PORTOS_ACCESS_TOKEN is set.

    PORTOS_ACCESS_TOKEN="$(../_tools/portos-token.sh)" .venv/Scripts/python -m pytest -q -m live

Rules: read-only lists and queries; writes and messages only to a simulator these tests
create (named sdk-test-python-<random>) and always delete. The token is never printed.
"""

from __future__ import annotations

import itertools
import os
import secrets

import pytest

import portos
from portos import models as m
from portos.capabilities import power

pytestmark = [
    pytest.mark.live,
    pytest.mark.skipif(not os.environ.get("PORTOS_ACCESS_TOKEN"), reason="PORTOS_ACCESS_TOKEN not set"),
]


@pytest.fixture(scope="module")
def client():  # type: ignore[no-untyped-def]
    with portos.PortOS() as c:  # token from PORTOS_ACCESS_TOKEN
        yield c


def test_sign_in(client: portos.PortOS) -> None:
    page = client.endpoints.list_endpoints(max_results=1)
    assert isinstance(page, m.EndpointQueryResponse)


def test_paginated_list(client: portos.PortOS) -> None:
    endpoints = list(itertools.islice(client.endpoints.iter(max_results=2), 6))
    assert all(isinstance(e, m.Endpoint) and e.id for e in endpoints)
    assert len({e.id for e in endpoints}) == len(endpoints)


def test_query(client: portos.PortOS) -> None:
    lights = list(itertools.islice(client.find_endpoints(type="LIGHT", page_size=5), 5))
    assert all(e.type == "LIGHT" for e in lights)


def test_simulator_create_control_delete(client: portos.PortOS) -> None:
    name = f"sdk-test-python-{secrets.token_hex(4)}"
    sim = client.endpoint_simulators.upsert_simulator(
        body=m.UpsertSimulatorRequest(name=m.TypeValue(type="PLAIN", value=name), device_type="LIGHT")
    )
    try:
        assert sim.id and sim.associated_endpoint_id
        for message in (power.turn_on(), power.turn_off()):
            request = client.control(sim.associated_endpoint_id, message, wait=30)
            assert isinstance(request, m.MessageRequest) and request.id
            assert request.status == "SUCCEEDED", (request.status, [e.code for e in request.errors])
        endpoint = client.get_endpoint(sim.associated_endpoint_id)
        assert endpoint is not None and endpoint.id == sim.associated_endpoint_id
    finally:
        current = client.endpoint_simulators.get_simulator(id=sim.id)
        client.endpoint_simulators.delete_simulator(id=sim.id, if_match=portos.etag_of(current))
    assert all(s.id != sim.id for s in client.endpoint_simulators.iter())
