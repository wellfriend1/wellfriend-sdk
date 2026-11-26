"""Operations, workflow runs, waiting, and tool results."""

from __future__ import annotations

import builtins
import os
import time
import urllib.parse
from collections.abc import AsyncIterator, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any

import anyio

from ._base_client import Request, RequestOptions
from ._core_models import Output, Usage
from ._exceptions import OperationFailedError, WaitTimeoutError, WellfriendError
from ._files import DocumentRef
from ._models import ApiObject, Conv, Model
from ._transfers import AsyncBinaryContent, BinaryContent

if TYPE_CHECKING:
    from ._base_client import AsyncAPIClient, SyncAPIClient

__all__ = [
    "Operation",
    "AsyncOperation",
    "WorkflowRun",
    "AsyncWorkflowRun",
    "WorkflowRunStep",
    "ToolResult",
    "AsyncToolResult",
    "OPERATION_TERMINAL_STATES",
    "RUN_TERMINAL_STATES",
]

# An operation ends completed, failed or cancelled (state `canceled` in webhook events, `cancelled` on the operation).
OPERATION_TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "canceled"})
RUN_TERMINAL_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})
POLL_START = 0.5
POLL_CAP = 5.0
POLL_FACTOR = 1.5

_EXTENSIONS = {
    "application/pdf": ".pdf",
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/tiff": ".tiff",
    "image/avif": ".avif",
    "image/bmp": ".bmp",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/html": ".html",
    "text/csv": ".csv",
    "application/json": ".json",
    "application/zip": ".zip",
    "application/epub+zip": ".epub",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
}


def _unwrap(raw: Any, key: str) -> Mapping[str, Any]:
    if isinstance(raw, Mapping) and isinstance(raw.get(key), Mapping):
        return raw[key]  # type: ignore[no-any-return]
    if isinstance(raw, Mapping):
        return raw
    raise WellfriendError(f"Unexpected response: {raw!r}")


@dataclass(kw_only=True, eq=True)
class _OperationData(Model):
    """A document operation: one tool run on one input (or several, for merges)."""

    id: str
    tool_id: str | None = None
    state: str = "queued"
    document_id: str | None = None
    input_version_id: str | None = None
    output_document_id: str | None = None
    output_version_id: str | None = None
    output_kind: str | None = None
    parameters: ApiObject | None = None
    result: ApiObject | None = None
    error_code: str | None = None
    error_message: str | None = None
    reused: bool | None = None
    input_repaired: bool | None = None
    inputs: list[Any] | None = None
    assets: ApiObject | None = None
    source: ApiObject | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    __wf_fields__ = (
        ("id", "id", str),
        ("tool_id", "toolId", str),
        ("state", "state", str),
        ("document_id", "documentId", str),
        ("input_version_id", "inputVersionId", str),
        ("output_document_id", "outputDocumentId", str),
        ("output_version_id", "outputVersionId", str),
        ("output_kind", "outputKind", str),
        ("parameters", "parameters", Conv.obj),
        ("result", "result", Conv.obj),
        ("error_code", "errorCode", str),
        ("error_message", "errorMessage", str),
        ("reused", "reused", bool),
        ("input_repaired", "inputRepaired", bool),
        ("inputs", "inputs", Conv.obj),
        ("assets", "assets", Conv.obj),
        ("source", "source", Conv.obj),
        ("created_at", "createdAt", Conv.dt),
        ("started_at", "startedAt", Conv.dt),
        ("completed_at", "completedAt", Conv.dt),
    )

    @property
    def done(self) -> bool:
        """True once the operation completed, failed or was cancelled."""
        return self.state in OPERATION_TERMINAL_STATES

    @property
    def succeeded(self) -> bool:
        return self.state == "completed"

    def outputs(self) -> list[Output]:
        """The operation's stored output (empty until it completes)."""
        if not self.output_document_id:
            return []
        result: Mapping[str, Any] = self.result.to_dict() if isinstance(self.result, ApiObject) else {}
        content_type = result.get("mimeType") if isinstance(result.get("mimeType"), str) else None
        name = result.get("fileName") if isinstance(result.get("fileName"), str) else None
        if not name:
            name = f"{self.tool_id or 'output'}{_EXTENSIONS.get(content_type or '', '')}"
        size = result.get("sizeBytes")
        return [
            Output(
                document_id=self.output_document_id,
                version_id=self.output_version_id,
                filename=os.path.basename(name),
                content_type=content_type,
                size_bytes=int(size) if isinstance(size, (int, float)) else None,
                index=0,
            )
        ]

    def usage(self) -> Usage | None:
        """Request units and credits, when the API reports them for this run."""
        if not isinstance(self.result, ApiObject):
            return None
        data = self.result.to_dict()
        for candidate in (data.get("usage"), data.get("metadata", {}).get("usage") if isinstance(data.get("metadata"), dict) else None, data):
            if isinstance(candidate, dict) and ("requestUnits" in candidate or "credits" in candidate):
                return Usage.from_json(candidate)
        return None

    def _failure(self) -> OperationFailedError:
        code = self.error_code or ("OPERATION_CANCELLED" if self.state != "failed" else "OPERATION_FAILED")
        reason = self.error_message or f"the operation ended {self.state}"
        return OperationFailedError(
            f"{self.tool_id or 'Operation'} {self.id} {self.state}: {reason} ({code})", code=code, operation=self
        )


