"""``wf.tools``: run any catalog tool on a file in one call."""

from __future__ import annotations

import base64
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, overload

import anyio.to_thread

from ._base_client import Request, RequestOptions
from ._files import DocumentRef, FileSource, resolve_input
from ._generated.tools import TOOL_SPECS, AsyncGeneratedTools, GeneratedTools
from ._models import to_camel
from ._operations import AsyncOperation, AsyncToolResult, Operation, ToolResult, wait_operation_async, wait_operation_sync
from ._tool_spec import ToolSpec
from ._transfers import upload_async, upload_sync

if TYPE_CHECKING:
    from ._base_client import AsyncAPIClient, SyncAPIClient

__all__ = ["Tools", "AsyncTools", "TOOL_SPECS", "normalize_tool_id"]


def normalize_tool_id(tool_id: str) -> str:
    """Accepts ``compress-pdf`` or ``compress_pdf``."""
    if tool_id in TOOL_SPECS:
        return tool_id
    hyphenated = tool_id.replace("_", "-")
    return hyphenated if hyphenated in TOOL_SPECS else tool_id


def _spec(tool_id: str) -> ToolSpec:
    return TOOL_SPECS.get(tool_id) or ToolSpec(id=tool_id, name=tool_id, max_files=50)


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, (list, tuple)) and not (
        isinstance(value, tuple) and len(value) in (2, 3) and isinstance(value[0], str) and not isinstance(value[1], str)
    ):
        return list(value)
    return [value]


