# portos

Python client for the Port OS API: generated pydantic models for every schema, one method per
REST operation, capability message builders, and sync and async clients with retries,
pagination, OAuth (PKCE, device code, client credentials, refresh, DPoP) and token refresh.
Python 3.10+; depends on `httpx` and `pydantic` v2 (`portos[dpop]` adds `cryptography` for DPoP keys).

## Install

```sh
pip install portos
pip install 'portos[dpop]'     # DPoP keys (needed for the device code flow)
```

## Authentication

The authorization server is `https://auth.portoperatingsystem.com` (metadata at
`/.well-known/oauth-authorization-server`). Tokens, refresh tokens, client secrets, PKCE
verifiers and DPoP keys never appear in reprs, error messages or the request hooks.

### Static token

With no auth argument, `PORTOS_ACCESS_TOKEN` (or `PORTOS_TOKEN`) from the environment is used.

```python
from portos import PortOS

client = PortOS(access_token="...")      # or PortOS() with PORTOS_ACCESS_TOKEN set
client = PortOS(token_provider=get_token)  # called per request (sync or async callable)
```

### Refresh token

Refreshes 60 s before expiry and once on 401; concurrent requests share one refresh. Port OS
rotates refresh tokens, so store the new one from `on_tokens`.

```python
from portos import PortOS, RefreshTokenAuth

auth = RefreshTokenAuth(
    stored_refresh_token,
    client_id="port1/systems/zero/oauth-clients/my-app",
    on_tokens=lambda tokens: save(tokens.refresh_token),   # called after every refresh
)
client = PortOS(auth=auth)
```

### Client credentials

For servers and automation only; never ship a client secret in a browser or an app.
The secret goes in HTTP Basic by default (`client_auth_method="client_secret_post"` puts it in the body).

```python
from portos import ClientCredentialsAuth, PortOS

client = PortOS(auth=ClientCredentialsAuth(client_id, client_secret, scope="endpoint:read"))
client = PortOS(client_id=client_id, client_secret=client_secret)   # the same, shorter
```

### Authorization code with PKCE

S256 PKCE, a random `state` that is checked, and the issuer check (RFC 9207) are built in.
Desktop and CLI apps can let the SDK catch the redirect on a loopback port:

```python
from portos import OAuthClient, PortOS, RefreshTokenAuth

oauth = OAuthClient("port1/systems/zero/oauth-clients/my-app")
tokens = oauth.authorize_in_browser(scope="endpoint:read message:send")   # opens the browser
client = PortOS(auth=RefreshTokenAuth.from_tokens(tokens, oauth, on_tokens=save))
```

Web apps redirect the user themselves and keep the request (its `state` and `code_verifier`) in the session:

```python
request = oauth.create_authorization_request("https://app.example/callback", scope="endpoint:read")
session["oauth"] = request            # then redirect the browser to request.url
# ... in the callback handler:
tokens = oauth.complete_authorization(callback_url, session.pop("oauth"))  # checks state, exchanges the code
```

### Device code

For TVs, CLIs on remote machines and other devices without a browser. Port OS binds device
tokens with DPoP, so the client makes a key (`pip install 'portos[dpop]'`) and keeps it on
`oauth.dpop`; polling honours `interval` and `slow_down`.

```python
from portos import OAuthClient, PortOS, RefreshTokenAuth

oauth = OAuthClient("port1/systems/zero/oauth-clients/my-device")
device = oauth.start_device_authorization(scope="endpoint:read")
print(f"Go to {device.verification_uri} and enter {device.user_code}")
tokens = oauth.poll_device_token(device)        # waits until the user approves, denies or it expires
client = PortOS(auth=RefreshTokenAuth.from_tokens(tokens, oauth, on_tokens=save))  # refreshes with the same key
```

### DPoP

`pip install 'portos[dpop]'` (adds `cryptography`). A `DPoP` holds one ES256 key and signs a
proof (RFC 9449) for every token request, and for API requests when the token type is `DPoP`
(the proof then carries `ath`). `use_dpop_nonce` challenges are retried once with the server's nonce.
A DPoP-bound refresh token only works with the key it was bound to, so persist the key next to it.

```python
from portos import DPoP, ECDPoPKey, PortOS, RefreshTokenAuth

dpop = DPoP()                                    # a new P-256 key
pem = dpop.private_pem()                         # store it as securely as the refresh token
dpop = DPoP(ECDPoPKey.from_pem(pem))             # later: load the same key
client = PortOS(auth=RefreshTokenAuth(refresh_token, client_id=client_id, dpop=dpop, on_tokens=save))
```

