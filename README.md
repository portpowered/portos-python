# portos

Python client for the Port OS API: generated pydantic models for every schema, one method per
REST operation, capability message builders, and sync and async clients with retries,
pagination and token refresh. Python 3.10+; depends on `httpx` and `pydantic` v2.

## Install

```sh
pip install portos
```

## Auth

Pick one; with none, `PORTOS_ACCESS_TOKEN` from the environment is used.

```python
from portos import PortOS

PortOS(access_token="...")                         # a static bearer token
PortOS(token_provider=get_token)                   # called per request (sync or async callable)
PortOS(refresh_token="...", client_id="...")       # OAuth refresh-token grant; refreshes before
                                                   # expiry and on 401, keeps rotated tokens
PortOS(auth=my_httpx_auth)                         # any httpx.Auth
```

`RefreshTokenAuth(..., on_tokens=save)` calls `save(TokenSet)` after each refresh so you can
store the rotated refresh token. Tokens never appear in reprs or error messages.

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
  of wire names); `options=RequestOptions(timeout=..., headers=..., max_retries=...)`.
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

## Errors and retries

Non-2xx responses raise `ApiError` with `status`, `code`, `family`, `message`, `details` and
`request_id`; compare with `ErrorCodes` / `ErrorFamilies`. Network failures raise
`PortOSConnectionError`. Idempotent operations retry on network errors and 408/429/5xx; others
retry only on connect failures and 429/503. Waits honour `Retry-After` (capped at 60 s), else
exponential backoff with jitter (`RetryPolicy`). Authenticated writes without an
`idempotency_key=` get a fresh UUID `Idempotency-Key`, reused across retries, so a retry never
acts twice (`PortOS(idempotency_keys=False)` turns it off).
Requests send `User-Agent: portos-python/<sdk version> contract/<contract version>`.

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
