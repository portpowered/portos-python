"""The PortOS (sync) and AsyncPortOS clients: transport, retries, pagination and wrappers."""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import platform
import time
import typing as _t
import uuid
import warnings
from collections.abc import Mapping

import httpx

from portos._auth import BearerAuth, ClientCredentialsAuth, RefreshTokenAuth, TokenProviderAuth
from portos._dpop import DPoP
from portos._hooks import RequestInfo, ResponseInfo, request_info, response_info
from portos._base import etag_of
from portos._capability import CapabilityMessage
from portos._errors import ApiError, PortOSConnectionError, PortOSError
from portos._generated import CONTRACT_VERSION, DEFAULT_BASE_URL
from portos._generated import models as _m
from portos._generated.operations import AsyncGroups, SyncGroups
from portos._operation import Operation, RequestOptions
from portos._throttle import AsyncThrottle, SyncThrottle, Throttle
from portos._transport import RetryPolicy, build_request, decode_response, get_wire, next_page_body
from portos._version import __version__

__all__ = ["PortOS", "AsyncPortOS", "user_agent"]

Target = _t.Union[str, _m.Endpoint, Mapping[str, _t.Any]]
Message = _t.Union[CapabilityMessage, Mapping[str, _t.Any]]


def user_agent(extra: str | None = None) -> str:
    """``portos-python/<sdk version> contract/<contract version>`` plus runtime details."""
    ua = f"portos-python/{__version__} contract/{CONTRACT_VERSION} python/{platform.python_version()}"
    return f"{ua} {extra}" if extra else ua


def _make_auth(
    access_token: str | None,
    token_provider: _t.Any,
    refresh_token: str | None,
    client_id: str | None,
    client_secret: str | None,
    auth: httpx.Auth | None,
    clock: _t.Callable[[], float],
    dpop: DPoP | None = None,
) -> httpx.Auth | None:
    given = [x is not None for x in (access_token, token_provider, refresh_token, auth)]
    if sum(given) > 1:
        raise ValueError("pass only one of access_token, token_provider, refresh_token or auth")
    if auth is not None:
        return auth
    if token_provider is not None:
        return TokenProviderAuth(token_provider)
    if refresh_token is not None:
        if not client_id:
            raise ValueError("refresh_token needs client_id")
        return RefreshTokenAuth(refresh_token, client_id=client_id, client_secret=client_secret, dpop=dpop, clock=clock)
    if access_token is None and client_id and client_secret:
        return ClientCredentialsAuth(client_id, client_secret, dpop=dpop, clock=clock)
    token = access_token or os.environ.get("PORTOS_ACCESS_TOKEN") or os.environ.get("PORTOS_TOKEN")
    return BearerAuth(token) if token else None


def _target(target: Target, target_type: str | None, route_id: str | None) -> dict[str, _t.Any]:
    if isinstance(target, str):
        out: dict[str, _t.Any] = {"type": target_type or "ENDPOINT", "id": target}
    elif isinstance(target, _m.Endpoint):
        out = {"type": target_type or "ENDPOINT", "id": target.id}
    elif isinstance(target, Mapping):
        out = dict(target)
        if target_type:
            out["type"] = target_type
    else:
        raise TypeError("target must be an endpoint id, an Endpoint or a target mapping")
    if route_id:
        out["routeId"] = route_id
    return out


def _message_body(
    target: Target, message: Message, response_type: str | None, target_type: str | None, route_id: str | None
) -> dict[str, _t.Any]:
    wire = message.to_wire() if isinstance(message, CapabilityMessage) else dict(message)
    body: dict[str, _t.Any] = {"target": _target(target, target_type, route_id), "message": wire}
    if response_type:
        body["responseType"] = response_type
    return body


