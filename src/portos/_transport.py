"""Request building, retry policy, response decoding and pagination helpers (no I/O here)."""

from __future__ import annotations

import dataclasses
import email.utils
import json
import random
import typing as _t
import urllib.parse
from collections.abc import Mapping

import httpx
import pydantic

from portos._base import to_wire
from portos._errors import ApiError, PortOSError
from portos._operation import Operation, RequestOptions

__all__ = ["RetryPolicy", "build_request", "decode_response", "get_wire", "set_wire_path", "next_page_body"]

DEFAULT_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})


@dataclasses.dataclass(frozen=True)
class RetryPolicy:
    """When and how long to wait before retrying.

    Defaults: 3 attempts in all, backoff 0.5 s doubling to at most 8 s with jitter, retry on
    HTTP 429, 502, 503 and 504, honour ``Retry-After``.

    - Only retry-safe requests are retried: operations the contract marks idempotent, and
      requests that carry an ``Idempotency-Key`` (the client adds one to every write).
    - Network errors and timeouts retry the same requests; a connection that never opened
      retries any request, since nothing was sent.
    - The wait honours ``Retry-After`` (seconds or an HTTP date, capped at ``max_retry_after``);
      otherwise it is ``initial_backoff * multiplier ** attempt``, capped at ``max_backoff``,
      and with jitter a random value between half of that and all of it.

    Attributes:
        max_attempts: attempts in all, the first included (1 disables retries).
        initial_backoff / max_backoff / multiplier: the exponential backoff, in seconds.
        jitter: True (random), False (exact backoff) or a callable returning [0, 1) for tests.
        retryable_statuses: HTTP statuses that are retried.
        respect_retry_after: wait as long as ``Retry-After`` says.
        max_retry_after: the longest ``Retry-After`` wait, in seconds.
        max_retries: deprecated alias; sets ``max_attempts = max_retries + 1``.
    """

    max_attempts: int = 3
    initial_backoff: float = 0.5
    max_backoff: float = 8.0
    multiplier: float = 2.0
    jitter: _t.Union[bool, _t.Callable[[], float]] = True
    retryable_statuses: _t.AbstractSet[int] = DEFAULT_RETRYABLE_STATUSES
    respect_retry_after: bool = True
    max_retry_after: float = 60.0
    max_retries: int | None = None

    def __post_init__(self) -> None:
        if self.max_retries is not None:
            object.__setattr__(self, "max_attempts", self.max_retries + 1)
            object.__setattr__(self, "max_retries", None)
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        object.__setattr__(self, "retryable_statuses", frozenset(self.retryable_statuses))

    @property
    def retries(self) -> int:
        """Retries after the first attempt (``max_attempts - 1``)."""
        return self.max_attempts - 1

    @staticmethod
    def retry_safe(op: Operation, request: httpx.Request | None = None) -> bool:
        return op.idempotent or (request is not None and "idempotency-key" in request.headers)

    def retry_status(self, op: Operation, status: int, request: httpx.Request | None = None) -> bool:
        return status in self.retryable_statuses and self.retry_safe(op, request)

    def retry_exception(self, op: Operation, exc: Exception, request: httpx.Request | None = None) -> bool:
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            return True
        return isinstance(exc, httpx.TransportError) and self.retry_safe(op, request)

    def delay(self, attempt: int, response: httpx.Response | None, now: float) -> float:
        """Seconds to wait before retry number ``attempt + 1`` (attempt counts from 0)."""
        if response is not None and self.respect_retry_after:
            after = parse_retry_after(response.headers.get("retry-after"), now)
            if after is not None:
                return min(max(after, 0.0), self.max_retry_after)
        base = min(self.max_backoff, self.initial_backoff * (self.multiplier**attempt))
        if self.jitter is False:
            return base
        rand = random.random if self.jitter is True else self.jitter
        return base * (0.5 + 0.5 * rand())


def parse_retry_after(value: str | None, now: float) -> float | None:
    """Parse a Retry-After header: delta seconds or an HTTP date (relative to ``now``)."""
    if not value:
        return None
    value = value.strip()
    try:
        return float(value)
    except ValueError:
        pass
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return when.timestamp() - now


