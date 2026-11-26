"""Hand-written additions to the generated namespaces: uploads with files,
downloads, waiting, local webhook verification and workflow definitions."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

import anyio.to_thread

from ._base_client import Request, RequestOptions
from ._core_models import Document
from ._exceptions import WebhookVerificationError
from ._files import DocumentRef, FileInput, resolve_input
from ._generated.resources import (
    AsyncDocumentOperationsResourceBase,
    AsyncDocumentsResourceBase,
    AsyncEmbedSessionsResourceBase,
    AsyncEsignResourceBase,
    AsyncUploadsPartsResourceBase,
    AsyncWebhooksResourceBase,
    AsyncWorkflowRunsResourceBase,
    AsyncWorkflowsResourceBase,
    DocumentOperationsResourceBase,
    DocumentsResourceBase,
    EmbedSessionsResourceBase,
    EsignResourceBase,
    UploadsPartsResourceBase,
    WebhooksResourceBase,
    WorkflowRunsResourceBase,
    WorkflowsResourceBase,
)
from ._models import ApiObject
from ._operations import AsyncToolResult, ToolResult, wait_operation_async, wait_operation_sync, wait_run_async, wait_run_sync
from ._pipelines import AsyncDefinedWorkflow, DefinedWorkflow, StepInput
from ._resource import _seg
from ._transfers import AsyncBinaryContent, BinaryContent, upload_async, upload_sync
from .webhooks import DEFAULT_TOLERANCE_SECONDS, WebhookEvent, verify_webhook

__all__ = [
    "DocumentsResource",
    "AsyncDocumentsResource",
    "UploadsPartsResource",
    "AsyncUploadsPartsResource",
    "EsignResource",
    "AsyncEsignResource",
    "WebhooksResource",
    "AsyncWebhooksResource",
    "DocumentOperationsResource",
    "AsyncDocumentOperationsResource",
    "WorkflowRunsResource",
    "AsyncWorkflowRunsResource",
    "WorkflowsResource",
    "AsyncWorkflowsResource",
    "EmbedSessionsResource",
    "AsyncEmbedSessionsResource",
]


def _version_request(document_id: str, version_id: str) -> Request:
    return Request("GET", f"/documents/{_seg(document_id)}/versions/{_seg(version_id)}/content")


def _ref(document: Document | DocumentRef | str) -> DocumentRef:
    if isinstance(document, str):
        return DocumentRef(document)
    return document.as_document_ref()


class DocumentsResource(DocumentsResourceBase):
    """``wf.documents``: upload, list, read and download documents."""

    def create(
        self, file: FileInput, *, title: str | None = None, options: RequestOptions | None = None
    ) -> Document:
        """Uploads a file and returns the stored document.

        Files up to 50 MiB go up in one streamed request; larger files use the
        resumable upload (parts sized by the API, each retried on its own).
        ``POST /documents`` or ``POST /uploads``.
        """
        resolved = resolve_input(file)
        if isinstance(resolved, DocumentRef):
            raise ValueError("this is already a stored document")
        return upload_sync(self._client, resolved, title=title, options=options)

    upload = create

    def download(
        self, document: Document | DocumentRef | str, version_id: str | None = None, *, options: RequestOptions | None = None
    ) -> BinaryContent:
        """A document version's bytes, streamed when you ``save()`` or read them
        (the current version unless ``version_id`` is given)."""
        ref = _ref(document)
        version = version_id or ref.version_id
        if not version:
            current = self.get(ref.document_id, options=options).current_version
            if current is None:
                raise ValueError(f"document {ref.document_id} has no version")
            version = current.id
        return BinaryContent(self._client, _version_request(ref.document_id, version), options)


class AsyncDocumentsResource(AsyncDocumentsResourceBase):
    """``wf.documents``: upload, list, read and download documents (async)."""

    async def create(
        self, file: FileInput, *, title: str | None = None, options: RequestOptions | None = None
    ) -> Document:
        """Uploads a file and returns the stored document."""
        resolved = await anyio.to_thread.run_sync(resolve_input, file)
        if isinstance(resolved, DocumentRef):
            raise ValueError("this is already a stored document")
        return await upload_async(self._client, resolved, title=title, options=options)

    upload = create

    async def download(
        self, document: Document | DocumentRef | str, version_id: str | None = None, *, options: RequestOptions | None = None
    ) -> AsyncBinaryContent:
        """A document version's bytes (the current version unless ``version_id`` is given)."""
        ref = _ref(document)
        version = version_id or ref.version_id
        if not version:
            current = (await self.get(ref.document_id, options=options)).current_version
            if current is None:
                raise ValueError(f"document {ref.document_id} has no version")
            version = current.id
        return AsyncBinaryContent(self._client, _version_request(ref.document_id, version), options)


