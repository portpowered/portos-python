"""Capability messages and attribute decoding (used by the generated capability modules)."""

from __future__ import annotations

import typing as _t
from collections.abc import Mapping

import pydantic

from portos._base import to_wire

__all__ = ["CapabilityMessage", "compact", "decode", "decode_attribute", "capability_module"]


class CapabilityMessage:
    """A capability message to send to an endpoint: header (namespace, name, version) and body.

    Build one with a generated builder, e.g. ``portos.capabilities.power.turn_off()``,
    and send it with ``client.control(target, message)``.
    """

    __slots__ = ("namespace", "name", "version", "body")

    def __init__(self, namespace: str, name: str, version: str, body: _t.Any = None) -> None:
        self.namespace = namespace
        self.name = name
        self.version = version
        self.body = body

    @property
    def header(self) -> dict[str, str]:
        return {"namespace": self.namespace, "name": self.name, "version": self.version}

    def to_wire(self) -> dict[str, _t.Any]:
        """The message as sent in ``CreateMessageRequest.message``."""
        body = to_wire(self.body) if self.body is not None else {}
        return {"header": self.header, "body": body}

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, CapabilityMessage):
            return NotImplemented
        return self.to_wire() == other.to_wire()

    def __hash__(self) -> int:
        return hash((self.namespace, self.name, self.version))

    def __repr__(self) -> str:
        return f"CapabilityMessage({self.namespace!r}, {self.name!r}, {self.version!r}, body={self.body!r})"


def compact(**kwargs: _t.Any) -> dict[str, _t.Any]:
    """Drop arguments left at None so they are not sent."""
    return {k: v for k, v in kwargs.items() if v is not None}


def decode(expr: str | None, value: _t.Any) -> _t.Any:
    """Validate ``value`` against a generated type expression; None returns the value as is."""
    if expr is None:
        return value
    from portos._generated.models import _adapter

    return _adapter(expr).validate_python(value)


def capability_module(namespace: str, version: str | None = None) -> _t.Any:
    """Return the generated capability module for a namespace (and version), or None."""
    from portos._generated import capabilities

    name = capabilities.MODULES.get((namespace, version)) if version else None
    if name is None:
        name = capabilities.LATEST.get(namespace)
    return getattr(capabilities, name) if name else None


def decode_attribute(state: _t.Any) -> _t.Any:
    """Decode an endpoint attribute (an ``AttributeState`` or its wire mapping) into its typed value.

    Unknown interfaces or attributes, and values that do not match the schema, are returned
    unchanged: decoding never fails on data a newer API sends.
    """
    if isinstance(state, pydantic.BaseModel):
        namespace, name = getattr(state, "namespace", None), getattr(state, "name", None)
        version, value = getattr(state, "version", None), getattr(state, "value", None)
    elif isinstance(state, Mapping):
        namespace, name = state.get("namespace"), state.get("name")
        version, value = state.get("version"), state.get("value")
    else:
        raise TypeError("decode_attribute expects an AttributeState")
    if value is None or not isinstance(namespace, str) or not isinstance(name, str):
        return value
    module = capability_module(namespace, version if isinstance(version, str) else None)
    if module is None:
        return value
    try:
        return module.decode_attribute(name, value)
    except pydantic.ValidationError:
        return value
