"""Pipelines: several tools on one file, chained on the server.

``wf.pipeline(["compress-pdf", ("ocr-pdf", {"languages": "eng"})]).run("in.pdf")``
uploads the input once, starts the first operation, and starts every next step
at once with ``source: {operationId: <previous>}``: the API holds it ``waiting``
and queues it when the previous step completes (a failed step fails the rest
with ``SOURCE_FAILED`` and refunds their request units). The SDK waits only for
the last operation and returns its result. No workflow is created.

``wf.workflows.define(name, steps)`` is a separate helper that stores steps as a
named, published workflow.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Union, overload

import anyio.to_thread

from ._base_client import Request, RequestOptions
from ._files import DocumentRef, resolve_input
from ._exceptions import OperationFailedError
from ._operations import (
    AsyncOperation,
    AsyncToolResult,
    AsyncWorkflowRun,
    Operation,
    ToolResult,
    WorkflowRun,
    wait_operation_async,
    wait_operation_sync,
    wait_run_async,
    wait_run_sync,
)
from ._tools import _spec, normalize_tool_id, prepare_params
from ._transfers import upload_async, upload_sync

if TYPE_CHECKING:
    from ._base_client import AsyncAPIClient, SyncAPIClient

__all__ = ["Step", "StepInput", "Pipeline", "AsyncPipeline", "DefinedWorkflow", "AsyncDefinedWorkflow", "MAX_STEPS"]

MAX_STEPS = 10
_SCHEMA = "wellfriend-workflow/v2"


class Step(NamedTuple):
    """One pipeline step: a tool id and its parameters (snake_case or camelCase)."""

    tool: str
    params: Mapping[str, Any] | None = None


StepInput = Union[str, Step, tuple[str, Mapping[str, Any]], Mapping[str, Any]]
"""``"compress-pdf"``, ``("ocr-pdf", {...})``, ``Step(...)`` or ``{"tool": ..., "params": {...}}``."""


def normalize_steps(steps: Sequence[StepInput]) -> list[dict[str, Any]]:
    """The API steps (``{"toolId", "parameters"}``), checked client-side."""
    if isinstance(steps, (str, bytes)) or not isinstance(steps, Sequence):
        raise TypeError("steps must be a list of tool ids or (tool, params) pairs")
    if not steps:
        raise ValueError("A pipeline needs at least one step")
    if len(steps) > MAX_STEPS:
        raise ValueError(f"A pipeline has at most {MAX_STEPS} steps; got {len(steps)}")
    normalized: list[dict[str, Any]] = []
    for position, step in enumerate(steps, start=1):
        if isinstance(step, str):
            tool, params = step, None
        elif isinstance(step, Mapping):
            tool = str(step.get("tool") or step.get("toolId") or step.get("tool_id") or "")
            params = step.get("params") or step.get("parameters")
        elif isinstance(step, tuple) and len(step) in (1, 2):
            tool = step[0]
            params = step[1] if len(step) == 2 else None
        else:
            raise TypeError(f"step {position}: expected a tool id or (tool, params), got {step!r}")
        if not tool:
            raise ValueError(f"step {position} names no tool")
        tool_id = normalize_tool_id(tool)
        spec = _spec(tool_id)
        if spec.multi_input:
            raise ValueError(f"step {position}: {tool_id} reads several files and cannot be a pipeline step")
        parameters, assets = prepare_params(spec, params)
        if assets:
            raise ValueError(f"step {position}: asset files ({', '.join(assets)}) cannot be used in a pipeline")
        normalized.append({"toolId": tool_id, "parameters": parameters})
    return normalized


def steps_digest(steps: list[dict[str, Any]], salt: str = "") -> str:
    canonical = json.dumps(steps, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((salt + canonical).encode("utf-8")).hexdigest()


def build_graph(steps: list[dict[str, Any]]) -> dict[str, Any]:
    """A linear workflow: each step reads the previous step's output version."""
    ids = [f"step{index}" for index in range(1, len(steps) + 1)]
    nodes: list[dict[str, Any]] = []
    for node_id, step in zip(ids, steps):
        configuration: dict[str, Any] = {"toolId": step["toolId"]}
        if step["parameters"]:
            configuration["parameters"] = step["parameters"]
        nodes.append(
            {
                "id": node_id,
                "type": "action",
                "action": "document-operations.create",
                "configuration": configuration,
                "input": {"documentId": "string", "versionId": "string"},
                "output": {"outputDocumentId": "string", "outputVersionId": "string"},
            }
        )
    nodes.append({"id": "done", "type": "completion"})
    edges: list[dict[str, Any]] = []
    for source, target in zip(ids, ids[1:]):
        edges.append(
            {
                "from": source,
                "to": target,
                "mappings": [
                    {"from": "outputDocumentId", "to": "documentId"},
                    {"from": "outputVersionId", "to": "versionId"},
                ],
            }
        )
    edges.append({"from": ids[-1], "to": "done"})
    return {"schemaVersion": _SCHEMA, "startNodeId": ids[0], "nodes": nodes, "edges": edges}


