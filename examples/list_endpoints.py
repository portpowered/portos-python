"""List every endpoint the token can read, with its power state when it reports one.

    PORTOS_ACCESS_TOKEN=... python examples/list_endpoints.py
"""

from __future__ import annotations

from portos import PortOS, decode_attribute
from portos.capabilities import power


def main() -> None:
    with PortOS() as client:  # token from PORTOS_ACCESS_TOKEN
        for endpoint in client.endpoints.iter(expand=["interfaces.attributes"], max_results=50):
            state = next(
                (decode_attribute(a) for a in endpoint.attributes or () if a.namespace == power.NAMESPACE),
                None,
            )
            power_state = getattr(state, "value", "-")
            print(f"{endpoint.type:<14} {power_state:<4} {endpoint.name.value}")


if __name__ == "__main__":
    main()