def _query(
    name: str | None, type: str | None, interface: str | None, group_id: str | None, ids: _t.Sequence[str] | None
) -> dict[str, _t.Any]:
    terms: list[dict[str, _t.Any]] = []
    for key, value in (("name", name), ("type", type), ("interfaces", interface), ("groupId", group_id)):
        if value is not None:
            terms.append({"match": {"key": key, "value": value}})
    if ids:
        alts = [{"match": {"key": "id", "value": i}} for i in ids]
        terms.append(alts[0] if len(alts) == 1 else {"or": alts})
    if not terms:
        return {}
    return terms[0] if len(terms) == 1 else {"and": terms}


_NOT_FINAL = frozenset({"QUEUED", "IN_PROGRESS"})


def _is_final(request: _m.MessageRequest) -> bool:
    # Unknown (newer) statuses count as final so a wait never hangs on them.
    return request.status not in _NOT_FINAL


def _wait_seconds(wait: bool | float) -> float:
    return 60.0 if wait is True else float(wait)


def _poll_args(request: _m.MessageRequest, remaining: float, poll_wait: int) -> dict[str, _t.Any]:
    tag = etag_of(request)
    if tag is None:
        return {}
    hold = max(1, min(int(poll_wait), math.ceil(remaining)))
    return {"if_none_match": tag, "prefer": f"wait={hold}", "options": RequestOptions(timeout=hold + 15.0)}


def _query_body(
    name: str | None,
    type: str | None,
    interface: str | None,
    group_id: str | None,
    ids: _t.Sequence[str] | None,
    attributes: bool,
    page_size: int | None,
) -> dict[str, _t.Any]:
    body: dict[str, _t.Any] = {"query": _query(name, type, interface, group_id, ids)}
    if attributes:
        body["expand"] = ["interfaces.attributes"]
    if page_size:
        body["paginationContext"] = {"maxResults": page_size}
    return body


def _endpoint_args(endpoint_id: str, attributes: bool, refresh: bool) -> dict[str, _t.Any]:
    return {
        "id": endpoint_id,
        "expand": ["interfaces.attributes"] if attributes else None,
        "force_device_attribute_query": True if refresh else None,
    }


def _attributes_of(endpoint_id: str, endpoint: _m.Endpoint | None) -> list[_m.AttributeState]:
    if endpoint is None:
        raise ApiError(404, code="NOT_FOUND", family="NOT_FOUND", message=f"endpoint {endpoint_id} not found")
    return list(endpoint.attributes or ())


class _SubscriptionPath(_t.TypedDict):
    namespace: str
    principal_type: str
    principal_id: str
    subscription_id: str


def _found(request: _m.MessageRequest | None) -> _m.MessageRequest:
    if request is None:  # only a conditional GET answers 304
        raise PortOSError("getMessageRequest returned 304 without a condition")
    return request


def _subscription_path(subscription_id: str) -> _SubscriptionPath:
    """Split ``<namespace>/<principalType>/<principalId>/subscriptions/<id>`` into path parameters."""
    parts = subscription_id.split("/")
    if len(parts) != 5 or parts[3] != "subscriptions":
        raise ValueError(f"expected an id like port1/principals/<principal>/subscriptions/<id>, got {subscription_id!r}")
    return _SubscriptionPath(
        namespace=parts[0], principal_type=parts[1], principal_id=parts[2], subscription_id=parts[4]
    )


def _require_etag(resource: object, resource_id: str) -> str:
    tag = etag_of(resource)
    if tag is None:
        raise PortOSError(f"{resource_id}: the server sent no entity tag; pass if_match")
    return tag