def _camel_keys(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {to_camel(str(key)): item for key, item in value.items()}
    return value


def prepare_params(spec: ToolSpec, params: Mapping[str, Any] | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The API's ``parameters`` and the asset values (still file inputs), from
    snake_case or camelCase names."""
    parameters: dict[str, Any] = {}
    assets: dict[str, Any] = {}
    for key, value in (params or {}).items():
        if value is None:
            continue
        name = spec.params.get(key) or (key if key in spec.params.values() else to_camel(key))
        if name in spec.assets:
            assets[name] = value
            continue
        if name in spec.string_choices and isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if name in spec.object_items and isinstance(value, Sequence) and not isinstance(value, str):
            value = [_camel_keys(item) for item in value]
        parameters[name] = value
    return parameters, assets


def check_inputs(spec: ToolSpec, inputs: list[Any]) -> None:
    if not inputs:
        raise ValueError(f"{spec.id} needs an input file")
    if len(inputs) < spec.min_files or len(inputs) > spec.max_files:
        if spec.max_files == 1:
            raise ValueError(f"{spec.id} takes one input file, got {len(inputs)}")
        raise ValueError(f"{spec.id} takes {spec.min_files} to {spec.max_files} input files, got {len(inputs)}")


def _derived_key(options: RequestOptions | None, suffix: str) -> RequestOptions:
    base: RequestOptions = {k: v for k, v in (options or {}).items() if k != "idempotency_key"}  # type: ignore[assignment]
    key = (options or {}).get("idempotency_key")
    if key:
        base["idempotency_key"] = f"{key}:{suffix}"
    return base


def operation_body(tool_id: str, refs: list[DocumentRef], parameters: dict[str, Any], assets: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {"toolId": tool_id, "documentId": refs[0].document_id}
    if refs[0].version_id:
        body["versionId"] = refs[0].version_id
    if len(refs) > 1:
        body["inputs"] = [
            {"documentId": ref.document_id, **({"versionId": ref.version_id} if ref.version_id else {})}
            for ref in refs[1:]
        ]
    if parameters:
        body["parameters"] = parameters
    if assets:
        body["assets"] = assets
    return body


def _inline_asset(source: FileSource) -> dict[str, Any]:
    stream = source.open()
    try:
        content = stream.read()
    finally:
        stream.close()
        source.close()
    return {"content": base64.b64encode(content).decode("ascii"), "fileName": source.filename}


class Tools(GeneratedTools):
    """Every catalog tool as a method: ``wf.tools.compress_pdf("in.pdf").save("out.pdf")``."""

    def __init__(self, client: SyncAPIClient) -> None:
        self._client = client

    def upload(self, input: Any, *, options: RequestOptions | None = None) -> DocumentRef:
        """Uploads a file input (or passes a stored document through)."""
        resolved = resolve_input(input)
        if isinstance(resolved, DocumentRef):
            return resolved
        return upload_sync(self._client, resolved, options=options).as_document_ref()

    def _asset(self, value: Any, source_kind: str, options: RequestOptions) -> Any:
        if isinstance(value, Mapping):
            return dict(value)
        resolved = resolve_input(value)
        if source_kind == "inline":
            if isinstance(resolved, DocumentRef):
                raise ValueError("this asset is sent inline: pass the file itself, not a stored document")
            return _inline_asset(resolved)
        ref = resolved if isinstance(resolved, DocumentRef) else upload_sync(self._client, resolved, options=options).as_document_ref()
        return {"documentId": ref.document_id, **({"versionId": ref.version_id} if ref.version_id else {})}

    @overload
    def run(
        self,
        tool_id: str,
        input: Any,
        params: Mapping[str, Any] | None = ...,
        *,
        wait: Literal[True] = ...,
        wait_timeout: float | None = ...,
        options: RequestOptions | None = ...,
    ) -> ToolResult: ...

    @overload
    def run(
        self,
        tool_id: str,
        input: Any,
        params: Mapping[str, Any] | None = ...,
        *,
        wait: Literal[False],
        wait_timeout: float | None = ...,
        options: RequestOptions | None = ...,
    ) -> Operation: ...

    def run(
        self,
        tool_id: str,
        input: Any,
        params: Mapping[str, Any] | None = None,
        *,
        wait: bool = True,
        wait_timeout: float | None = None,
        options: RequestOptions | None = None,
    ) -> ToolResult | Operation:
        """Runs any tool by id. ``input`` is a file input, or a list for merge-pdf
        and image-to-pdf; ``params`` uses snake_case or camelCase names.

        Uploads the input, starts the operation, waits for it and returns the
        :class:`ToolResult`. With ``wait=False`` it returns the started
        :class:`Operation` (call ``.wait()`` later).
        """
        return self._run_tool(normalize_tool_id(tool_id), input, dict(params or {}), wait=wait, wait_timeout=wait_timeout, options=options)

    def _run_tool(
        self,
        tool_id: str,
        input: Any,
        params: dict[str, Any],
        *,
        wait: bool,
        wait_timeout: float | None,
        options: RequestOptions | None,
    ) -> ToolResult | Operation:
        spec = _spec(tool_id)
        inputs = _as_list(input) if spec.multi_input else [input]
        check_inputs(spec, inputs)
        parameters, asset_values = prepare_params(spec, params)
        refs = [self.upload(item, options=_derived_key(options, f"input-{index}")) for index, item in enumerate(inputs)]
        assets = {
            name: self._asset(value, spec.assets.get(name, "document"), _derived_key(options, f"asset-{name}"))
            for name, value in asset_values.items()
        }
        raw = self._client.request_json(
            Request("POST", "/document-operations", json=operation_body(tool_id, refs, parameters, assets), idempotency="body"),
            options,
        )
        operation = Operation.parse(raw, self._client)
        if not wait:
            return operation
        if operation.done:
            if not operation.succeeded:
                raise operation._failure()
            return ToolResult(self._client, operation)
        finished = wait_operation_sync(self._client, operation.id, timeout=wait_timeout)
        return ToolResult(self._client, finished)


class AsyncTools(AsyncGeneratedTools):
    """Every catalog tool as an async method: ``await (await wf.tools.compress_pdf("in.pdf")).save("out.pdf")``."""

    def __init__(self, client: AsyncAPIClient) -> None:
        self._client = client

    async def upload(self, input: Any, *, options: RequestOptions | None = None) -> DocumentRef:
        resolved = await anyio.to_thread.run_sync(resolve_input, input)
        if isinstance(resolved, DocumentRef):
            return resolved
        document = await upload_async(self._client, resolved, options=options)
        return document.as_document_ref()

    async def _asset(self, value: Any, source_kind: str, options: RequestOptions) -> Any:
        if isinstance(value, Mapping):
            return dict(value)
        resolved = await anyio.to_thread.run_sync(resolve_input, value)
        if source_kind == "inline":
            if isinstance(resolved, DocumentRef):
                raise ValueError("this asset is sent inline: pass the file itself, not a stored document")
            return await anyio.to_thread.run_sync(_inline_asset, resolved)
        if isinstance(resolved, DocumentRef):
            ref = resolved
        else:
            ref = (await upload_async(self._client, resolved, options=options)).as_document_ref()
        return {"documentId": ref.document_id, **({"versionId": ref.version_id} if ref.version_id else {})}

    @overload
    async def run(
        self,
        tool_id: str,
        input: Any,
        params: Mapping[str, Any] | None = ...,
        *,
        wait: Literal[True] = ...,
        wait_timeout: float | None = ...,
        options: RequestOptions | None = ...,
    ) -> AsyncToolResult: ...

    @overload
    async def run(
        self,
        tool_id: str,
        input: Any,
        params: Mapping[str, Any] | None = ...,
        *,
        wait: Literal[False],
        wait_timeout: float | None = ...,
        options: RequestOptions | None = ...,
    ) -> AsyncOperation: ...

    async def run(
        self,
        tool_id: str,
        input: Any,
        params: Mapping[str, Any] | None = None,
        *,
        wait: bool = True,
        wait_timeout: float | None = None,
        options: RequestOptions | None = None,
    ) -> AsyncToolResult | AsyncOperation:
        """Runs any tool by id (async); see :meth:`Tools.run`."""
        return await self._run_tool(
            normalize_tool_id(tool_id), input, dict(params or {}), wait=wait, wait_timeout=wait_timeout, options=options
        )

    async def _run_tool(
        self,
        tool_id: str,
        input: Any,
        params: dict[str, Any],
        *,
        wait: bool,
        wait_timeout: float | None,
        options: RequestOptions | None,
    ) -> AsyncToolResult | AsyncOperation:
        spec = _spec(tool_id)
        inputs = _as_list(input) if spec.multi_input else [input]
        check_inputs(spec, inputs)
        parameters, asset_values = prepare_params(spec, params)
        refs = [await self.upload(item, options=_derived_key(options, f"input-{index}")) for index, item in enumerate(inputs)]
        assets = {
            name: await self._asset(value, spec.assets.get(name, "document"), _derived_key(options, f"asset-{name}"))
            for name, value in asset_values.items()
        }
        raw = await self._client.request_json(
            Request("POST", "/document-operations", json=operation_body(tool_id, refs, parameters, assets), idempotency="body"),
            options,
        )
        operation = AsyncOperation.parse(raw, self._client)
        if not wait:
            return operation
        if operation.done:
            if not operation.succeeded:
                raise operation._failure()
            return AsyncToolResult(self._client, operation)
        finished = await wait_operation_async(self._client, operation.id, timeout=wait_timeout)
        return AsyncToolResult(self._client, finished)
