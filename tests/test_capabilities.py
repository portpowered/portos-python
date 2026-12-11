"""Capability message builders and attribute decoders."""

from __future__ import annotations

import pytest

import portos
from portos import CapabilityMessage, decode_attribute
from portos.capabilities import LATEST, brightness, power


def test_builder_produces_header_and_body() -> None:
    msg = brightness.set_brightness(brightness=40)
    assert msg.to_wire() == {
        "header": {"namespace": brightness.NAMESPACE, "name": "set-brightness", "version": "1.0"},
        "body": {"brightness": 40},
    }
    assert power.turn_off() == CapabilityMessage(power.NAMESPACE, "turn-off", "1.0", {})
    assert power.NAMESPACE == "port1/systems/zero/capability-interfaces/power"
    assert LATEST[power.NAMESPACE] == "power"


def test_builder_validates_and_passes_extra_fields() -> None:
    with pytest.raises(Exception):
        brightness.set_brightness(brightness="bright")  # type: ignore[arg-type]
    assert brightness.set_brightness(brightness=1, rampMs=5).to_wire()["body"] == {"brightness": 1, "rampMs": 5}


def test_decode_attribute_typed_and_lenient() -> None:
    state = {"namespace": power.NAMESPACE, "name": "power", "version": "1.0", "value": {"value": "ON"}}
    decoded = decode_attribute(state)
    assert isinstance(decoded, portos.Model)
    assert decoded.to_wire() == {"value": "ON"}
    unknown = {"namespace": "x/unknown", "name": "a", "value": {"v": 1}}
    assert decode_attribute(unknown) == {"v": 1}
