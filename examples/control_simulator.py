"""Create a simulated light, turn it on and off, then delete it.

    PORTOS_ACCESS_TOKEN=... python examples/control_simulator.py

Touches only the simulator it creates.
"""

from __future__ import annotations

import secrets

from portos import PortOS, etag_of
from portos import models as m
from portos.capabilities import power


def main() -> None:
    with PortOS() as client:
        name = f"sdk-test-python-example-{secrets.token_hex(4)}"
        sim = client.endpoint_simulators.upsert_simulator(
            body=m.UpsertSimulatorRequest(name=m.TypeValue(type="PLAIN", value=name), device_type="LIGHT")
        )
        print("created", name)
        endpoint_id = sim.associated_endpoint_id
        assert endpoint_id, "the simulator has no endpoint"
        try:
            for message in (power.turn_on(), power.turn_off()):
                request = client.control(endpoint_id, message, wait=30)
                print(message.name, request.status)
            for attribute in client.read_attributes(endpoint_id):
                print(attribute.namespace.rsplit("/", 1)[-1], attribute.name, attribute.value)
        finally:
            current = client.endpoint_simulators.get_simulator(id=sim.id)
            client.endpoint_simulators.delete_simulator(id=sim.id, if_match=etag_of(current) or "")
            print("deleted", name)


if __name__ == "__main__":
    main()
