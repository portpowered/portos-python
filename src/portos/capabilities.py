"""Capability interfaces: ``from portos.capabilities import power``, then ``power.turn_off()``.

Each module has message builders (one function per inbound message), ``decode_<attribute>``
functions, ``NAMESPACE``/``VERSION``, and ``MESSAGES``/``ATTRIBUTES`` registries. Modules are
imported on first access.
"""

import typing as _t

from portos._generated import capabilities as _caps
from portos._generated.capabilities import __all__ as __all__

if _t.TYPE_CHECKING:
    from portos._generated.capabilities import *  # noqa: F403


def __getattr__(name: str) -> _t.Any:
    if name in __all__:
        return getattr(_caps, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> _t.List[str]:
    return sorted(set(globals()) | set(__all__))