def _parse_operation(cls: Any, raw: Any, client: Any) -> Any:
    operation = cls.from_json(_unwrap(raw, "operation"))
    object.__setattr__(operation, "_client", client)
    return operation


class Operation(_OperationData):
    """A document operation (sync client). ``wait()`` blocks until it finishes."""

    _client: SyncAPIClient

    @classmethod
    def parse(cls, raw: Any, client: SyncAPIClient) -> Operation:
        result: Operation = _parse_operation(cls, raw, client)
        return result

    def refresh(self) -> Operation:
        """The operation's current state."""
        return Operation.parse(
            self._client.request_json(Request("GET", f"/document-operations/{_seg(self.id)}")), self._client
        )

    def wait(self, *, timeout: float | None = None) -> ToolResult:
        """Waits until the operation finishes and returns its result.

        Raises :class:`OperationFailedError` when it fails or is cancelled, and
        :class:`WaitTimeoutError` when ``timeout`` (default: the client's
        ``wait_timeout``) passes first.
        """
        finished = wait_operation_sync(self._client, self.id, timeout=timeout)
        return ToolResult(self._client, finished)


class AsyncOperation(_OperationData):
    """A document operation (async client). ``await op.wait()`` until it finishes."""

    _client: AsyncAPIClient

    @classmethod
    def parse(cls, raw: Any, client: AsyncAPIClient) -> AsyncOperation:
        result: AsyncOperation = _parse_operation(cls, raw, client)
        return result

    async def refresh(self) -> AsyncOperation:
        raw = await self._client.request_json(Request("GET", f"/document-operations/{_seg(self.id)}"))
        return AsyncOperation.parse(raw, self._client)

    async def wait(self, *, timeout: float | None = None) -> AsyncToolResult:
        """Waits until the operation finishes and returns its result."""
        finished = await wait_operation_async(self._client, self.id, timeout=timeout)
        return AsyncToolResult(self._client, finished)


