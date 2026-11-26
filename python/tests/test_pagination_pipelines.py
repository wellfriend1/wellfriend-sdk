"""Auto-paging lists and pipelines chained by source operation."""

from __future__ import annotations

from typing import Any

import pytest

from wellfriend import Document, OperationFailedError, Step, ToolResult, Wellfriend, WorkflowRun
from wellfriend._pipelines import build_graph, normalize_steps

from .conftest import FakeAPI, Seen, document, operation, reply


def test_list_pages_through_every_item(wf: Wellfriend, api: FakeAPI) -> None:
    def page(seen: Seen):  # type: ignore[no-untyped-def]
        cursor = seen.query.get("cursor")
        if cursor is None:
            return reply(200, {"items": [document("doc_1"), document("doc_2")], "nextCursor": "c2"})(seen)
        if cursor == "c2":
            return reply(200, {"items": [document("doc_3")], "nextCursor": None})(seen)
        raise AssertionError(cursor)

    api.on("GET", "/documents", page)
    first = wf.documents.list(limit=2, q="report")
    assert [d.id for d in first.items] == ["doc_1", "doc_2"] and first.has_next_page()
    assert all(isinstance(d, Document) for d in first.items)
    assert [d.id for d in first] == ["doc_1", "doc_2", "doc_3"]
    assert [len(p.items) for p in first.iter_pages()] == [2, 1]
    assert api.seen[0].query == {"limit": "2", "q": "report"}
    assert api.seen[1].query == {"limit": "2", "q": "report", "cursor": "c2"}