Any object with `public_jwk` and `sign(data) -> 64-byte r||s` works as the key (a KMS, a TPM).

### Revoke

```python
oauth.revoke(tokens.refresh_token)     # on sign-out
```

`AsyncOAuthClient` has the same methods as coroutines. `OAuthClient.discover(client_id)` reads
the endpoints from the server's metadata instead of using the built-in defaults.

## Configuration

### HTTP client

Pass your own `httpx.Client` (proxies, TLS, connection limits, event hooks) or just a transport.
Token requests made by `RefreshTokenAuth` and `ClientCredentialsAuth` go through the same client.
You close a client you pass in.

```python
import httpx
from portos import PortOS

http = httpx.Client(proxy="http://proxy.internal:3128", verify="/etc/ssl/corp.pem",
                    limits=httpx.Limits(max_connections=20),
                    timeout=httpx.Timeout(10.0, connect=3.0))
client = PortOS(access_token=token, http_client=http)
client = PortOS(access_token=token, timeout=httpx.Timeout(10.0, connect=3.0))  # without your own client
```

### Retries and throttling

Defaults: 3 attempts in all, backoff 0.5 s doubling to 8 s with jitter, retry on 429, 502, 503
and 504, and wait what `Retry-After` says (capped at 60 s). Only retry-safe requests are retried:
operations the contract marks idempotent, and writes carrying an `Idempotency-Key` (the client
adds one to every authenticated write, reused across its retries). The throttle is off by default.

```python
from portos import PortOS, RequestOptions, RetryPolicy, Throttle

client = PortOS(
    access_token=token,
    retry=RetryPolicy(max_attempts=5, initial_backoff=0.25, max_backoff=4.0,
                      retryable_statuses={429, 500, 502, 503, 504}),
    throttle=Throttle(max_concurrent=4, requests_per_second=10, burst=10),
)
client = PortOS(access_token=token, max_retries=0)          # no retries
client.endpoints.list_endpoints(options=RequestOptions(max_retries=0, timeout=5.0))  # per call
```

### Headers, hooks and request ids

```python
from portos import PortOS, request_id_of

client = PortOS(
    access_token=token,
    headers={"X-Team": "lights"},                                 # sent with every request
    on_request=lambda info: log.debug("%s %s", info.method, info.url),
    on_response=lambda info: log.debug("%s %s", info.status, info.request_id),
)
page = client.endpoints.list_endpoints()
print(request_id_of(page))                                        # X-Request-ID, for support
```

The hooks see every request, token requests and retries included, with `Authorization`, `DPoP`,
`Cookie`, `Set-Cookie` and `Proxy-Authorization` replaced by `<redacted>`. `ApiError.request_id`
and `AuthError.request_id` carry the same id on failures.

## First call

```python
from portos import PortOS, decode_attribute, etag_of
from portos.capabilities import power

with PortOS() as client:
    for endpoint in client.endpoints.iter(max_results=50):        # follows every page
        print(endpoint.id, endpoint.name.value)

    lights = list(client.find_endpoints(type="LIGHT", attributes=True))  # endpointQuery
    request = client.control(lights[0], power.turn_off(), wait=30)     # upsertMessageRequest
    print(request.status)                     # SUCCEEDED, PARTIALLY_SUCCEEDED or FAILED
    for state in client.read_attributes(lights[0].id):
        print(state.name, decode_attribute(state))
```

`control()` creates a durable message request (POST /message-requests). With `wait`, or later
with `client.wait_for_result(request)`, it long-polls `getMessageRequest` (`If-None-Match` +
`Prefer: wait`) until the status is final or the timeout passes.

Conditional writes take the entity tag of what you last read: `etag_of(model)` returns the
response's `ETag` header (or the resource's `etag` field), e.g.

```python
sim = client.endpoint_simulators.get_simulator(id=sim_id)
client.endpoint_simulators.delete_simulator(id=sim_id, if_match=etag_of(sim))
```

A conditional GET answered with 304 Not Modified returns `None`.

Async: `AsyncPortOS` has the same surface; `await` calls and use `async for` on iterators.

```python
async with AsyncPortOS() as client:
    async for endpoint in client.iter_endpoints():
        ...
```

## Naming rules

- Operation groups are the API tags in snake_case: `client.endpoints`, `client.endpoint_groups`,
  `client.endpoint_simulators`, `client.subscriptions`, ...