def _part_request(upload_id: str, index: int | str, content: bytes, part_sha256: str | None) -> Request:
    return Request(
        "PUT",
        f"/uploads/{_seg(upload_id)}/parts/{_seg(index)}",
        content=content,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Part-SHA256": part_sha256 or hashlib.sha256(content).hexdigest(),
        },
        retry_safe=True,
    )


class UploadsPartsResource(UploadsPartsResourceBase):
    """``wf.uploads.parts``."""

    def put(
        self,
        upload_id: str,
        index: int | str,
        content: bytes,
        *,
        part_sha256: str | None = None,
        options: RequestOptions | None = None,
    ) -> ApiObject:
        """Sends part ``index`` (zero-based) of a resumable upload. Re-sending a part is safe.

        ``PUT /uploads/{uploadId}/parts/{index}``.
        """
        return ApiObject(self._client.request_json(_part_request(upload_id, index, content, part_sha256), options))


class AsyncUploadsPartsResource(AsyncUploadsPartsResourceBase):
    """``wf.uploads.parts`` (async)."""

    async def put(
        self,
        upload_id: str,
        index: int | str,
        content: bytes,
        *,
        part_sha256: str | None = None,
        options: RequestOptions | None = None,
    ) -> ApiObject:
        """Sends part ``index`` (zero-based) of a resumable upload."""
        raw = await self._client.request_json(_part_request(upload_id, index, content, part_sha256), options)
        return ApiObject(raw)


def _pdf_bytes(file: FileInput) -> bytes:
    resolved = resolve_input(file)
    if isinstance(resolved, DocumentRef):
        raise ValueError("validate takes the PDF file itself")
    stream = resolved.open()
    try:
        return stream.read()
    finally:
        stream.close()
        resolved.close()


class EsignResource(EsignResourceBase):
    """``wf.esign``."""

    def validate(self, file: FileInput, *, options: RequestOptions | None = None) -> ApiObject:
        """Validates the signatures in a PDF. ``POST /esign/validate``."""
        request = Request("POST", "/esign/validate", content=_pdf_bytes(file), headers={"Content-Type": "application/pdf"})
        return ApiObject(self._client.request_json(request, options))


class AsyncEsignResource(AsyncEsignResourceBase):
    """``wf.esign`` (async)."""

    async def validate(self, file: FileInput, *, options: RequestOptions | None = None) -> ApiObject:
        """Validates the signatures in a PDF. ``POST /esign/validate``."""
        content = await anyio.to_thread.run_sync(_pdf_bytes, file)
        request = Request("POST", "/esign/validate", content=content, headers={"Content-Type": "application/pdf"})
        return ApiObject(await self._client.request_json(request, options))


def _secret(explicit: str | Sequence[str] | None, configured: str | None) -> str | Sequence[str]:
    secret = explicit if explicit is not None else configured
    if not secret:
        raise WebhookVerificationError(
            "No signing secret: pass secret= or set WELLFRIEND_WEBHOOK_SECRET (the endpoint's whsec_... secret)"
        )
    return secret


class WebhooksResource(WebhooksResourceBase):
    """``wf.webhooks``: endpoints, deliveries and local signature verification."""

    def verify(
        self,
        payload: bytes | str,
        headers: Mapping[str, str] | Iterable[tuple[str, str]],
        secret: str | Sequence[str] | None = None,
        *,
        tolerance: int = DEFAULT_TOLERANCE_SECONDS,
    ) -> WebhookEvent:
        """Verifies a delivery locally and returns the typed event (same as
        :func:`wellfriend.verify_webhook`). ``secret`` defaults to the client's
        ``webhook_secret`` (env ``WELLFRIEND_WEBHOOK_SECRET``)."""
        return verify_webhook(payload, headers, _secret(secret, self._client.webhook_secret), tolerance=tolerance)


class AsyncWebhooksResource(AsyncWebhooksResourceBase):
    """``wf.webhooks`` (async). ``verify`` is synchronous: it does no I/O."""

    def verify(
        self,
        payload: bytes | str,
        headers: Mapping[str, str] | Iterable[tuple[str, str]],
        secret: str | Sequence[str] | None = None,
        *,
        tolerance: int = DEFAULT_TOLERANCE_SECONDS,
    ) -> WebhookEvent:
        """Verifies a delivery locally and returns the typed event."""
        return verify_webhook(payload, headers, _secret(secret, self._client.webhook_secret), tolerance=tolerance)


class DocumentOperationsResource(DocumentOperationsResourceBase):
    """``wf.document_operations``."""

    def wait(self, operation_id: str, *, timeout: float | None = None) -> ToolResult:
        """Waits for an operation (for example after ``wait=False`` or a
        :class:`WaitTimeoutError`) and returns its result."""
        return ToolResult(self._client, wait_operation_sync(self._client, operation_id, timeout=timeout))