class _Config:
    def __init__(
        self,
        *,
        base_url: str | None,
        max_retries: int | None,
        retry: RetryPolicy | None,
        clock: _t.Callable[[], float],
    ) -> None:
        self.base_url = (base_url or os.environ.get("PORTOS_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        if retry is None:
            retry = RetryPolicy() if max_retries is None else RetryPolicy(max_attempts=max_retries + 1)
        elif max_retries is not None:
            raise ValueError("pass max_retries or retry, not both")
        self.retry = retry
        self.clock = clock

    def _policy(self, options: RequestOptions | None) -> RetryPolicy:
        if options is not None and options.max_retries is not None:
            import dataclasses

            return dataclasses.replace(self.retry, max_attempts=options.max_retries + 1)
        return self.retry


def _setup_http(
    http: httpx.Client | httpx.AsyncClient,
    base_url: str,
    user_agent_extra: str | None,
    headers: Mapping[str, str] | None,
    on_request: _t.Callable[[RequestInfo], None] | None,
    on_response: _t.Callable[[ResponseInfo], None] | None,
) -> None:
    http.base_url = httpx.URL(base_url)
    http.headers["User-Agent"] = user_agent(user_agent_extra)
    if headers:
        http.headers.update(headers)
    is_async = isinstance(http, httpx.AsyncClient)
    hooks = http.event_hooks
    if on_request is not None:
        req_cb = on_request

        def req_hook(request: httpx.Request) -> None:
            req_cb(request_info(request))

        async def areq_hook(request: httpx.Request) -> None:
            req_cb(request_info(request))

        hooks["request"].append(areq_hook if is_async else req_hook)
    if on_response is not None:
        resp_cb = on_response

        def resp_hook(response: httpx.Response) -> None:
            resp_cb(response_info(response))

        async def aresp_hook(response: httpx.Response) -> None:
            resp_cb(response_info(response))

        hooks["response"].append(aresp_hook if is_async else resp_hook)
    http.event_hooks = hooks


_WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


def _with_idempotency_key(
    enabled: bool, op: Operation, headers: Mapping[str, _t.Any] | None, options: RequestOptions | None
) -> Mapping[str, _t.Any] | None:
    """Add a fresh ``Idempotency-Key`` to an authenticated write that has none.

    Port OS requires one on its writes; the same key is reused when the request is retried,
    so the server replays the first outcome instead of acting twice.
    """
    if options is not None and options.idempotency_key is not None:
        return {**(headers or {}), "Idempotency-Key": options.idempotency_key}
    if not enabled or not op.auth or op.method not in _WRITE_METHODS:
        return headers
    given = {k.lower() for k, v in (headers or {}).items() if v is not None}
    given |= {k.lower() for k in ((options.headers if options else None) or {})}
    if "idempotency-key" in given:
        return headers
    return {**(headers or {}), "Idempotency-Key": str(uuid.uuid4())}


def _warn_deprecated(op: Operation) -> None:
    if op.deprecated:
        warnings.warn(f"Port OS operation {op.operation_id} is deprecated", DeprecationWarning, stacklevel=4)


class PortOS(SyncGroups, _Config):
    """Synchronous Port OS client.

    Every REST operation is a method on a group attribute named after its tag, e.g.
    ``client.endpoints.list_endpoints(...)`` (method = snake_case operationId); paginated
    operations also have ``iter_<method>`` (and ``iter`` when a group has one paginated GET).
    Common tasks have wrappers: :meth:`control`, :meth:`wait_for_result`, :meth:`find_endpoints`, :meth:`read_attributes`,
    :meth:`iter_subscriptions`, :meth:`upsert_subscription`, :meth:`delete_subscription`.

    Auth (pick one; with none, ``PORTOS_ACCESS_TOKEN`` or ``PORTOS_TOKEN`` is used if set):
        access_token: a static bearer token.
        token_provider: a callable returning a token, called per request.
        refresh_token + client_id (+ client_secret): OAuth refresh-token grant.
        client_id + client_secret (no refresh_token): client credentials grant.
        auth: any ``httpx.Auth`` (``RefreshTokenAuth``, ``ClientCredentialsAuth``, ``BearerAuth`` ...).
        dpop: a :class:`portos.DPoP` for the refresh-token and client-credentials shortcuts.

    Args:
        base_url: API base URL (default ``PORTOS_BASE_URL`` or the contract's first server).
        timeout: seconds, or an ``httpx.Timeout`` (separate connect/read/write/pool timeouts).
        max_retries: retries after the first attempt (shortcut for ``retry=RetryPolicy(max_attempts=n + 1)``).
        retry: a :class:`portos.RetryPolicy` (default 3 attempts, 0.5 s doubling to 8 s, 429/502/503/504).
        throttle: a :class:`portos.Throttle` (max concurrent requests, requests per second); default off.
        headers: default headers sent with every request.
        on_request / on_response: observers called for every HTTP request and response (token
            requests and retries included) with Authorization, DPoP and cookies redacted.
        http_client: an ``httpx.Client`` to use (the caller closes it); token requests use it too.
        transport: an httpx transport (tests use ``httpx.MockTransport``).
        idempotency_keys: add a fresh ``Idempotency-Key`` header to authenticated writes that
            have none (default True; the same key is reused on retries).
        sleep / clock: injectable for tests.
    """

    def __init__(
        self,
        access_token: str | None = None,
        *,
        token_provider: _t.Callable[[], str] | None = None,
        refresh_token: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth: httpx.Auth | None = None,
        dpop: DPoP | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout = 30.0,
        max_retries: int | None = None,
        retry: RetryPolicy | None = None,
        throttle: Throttle | None = None,
        headers: Mapping[str, str] | None = None,
        on_request: _t.Callable[[RequestInfo], None] | None = None,
        on_response: _t.Callable[[ResponseInfo], None] | None = None,
        http_client: httpx.Client | None = None,
        transport: httpx.BaseTransport | None = None,
        user_agent_extra: str | None = None,
        idempotency_keys: bool = True,
        sleep: _t.Callable[[float], None] = time.sleep,
        clock: _t.Callable[[], float] = time.time,
    ) -> None:
        _Config.__init__(self, base_url=base_url, max_retries=max_retries, retry=retry, clock=clock)
        self._auth = _make_auth(access_token, token_provider, refresh_token, client_id, client_secret, auth, clock, dpop)
        self._sleep = sleep
        self._idempotency_keys = idempotency_keys
        self._throttle = SyncThrottle(throttle, clock, sleep) if throttle else None
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(transport=transport, timeout=timeout)
        _setup_http(self._http, self.base_url, user_agent_extra, headers, on_request, on_response)

    def __repr__(self) -> str:
        return f"PortOS(base_url={self.base_url!r})"

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> PortOS:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- core ---------------------------------------------------------------

    def _send(self, op: Operation, request: httpx.Request, options: RequestOptions | None) -> httpx.Response:
        policy = self._policy(options)
        auth = self._auth if op.auth else None
        attempt = 0
        while True:
            try:
                with self._throttle.slot() if self._throttle else contextlib.nullcontext():
                    response = self._http.send(request, auth=auth) if auth else self._http.send(request)
            except httpx.TransportError as exc:
                if attempt >= policy.retries or not policy.retry_exception(op, exc, request):
                    raise PortOSConnectionError(f"{op.operation_id}: {type(exc).__name__}: {exc}") from exc
                self._sleep(policy.delay(attempt, None, self.clock()))
                attempt += 1
                continue
            if attempt < policy.retries and policy.retry_status(op, response.status_code, request):
                response.close()
                self._sleep(policy.delay(attempt, response, self.clock()))
                attempt += 1
                continue
            return response

    def _request(
        self,
        op: Operation,
        *,
        path: Mapping[str, _t.Any] | None = None,
        query: Mapping[str, _t.Any] | None = None,
        headers: Mapping[str, _t.Any] | None = None,
        body: _t.Any = None,
        options: RequestOptions | None = None,
    ) -> _t.Any:
        _warn_deprecated(op)
        headers = _with_idempotency_key(self._idempotency_keys, op, headers, options)
        request = build_request(self._http, op, path=path, query=query, headers=headers, body=body, options=options)
        return decode_response(op, self._send(op, request, options))

    def _paginate(
        self,
        op: Operation,
        *,
        path: Mapping[str, _t.Any] | None = None,
        query: Mapping[str, _t.Any] | None = None,
        headers: Mapping[str, _t.Any] | None = None,
        body: _t.Any = None,
        options: RequestOptions | None = None,
    ) -> _t.Iterator[_t.Any]:
        pg = op.pagination
        if pg is None:
            raise PortOSError(f"{op.operation_id} is not paginated")
        token: str | None = None
        seen: set[str] = set()
        while True:
            q, b = dict(query or {}), body
            if token is not None:
                if pg.request_in == "query":
                    q[pg.request_param] = token
                else:
                    b = next_page_body(body, pg.request_param, token)
            page = self._request(op, path=path, query=q, headers=headers, body=b, options=options)
            yield from get_wire(page, pg.items_field) or ()
            token = get_wire(page, pg.response_field)
            if not token:
                return
            if token in seen:
                raise PortOSError(f"{op.operation_id}: the API repeated a continuation token")
            seen.add(token)

    # -- wrappers ------------------------------------------------------------

    def control(
        self,
        target: Target,
        message: Message,
        *,
        wait: bool | float = False,
        response_type: str | None = None,
        target_type: str | None = None,
        route_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> _m.MessageRequest:
        """Send a capability message to a target (``upsertMessageRequest``, POST /message-requests).

        Args:
            target: an endpoint id, an :class:`Endpoint`, or a ``{"type", "id"}`` / ``{"query"}`` mapping.
            message: a builder result such as ``power.turn_off()``, or a wire mapping.
            wait: True (60 s) or seconds: wait for a final status with :meth:`wait_for_result`.
            response_type: ``"SYNC"``, ``"FIRE_FORGET"`` or ``"AUTO"`` (how long creation waits).
            target_type: ``"ENDPOINT"`` (default for ids), ``"GROUP"``, ``"SYSTEM"`` or ``"PLUGIN"``.
            route_id: pin one provider route of the target.
            idempotency_key: default a fresh UUID; a retry with the same key attaches to the
                same request and never resends the command.

        Returns the durable :class:`MessageRequest` (``status``, ``results``, ``errors``).
        """
        body = _message_body(target, message, response_type, target_type, route_id)
        request = self.messages.upsert_message_request(body=body, idempotency_key=idempotency_key)
        if wait:
            return self.wait_for_result(request, timeout=_wait_seconds(wait))
        return request

    def wait_for_result(
        self, request: _m.MessageRequest | str, *, timeout: float = 60.0, poll_wait: int = 30
    ) -> _m.MessageRequest:
        """Wait until a message request is final (SUCCEEDED, PARTIALLY_SUCCEEDED or FAILED).

        Long-polls ``getMessageRequest`` with ``If-None-Match`` and ``Prefer: wait=<poll_wait>``,
        so the server answers as soon as the request changes. Returns the latest representation;
        when ``timeout`` passes first, its ``status`` is still QUEUED or IN_PROGRESS.
        """
        current = request if isinstance(request, _m.MessageRequest) else _found(self.messages.get_message_request(id=request))
        deadline = self.clock() + timeout
        while not _is_final(current):
            remaining = deadline - self.clock()
            if remaining <= 0:
                return current
            started = self.clock()
            latest = self.messages.get_message_request(id=current.id, **_poll_args(current, remaining, poll_wait))
            if latest is not None:
                current = latest
            if self.clock() - started < 1.0 and not _is_final(current):
                self._sleep(min(1.0, max(remaining, 0.0)))  # server did not hold the poll
        return current

    def iter_endpoints(self, **kwargs: _t.Any) -> _t.Iterator[_m.Endpoint]:
        """Every endpoint the caller can read (``listEndpoints``, all pages)."""
        return self.endpoints.iter_list_endpoints(**kwargs)

    def find_endpoints(
        self,
        *,
        name: str | None = None,
        type: str | None = None,
        interface: str | None = None,
        group_id: str | None = None,
        ids: _t.Sequence[str] | None = None,
        attributes: bool = False,
        page_size: int | None = None,
    ) -> _t.Iterator[_m.Endpoint]:
        """Endpoints matching every given filter (``endpointQuery``, all pages).

        ``interface`` is a capability interface name (e.g. a namespace); ``attributes=True``
        expands reported state into each endpoint's ``attributes``.
        """
        body = _query_body(name, type, interface, group_id, ids, attributes, page_size)
        while True:
            page = self.endpoints.endpoint_query(body=body)
            yield from page.results or ()
            token = get_wire(page, "paginationContext.nextToken")
            if not token:
                return
            body = next_page_body(body, "paginationContext.nextToken", token)

    def get_endpoint(self, endpoint_id: str, *, attributes: bool = True, refresh: bool = False) -> _m.Endpoint | None:
        """One endpoint by id (with its reported attributes by default), or None."""
        page = self.endpoints.list_endpoints(**_endpoint_args(endpoint_id, attributes, refresh))
        return next(iter(page.results or ()), None)

    def read_attributes(self, endpoint_id: str, *, refresh: bool = False) -> list[_m.AttributeState]:
        """The endpoint's reported attribute states. Decode values with :func:`portos.decode_attribute`."""
        return _attributes_of(endpoint_id, self.get_endpoint(endpoint_id, attributes=True, refresh=refresh))

    def iter_subscriptions(self, **kwargs: _t.Any) -> _t.Iterator[_m.Subscription]:
        """Every subscription the caller can read (``listSubscriptions``, all pages)."""
        return self.subscriptions.iter_list_subscriptions(**kwargs)

    def upsert_subscription(
        self, subscription: _m.Subscription | Mapping[str, _t.Any], *, if_match: str | None = None
    ) -> _m.Subscription:
        """Create a subscription (no ``id``) or replace one (``if_match`` = :func:`portos.etag_of` of it)."""
        return self.subscriptions.upsert_subscription(body={"subscription": subscription}, if_match=if_match)

    def delete_subscription(self, subscription_id: str, *, if_match: str | None = None) -> None:
        """Delete a subscription by its full id (``port1/principals/<p>/subscriptions/<id>``).

        Without ``if_match`` the subscription is read first for its current entity tag.
        """
        p = _subscription_path(subscription_id)
        if if_match is None:
            if_match = _require_etag(self.subscriptions.get_subscription(**p), subscription_id)
        self.subscriptions.delete_subscription(**p, if_match=if_match)


class AsyncPortOS(AsyncGroups, _Config):
    """Asynchronous Port OS client; the same surface as :class:`PortOS` with ``await``.

    Paginated ``iter_*`` methods return async iterators: ``async for ep in client.iter_endpoints()``.
    """

    def __init__(
        self,
        access_token: str | None = None,
        *,
        token_provider: _t.Callable[[], _t.Union[str, _t.Awaitable[str]]] | None = None,
        refresh_token: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        auth: httpx.Auth | None = None,
        dpop: DPoP | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout = 30.0,
        max_retries: int | None = None,
        retry: RetryPolicy | None = None,
        throttle: Throttle | None = None,
        headers: Mapping[str, str] | None = None,
        on_request: _t.Callable[[RequestInfo], None] | None = None,
        on_response: _t.Callable[[ResponseInfo], None] | None = None,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        user_agent_extra: str | None = None,
        idempotency_keys: bool = True,
        sleep: _t.Callable[[float], _t.Awaitable[None]] = asyncio.sleep,
        clock: _t.Callable[[], float] = time.time,
    ) -> None:
        _Config.__init__(self, base_url=base_url, max_retries=max_retries, retry=retry, clock=clock)
        self._auth = _make_auth(access_token, token_provider, refresh_token, client_id, client_secret, auth, clock, dpop)
        self._sleep = sleep
        self._idempotency_keys = idempotency_keys
        self._throttle = AsyncThrottle(throttle, clock, sleep) if throttle else None
        self._owns_http = http_client is None
        self._http = http_client or httpx.AsyncClient(transport=transport, timeout=timeout)
        _setup_http(self._http, self.base_url, user_agent_extra, headers, on_request, on_response)

    def __repr__(self) -> str:
        return f"AsyncPortOS(base_url={self.base_url!r})"

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> AsyncPortOS:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # -- core ---------------------------------------------------------------

    async def _send(self, op: Operation, request: httpx.Request, options: RequestOptions | None) -> httpx.Response:
        policy = self._policy(options)
        auth = self._auth if op.auth else None
        attempt = 0
        while True:
            try:
                async with self._throttle.slot() if self._throttle else contextlib.nullcontext():
                    response = await (self._http.send(request, auth=auth) if auth else self._http.send(request))
            except httpx.TransportError as exc:
                if attempt >= policy.retries or not policy.retry_exception(op, exc, request):
                    raise PortOSConnectionError(f"{op.operation_id}: {type(exc).__name__}: {exc}") from exc
                await self._sleep(policy.delay(attempt, None, self.clock()))
                attempt += 1
                continue
            if attempt < policy.retries and policy.retry_status(op, response.status_code, request):
                await response.aclose()
                await self._sleep(policy.delay(attempt, response, self.clock()))
                attempt += 1
                continue
            return response

    async def _request(
        self,
        op: Operation,
        *,
        path: Mapping[str, _t.Any] | None = None,
        query: Mapping[str, _t.Any] | None = None,
        headers: Mapping[str, _t.Any] | None = None,
        body: _t.Any = None,
        options: RequestOptions | None = None,
    ) -> _t.Any:
        _warn_deprecated(op)
        headers = _with_idempotency_key(self._idempotency_keys, op, headers, options)
        request = build_request(self._http, op, path=path, query=query, headers=headers, body=body, options=options)
        return decode_response(op, await self._send(op, request, options))

    async def _paginate(
        self,
        op: Operation,
        *,
        path: Mapping[str, _t.Any] | None = None,
        query: Mapping[str, _t.Any] | None = None,
        headers: Mapping[str, _t.Any] | None = None,
        body: _t.Any = None,
        options: RequestOptions | None = None,
    ) -> _t.AsyncIterator[_t.Any]:
        pg = op.pagination
        if pg is None:
            raise PortOSError(f"{op.operation_id} is not paginated")
        token: str | None = None
        seen: set[str] = set()
        while True:
            q, b = dict(query or {}), body
            if token is not None:
                if pg.request_in == "query":
                    q[pg.request_param] = token
                else:
                    b = next_page_body(body, pg.request_param, token)
            page = await self._request(op, path=path, query=q, headers=headers, body=b, options=options)
            for item in get_wire(page, pg.items_field) or ():
                yield item
            token = get_wire(page, pg.response_field)
            if not token:
                return
            if token in seen:
                raise PortOSError(f"{op.operation_id}: the API repeated a continuation token")
            seen.add(token)

    # -- wrappers ------------------------------------------------------------

    async def control(
        self,
        target: Target,
        message: Message,
        *,
        wait: bool | float = False,
        response_type: str | None = None,
        target_type: str | None = None,
        route_id: str | None = None,
        idempotency_key: str | None = None,
    ) -> _m.MessageRequest:
        """Send a capability message to a target (``upsertMessageRequest``, POST /message-requests).

        Args:
            target: an endpoint id, an :class:`Endpoint`, or a ``{"type", "id"}`` / ``{"query"}`` mapping.
            message: a builder result such as ``power.turn_off()``, or a wire mapping.
            wait: True (60 s) or seconds: wait for a final status with :meth:`wait_for_result`.
            response_type: ``"SYNC"``, ``"FIRE_FORGET"`` or ``"AUTO"`` (how long creation waits).
            target_type: ``"ENDPOINT"`` (default for ids), ``"GROUP"``, ``"SYSTEM"`` or ``"PLUGIN"``.
            route_id: pin one provider route of the target.
            idempotency_key: default a fresh UUID; a retry with the same key attaches to the
                same request and never resends the command.

        Returns the durable :class:`MessageRequest` (``status``, ``results``, ``errors``).
        """
        body = _message_body(target, message, response_type, target_type, route_id)
        request = await self.messages.upsert_message_request(body=body, idempotency_key=idempotency_key)
        if wait:
            return await self.wait_for_result(request, timeout=_wait_seconds(wait))
        return request

    async def wait_for_result(
        self, request: _m.MessageRequest | str, *, timeout: float = 60.0, poll_wait: int = 30
    ) -> _m.MessageRequest:
        """Wait until a message request is final (SUCCEEDED, PARTIALLY_SUCCEEDED or FAILED).

        Long-polls ``getMessageRequest`` with ``If-None-Match`` and ``Prefer: wait=<poll_wait>``,
        so the server answers as soon as the request changes. Returns the latest representation;
        when ``timeout`` passes first, its ``status`` is still QUEUED or IN_PROGRESS.
        """
        current = (
            request if isinstance(request, _m.MessageRequest) else _found(await self.messages.get_message_request(id=request))
        )
        deadline = self.clock() + timeout
        while not _is_final(current):
            remaining = deadline - self.clock()
            if remaining <= 0:
                return current
            started = self.clock()
            latest = await self.messages.get_message_request(id=current.id, **_poll_args(current, remaining, poll_wait))
            if latest is not None:
                current = latest
            if self.clock() - started < 1.0 and not _is_final(current):
                await self._sleep(min(1.0, max(remaining, 0.0)))  # server did not hold the poll
        return current

    def iter_endpoints(self, **kwargs: _t.Any) -> _t.AsyncIterator[_m.Endpoint]:
        """Every endpoint the caller can read (``listEndpoints``, all pages)."""
        return self.endpoints.iter_list_endpoints(**kwargs)

    async def find_endpoints(
        self,
        *,
        name: str | None = None,
        type: str | None = None,
        interface: str | None = None,
        group_id: str | None = None,
        ids: _t.Sequence[str] | None = None,
        attributes: bool = False,
        page_size: int | None = None,
    ) -> _t.AsyncIterator[_m.Endpoint]:
        """Endpoints matching every given filter (``endpointQuery``, all pages).

        ``interface`` is a capability interface name (e.g. a namespace); ``attributes=True``
        expands reported state into each endpoint's ``attributes``.
        """
        body = _query_body(name, type, interface, group_id, ids, attributes, page_size)
        while True:
            page = await self.endpoints.endpoint_query(body=body)
            for item in page.results or ():
                yield item
            token = get_wire(page, "paginationContext.nextToken")
            if not token:
                return
            body = next_page_body(body, "paginationContext.nextToken", token)

    async def get_endpoint(self, endpoint_id: str, *, attributes: bool = True, refresh: bool = False) -> _m.Endpoint | None:
        """One endpoint by id (with its reported attributes by default), or None."""
        page = await self.endpoints.list_endpoints(**_endpoint_args(endpoint_id, attributes, refresh))
        return next(iter(page.results or ()), None)

    async def read_attributes(self, endpoint_id: str, *, refresh: bool = False) -> list[_m.AttributeState]:
        """The endpoint's reported attribute states. Decode values with :func:`portos.decode_attribute`."""
        return _attributes_of(endpoint_id, await self.get_endpoint(endpoint_id, attributes=True, refresh=refresh))

    def iter_subscriptions(self, **kwargs: _t.Any) -> _t.AsyncIterator[_m.Subscription]:
        """Every subscription the caller can read (``listSubscriptions``, all pages)."""
        return self.subscriptions.iter_list_subscriptions(**kwargs)

    async def upsert_subscription(
        self, subscription: _m.Subscription | Mapping[str, _t.Any], *, if_match: str | None = None
    ) -> _m.Subscription:
        """Create a subscription (no ``id``) or replace one (``if_match`` = :func:`portos.etag_of` of it)."""
        return await self.subscriptions.upsert_subscription(body={"subscription": subscription}, if_match=if_match)

    async def delete_subscription(self, subscription_id: str, *, if_match: str | None = None) -> None:
        """Delete a subscription by its full id (``port1/principals/<p>/subscriptions/<id>``).

        Without ``if_match`` the subscription is read first for its current entity tag.
        """
        p = _subscription_path(subscription_id)
        if if_match is None:
            if_match = _require_etag(await self.subscriptions.get_subscription(**p), subscription_id)
        await self.subscriptions.delete_subscription(**p, if_match=if_match)