- Methods are the operationId in snake_case (`listEndpoints` -> `list_endpoints`,
  `upsertOAuthClient` -> `upsert_oauth_client`). Every argument is keyword-only; path, query and
  header parameters use snake_case names; the request body is `body=` (a model or a mapping
  of wire names); `options=RequestOptions(timeout=..., headers=..., max_retries=..., idempotency_key=...)`.
- Paginated operations also have `iter_<method>`, which yields items across pages. A group with
  exactly one paginated GET also has `iter` (`client.endpoints.iter(...)`).
- Model fields are snake_case attributes with the wire name as alias; both names are accepted
  on input and `model.to_wire()` returns wire names. Names that clash with Python keywords or
  pydantic members get a trailing `_` (`from_`, `json_`).
- Capability modules are the interface name in snake_case (`portos.capabilities.power`); with
  several versions, `<name>` is the latest and `<name>_v1_0` pins one. Builders are the message
  name in snake_case (`turn-off` -> `turn_off()`); `decode_<attribute>()` decodes reported state.

## Forward compatibility

Unknown fields are kept (`model.model_extra`) and round-trip through `to_wire()`. Enums are open:
unknown values pass through as strings, and `<Enum>Values` holds the known constants. Tagged
unions decode unknown tags to `UnknownVariant`. Untagged capability message unions
(`CapabilityRequestMessage`, `CapabilityResponseMessage`) keep the raw JSON; `.variant()` returns
the typed envelope chosen from the message header.

## Errors

Non-2xx responses raise `ApiError` with `status`, `code`, `family`, `message`, `details` and
`request_id`; compare with `ErrorCodes` / `ErrorFamilies`. Network failures raise
`PortOSConnectionError`. OAuth failures raise `AuthError` with `status`, `error` (for example
`invalid_grant`, `access_denied`, `expired_token`), `error_description` and `request_id`.
Requests send `User-Agent: portos-python/<sdk version> contract/<contract version>`.

## Testing your integration

Hand the client an `httpx.MockTransport` (or use [respx](https://lundberg.github.io/respx/)):
nothing goes over the network, and `sleep`/`clock` make retries instant and exact. This is the
SDK's own test file `tests/test_readme_example.py`:

```python
import json

import httpx

import portos

LAMP = {"id": "e1", "name": {"type": "PLAIN", "value": "Lamp"}, "type": "LIGHT", "interfaces": [],
        "ownerId": "port1/principals/p", "enablement": "ENABLED", "etag": "\"v1\""}


def test_find_lights_sends_the_expected_request() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/endpoint-query"
        assert request.headers["authorization"] == "Bearer test-token"
        assert json.loads(request.content)["query"] == {"match": {"key": "type", "value": "LIGHT"}}
        return httpx.Response(200, json={"results": [LAMP]}, headers={"X-Request-ID": "req-1"})

    with portos.PortOS("test-token", transport=httpx.MockTransport(handler)) as client:
        lights = list(client.find_endpoints(type="LIGHT"))
    assert [light.name.value for light in lights] == ["Lamp"]


def test_retries_use_the_fake_clock_and_never_sleep() -> None:
    answers = [httpx.Response(503, headers={"Retry-After": "2"}), httpx.Response(200, json={"results": []})]
    slept: list[float] = []
    with portos.PortOS(
        "test-token",
        transport=httpx.MockTransport(lambda request: answers.pop(0)),
        sleep=slept.append,   # recorded, not slept
        clock=lambda: 0.0,
    ) as client:
        client.endpoints.list_endpoints()
    assert slept == [2.0]     # waited exactly what Retry-After asked for
```

## Import time

The contract has thousands of types, so `models.py` creates each class on first access (with
everything it references); `models.pyi` gives type checkers the full definitions. Capability
modules are also imported on first access. `import portos` takes well under a second.

## Regenerate

`src/portos/_generated` is written only by
[portos-sdkgen](https://github.com/portpowered/portos-sdkgen), from the `@portpowered/reference-data` release that
[`contract.json`](contract.json) names, with the generator version it pins. CI regenerates and fails on any
difference, so never edit it by hand. A daily workflow proposes newer contract releases; see
[RELEASING.md](RELEASING.md).

```sh
scripts/generate.sh                               # needs Go and bash
PORTOS_SDKGEN=../portos-sdkgen scripts/generate.sh  # a local portos-sdkgen checkout instead of the pin
```

## Develop

```sh
python -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -q                                              # unit tests, no network
PORTOS_ACCESS_TOKEN=... .venv/bin/pytest -q -m live              # 4 live tests; they create,
                                                                 # control and delete one simulator
```