class AsyncDocumentOperationsResource(AsyncDocumentOperationsResourceBase):
    """``wf.document_operations`` (async)."""

    async def wait(self, operation_id: str, *, timeout: float | None = None) -> AsyncToolResult:
        """Waits for an operation and returns its result."""
        return AsyncToolResult(self._client, await wait_operation_async(self._client, operation_id, timeout=timeout))


class WorkflowRunsResource(WorkflowRunsResourceBase):
    """``wf.workflow_runs``."""

    def wait(self, run_id: str, *, timeout: float | None = None) -> ToolResult:
        """Waits for a workflow run and returns the result of its last document step."""
        return wait_run_sync(self._client, run_id, timeout=timeout)


class AsyncWorkflowRunsResource(AsyncWorkflowRunsResourceBase):
    """``wf.workflow_runs`` (async)."""

    async def wait(self, run_id: str, *, timeout: float | None = None) -> AsyncToolResult:
        """Waits for a workflow run and returns the result of its last document step."""
        return await wait_run_async(self._client, run_id, timeout=timeout)


class WorkflowsResource(WorkflowsResourceBase):
    """``wf.workflows``."""

    def define(self, name: str, steps: Sequence[StepInput], *, description: str = "") -> DefinedWorkflow:
        """A reusable, named workflow of tool steps; ``.run(input)`` behaves like a tool.

        The workflow is created and published on first use, and the same name
        and steps always map to the same workflow.
        """
        return DefinedWorkflow(self._client, name, steps, description)


class AsyncWorkflowsResource(AsyncWorkflowsResourceBase):
    """``wf.workflows`` (async)."""

    def define(self, name: str, steps: Sequence[StepInput], *, description: str = "") -> AsyncDefinedWorkflow:
        """A reusable, named workflow of tool steps; ``await .run(input)`` behaves like a tool."""
        return AsyncDefinedWorkflow(self._client, name, steps, description)


def _tool_session_request(
    tool_id: str,
    parent_origin: str,
    preset: Mapping[str, Any] | None,
    locked_parameters: Sequence[str] | None,
    source: Mapping[str, str] | None,
    branding: Mapping[str, str] | None,
    host_reference: str | None,
    ttl_seconds: int | None,
) -> Request:
    body: dict[str, Any] = {"surface": "TOOL", "toolId": tool_id, "parentOrigin": parent_origin}
    for key, value in (
        ("preset", preset),
        ("lockedParameters", list(locked_parameters) if locked_parameters is not None else None),
        ("source", source),
        ("branding", branding),
        ("hostReference", host_reference),
        ("ttlSeconds", ttl_seconds),
    ):
        if value is not None:
            body[key] = value
    return Request("POST", "/embed-sessions", json=body)


def _session(raw: Any) -> ApiObject:
    if isinstance(raw, dict) and isinstance(raw.get("session"), dict):
        return ApiObject(raw["session"])
    return ApiObject(raw if isinstance(raw, dict) else {})


class EmbedSessionsResource(EmbedSessionsResourceBase):
    """``wf.embed_sessions``."""

    def create_tool(
        self,
        tool_id: str,
        parent_origin: str,
        *,
        preset: Mapping[str, Any] | None = None,
        locked_parameters: Sequence[str] | None = None,
        source: Mapping[str, str] | None = None,
        branding: Mapping[str, str] | None = None,
        host_reference: str | None = None,
        ttl_seconds: int | None = None,
        options: RequestOptions | None = None,
    ) -> ApiObject:
        """A TOOL embed session: one tool workspace in your page, charged like the API.

        ``POST /embed-sessions`` with ``surface`` ``TOOL``.
        """
        request = _tool_session_request(tool_id, parent_origin, preset, locked_parameters, source, branding, host_reference, ttl_seconds)
        return _session(self._client.request_json(request, options))


class AsyncEmbedSessionsResource(AsyncEmbedSessionsResourceBase):
    """``wf.embed_sessions`` (async)."""

    async def create_tool(
        self,
        tool_id: str,
        parent_origin: str,
        *,
        preset: Mapping[str, Any] | None = None,
        locked_parameters: Sequence[str] | None = None,
        source: Mapping[str, str] | None = None,
        branding: Mapping[str, str] | None = None,
        host_reference: str | None = None,
        ttl_seconds: int | None = None,
        options: RequestOptions | None = None,
    ) -> ApiObject:
        """A TOOL embed session: one tool workspace in your page, charged like the API."""
        request = _tool_session_request(tool_id, parent_origin, preset, locked_parameters, source, branding, host_reference, ttl_seconds)
        return _session(await self._client.request_json(request, options))