def test_a_list_without_cursor_is_one_page(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/workflows", reply(200, {"items": [{"id": "wf_1", "name": "a"}]}))
    page = wf.workflows.list()
    assert [w.id for w in page] == ["wf_1"] and not page.has_next_page() and page.next_page() is None


STEPS = ["compress-pdf", ("rotate-pdf", {"angle": 90, "page_mode": "all"})]


def test_pipeline_steps_are_checked_client_side() -> None:
    assert normalize_steps(STEPS) == [
        {"toolId": "compress-pdf", "parameters": {}},
        {"toolId": "rotate-pdf", "parameters": {"angle": "90", "pageMode": "all"}},
    ]
    assert normalize_steps([Step("compress_pdf")]) == [{"toolId": "compress-pdf", "parameters": {}}]
    assert normalize_steps([{"tool": "ocr-pdf", "params": {"languages": "eng"}}]) == [{"toolId": "ocr-pdf", "parameters": {"languages": "eng"}}]
    with pytest.raises(ValueError, match="at most 10 steps"):
        normalize_steps(["compress-pdf"] * 11)
    with pytest.raises(ValueError, match="at least one"):
        normalize_steps([])
    with pytest.raises(ValueError, match="several files"):
        normalize_steps(["merge-pdf"])


def _chain(api: FakeAPI) -> None:
    api.on("POST", "/documents", reply(201, {"document": document()}))

    def create(seen: Seen):  # type: ignore[no-untyped-def]
        body = seen.json()
        if "source" in body:
            return reply(202, {"operation": operation("waiting", op_id="WF-JOB-2", tool=body["toolId"])})(seen)
        return reply(202, {"operation": operation("queued", op_id="WF-JOB-1", tool=body["toolId"])})(seen)

    api.on("POST", "/document-operations", create)


def test_pipeline_uploads_once_chains_by_source_and_waits_on_the_last_step(wf: Wellfriend, api: FakeAPI) -> None:
    _chain(api)
    api.on(
        "GET",
        "/document-operations/WF-JOB-2",
        reply(200, {"operation": operation("waiting", op_id="WF-JOB-2", tool="rotate-pdf")}),
        reply(200, {"operation": operation("completed", op_id="WF-JOB-2", tool="rotate-pdf", outputVersionId="ver_final")}),
    )
    result = wf.pipeline(STEPS).run(("in.pdf", b"%PDF-1.4"), options={"idempotency_key": "order-42-pipeline"})
    assert isinstance(result, ToolResult)
    assert result.operation.id == "WF-JOB-2" and result.outputs[0].version_id == "ver_final"
    assert len(api.requests("POST", "/documents")) == 1
    assert api.requests("POST", "/documents")[0].headers["idempotency-key"] == "order-42-pipeline:input"
    first, second = (s.json() for s in api.requests("POST", "/document-operations"))
    assert first == {"toolId": "compress-pdf", "documentId": "doc_input1", "versionId": "ver_input1", "idempotencyKey": "order-42-pipeline:step-1"}
    assert second == {"toolId": "rotate-pdf", "source": {"operationId": "WF-JOB-1"}, "parameters": {"angle": "90", "pageMode": "all"}, "idempotencyKey": "order-42-pipeline:step-2"}
    assert not api.requests("GET", "/document-operations/WF-JOB-1")  # only the last step is polled
    assert not api.requests("POST", "/workflows")


def test_a_failed_step_is_named(wf: Wellfriend, api: FakeAPI) -> None:
    _chain(api)
    api.on("GET", "/document-operations/WF-JOB-2", reply(200, {"operation": operation("failed", op_id="WF-JOB-2", tool="rotate-pdf", errorCode="SOURCE_FAILED")}))
    api.on("GET", "/document-operations/WF-JOB-1", reply(200, {"operation": operation("failed", op_id="WF-JOB-1", errorCode="PDF_ENCRYPTED", errorMessage="The PDF needs a password.")}))
    with pytest.raises(OperationFailedError) as caught:
        wf.pipeline(STEPS).run("doc_aaaa1")
    assert caught.value.code == "PDF_ENCRYPTED"
    assert str(caught.value).startswith("Pipeline step 1 (compress-pdf) failed: The PDF needs a password.")
    assert caught.value.operation.id == "WF-JOB-1"


def test_a_failed_last_step_is_named(wf: Wellfriend, api: FakeAPI) -> None:
    _chain(api)
    api.on("GET", "/document-operations/WF-JOB-2", reply(200, {"operation": operation("failed", op_id="WF-JOB-2", tool="rotate-pdf", errorCode="OPERATION_INPUT_INVALID")}))
    api.on("GET", "/document-operations/WF-JOB-1", reply(200, {"operation": operation("completed", op_id="WF-JOB-1")}))
    with pytest.raises(OperationFailedError, match=r"^Pipeline step 2 \(rotate-pdf\) failed"):
        wf.pipeline(STEPS).run("doc_aaaa1")


def test_wait_false_returns_the_last_operation(wf: Wellfriend, api: FakeAPI) -> None:
    _chain(api)
    started = wf.pipeline(STEPS).run("doc_aaaa1", wait=False)
    assert started.id == "WF-JOB-2" and started.state == "waiting"
    assert api.requests("POST", "/document-operations")[0].json()["idempotencyKey"].endswith(":step-1")


def test_defined_workflows_are_named_and_reusable(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/workflows", reply(200, {"workflow": {"id": "wf_named", "status": "PUBLISHED"}}))
    api.on("POST", "/workflows/wf_named/runs", reply(202, {"run": {"id": "wfrun_9", "state": "RUNNING"}}))
    flow = wf.workflows.define("Shrink and rotate", STEPS)
    assert flow.workflow_id == "wf_named"
    run = flow.run("doc_aaaa1", wait=False)
    assert isinstance(run, WorkflowRun) and run.id == "wfrun_9"
    body = api.requests("POST", "/workflows")[0].json()
    assert body["name"] == "Shrink and rotate" and body["idempotencyKey"].startswith("sdk-workflow-")
    assert body["graph"] == build_graph(normalize_steps(STEPS))


def _workflow_run(output: dict, steps: list[dict]) -> dict:  # type: ignore[type-arg]
    return {"run": {"id": "wfrun_9", "workflowId": "wf_named", "state": "SUCCEEDED", "input": {"documentId": "doc_aaaa1"}, "output": output, "steps": steps}}


def _step(node: str, output: dict, completed: str) -> dict:  # type: ignore[type-arg]
    return {"id": f"wfstep_{node}", "nodeId": node, "nodeType": "action", "action": "document-operations.create", "state": "SUCCEEDED", "output": output, "completedAt": completed}


# What the server stores. Each step's output is the public operation view of its job;
# the run output names the result document and holds every step's output.
_STEP1 = operation("completed", op_id="WF-JOB-1", outputVersionId="ver_step1")
_STEP2 = operation("completed", op_id="WF-JOB-2", tool="rotate-pdf", inputVersionId="ver_step1", outputVersionId="ver_step2")
_RUN_STEPS = [_step("step1", _STEP1, "2026-11-24T08:12:15Z"), _step("step2", _STEP2, "2026-11-24T08:12:16Z"), {"id": "wfstep_done", "nodeId": "done", "nodeType": "completion", "state": "SUCCEEDED", "output": {"completed": True}}]
_RUN_OUTPUT = {"outputDocumentId": "doc_input1", "outputVersionId": "ver_step2", "operationId": "WF-JOB-2", "steps": {"step1": _STEP1, "step2": _STEP2}}


def test_a_defined_workflow_run_returns_the_result_the_run_output_names(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/workflows", reply(200, {"workflow": {"id": "wf_named", "status": "PUBLISHED"}}))
    api.on("POST", "/workflows/wf_named/runs", reply(202, {"run": {"id": "wfrun_9", "state": "RUNNING"}}))
    api.on("GET", "/workflow-runs/wfrun_9", reply(200, _workflow_run(_RUN_OUTPUT, _RUN_STEPS)))
    api.on("GET", "/document-operations/WF-JOB-2", reply(200, {"operation": _STEP2}))
    result = wf.workflows.define("Shrink and rotate", STEPS).run("doc_aaaa1")
    assert isinstance(result, ToolResult)
    assert result.operation.id == "WF-JOB-2"
    assert result.outputs[0].document_id == "doc_input1" and result.outputs[0].version_id == "ver_step2"
    assert result.run is not None and result.run.id == "wfrun_9"
    assert not api.requests("GET", "/document-operations/WF-JOB-1")


def test_a_run_without_a_named_result_falls_back_to_the_last_step_operation(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/workflows", reply(200, {"workflow": {"id": "wf_named", "status": "PUBLISHED"}}))
    api.on("POST", "/workflows/wf_named/runs", reply(202, {"run": {"id": "wfrun_9", "state": "RUNNING"}}))
    api.on("GET", "/workflow-runs/wfrun_9", reply(200, _workflow_run({"steps": {"step1": _STEP1, "step2": _STEP2}}, _RUN_STEPS)))
    api.on("GET", "/document-operations/WF-JOB-2", reply(200, {"operation": _STEP2}))
    result = wf.workflows.define("Shrink and rotate", STEPS).run("doc_aaaa1")
    assert result.operation.id == "WF-JOB-2" and result.outputs[0].version_id == "ver_step2"


@pytest.mark.anyio
async def test_an_async_defined_workflow_run_returns_the_named_result(awf: Any, api: FakeAPI) -> None:
    api.on("POST", "/workflows", reply(200, {"workflow": {"id": "wf_named", "status": "PUBLISHED"}}))
    api.on("POST", "/workflows/wf_named/runs", reply(202, {"run": {"id": "wfrun_9", "state": "RUNNING"}}))
    api.on("GET", "/workflow-runs/wfrun_9", reply(200, _workflow_run(_RUN_OUTPUT, _RUN_STEPS)))
    api.on("GET", "/document-operations/WF-JOB-2", reply(200, {"operation": _STEP2}))
    result = await awf.workflows.define("Shrink and rotate", STEPS).run("doc_aaaa1")
    assert result.operation.id == "WF-JOB-2" and result.outputs[0].version_id == "ver_step2"
