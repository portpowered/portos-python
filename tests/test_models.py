"""Generated models: aliases, open enums, open unions, unknown fields."""

from __future__ import annotations

import pytest
from conftest import endpoint

from portos import RawUnion, UnknownVariant
from portos import models as m
from portos._generated.models import _adapter
from portos.capabilities import power


def test_endpoint_round_trips_unknown_fields_and_enum_values() -> None:
    wire = endpoint(1, enablement="PAUSED_BY_FUTURE_API", futureField={"x": 1})
    ep = m.Endpoint.model_validate(wire)
    assert ep.owner_id == "port1/principals/p"  # snake_case attribute, wire alias ownerId
    assert ep.enablement == "PAUSED_BY_FUTURE_API"  # open enum keeps unknown values
    assert ep.model_extra == {"futureField": {"x": 1}}
    assert ep.to_wire() == wire


def test_models_accept_attribute_and_wire_names() -> None:
    assert m.CreateMessageTarget(type="ENDPOINT", id="a", route_id="r").to_wire() == {
        "type": "ENDPOINT",
        "id": "a",
        "routeId": "r",
    }
    assert m.CreateMessageTarget.model_validate({"type": "ENDPOINT", "id": "a", "routeId": "r"}).route_id == "r"


def test_enum_values_constants() -> None:
    assert m.CreateMessageTargetTypeValues.ENDPOINT == "ENDPOINT"


def test_discriminated_union_keeps_unknown_variant() -> None:
    plugin = _adapter("Plugin").validate_python({"type": "QUANTUM", "id": "p1", "extra": [1]})
    assert isinstance(plugin, UnknownVariant)
    assert plugin.to_wire() == {"type": "QUANTUM", "id": "p1", "extra": [1]}


def test_raw_union_selects_variant_by_message_header() -> None:
    req = m.CreateMessageRequest(target={"type": "ENDPOINT", "id": "e"}, message=power.turn_on().to_wire())
    assert isinstance(req.message, RawUnion)
    assert isinstance(req.message.variant(), m.PowerInterfaceTurnOnMessageEnvelope)
    unknown = m.CapabilityRequestMessage.model_validate(
        {"header": {"namespace": "x/future", "name": "zap", "version": "9.0"}, "body": {"v": 1}}
    )
    assert isinstance(unknown.variant(), UnknownVariant)
    assert unknown.to_wire()["body"] == {"v": 1}


def test_untagged_primitive_union_keeps_any_value() -> None:
    # str | list[str] union of ICE server URLs; its name has changed between contract builds.
    names = [n for n in ("RtcIceServerUrls", "RtcSessionConfigurationIceServersItemUrls") if n in m.__all__]
    if not names:
        pytest.skip("this contract has no ICE server URL union")
    urls = _adapter(names[0])
    assert urls.validate_python(["stun:a"]) == ["stun:a"]
    assert urls.validate_python("stun:a") == "stun:a"
    assert urls.validate_python(5) == 5
