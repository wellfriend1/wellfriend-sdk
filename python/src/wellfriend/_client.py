"""The clients: :class:`Wellfriend` and :class:`AsyncWellfriend`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import cached_property
from typing import Any

import httpx

from ._base_client import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_TIMEOUT,
    DEFAULT_WAIT_TIMEOUT,
    Request,
    RequestOptions,
)
from ._generated.models import Quote
from ._generated.resources import AsyncGeneratedNamespaces, GeneratedNamespaces
from ._pipelines import AsyncPipeline, Pipeline, StepInput, normalize_steps
from ._tools import AsyncTools, Tools, normalize_tool_id, prepare_params, _spec

__all__ = ["Wellfriend", "AsyncWellfriend"]

_NOT_GIVEN: Any = object()


def _quote_body(
    tool_or_steps: str | Sequence[StepInput], params: Mapping[str, Any] | None, pages: int | None, size_bytes: int | None
) -> dict[str, Any]:
    body: dict[str, Any]
    if isinstance(tool_or_steps, str):
        tool_id = normalize_tool_id(tool_or_steps)
        parameters, _ = prepare_params(_spec(tool_id), params)
        body = {"toolId": tool_id}
        if parameters:
            body["parameters"] = parameters
    else:
        if params:
            raise ValueError("params go inside each step when quoting a pipeline")
        body = {"steps": normalize_steps(tool_or_steps)}
    file: dict[str, int] = {}
    if pages is not None:
        file["pages"] = pages
    if size_bytes is not None:
        file["sizeBytes"] = size_bytes
    if file:
        body["file"] = file
    return body


def _quote(raw: Any) -> Quote:
    return Quote.from_json(raw["quote"] if isinstance(raw, dict) and isinstance(raw.get("quote"), dict) else raw)


class Wellfriend(GeneratedNamespaces):
    """The Wellfriend API client.

    >>> wf = Wellfriend()  # reads WELLFRIEND_API_KEY
    >>> wf.tools.compress_pdf("in.pdf").save("out.pdf")

    Args:
        api_key: The API key (default: env ``WELLFRIEND_API_KEY``).
        base_url: The API root (default: env ``WELLFRIEND_BASE_URL``, else
            ``https://wellfriend.dev/api/v2``).
        timeout: Seconds for connecting, for the response headers and for each
            idle read. It never limits a whole upload or download.
        max_retries: Retries for network errors and 408/429/5xx/52x answers, on
            reads and on writes that carry an idempotency key.
        wait_timeout: How long ``wait()`` and the tool methods wait for an
            operation to finish (default 15 minutes).
        http_client: Your own ``httpx.Client`` (proxies, certificates, ...).
        default_headers: Headers sent with every request.
        webhook_secret: The default secret of ``wf.webhooks.verify`` (default:
            env ``WELLFRIEND_WEBHOOK_SECRET``).
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout | None = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
        http_client: httpx.Client | None = None,
        default_headers: Mapping[str, str] | None = None,
        webhook_secret: str | None = None,
    ) -> None:
        super().__init__(
            http_client=http_client,
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            wait_timeout=wait_timeout,
            default_headers=default_headers,
            webhook_secret=webhook_secret,
        )

    @cached_property
    def tools(self) -> Tools:
        """Every catalog tool: ``wf.tools.<tool>(input, **params)`` and ``wf.tools.run(tool_id, ...)``."""
        return Tools(self)

    def pipeline(self, steps: Sequence[StepInput]) -> Pipeline:
        """Several tools on one file: ``wf.pipeline(["compress-pdf", "ocr-pdf"]).run("in.pdf")``.

        At most 10 steps. The input is uploaded once and each step reads the
        previous step's output on the server; only the last step is awaited.
        """
        return Pipeline(self, steps)

    def quote(
        self,
        tool_or_steps: str | Sequence[StepInput],
        params: Mapping[str, Any] | None = None,
        *,
        pages: int | None = None,
        size_bytes: int | None = None,
        options: RequestOptions | None = None,
    ) -> Quote:
        """What a tool run (or a pipeline of steps) costs, before you send it.

        Free: nothing is reserved or recorded. ``POST /quote``.
        """
        request = Request("POST", "/quote", json=_quote_body(tool_or_steps, params, pages, size_bytes), retry_safe=True)
        return _quote(self.request_json(request, options))

    def with_options(
        self,
        *,
        timeout: float | httpx.Timeout | None = _NOT_GIVEN,
        max_retries: int | None = None,
        wait_timeout: float | None = None,
        default_headers: Mapping[str, str] | None = None,
    ) -> Wellfriend:
        """A copy with other settings that shares this client's connection pool."""
        return Wellfriend(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout if timeout is _NOT_GIVEN else timeout,
            max_retries=self.max_retries if max_retries is None else max_retries,
            wait_timeout=self.wait_timeout if wait_timeout is None else wait_timeout,
            http_client=self._http,
            default_headers={**self.default_headers, **(default_headers or {})},
            webhook_secret=self.webhook_secret,
        )


class AsyncWellfriend(AsyncGeneratedNamespaces):
    """The Wellfriend API client for asyncio and trio, with the same surface as
    :class:`Wellfriend`.

    >>> wf = AsyncWellfriend()
    >>> result = await wf.tools.compress_pdf("in.pdf")
    >>> await result.save("out.pdf")
    """

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout: float | httpx.Timeout | None = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        wait_timeout: float = DEFAULT_WAIT_TIMEOUT,
        http_client: httpx.AsyncClient | None = None,
        default_headers: Mapping[str, str] | None = None,
        webhook_secret: str | None = None,
    ) -> None:
        super().__init__(
            http_client=http_client,
            api_key=api_key,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            wait_timeout=wait_timeout,
            default_headers=default_headers,
            webhook_secret=webhook_secret,
        )

    @cached_property
    def tools(self) -> AsyncTools:
        """Every catalog tool: ``await wf.tools.<tool>(input, **params)``."""
        return AsyncTools(self)

    def pipeline(self, steps: Sequence[StepInput]) -> AsyncPipeline:
        """Several tools on one file: ``await wf.pipeline([...]).run("in.pdf")``."""
        return AsyncPipeline(self, steps)

    async def quote(
        self,
        tool_or_steps: str | Sequence[StepInput],
        params: Mapping[str, Any] | None = None,
        *,
        pages: int | None = None,
        size_bytes: int | None = None,
        options: RequestOptions | None = None,
    ) -> Quote:
        """What a tool run (or a pipeline of steps) costs, before you send it."""
        request = Request("POST", "/quote", json=_quote_body(tool_or_steps, params, pages, size_bytes), retry_safe=True)
        return _quote(await self.request_json(request, options))

    def with_options(
        self,
        *,
        timeout: float | httpx.Timeout | None = _NOT_GIVEN,
        max_retries: int | None = None,
        wait_timeout: float | None = None,
        default_headers: Mapping[str, str] | None = None,
    ) -> AsyncWellfriend:
        """A copy with other settings that shares this client's connection pool."""
        return AsyncWellfriend(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=self.timeout if timeout is _NOT_GIVEN else timeout,
            max_retries=self.max_retries if max_retries is None else max_retries,
            wait_timeout=self.wait_timeout if wait_timeout is None else wait_timeout,
            http_client=self._http,
            default_headers={**self.default_headers, **(default_headers or {})},
            webhook_secret=self.webhook_secret,
        )
