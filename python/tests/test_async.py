"""The async client has the same surface and behaviour."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from wellfriend import AsyncOperation, AsyncToolResult, AsyncWellfriend, OperationFailedError, ServerError, WaitTimeoutError

from .conftest import PDF, FakeAPI, Seen, document, operation, reply

pytestmark = pytest.mark.anyio

OUTPUT = b"%PDF-1.7 async"


def _flow(api: FakeAPI, *states: str) -> None:
    api.on("POST", "/documents", reply(201, {"document": document()}))
    api.on("POST", "/document-operations", reply(500, {"error": {"code": "X", "message": "x", "referenceId": "r"}}), reply(202, {"operation": operation("queued")}))
    api.on("GET", "/document-operations/WF-JOB-1", *[reply(200, {"operation": operation(s)}) for s in states])
    api.on("GET", "/documents/doc_input1/versions/ver_output1/content", reply(200, OUTPUT, {"ETag": f'"sha256:{hashlib.sha256(OUTPUT).hexdigest()}"'}))


async def test_async_tool_run_with_retry_and_save(awf: AsyncWellfriend, api: FakeAPI, tmp_path: Path) -> None:
    _flow(api, "running", "completed")
    result = await awf.tools.compress_pdf(("in.pdf", PDF), profile="best")
    assert isinstance(result, AsyncToolResult)
    written = await result.save(tmp_path / "out.pdf")
    assert Path(written).read_bytes() == OUTPUT
    assert await result.bytes() == OUTPUT
    first, second = api.requests("POST", "/document-operations")
    assert first.json()["idempotencyKey"] == second.json()["idempotencyKey"]


async def test_async_wait_false_failure_and_timeout(awf: AsyncWellfriend, api: FakeAPI) -> None:
    _flow(api, "running", "failed")
    started = await awf.tools.compress_pdf(("in.pdf", PDF), wait=False)
    assert isinstance(started, AsyncOperation)
    with pytest.raises(OperationFailedError):
        await started.wait()
    api.routes.clear()
    api.on("GET", "/document-operations/WF-JOB-1", reply(200, {"operation": operation("running")}))
    with pytest.raises(WaitTimeoutError):
        await awf.document_operations.wait("WF-JOB-1", timeout=0.05)


async def test_async_pagination(awf: AsyncWellfriend, api: FakeAPI) -> None:
    def page(seen: Seen):  # type: ignore[no-untyped-def]
        if seen.query.get("cursor") == "c2":
            return reply(200, {"items": [document("doc_3")], "nextCursor": None})(seen)
        return reply(200, {"items": [document("doc_1"), document("doc_2")], "nextCursor": "c2"})(seen)

    api.on("GET", "/documents", page)
    first = await awf.documents.list(limit=2)
    assert [d.id for d in first.items] == ["doc_1", "doc_2"]
    assert [d.id async for d in awf.documents.list(limit=2)] == ["doc_1", "doc_2", "doc_3"]


async def test_async_errors_and_upload(awf: AsyncWellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", reply(503, {"error": {"code": "DOWN", "message": "down", "referenceId": "r"}}))
    with pytest.raises(ServerError):
        await awf.usage.get()
    assert len(api.requests("GET", "/usage")) == 3
    api.on("POST", "/documents", reply(201, {"document": document("doc_a")}))
    doc = await awf.documents.create(("a.pdf", PDF))
    assert doc.id == "doc_a" and api.requests("POST", "/documents")[0].body == PDF


async def test_async_pipeline_chains_by_source(awf: AsyncWellfriend, api: FakeAPI) -> None:
    def create(seen: Seen):  # type: ignore[no-untyped-def]
        if "source" in seen.json():
            return reply(202, {"operation": operation("waiting", op_id="WF-JOB-2", tool="rotate-pdf")})(seen)
        return reply(202, {"operation": operation("queued", op_id="WF-JOB-1")})(seen)

    api.on("POST", "/document-operations", create)
    api.on("GET", "/document-operations/WF-JOB-2", reply(200, {"operation": operation("completed", op_id="WF-JOB-2", tool="rotate-pdf")}))
    result = await awf.pipeline(["compress-pdf", ("rotate-pdf", {"angle": 90})]).run("doc_aaaa1")
    assert result.operation.id == "WF-JOB-2"
    assert api.requests("POST", "/document-operations")[1].json()["source"] == {"operationId": "WF-JOB-1"}