def _run_input(ref: DocumentRef) -> dict[str, Any]:
    data: dict[str, Any] = {"documentId": ref.document_id}
    if ref.version_id:
        data["versionId"] = ref.version_id
    return data


def _workflow_cache(client: Any) -> dict[str, str]:
    cache: dict[str, str] | None = getattr(client, "_workflow_ids", None)
    if cache is None:
        cache = {}
        client._workflow_ids = cache
    return cache


def _definition(name: str, description: str, graph: dict[str, Any], key: str) -> dict[str, Any]:
    return {"name": name, "description": description, "trigger": {"type": "manual"}, "graph": graph, "idempotencyKey": key}


def ensure_workflow_sync(client: SyncAPIClient, name: str, description: str, graph: dict[str, Any], key: str) -> str:
    cache = _workflow_cache(client)
    if key in cache:
        return cache[key]
    created = client.request_json(Request("POST", "/workflows", json=_definition(name, description, graph, key)))
    workflow = created.get("workflow", created)
    workflow_id = str(workflow["id"])
    if workflow.get("status") != "PUBLISHED":
        client.request_json(
            Request("POST", f"/workflows/{workflow_id}/publish", json={"workflowId": workflow_id}, retry_safe=True)
        )
    cache[key] = workflow_id
    return workflow_id


async def ensure_workflow_async(
    client: AsyncAPIClient, name: str, description: str, graph: dict[str, Any], key: str
) -> str:
    cache = _workflow_cache(client)
    if key in cache:
        return cache[key]
    created = await client.request_json(Request("POST", "/workflows", json=_definition(name, description, graph, key)))
    workflow = created.get("workflow", created)
    workflow_id = str(workflow["id"])
    if workflow.get("status") != "PUBLISHED":
        await client.request_json(
            Request("POST", f"/workflows/{workflow_id}/publish", json={"workflowId": workflow_id}, retry_safe=True)
        )
    cache[key] = workflow_id
    return workflow_id


