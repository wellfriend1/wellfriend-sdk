"""HTTP core shared by :class:`~wellfriend.Wellfriend` and :class:`~wellfriend.AsyncWellfriend`.

Configuration, authentication, automatic idempotency keys, retries with
exponential backoff and full jitter (honouring ``Retry-After``), and the
mapping of responses to the error tree.
"""

from __future__ import annotations

import json as jsonlib
import logging
import os
import platform
import random
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal, TypedDict, TypeVar

import anyio
import httpx

from ._exceptions import (
    APIError,
    AuthenticationError,
    ConnectionError,
    TimeoutError,
    WellfriendError,
    error_from_response,
    parse_retry_after,
)
from ._version import __version__

__all__ = ["RequestOptions", "DEFAULT_BASE_URL", "DEFAULT_TIMEOUT", "DEFAULT_MAX_RETRIES"]

log = logging.getLogger("wellfriend")

DEFAULT_BASE_URL = "https://wellfriend.dev/api/v2"
DEFAULT_TIMEOUT = 60.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_WAIT_TIMEOUT = 15 * 60.0
KEYS_URL = "https://wellfriend.dev/dashboard/developer-api/keys"

# 520-524: the edge in front of the API answered for an origin that timed out or reset.
RETRY_STATUSES = frozenset({408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
SAFE_METHODS = frozenset({"GET", "HEAD", "DELETE", "OPTIONS"})
BACKOFF_BASE = 0.5
BACKOFF_CAP = 8.0
RETRY_AFTER_CAP = 60.0

_T = TypeVar("_T")


class RequestOptions(TypedDict, total=False):
    """Per-call options, accepted as ``options=`` by every method.

    ``idempotency_key``: the key for a write the API de-duplicates (one is
    generated and reused across retries when you leave it out).
    ``timeout``: seconds for connect, response headers and each idle read.
    ``max_retries``: retries for this call. ``headers``: extra request headers.
    """

    idempotency_key: str
    timeout: float | httpx.Timeout | None
    max_retries: int
    headers: Mapping[str, str]


Idempotency = Literal["none", "header", "body"]


class _NoBody:
    pass


NO_BODY: Any = _NoBody()


@dataclass
class Request:
    """One API call before it is sent (rebuilt for every attempt)."""

    method: str
    path: str
    query: Mapping[str, Any] | None = None
    json: Any = NO_BODY
    content: bytes | Callable[[], Any] | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    idempotency: Idempotency = "none"
    retry_safe: bool = False


def _loopback(host: str) -> bool:
    return host in ("localhost", "::1", "[::1]") or host.endswith(".localhost") or host.startswith("127.")


def user_agent() -> str:
    return f"wellfriend-sdk-python/{__version__} python/{platform.python_version()} httpx/{httpx.__version__}"


def _query(values: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (values or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            out[key] = "true" if value else "false"
        else:
            out[key] = value
    return out


def _timeout(value: float | httpx.Timeout | None) -> httpx.Timeout:
    if isinstance(value, httpx.Timeout):
        return value
    return httpx.Timeout(value)


def backoff_delay(attempt: int, retry_after: float | None = None) -> float:
    """Full-jitter exponential backoff (0.5 s base, 8 s cap); ``Retry-After`` wins."""
    if retry_after is not None:
        return min(retry_after, RETRY_AFTER_CAP)
    return random.uniform(0, min(BACKOFF_CAP, BACKOFF_BASE * (2**attempt)))


def decode_json(response: httpx.Response, body: bytes) -> Any:
    if not body.strip():
        return None
    try:
        return jsonlib.loads(body)
    except ValueError as error:
        raise WellfriendError(
            f"The API answered {response.status_code} with a body that is not JSON: {body[:120]!r}"
        ) from error


class BaseClient:
    """Configuration shared by the sync and async clients."""

    api_key: str | None
    base_url: str
    timeout: float | httpx.Timeout | None
    max_retries: int
    wait_timeout: float
    default_headers: dict[str, str]
    webhook_secret: str | None

    def __init__(
        self,
        *,
        api_key: str | None,
        base_url: str | None,
        timeout: float | httpx.Timeout | None,
        max_retries: int,
        wait_timeout: float,
        default_headers: Mapping[str, str] | None,
        webhook_secret: str | None,
    ) -> None:
        self.api_key = api_key if api_key is not None else os.environ.get("WELLFRIEND_API_KEY") or None
        resolved = base_url or os.environ.get("WELLFRIEND_BASE_URL") or DEFAULT_BASE_URL
        self.base_url = resolved.rstrip("/")
        if not self.base_url.startswith(("https://", "http://")):
            raise ValueError(f"base_url must be an https:// URL, got {resolved!r}")
        if self.base_url.startswith("http://") and not _loopback(httpx.URL(self.base_url).host):
            raise ValueError("base_url must use https:// (plain http:// only for a loopback host)")
        self.timeout = timeout
        if max_retries < 0:
            raise ValueError("max_retries must be 0 or more")
        self.max_retries = max_retries
        self.wait_timeout = wait_timeout
        self.default_headers = dict(default_headers or {})
        self.webhook_secret = webhook_secret if webhook_secret is not None else os.environ.get("WELLFRIEND_WEBHOOK_SECRET")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(base_url={self.base_url!r})"

    # -- request building -------------------------------------------------

    def _require_key(self) -> str:
        if not self.api_key:
            raise AuthenticationError(
                "No API key: pass api_key= to the client or set WELLFRIEND_API_KEY. "
                f"Create a key at {KEYS_URL}",
                status=401,
                code="API_KEY_MISSING",
            )
        return self.api_key

    def _idempotency_key(self, request: Request, options: RequestOptions) -> str | None:
        if request.idempotency == "none":
            return None
        return options.get("idempotency_key") or f"sdk-{uuid.uuid4()}"

    def _headers(self, request: Request, options: RequestOptions, key: str | None) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._require_key()}",
            "User-Agent": user_agent(),
            "Accept": "application/json",
        }
        headers.update(self.default_headers)
        headers.update(request.headers)
        if key is not None:
            headers["Idempotency-Key"] = key
        headers.update(options.get("headers") or {})
        return headers

    def _json_body(self, request: Request, key: str | None) -> Any:
        body = request.json
        if request.idempotency == "body" and key is not None and isinstance(body, dict):
            body = {**body}
            body.setdefault("idempotencyKey", key)
        return body

    def _url(self, path: str) -> str:
        if path.startswith(("https://", "http://")):
            return path
        return self.base_url + path

    def _retry_allowed(self, request: Request, key: str | None) -> bool:
        return request.method in SAFE_METHODS or key is not None or request.retry_safe

    def _max_retries(self, options: RequestOptions) -> int:
        value = options.get("max_retries")
        return self.max_retries if value is None else max(0, int(value))

    def _request_timeout(self, options: RequestOptions) -> httpx.Timeout:
        if "timeout" in options:
            return _timeout(options["timeout"])
        return _timeout(self.timeout)


def _worth_retrying(failure: APIError) -> bool:
    """A 429 the API marks as not retryable (an exhausted balance, not a
    per-minute limit) fails at once instead of waiting out every retry."""
    return not (failure.status == 429 and failure.retryable is False)


def _log_retry(request: Request, attempt: int, delay: float, reason: str) -> None:
    log.info("retrying %s %s in %.2fs (attempt %d): %s", request.method, request.path, delay, attempt + 1, reason)


class SyncAPIClient(BaseClient):
    _http: httpx.Client
    _owns_http: bool

    def __init__(self, *, http_client: httpx.Client | None, **config: Any) -> None:
        super().__init__(**config)
        if http_client is None:
            self._http = httpx.Client(timeout=_timeout(self.timeout), follow_redirects=False)
            self._owns_http = True
        else:
            self._http = http_client
            self._owns_http = False

    def close(self) -> None:
        """Closes the connection pool (only when the client created it)."""
        if self._owns_http:
            self._http.close()

    def __enter__(self: _T) -> _T:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _build(self, request: Request, options: RequestOptions, key: str | None) -> httpx.Request:
        headers = self._headers(request, options, key)
        kwargs: dict[str, Any] = {}
        if request.json is not NO_BODY:
            kwargs["json"] = self._json_body(request, key)
        elif request.content is not None:
            kwargs["content"] = request.content() if callable(request.content) else request.content
        return self._http.build_request(
            request.method,
            self._url(request.path),
            params=_query(request.query),
            headers=headers,
            timeout=self._request_timeout(options),
            **kwargs,
        )

    def send(self, request: Request, options: RequestOptions | None = None, *, stream: bool = False) -> httpx.Response:
        """Sends with retries; returns a successful response or raises."""
        opts: RequestOptions = options or {}
        key = self._idempotency_key(request, opts)
        retries = self._max_retries(opts)
        retry = self._retry_allowed(request, key)
        attempt = 0
        while True:
            built = self._build(request, opts, key)
            try:
                response = self._http.send(built, stream=True)
            except httpx.TimeoutException as error:
                if retry and attempt < retries:
                    delay = backoff_delay(attempt)
                    _log_retry(request, attempt, delay, "timeout")
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise TimeoutError(f"{request.method} {request.path} timed out: {error}") from error
            except httpx.TransportError as error:
                if retry and attempt < retries:
                    delay = backoff_delay(attempt)
                    _log_retry(request, attempt, delay, type(error).__name__)
                    time.sleep(delay)
                    attempt += 1
                    continue
                raise ConnectionError(f"{request.method} {request.path} failed: {error}") from error
            if response.status_code < 300:  # redirects are never followed
                if not stream:
                    try:
                        response.read()
                    except httpx.TimeoutException as error:
                        response.close()
                        raise TimeoutError(f"{request.method} {request.path} timed out reading the response") from error
                    except httpx.TransportError as error:
                        response.close()
                        if retry and attempt < retries:
                            delay = backoff_delay(attempt)
                            _log_retry(request, attempt, delay, type(error).__name__)
                            time.sleep(delay)
                            attempt += 1
                            continue
                        raise ConnectionError(f"{request.method} {request.path} failed: {error}") from error
                return response
            try:
                body = response.read()
            except httpx.HTTPError:
                body = b""
            finally:
                response.close()
            failure = error_from_response(response, body)
            if response.status_code in RETRY_STATUSES and retry and attempt < retries and _worth_retrying(failure):
                delay = backoff_delay(attempt, parse_retry_after(response.headers.get("retry-after")))
                _log_retry(request, attempt, delay, f"HTTP {response.status_code}")
                time.sleep(delay)
                attempt += 1
                continue
            raise failure

    def request_json(self, request: Request, options: RequestOptions | None = None) -> Any:
        response = self.send(request, options)
        return decode_json(response, response.content)

    @contextmanager
    def stream(self, request: Request, options: RequestOptions | None = None) -> Iterator[httpx.Response]:
        response = self.send(request, options, stream=True)
        try:
            yield response
        finally:
            response.close()


class AsyncAPIClient(BaseClient):
    _http: httpx.AsyncClient
    _owns_http: bool

    def __init__(self, *, http_client: httpx.AsyncClient | None, **config: Any) -> None:
        super().__init__(**config)
        if http_client is None:
            self._http = httpx.AsyncClient(timeout=_timeout(self.timeout), follow_redirects=False)
            self._owns_http = True
        else:
            self._http = http_client
            self._owns_http = False

    async def close(self) -> None:
        """Closes the connection pool (only when the client created it)."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self: _T) -> _T:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.close()

    def _build(self, request: Request, options: RequestOptions, key: str | None) -> httpx.Request:
        headers = self._headers(request, options, key)
        kwargs: dict[str, Any] = {}
        if request.json is not NO_BODY:
            kwargs["json"] = self._json_body(request, key)
        elif request.content is not None:
            kwargs["content"] = request.content() if callable(request.content) else request.content
        return self._http.build_request(
            request.method,
            self._url(request.path),
            params=_query(request.query),
            headers=headers,
            timeout=self._request_timeout(options),
            **kwargs,
        )

    async def send(
        self, request: Request, options: RequestOptions | None = None, *, stream: bool = False
    ) -> httpx.Response:
        """Sends with retries; returns a successful response or raises."""
        opts: RequestOptions = options or {}
        key = self._idempotency_key(request, opts)
        retries = self._max_retries(opts)
        retry = self._retry_allowed(request, key)
        attempt = 0
        while True:
            built = self._build(request, opts, key)
            try:
                response = await self._http.send(built, stream=True)
            except httpx.TimeoutException as error:
                if retry and attempt < retries:
                    delay = backoff_delay(attempt)
                    _log_retry(request, attempt, delay, "timeout")
                    await anyio.sleep(delay)
                    attempt += 1
                    continue
                raise TimeoutError(f"{request.method} {request.path} timed out: {error}") from error
            except httpx.TransportError as error:
                if retry and attempt < retries:
                    delay = backoff_delay(attempt)
                    _log_retry(request, attempt, delay, type(error).__name__)
                    await anyio.sleep(delay)
                    attempt += 1
                    continue
                raise ConnectionError(f"{request.method} {request.path} failed: {error}") from error
            if response.status_code < 300:  # redirects are never followed
                if not stream:
                    try:
                        await response.aread()
                    except httpx.TimeoutException as error:
                        await response.aclose()
                        raise TimeoutError(f"{request.method} {request.path} timed out reading the response") from error
                    except httpx.TransportError as error:
                        await response.aclose()
                        if retry and attempt < retries:
                            delay = backoff_delay(attempt)
                            _log_retry(request, attempt, delay, type(error).__name__)
                            await anyio.sleep(delay)
                            attempt += 1
                            continue
                        raise ConnectionError(f"{request.method} {request.path} failed: {error}") from error
                return response
            try:
                body = await response.aread()
            except httpx.HTTPError:
                body = b""
            finally:
                await response.aclose()
            failure = error_from_response(response, body)
            if response.status_code in RETRY_STATUSES and retry and attempt < retries and _worth_retrying(failure):
                delay = backoff_delay(attempt, parse_retry_after(response.headers.get("retry-after")))
                _log_retry(request, attempt, delay, f"HTTP {response.status_code}")
                await anyio.sleep(delay)
                attempt += 1
                continue
            raise failure

    async def request_json(self, request: Request, options: RequestOptions | None = None) -> Any:
        response = await self.send(request, options)
        return decode_json(response, response.content)

    @asynccontextmanager
    async def stream(self, request: Request, options: RequestOptions | None = None) -> AsyncIterator[httpx.Response]:
        response = await self.send(request, options, stream=True)
        try:
            yield response
        finally:
            await response.aclose()


def is_api_error(error: BaseException, *statuses: int) -> bool:
    return isinstance(error, APIError) and (not statuses or error.status in statuses)
