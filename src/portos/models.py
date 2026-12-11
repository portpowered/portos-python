"""Every Port OS API and capability model (re-exported from the generated package).

Classes are created on first access, so ``from portos import models as m; m.Endpoint`` is cheap.
"""

import typing as _t

from portos._generated import models as _models
from portos._generated.models import __all__ as __all__

if _t.TYPE_CHECKING:
    from portos._generated.models import *  # noqa: F403


def __getattr__(name: str) -> _t.Any:
    if name in __all__:
        return getattr(_models, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> _t.List[str]:
    return sorted(set(globals()) | set(__all__))