def _query_value(value: _t.Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    return json.dumps(to_wire(value), separators=(",", ":"))


def build_request(
    http: httpx.Client | httpx.AsyncClient,
    op: Operation,
    *,
    path: Mapping[str, _t.Any] | None = None,
    query: Mapping[str, _t.Any] | None = None,
    headers: Mapping[str, _t.Any] | None = None,
    body: _t.Any = None,
    options: RequestOptions | None = None,
) -> httpx.Request:
    """Build the httpx request for an operation call."""
    url = op.path
    for name in op.path_params:
        value = (path or {}).get(name)
        if value is None:
            raise TypeError(f"{op.operation_id}: missing path parameter {name!r}")
        url = url.replace("{" + name + "}", urllib.parse.quote(_query_value(value), safe=""))

    params: list[tuple[str, str]] = []
    for name, value in (query or {}).items():
        if value is None:
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            items = [_query_value(v) for v in value]
            if name in op.exploded_query_params:
                params.extend((name, v) for v in items)
            else:
                params.append((name, ",".join(items)))
        else:
            params.append((name, _query_value(value)))

    hdrs: dict[str, str] = {"Accept": "application/json"}
    for name, value in (headers or {}).items():
        if value is not None:
            hdrs[name] = _query_value(value)
    if options is not None and options.headers:
        hdrs.update(options.headers)

    content: bytes | None = None
    if body is not None and op.body_content_type is not None:
        wire = to_wire(body)
        if "x-www-form-urlencoded" in op.body_content_type:
            if not isinstance(wire, Mapping):
                raise TypeError(f"{op.operation_id}: a form body must be a mapping or model")
            pairs = [(k, _query_value(v)) for k, v in wire.items() if v is not None]
            content = urllib.parse.urlencode(pairs).encode()
        else:
            content = json.dumps(wire, separators=(",", ":"), ensure_ascii=False).encode()
        hdrs["Content-Type"] = op.body_content_type
    elif op.body_content_type is not None and op.method in ("POST", "PUT", "PATCH"):
        pass

    extensions: dict[str, _t.Any] = {}
    timeout: _t.Any = httpx.USE_CLIENT_DEFAULT
    if options is not None and options.timeout is not None:
        timeout = options.timeout
    request = http.build_request(
        op.method, url, params=_t.cast(_t.Any, params or None), headers=hdrs, content=content, timeout=timeout,
        extensions=extensions or None,
    )
    return request


def decode_response(op: Operation, response: httpx.Response) -> _t.Any:
    """Decode a response: the success type for 2xx, None for 304 Not Modified, else raise ApiError.

    A decoded model keeps the response headers (see :func:`portos.etag_of`).
    """
    if response.status_code == 304:
        return None
    if not 200 <= response.status_code < 300:
        raise ApiError.from_response(response, op.operation_id)
    if op.text_content_type is not None:
        return response.text
    if op.success is None or not response.content.strip():
        return None
    from portos._generated.models import _adapter

    try:
        result = _adapter(op.success).validate_json(response.content)
    except pydantic.ValidationError as exc:
        raise ResponseValidationError(op.operation_id, exc, response) from exc
    if isinstance(result, pydantic.BaseModel) and "_portos_headers" in (result.__private_attributes__ or {}):
        setattr(result, "_portos_headers", response.headers)  # noqa: B010
    return result


class ResponseValidationError(PortOSError):
    """A 2xx response did not match the documented success schema.

    ``raw`` holds the decoded JSON so callers can still use the data.
    """

    def __init__(self, operation_id: str, error: pydantic.ValidationError, response: httpx.Response) -> None:
        self.operation_id = operation_id
        self.error = error
        try:
            self.raw: _t.Any = response.json()
        except ValueError:
            self.raw = response.text
        super().__init__(f"{operation_id}: response does not match the contract: {error}")


def get_wire(obj: _t.Any, path: str) -> _t.Any:
    """Read a dotted wire-name path from a model or mapping; None when absent."""
    for part in path.split("."):
        if obj is None:
            return None
        if isinstance(obj, Mapping):
            obj = obj.get(part)
            continue
        if isinstance(obj, pydantic.BaseModel):
            found = False
            for name, field in type(obj).model_fields.items():
                if (field.alias or name) == part:
                    obj = getattr(obj, name)
                    found = True
                    break
            if not found:
                obj = (obj.model_extra or {}).get(part)
            continue
        return None
    return obj


def set_wire_path(data: dict[str, _t.Any], path: str, value: _t.Any) -> dict[str, _t.Any]:
    """Return a copy of ``data`` with the dotted ``path`` set to ``value``."""
    out = dict(data)
    head, _, rest = path.partition(".")
    if rest:
        inner = out.get(head)
        out[head] = set_wire_path(dict(inner) if isinstance(inner, Mapping) else {}, rest, value)
    else:
        out[head] = value
    return out


def next_page_body(body: _t.Any, path: str, token: str) -> dict[str, _t.Any]:
    """Body for the next page: the original body (as wire JSON) with the token set at ``path``."""
    wire = to_wire(body) if body is not None else {}
    if not isinstance(wire, Mapping):
        raise TypeError("a paginated request body must be an object")
    return set_wire_path(dict(wire), path, token)
