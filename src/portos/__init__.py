"""Port OS Python SDK.

    from portos import PortOS
    from portos.capabilities import power

    with PortOS() as client:                      # PORTOS_ACCESS_TOKEN from the environment
        for ep in client.iter_endpoints():
            print(ep.id, ep.name.value)
        client.control("port1/principals/<p>/endpoints/<id>", power.turn_off())
"""

from portos import capabilities
from portos._auth import BearerAuth, RefreshTokenAuth, TokenProviderAuth, TokenSet
from portos._base import Model, RawUnion, UnknownVariant, etag_of, response_headers, to_wire
from portos._capability import CapabilityMessage, capability_module, decode_attribute
from portos._client import AsyncPortOS, PortOS, user_agent
from portos._errors import ApiError, AuthError, PortOSConnectionError, PortOSError
from portos._generated import API_VERSION, CONTRACT_VERSION, DEFAULT_BASE_URL, SPEC_HASH
from portos._generated.errors import ErrorCodes, ErrorFamilies
from portos._operation import RequestOptions
from portos._transport import ResponseValidationError, RetryPolicy
from portos._version import __version__

__all__ = [
    "API_VERSION",
    "CONTRACT_VERSION",
    "DEFAULT_BASE_URL",
    "SPEC_HASH",
    "ApiError",
    "AsyncPortOS",
    "AuthError",
    "BearerAuth",
    "CapabilityMessage",
    "ErrorCodes",
    "ErrorFamilies",
    "Model",
    "PortOS",
    "PortOSConnectionError",
    "PortOSError",
    "RawUnion",
    "RefreshTokenAuth",
    "RequestOptions",
    "ResponseValidationError",
    "RetryPolicy",
    "TokenProviderAuth",
    "TokenSet",
    "UnknownVariant",
    "__version__",
    "capabilities",
    "capability_module",
    "decode_attribute",
    "etag_of",
    "response_headers",
    "to_wire",
    "user_agent",
]