def _seg(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


def wait_operation_sync(client: SyncAPIClient, operation_id: str, *, timeout: float | None = None) -> Operation:
    limit = client.wait_timeout if timeout is None else timeout
    deadline = time.monotonic() + limit
    delay = POLL_START
    while True:
        operation = Operation.parse(
            client.request_json(Request("GET", f"/document-operations/{_seg(operation_id)}")), client
        )
        if operation.done:
            if not operation.succeeded:
                raise operation._failure()
            return operation
        if time.monotonic() + delay > deadline:
            raise WaitTimeoutError(
                f"Operation {operation_id} is still {operation.state} after {limit:g} s", operation_id=operation_id
            )
        time.sleep(delay)
        delay = min(delay * POLL_FACTOR, POLL_CAP)


async def wait_operation_async(
    client: AsyncAPIClient, operation_id: str, *, timeout: float | None = None
) -> AsyncOperation:
    limit = client.wait_timeout if timeout is None else timeout
    deadline = time.monotonic() + limit
    delay = POLL_START
    while True:
        raw = await client.request_json(Request("GET", f"/document-operations/{_seg(operation_id)}"))
        operation = AsyncOperation.parse(raw, client)
        if operation.done:
            if not operation.succeeded:
                raise operation._failure()
            return operation
        if time.monotonic() + delay > deadline:
            raise WaitTimeoutError(
                f"Operation {operation_id} is still {operation.state} after {limit:g} s", operation_id=operation_id
            )
        await anyio.sleep(delay)
        delay = min(delay * POLL_FACTOR, POLL_CAP)


# ---------------------------------------------------------------------------
# Workflow runs


@dataclass(kw_only=True, eq=True)
class WorkflowRunStep(Model):
    """One node of a workflow run."""

    id: str
    node_id: str | None = None
    node_type: str | None = None
    action: str | None = None
    state: str | None = None
    approval_id: str | None = None
    attempt: int | None = None
    retry_count: int | None = None
    maximum_attempts: int | None = None
    input: ApiObject | None = None
    output: ApiObject | None = None
    error: ApiObject | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None

    __wf_fields__ = (
        ("id", "id", str),
        ("node_id", "nodeId", str),
        ("node_type", "nodeType", str),
        ("action", "action", str),
        ("state", "state", str),
        ("approval_id", "approvalId", str),
        ("attempt", "attempt", Conv.int_),
        ("retry_count", "retryCount", Conv.int_),
        ("maximum_attempts", "maximumAttempts", Conv.int_),
        ("input", "input", Conv.obj),
        ("output", "output", Conv.obj),
        ("error", "error", Conv.obj),
        ("started_at", "startedAt", Conv.dt),
        ("completed_at", "completedAt", Conv.dt),
    )


@dataclass(kw_only=True, eq=True)
class _WorkflowRunData(Model):
    """A run of a published workflow."""

    id: str
    workflow_id: str | None = None
    workflow_version_id: str | None = None
    state: str = "PENDING"
    input: ApiObject | None = None
    output: ApiObject | None = None
    error: ApiObject | None = None
    idempotency_key: str | None = None
    steps: list[WorkflowRunStep] | None = None
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None

    __wf_fields__ = (
        ("id", "id", str),
        ("workflow_id", "workflowId", str),
        ("workflow_version_id", "workflowVersionId", str),
        ("state", "state", str),
        ("input", "input", Conv.obj),
        ("output", "output", Conv.obj),
        ("error", "error", Conv.obj),
        ("idempotency_key", "idempotencyKey", str),
        ("steps", "steps", Conv.list_(Conv.model(WorkflowRunStep))),
        ("created_at", "createdAt", Conv.dt),
        ("started_at", "startedAt", Conv.dt),
        ("completed_at", "completedAt", Conv.dt),
        ("cancelled_at", "cancelledAt", Conv.dt),
    )

    @property
    def done(self) -> bool:
        return self.state in RUN_TERMINAL_STATES

    @property
    def succeeded(self) -> bool:
        return self.state == "SUCCEEDED"

    def _result_operation_id(self) -> str | None:
        """The operation whose output is the run's result document.

        A run that succeeded names it in its output (``operationId``, beside
        ``outputDocumentId`` and ``outputVersionId``); otherwise it is the
        ``id`` of the last document step's output (the step's operation).
        """
        output = self.output.to_dict() if isinstance(self.output, ApiObject) else {}
        named = output.get("operationId")
        if isinstance(named, str) and named:
            return named
        final = self._final_output()
        if final is not None and isinstance(final.get("id"), str) and final["id"]:
            return str(final["id"])
        return None

    def _final_output(self) -> Mapping[str, Any] | None:
        """The output of the last document step (the run's result document)."""
        best: tuple[str, Mapping[str, Any]] | None = None
        for step in self.steps or []:
            output = step.output.to_dict() if isinstance(step.output, ApiObject) else {}
            if output.get("outputDocumentId"):
                stamp = str(step.to_dict().get("completedAt") or "")
                key = f"{stamp}|{step.node_id or ''}"
                if best is None or key >= best[0]:
                    best = (key, output)
        return best[1] if best else None

    def _failure(self) -> OperationFailedError:
        error = self.error.to_dict() if isinstance(self.error, ApiObject) else {}
        code = str(error.get("code") or ("WORKFLOW_RUN_CANCELLED" if self.state == "CANCELLED" else "WORKFLOW_RUN_FAILED"))
        failed = [s for s in self.steps or [] if s.state == "FAILED"]
        where = f" at step {failed[0].node_id}" if failed else ""
        message = str(error.get("message") or f"the run ended {self.state.lower()}{where}")
        return OperationFailedError(f"Workflow run {self.id} {self.state.lower()}: {message} ({code})", code=code, operation=self)


def _parse_run(cls: Any, raw: Any, client: Any) -> Any:
    run = cls.from_json(_unwrap(raw, "run"))
    object.__setattr__(run, "_client", client)
    return run


class WorkflowRun(_WorkflowRunData):
    """A workflow run (sync client)."""

    _client: SyncAPIClient

    @classmethod
    def parse(cls, raw: Any, client: SyncAPIClient) -> WorkflowRun:
        result: WorkflowRun = _parse_run(cls, raw, client)
        return result

    def wait(self, *, timeout: float | None = None) -> ToolResult:
        """Waits for the run to finish and returns the result of its last document step."""
        return wait_run_sync(self._client, self.id, timeout=timeout)


class AsyncWorkflowRun(_WorkflowRunData):
    """A workflow run (async client)."""

    _client: AsyncAPIClient

    @classmethod
    def parse(cls, raw: Any, client: AsyncAPIClient) -> AsyncWorkflowRun:
        result: AsyncWorkflowRun = _parse_run(cls, raw, client)
        return result

    async def wait(self, *, timeout: float | None = None) -> AsyncToolResult:
        return await wait_run_async(self._client, self.id, timeout=timeout)


def wait_run_sync(client: SyncAPIClient, run_id: str, *, timeout: float | None = None) -> ToolResult:
    limit = client.wait_timeout if timeout is None else timeout
    deadline = time.monotonic() + limit
    delay = POLL_START
    while True:
        run = WorkflowRun.parse(client.request_json(Request("GET", f"/workflow-runs/{_seg(run_id)}")), client)
        if run.done:
            if not run.succeeded:
                raise run._failure()
            operation_id = run._result_operation_id()
            if operation_id is None:
                raise WellfriendError(f"Workflow run {run_id} succeeded without a document output")
            raw = client.request_json(Request("GET", f"/document-operations/{_seg(operation_id)}"))
            return ToolResult(client, Operation.parse(raw, client), run=run)
        if time.monotonic() + delay > deadline:
            raise WaitTimeoutError(f"Workflow run {run_id} is still {run.state} after {limit:g} s", operation_id=run_id)
        time.sleep(delay)
        delay = min(delay * POLL_FACTOR, POLL_CAP)


async def wait_run_async(client: AsyncAPIClient, run_id: str, *, timeout: float | None = None) -> AsyncToolResult:
    limit = client.wait_timeout if timeout is None else timeout
    deadline = time.monotonic() + limit
    delay = POLL_START
    while True:
        raw = await client.request_json(Request("GET", f"/workflow-runs/{_seg(run_id)}"))
        run = AsyncWorkflowRun.parse(raw, client)
        if run.done:
            if not run.succeeded:
                raise run._failure()
            operation_id = run._result_operation_id()
            if operation_id is None:
                raise WellfriendError(f"Workflow run {run_id} succeeded without a document output")
            raw = await client.request_json(Request("GET", f"/document-operations/{_seg(operation_id)}"))
            return AsyncToolResult(client, AsyncOperation.parse(raw, client), run=run)
        if time.monotonic() + delay > deadline:
            raise WaitTimeoutError(f"Workflow run {run_id} is still {run.state} after {limit:g} s", operation_id=run_id)
        await anyio.sleep(delay)
        delay = min(delay * POLL_FACTOR, POLL_CAP)


# ---------------------------------------------------------------------------
# Results


def _download_request(output: Output) -> Request:
    if not output.version_id:
        raise WellfriendError(f"Output of document {output.document_id} has no version to download")
    return Request("GET", f"/documents/{_seg(output.document_id)}/versions/{_seg(output.version_id)}/content")


class _ResultBase:
    outputs: list[Output]
    usage: Usage | None

    def _first(self) -> Output:
        if not self.outputs:
            raise WellfriendError("The operation produced no output")
        return self.outputs[0]

    @property
    def document_id(self) -> str:
        """The document that holds the (first) output."""
        return self._first().document_id

    @property
    def version_id(self) -> str | None:
        return self._first().version_id

    def as_document_ref(self) -> DocumentRef:
        """The output as the input of another tool."""
        first = self._first()
        return DocumentRef(first.document_id, first.version_id)


class ToolResult(_ResultBase):
    """The finished result of a tool, pipeline or workflow run.

    ``save(path)`` streams the output to disk, ``bytes()`` reads it into
    memory and ``stream()`` yields chunks. Pass the result to another tool to
    keep working on the output without downloading it.
    """

    operation: Operation
    run: WorkflowRun | None

    def __init__(self, client: SyncAPIClient, operation: Operation, *, run: WorkflowRun | None = None) -> None:
        self._client = client
        self.operation = operation
        self.run = run
        self.outputs = operation.outputs()
        self.usage = operation.usage()

    def __repr__(self) -> str:
        return f"ToolResult(operation={self.operation.id!r}, outputs={[o.filename for o in self.outputs]!r})"

    def download(self, index: int = 0) -> BinaryContent:
        output = self.outputs[index]
        return BinaryContent(self._client, _download_request(output), filename=output.filename)

    def save(self, path: str | os.PathLike[str]) -> str:
        """Streams the output to ``path`` and returns the file written.

        ``path`` may be a directory: the output keeps its own file name. With
        several outputs, ``path`` must be a directory and each output is
        written there; the directory is returned.
        """
        self._first()
        if len(self.outputs) == 1:
            return self.download(0).save(path)
        os.makedirs(path, exist_ok=True)
        for index in range(len(self.outputs)):
            self.download(index).save(os.path.join(os.fspath(path), ""))
        return os.fspath(path)

    def bytes(self) -> builtins.bytes:
        """The (first) output's bytes."""
        self._first()
        return self.download(0).read()

    def stream(self, chunk_size: int = 64 * 1024) -> Iterator[builtins.bytes]:
        """The (first) output as a stream of chunks."""
        self._first()
        return self.download(0).iter_bytes(chunk_size)


class AsyncToolResult(_ResultBase):
    """The finished result of a tool, pipeline or workflow run (async)."""

    operation: AsyncOperation
    run: AsyncWorkflowRun | None

    def __init__(
        self, client: AsyncAPIClient, operation: AsyncOperation, *, run: AsyncWorkflowRun | None = None
    ) -> None:
        self._client = client
        self.operation = operation
        self.run = run
        self.outputs = operation.outputs()
        self.usage = operation.usage()

    def __repr__(self) -> str:
        return f"AsyncToolResult(operation={self.operation.id!r}, outputs={[o.filename for o in self.outputs]!r})"

    def download(self, index: int = 0) -> AsyncBinaryContent:
        output = self.outputs[index]
        return AsyncBinaryContent(self._client, _download_request(output), filename=output.filename)

    async def save(self, path: str | os.PathLike[str]) -> str:
        """Streams the output to ``path`` (a file or a directory) and returns the file written."""
        self._first()
        if len(self.outputs) == 1:
            return await self.download(0).save(path)
        os.makedirs(path, exist_ok=True)
        for index in range(len(self.outputs)):
            await self.download(index).save(os.path.join(os.fspath(path), ""))
        return os.fspath(path)

    async def bytes(self) -> builtins.bytes:
        self._first()
        return await self.download(0).read()

    def stream(self, chunk_size: int = 64 * 1024) -> AsyncIterator[builtins.bytes]:
        self._first()
        return self.download(0).iter_bytes(chunk_size)