class _SyncRunner:
    _client: SyncAPIClient
    _name: str
    _description: str
    _key: str
    steps: list[dict[str, Any]]

    @property
    def workflow_id(self) -> str:
        """The published workflow behind this definition (created on first use)."""
        return ensure_workflow_sync(self._client, self._name, self._description, build_graph(self.steps), self._key)

    @overload
    def run(
        self, input: Any, *, wait: Literal[True] = ..., wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> ToolResult: ...

    @overload
    def run(
        self, input: Any, *, wait: Literal[False], wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> WorkflowRun: ...

    def run(
        self, input: Any, *, wait: bool = True, wait_timeout: float | None = None, options: RequestOptions | None = None
    ) -> ToolResult | WorkflowRun:
        """Runs every step on ``input`` and returns the result of the last one.

        With ``wait=False`` it returns the started :class:`WorkflowRun`.
        """
        workflow_id = self.workflow_id
        resolved = resolve_input(input)
        if isinstance(resolved, DocumentRef):
            ref = resolved
        else:
            upload_options: RequestOptions = {k: v for k, v in (options or {}).items() if k != "idempotency_key"}  # type: ignore[assignment]
            if (options or {}).get("idempotency_key"):
                upload_options["idempotency_key"] = f"{(options or {})['idempotency_key']}:input-0"
            ref = upload_sync(self._client, resolved, options=upload_options).as_document_ref()
        raw = self._client.request_json(
            Request("POST", f"/workflows/{workflow_id}/runs", json={"input": _run_input(ref)}, idempotency="body"), options
        )
        run = WorkflowRun.parse(raw, self._client)
        if not wait:
            return run
        return wait_run_sync(self._client, run.id, timeout=wait_timeout)


class _AsyncRunner:
    _client: AsyncAPIClient
    _name: str
    _description: str
    _key: str
    steps: list[dict[str, Any]]

    async def workflow_id(self) -> str:
        """The published workflow behind this definition (created on first use)."""
        return await ensure_workflow_async(self._client, self._name, self._description, build_graph(self.steps), self._key)

    @overload
    async def run(
        self, input: Any, *, wait: Literal[True] = ..., wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> AsyncToolResult: ...

    @overload
    async def run(
        self, input: Any, *, wait: Literal[False], wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> AsyncWorkflowRun: ...

    async def run(
        self, input: Any, *, wait: bool = True, wait_timeout: float | None = None, options: RequestOptions | None = None
    ) -> AsyncToolResult | AsyncWorkflowRun:
        """Runs every step on ``input`` and returns the result of the last one."""
        workflow_id = await self.workflow_id()
        resolved = await anyio.to_thread.run_sync(resolve_input, input)
        if isinstance(resolved, DocumentRef):
            ref = resolved
        else:
            upload_options: RequestOptions = {k: v for k, v in (options or {}).items() if k != "idempotency_key"}  # type: ignore[assignment]
            if (options or {}).get("idempotency_key"):
                upload_options["idempotency_key"] = f"{(options or {})['idempotency_key']}:input-0"
            ref = (await upload_async(self._client, resolved, options=upload_options)).as_document_ref()
        raw = await self._client.request_json(
            Request("POST", f"/workflows/{workflow_id}/runs", json={"input": _run_input(ref)}, idempotency="body"), options
        )
        run = AsyncWorkflowRun.parse(raw, self._client)
        if not wait:
            return run
        return await wait_run_async(self._client, run.id, timeout=wait_timeout)


def _run_key(options: RequestOptions | None) -> str:
    return (options or {}).get("idempotency_key") or f"sdk-{uuid.uuid4()}"


def _keyed(options: RequestOptions | None, key: str) -> RequestOptions:
    derived: RequestOptions = {k: v for k, v in (options or {}).items() if k != "idempotency_key"}  # type: ignore[assignment]
    derived["idempotency_key"] = key
    return derived


def _step_body(step: dict[str, Any], previous: str | None, ref: DocumentRef) -> dict[str, Any]:
    body: dict[str, Any] = {"toolId": step["toolId"]}
    if previous is None:
        body["documentId"] = ref.document_id
        if ref.version_id:
            body["versionId"] = ref.version_id
    else:
        body["source"] = {"operationId": previous}
    if step["parameters"]:
        body["parameters"] = step["parameters"]
    return body


def _step_failure(index: int, step: dict[str, Any], operation: Any) -> OperationFailedError:
    code = operation.error_code or ("OPERATION_CANCELLED" if operation.state != "failed" else "OPERATION_FAILED")
    reason = operation.error_message or f"the operation ended {operation.state}"
    tool = step["toolId"]
    return OperationFailedError(
        f"Pipeline step {index} ({tool}) {operation.state}: {reason} ({code})", code=code, operation=operation
    )


class Pipeline:
    """Several tools on one file, chained on the server. Built with ``wf.pipeline(steps)``."""

    def __init__(self, client: SyncAPIClient, steps: Sequence[StepInput]) -> None:
        self._client = client
        self.steps = normalize_steps(steps)

    def __repr__(self) -> str:
        return f"Pipeline({[step['toolId'] for step in self.steps]!r})"

    def start(self, input: Any, *, options: RequestOptions | None = None) -> list[Operation]:
        """Uploads ``input`` once and starts every step; returns the operations in step order."""
        key = _run_key(options)
        resolved = resolve_input(input)
        if isinstance(resolved, DocumentRef):
            ref = resolved
        else:
            ref = upload_sync(self._client, resolved, options=_keyed(options, f"{key}:input")).as_document_ref()
        operations: list[Operation] = []
        for index, step in enumerate(self.steps, start=1):
            previous = operations[-1].id if operations else None
            raw = self._client.request_json(
                Request("POST", "/document-operations", json=_step_body(step, previous, ref), idempotency="body"),
                _keyed(options, f"{key}:step-{index}"),
            )
            operations.append(Operation.parse(raw, self._client))
        return operations

    @overload
    def run(
        self, input: Any, *, wait: Literal[True] = ..., wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> ToolResult: ...

    @overload
    def run(
        self, input: Any, *, wait: Literal[False], wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> Operation: ...

    def run(
        self, input: Any, *, wait: bool = True, wait_timeout: float | None = None, options: RequestOptions | None = None
    ) -> ToolResult | Operation:
        """Runs every step on ``input`` and returns the result of the last one.

        With ``wait=False`` it returns the last step's started :class:`Operation`.
        A failed step raises :class:`OperationFailedError` naming the step.
        """
        operations = self.start(input, options=options)
        if not wait:
            return operations[-1]
        try:
            finished = wait_operation_sync(self._client, operations[-1].id, timeout=wait_timeout)
        except OperationFailedError as error:
            for index, operation in enumerate(operations[:-1], start=1):
                current = operation.refresh()
                if current.done and not current.succeeded:
                    raise _step_failure(index, self.steps[index - 1], current) from None
            raise _step_failure(len(operations), self.steps[-1], error.operation) from None
        return ToolResult(self._client, finished)


class AsyncPipeline:
    """Several tools on one file, chained on the server (async)."""

    def __init__(self, client: AsyncAPIClient, steps: Sequence[StepInput]) -> None:
        self._client = client
        self.steps = normalize_steps(steps)

    def __repr__(self) -> str:
        return f"AsyncPipeline({[step['toolId'] for step in self.steps]!r})"

    async def start(self, input: Any, *, options: RequestOptions | None = None) -> list[AsyncOperation]:
        """Uploads ``input`` once and starts every step; returns the operations in step order."""
        key = _run_key(options)
        resolved = await anyio.to_thread.run_sync(resolve_input, input)
        if isinstance(resolved, DocumentRef):
            ref = resolved
        else:
            ref = (await upload_async(self._client, resolved, options=_keyed(options, f"{key}:input"))).as_document_ref()
        operations: list[AsyncOperation] = []
        for index, step in enumerate(self.steps, start=1):
            previous = operations[-1].id if operations else None
            raw = await self._client.request_json(
                Request("POST", "/document-operations", json=_step_body(step, previous, ref), idempotency="body"),
                _keyed(options, f"{key}:step-{index}"),
            )
            operations.append(AsyncOperation.parse(raw, self._client))
        return operations

    @overload
    async def run(
        self, input: Any, *, wait: Literal[True] = ..., wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> AsyncToolResult: ...

    @overload
    async def run(
        self, input: Any, *, wait: Literal[False], wait_timeout: float | None = ..., options: RequestOptions | None = ...
    ) -> AsyncOperation: ...

    async def run(
        self, input: Any, *, wait: bool = True, wait_timeout: float | None = None, options: RequestOptions | None = None
    ) -> AsyncToolResult | AsyncOperation:
        """Runs every step on ``input`` and returns the result of the last one."""
        operations = await self.start(input, options=options)
        if not wait:
            return operations[-1]
        try:
            finished = await wait_operation_async(self._client, operations[-1].id, timeout=wait_timeout)
        except OperationFailedError as error:
            for index, operation in enumerate(operations[:-1], start=1):
                current = await operation.refresh()
                if current.done and not current.succeeded:
                    raise _step_failure(index, self.steps[index - 1], current) from None
            raise _step_failure(len(operations), self.steps[-1], error.operation) from None
        return AsyncToolResult(self._client, finished)


def _defined_key(name: str, steps: list[dict[str, Any]]) -> str:
    return f"sdk-workflow-{steps_digest(steps, salt=name + chr(10))[:24]}"


class DefinedWorkflow(_SyncRunner):
    """A named, reusable workflow from ``wf.workflows.define(name, steps)``.

    ``run(input)`` behaves like a tool. Defining the same name and steps again
    reuses the same workflow.
    """

    def __init__(self, client: SyncAPIClient, name: str, steps: Sequence[StepInput], description: str = "") -> None:
        if not name or len(name) > 200:
            raise ValueError("A workflow name is 1 to 200 characters")
        self._client = client
        self.name = name
        self.steps = normalize_steps(steps)
        self._name = name
        self._description = description
        self._key = _defined_key(name, self.steps)

    def __repr__(self) -> str:
        return f"DefinedWorkflow({self.name!r}, {[step['toolId'] for step in self.steps]!r})"


class AsyncDefinedWorkflow(_AsyncRunner):
    """A named, reusable workflow (async)."""

    def __init__(self, client: AsyncAPIClient, name: str, steps: Sequence[StepInput], description: str = "") -> None:
        if not name or len(name) > 200:
            raise ValueError("A workflow name is 1 to 200 characters")
        self._client = client
        self.name = name
        self.steps = normalize_steps(steps)
        self._name = name
        self._description = description
        self._key = _defined_key(name, self.steps)

    def __repr__(self) -> str:
        return f"AsyncDefinedWorkflow({self.name!r}, {[step['toolId'] for step in self.steps]!r})"
