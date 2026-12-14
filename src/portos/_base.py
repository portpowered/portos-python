"""Base model and helpers the generated models build on."""

from __future__ import annotations

import typing as _t
from collections.abc import Mapping

import pydantic

__all__ = ["Model", "RawUnion", "UnknownVariant", "discriminator", "to_wire"]


class Model(pydantic.BaseModel):
    """Base of every generated model.

    - Attributes are snake_case; each is aliased to its wire name. Both names are
      accepted when constructing (``Endpoint(owner_id=...)`` or ``Endpoint(ownerId=...)``).
    - Unknown fields are kept (``extra="allow"``) and sent back unchanged, so a newer
      server never breaks an older SDK and nothing is lost on a read-modify-write.
    - Schemas are built on first use (``defer_build``) so importing the SDK stays fast.
    """

    model_config = pydantic.ConfigDict(
        populate_by_name=True,
        extra="allow",
        defer_build=True,
        protected_namespaces=(),
    )

    _portos_headers: _t.Optional[Mapping[str, str]] = pydantic.PrivateAttr(default=None)
    """Headers of the HTTP response this model was decoded from (see :func:`etag_of`)."""

    def to_wire(self) -> dict[str, _t.Any]:
        """Return the JSON-ready wire form: wire names, only fields that were set."""
        return self.model_dump(mode="json", by_alias=True, exclude_unset=True)


class UnknownVariant(Model):
    """A union variant this SDK version does not know. Every field is kept as received."""


_M = _t.TypeVar("_M", bound=pydantic.BaseModel)


class RawUnion(pydantic.RootModel[_t.Any]):
    """An open union of objects with no discriminator property.

    The value is kept as raw JSON in ``root`` and is never validated against every variant
    (a 146-variant union would be slow and, with open enums, ambiguous). Decode on demand:

    - ``variant()`` picks the variant from the message header (namespace, name, version)
      when the union is a capability message union, and returns it typed; an unknown
      header returns an :class:`UnknownVariant` holding the raw fields.
    - ``as_variant(cls)`` decodes the value as the given variant class.

    Generated subclasses set ``__variants__`` (variant class names) and, for message
    unions, ``__selectors__`` ((namespace, name, version) -> variant class name).
    Constructing one from a model stores that model's wire form.
    """

    model_config = pydantic.ConfigDict(defer_build=True)

    __variants__: _t.ClassVar[tuple[str, ...]] = ()
    __selectors__: _t.ClassVar[_t.Mapping[tuple[str, str, str], str]] = {}
    _portos_headers: _t.Optional[Mapping[str, str]] = pydantic.PrivateAttr(default=None)

    @pydantic.model_validator(mode="before")
    @classmethod
    def _store_wire(cls, value: _t.Any) -> _t.Any:
        if isinstance(value, RawUnion):
            return value.root
        return to_wire(value)

    @property
    def header(self) -> tuple[str, str, str] | None:
        """The (namespace, name, version) of a message value, if it has a header."""
        h = self.root.get("header") if isinstance(self.root, Mapping) else None
        if not isinstance(h, Mapping):
            return None
        ns, name, version = h.get("namespace"), h.get("name"), h.get("version")
        if isinstance(ns, str) and isinstance(name, str) and isinstance(version, str):
            return ns, name, version
        return None

    def variant(self) -> pydantic.BaseModel:
        """Decode the value as the variant its header selects (UnknownVariant otherwise)."""
        header = self.header
        name = self.__selectors__.get(header) if header is not None else None
        if name is None:
            return UnknownVariant.model_validate(self.root if isinstance(self.root, Mapping) else {})
        from portos._generated import models

        cls: type[pydantic.BaseModel] = getattr(models, name)
        return cls.model_validate(self.root)

    def as_variant(self, cls: type[_M]) -> _M:
        """Decode the value as ``cls`` (raises pydantic.ValidationError if it does not fit)."""
        return cls.model_validate(self.root)

    def to_wire(self) -> _t.Any:
        """Return the raw JSON value."""
        return self.root


_UNKNOWN_TAG = ""


def discriminator(prop: str, mapping: Mapping[str, str]) -> _t.Callable[[_t.Any], str]:
    """Return a pydantic discriminator callable for an open tagged union.

    ``mapping`` maps a wire tag value to the variant class name (also its pydantic Tag).
    An unknown tag selects the UnknownVariant branch instead of failing validation.
    """
    names = frozenset(mapping.values())

    def pick(value: _t.Any) -> str:
        if isinstance(value, Mapping):
            tag = value.get(prop)
            return mapping.get(tag, _UNKNOWN_TAG) if isinstance(tag, str) else _UNKNOWN_TAG
        name = type(value).__name__
        if name in names:
            return name
        return _UNKNOWN_TAG

    return pick


def to_wire(value: _t.Any) -> _t.Any:
    """Convert models (and containers of them) to JSON-ready wire values."""
    if isinstance(value, pydantic.BaseModel):
        return value.model_dump(mode="json", by_alias=True, exclude_unset=True)
    if isinstance(value, Mapping):
        return {str(k): to_wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_wire(v) for v in value]
    to_wire_method = getattr(value, "to_wire", None)
    if callable(to_wire_method):
        return to_wire_method()
    return value


def response_headers(value: object) -> _t.Optional[Mapping[str, str]]:
    """Headers of the HTTP response a returned model was decoded from, if any."""
    return getattr(value, "_portos_headers", None)


def request_id_of(value: object) -> _t.Optional[str]:
    """The server's ``X-Request-ID`` for the response a returned model was decoded from, if any."""
    headers = response_headers(value)
    return headers.get("x-request-id") if headers is not None else None


def etag_of(value: object) -> _t.Optional[str]:
    """The entity tag to send as ``If-Match`` / ``If-None-Match`` for a returned resource.

    Uses the response's ``ETag`` header when the model came from a response, else the
    resource's own ``etag`` field (quoted as a strong tag when the server sent it bare).
    """
    headers = response_headers(value)
    if headers is not None and headers.get("etag"):
        return headers["etag"]
    tag = getattr(value, "etag", None)
    if isinstance(tag, str) and tag:
        return tag if tag.startswith(('"', "W/")) else f'"{tag}"'
    return None
