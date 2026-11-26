"""Tool methods: upload, start, wait (success, failure, timeout) and results."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from wellfriend import Operation, OperationFailedError, ToolResult, WaitTimeoutError, Wellfriend
from wellfriend._generated.tools import TOOL_IDS, TOOL_SPECS

from .conftest import PDF, FakeAPI, document, operation, reply

OUTPUT = b"%PDF-1.7 smaller"


def _flow(api: FakeAPI, *states: str, tool: str = "compress-pdf") -> None:
    api.on("POST", "/documents", reply(201, {"document": document(), "created": True}))
    api.on("POST", "/document-operations", reply(202, {"accepted": True, "operation": operation("queued", tool=tool)}))
    api.on("GET", "/document-operations/WF-JOB-1", *[reply(200, {"operation": operation(s, tool=tool)}) for s in states])
    api.on(
        "GET",
        "/documents/doc_input1/versions/ver_output1/content",
        reply(200, OUTPUT, {"Content-Type": "application/pdf", "ETag": f'"sha256:{hashlib.sha256(OUTPUT).hexdigest()}"'}),
    )


def test_compress_pdf_in_one_line(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    source = tmp_path / "in.pdf"
    source.write_bytes(PDF)
    _flow(api, "queued", "running", "completed")
    written = wf.tools.compress_pdf(source, profile="medium", fast_web_view=True).save(tmp_path / "out.pdf")
    assert Path(written).read_bytes() == OUTPUT
    body = api.requests("POST", "/document-operations")[0].json()
    assert body["toolId"] == "compress-pdf"
    assert body["documentId"] == "doc_input1" and body["versionId"] == "ver_input1"
    assert body["parameters"] == {"profile": "medium", "fastWebView": True}
    assert len(api.requests("GET", "/document-operations/WF-JOB-1")) == 3


def test_tool_result_is_typed(wf: Wellfriend, api: FakeAPI) -> None:
    _flow(api, "completed")
    result = wf.tools.compress_pdf(("in.pdf", PDF))
    assert isinstance(result, ToolResult)
    assert result.operation.state == "completed" and result.operation.tool_id == "compress-pdf"
    [output] = result.outputs
    assert (output.document_id, output.version_id, output.filename, output.content_type, output.size_bytes) == (
        "doc_input1",
        "ver_output1",
        "compressed.pdf",
        "application/pdf",
        9,
    )
    assert result.bytes() == OUTPUT
    assert b"".join(result.stream(5)) == OUTPUT
    assert result.usage is None


def test_save_into_a_directory_uses_the_output_name(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    _flow(api, "completed")
    assert wf.tools.compress_pdf(("in.pdf", PDF)).save(tmp_path) == str(tmp_path / "compressed.pdf")


def test_a_failed_operation_raises_with_its_code(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/documents", reply(201, {"document": document()}))
    api.on("POST", "/document-operations", reply(202, {"operation": operation("queued")}))
    api.on(
        "GET",
        "/document-operations/WF-JOB-1",
        reply(200, {"operation": operation("running")}),
        reply(200, {"operation": operation("failed", errorCode="PDF_ENCRYPTED", errorMessage="The PDF needs a password.")}),
    )
    with pytest.raises(OperationFailedError) as caught:
        wf.tools.compress_pdf(("in.pdf", PDF))
    assert caught.value.code == "PDF_ENCRYPTED"
    assert "The PDF needs a password." in str(caught.value)
    assert caught.value.operation.state == "failed"


def test_waiting_past_the_limit_raises_wait_timeout_with_the_operation_id(wf: Wellfriend, api: FakeAPI) -> None:
    _flow(api, "running")
    with pytest.raises(WaitTimeoutError) as caught:
        wf.tools.compress_pdf(("in.pdf", PDF), wait_timeout=0.05)
    assert caught.value.operation_id == "WF-JOB-1"


def test_wait_false_returns_the_operation_and_wait_resumes(wf: Wellfriend, api: FakeAPI) -> None:
    _flow(api, "running", "completed")
    started = wf.tools.compress_pdf(("in.pdf", PDF), wait=False)
    assert isinstance(started, Operation) and started.state == "queued" and not started.done
    result = started.wait()
    assert result.outputs[0].version_id == "ver_output1"
    again = wf.document_operations.wait("WF-JOB-1")
    assert again.operation.succeeded


def test_merge_takes_a_list_and_sends_further_inputs(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/document-operations", reply(202, {"operation": operation("completed", tool="merge-pdf")}))
    result = wf.tools.merge_pdf(["doc_aaaa1", "doc_bbbb2", "doc_cccc3"], file_rotations="0,90,0")
    body = api.requests("POST", "/document-operations")[0].json()
    assert body["documentId"] == "doc_aaaa1"
    assert body["inputs"] == [{"documentId": "doc_bbbb2"}, {"documentId": "doc_cccc3"}]
    assert body["parameters"] == {"fileRotations": "0,90,0"}
    assert result.operation.tool_id == "merge-pdf"


def test_merge_refuses_a_single_file_before_any_request(wf: Wellfriend, api: FakeAPI) -> None:
    with pytest.raises(ValueError, match="2 to 30"):
        wf.tools.merge_pdf(["doc_aaaa1"])
    assert api.seen == []


def test_run_by_id_with_snake_or_camel_params_and_number_choices(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/document-operations", reply(202, {"operation": operation("completed", tool="rotate-pdf")}))
    wf.tools.run("rotate_pdf", "doc_aaaa1", {"angle": 90, "pageMode": "all"})
    wf.tools.rotate_pdf("doc_aaaa1", angle=180, page_mode="all")
    first, second = (s.json() for s in api.requests("POST", "/document-operations"))
    assert first["toolId"] == "rotate-pdf" and first["parameters"] == {"angle": "90", "pageMode": "all"}
    assert second["parameters"] == {"angle": "180", "pageMode": "all"}


def test_asset_files_are_uploaded_and_referenced(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/documents", reply(201, {"document": document("doc_logo", "ver_logo", "logo.png")}))
    api.on("POST", "/document-operations", reply(202, {"operation": operation("completed", tool="add-watermark")}))
    wf.tools.add_watermark("doc_aaaa1", type="image", watermark_image=("logo.png", b"\x89PNG\r\n\x1a\nxx"))
    body = api.requests("POST", "/document-operations")[0].json()
    assert body["assets"] == {"watermarkImage": {"documentId": "doc_logo", "versionId": "ver_logo"}}
    assert body["parameters"] == {"type": "image"}


def test_a_result_feeds_the_next_tool_without_downloading(wf: Wellfriend, api: FakeAPI) -> None:
    _flow(api, "completed")
    first = wf.tools.compress_pdf(("in.pdf", PDF))
    api.on("POST", "/document-operations", reply(202, {"operation": operation("completed", op_id="WF-JOB-2", tool="ocr-pdf")}))
    wf.tools.ocr_pdf(first)
    body = api.requests("POST", "/document-operations")[-1].json()
    assert body["documentId"] == "doc_input1" and body["versionId"] == "ver_output1"


def test_a_user_idempotency_key_derives_the_upload_keys(wf: Wellfriend, api: FakeAPI) -> None:
    _flow(api, "completed")
    wf.tools.compress_pdf(("in.pdf", PDF), options={"idempotency_key": "invoice-77-compress"})
    assert api.requests("POST", "/documents")[0].headers["idempotency-key"] == "invoice-77-compress:input-0"
    assert api.requests("POST", "/document-operations")[0].json()["idempotencyKey"] == "invoice-77-compress"


def test_every_catalog_tool_has_a_method() -> None:
    assert "compress-pdf" in TOOL_IDS and "merge-pdf" in TOOL_IDS and "pdf-edit" not in TOOL_IDS
    tools = Wellfriend(api_key="k").tools
    for tool_id in TOOL_IDS:
        assert callable(getattr(tools, tool_id.replace("-", "_")))
    assert len(TOOL_IDS) == 49
    assert TOOL_SPECS["merge-pdf"].max_files == 30 and TOOL_SPECS["merge-pdf"].min_files == 2
    assert TOOL_SPECS["sign-pdf"].assets["certificateFile"] == "inline"


def test_quote_is_typed(wf: Wellfriend, api: FakeAPI) -> None:
    api.on(
        "POST",
        "/quote",
        reply(200, {"quote": {"kind": "operation", "operation": "document-operations.create", "requestUnits": 1, "credits": 0, "steps": [{"id": "step-1", "toolId": "compress-pdf", "pages": None, "requestUnits": 1, "credits": 0, "pricing": "flat"}], "transfers": {"upload": {"operation": "documents.create", "requestUnits": 1}, "download": {"operation": "document-versions.download", "requestUnits": 1}}, "withTransfers": {"requestUnits": 3, "credits": 0}, "ocrCreditRule": None, "notes": ["n"]}}),
    )
    quote = wf.quote("compress_pdf", {"profile": "medium"}, pages=12)
    assert quote.request_units == 1 and quote.with_transfers is not None and quote.with_transfers.request_units == 3
    assert quote.steps is not None and quote.steps[0].tool_id == "compress-pdf"
    assert quote.transfers is not None and quote.transfers.upload is not None and quote.transfers.upload.request_units == 1
    assert api.seen[0].json() == {"toolId": "compress-pdf", "parameters": {"profile": "medium"}, "file": {"pages": 12}}
