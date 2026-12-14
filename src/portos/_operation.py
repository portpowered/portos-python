"""Operation specs and group base classes used by the generated operation layer."""

from __future__ import annotations

import dataclasses
import typing as _t

__all__ = ["Operation", "Pagination", "RequestOptions", "SyncGroup", "AsyncGroup"]


@dataclasses.dataclass(frozen=True)
class Pagination:
    """How an operation pages: where the continuation token goes and comes back.

    Paths are dotted wire names (``"paginationContext.nextToken"``).
    """

    request_param: str
    request_in: str  # "query" or "body"
    response_field: str
    items_field: str
    page_size_param: str | None = None


@dataclasses.dataclass(frozen=True)
class Operation:
    """One REST operation, as generated from the IR."""

    operation_id: str
    group: str
    method: str
    path: str
    path_params: tuple[str, ...] = ()
    exploded_query_params: tuple[str, ...] = ()
    header_params: tuple[str, ...] = ()
    body_content_type: str | None = None
    success: str | None = None  # type expression over portos._generated.models
    text_content_type: str | None = None  # success body returned as text
    idempotent: bool = False
    auth: bool = True
    deprecated: bool = False
    pagination: Pagination | None = None


@dataclasses.dataclass(frozen=True)
class RequestOptions:
    """Per-request overrides.

    Attributes:
        timeout: Seconds for this request (overrides the client timeout).
        headers: Extra headers for this request.
        max_retries: Retries after the first attempt for this request (overrides the client policy).
        idempotency_key: ``Idempotency-Key`` for this write (default: a fresh UUID per call).
    """

    timeout: float | None = None
    headers: _t.Mapping[str, str] | None = None
    max_retries: int | None = None
    idempotency_key: str | None = None


class _Requester(_t.Protocol):
    def _request(self, op: Operation, **kwargs: _t.Any) -> _t.Any: ...

    def _paginate(self, op: Operation, **kwargs: _t.Any) -> _t.Any: ...


class SyncGroup:
    """Base of generated sync group classes (``client.endpoints``)."""

    __slots__ = ("_client",)

    def __init__(self, client: _Requester) -> None:
        self._client = client

    def _call(self, op: Operation, **kwargs: _t.Any) -> _t.Any:
        return self._client._request(op, **kwargs)

    def _paginate(self, op: Operation, **kwargs: _t.Any) -> _t.Any:
        return self._client._paginate(op, **kwargs)

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


class AsyncGroup:
    """Base of generated async group classes."""

    __slots__ = ("_client",)

    def __init__(self, client: _Requester) -> None:
        self._client = client

    async def _call(self, op: Operation, **kwargs: _t.Any) -> _t.Any:
        return await self._client._request(op, **kwargs)

    def _paginate(self, op: Operation, **kwargs: _t.Any) -> _t.Any:
        return self._client._paginate(op, **kwargs)

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"
