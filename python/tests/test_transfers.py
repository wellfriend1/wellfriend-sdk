"""Direct and chunked uploads, streaming downloads."""

from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path

import pytest

import wellfriend._transfers as transfers
from wellfriend import ConnectionError, File, Wellfriend

from .conftest import PDF, FakeAPI, document, reply


def test_direct_upload_streams_the_file_with_its_own_content_type(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    image = tmp_path / "photo.png"
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 100)
    api.on("POST", "/documents", reply(201, {"document": document("doc_png", "ver_png", "photo.png"), "created": True}))
    doc = wf.documents.create(image, title="Holiday")
    assert doc.id == "doc_png" and doc.current_version is not None and doc.current_version.size_bytes == 13264
    sent = api.requests("POST", "/documents")[0]
    assert sent.headers["content-type"] == "image/png"
    assert sent.headers["x-wellfriend-filename"] == "photo.png"
    assert sent.headers["x-wellfriend-title"] == "Holiday"
    assert sent.headers["content-length"] == str(108)
    assert "transfer-encoding" not in sent.headers
    assert sent.headers["idempotency-key"].startswith("sdk-")
    assert sent.body == image.read_bytes()


def test_bytes_without_a_name_are_sniffed(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/documents", reply(201, {"document": document()}))
    wf.documents.create(PDF)
    sent = api.seen[0]
    assert sent.headers["content-type"] == "application/pdf"
    assert sent.headers["x-wellfriend-filename"] == "upload.pdf"


def test_a_one_way_stream_is_spooled_and_named(wf: Wellfriend, api: FakeAPI) -> None:
    class OneWay(io.RawIOBase):
        def __init__(self) -> None:
            self.inner = io.BytesIO(b"col1,col2\n1,2\n")

        def readable(self) -> bool:
            return True

        def seekable(self) -> bool:
            return False

        def readinto(self, buffer: bytearray) -> int:  # type: ignore[override]
            data = self.inner.read(len(buffer))
            buffer[: len(data)] = data
            return len(data)

    api.on("POST", "/documents", reply(201, {"document": document()}))
    wf.documents.create(File(OneWay(), "table.csv"))
    assert api.seen[0].headers["content-type"] == "text/csv"
    assert api.seen[0].body == b"col1,col2\n1,2\n"


def test_a_retried_direct_upload_resends_the_whole_body_with_the_same_key(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/documents", reply(503, {"error": {"code": "BUSY", "message": "busy", "referenceId": "r"}}), reply(201, {"document": document()}))
    wf.documents.create(("in.pdf", PDF))
    first, second = api.requests("POST", "/documents")
    assert first.body == second.body == PDF
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"]


def test_large_files_use_the_resumable_upload_with_parts_retried_alone(
    wf: Wellfriend, api: FakeAPI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transfers, "DIRECT_UPLOAD_LIMIT", 10)
    data = bytes(range(20))
    path = tmp_path / "big.pdf"
    path.write_bytes(data)
    session = {
        "uploadId": "upload_1",
        "status": "uploading",
        "filename": "big.pdf",
        "contentType": "application/pdf",
        "sizeBytes": 20,
        "partSizeBytes": 8,
        "partCount": 3,
        "receivedParts": [],
        "expiresAt": "2026-11-25T08:13:04.722Z",
    }
    api.on("POST", "/uploads", reply(201, session))
    api.on("PUT", "/uploads/upload_1/parts/0", reply(200, {"partIndex": 0}))
    api.on("PUT", "/uploads/upload_1/parts/1", reply(503, {"error": {"code": "BUSY", "message": "b", "referenceId": "r"}}), reply(200, {"partIndex": 1}))
    api.on("PUT", "/uploads/upload_1/parts/2", reply(200, {"partIndex": 2}))
    api.on("POST", "/uploads/upload_1/complete", reply(201, {"document": document("doc_big", "ver_big", "big.pdf"), "created": True}))
    doc = wf.documents.upload(path)
    assert doc.id == "doc_big"
    created = api.requests("POST", "/uploads")[0].json()
    assert created == {"filename": "big.pdf", "contentType": "application/pdf", "sizeBytes": 20, "sha256": hashlib.sha256(data).hexdigest()}
    assert api.requests("POST", "/uploads")[0].headers["idempotency-key"]
    bodies = {s.path.rsplit("/", 1)[1]: s for s in api.seen if s.method == "PUT"}
    assert bodies["0"].body == data[:8] and bodies["1"].body == data[8:16] and bodies["2"].body == data[16:]
    assert bodies["2"].headers["x-part-sha256"] == hashlib.sha256(data[16:]).hexdigest()
    assert len(api.requests("PUT", "/uploads/upload_1/parts/1")) == 2


def test_a_resumable_upload_skips_received_parts_and_polls_assembly(
    wf: Wellfriend, api: FakeAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(transfers, "DIRECT_UPLOAD_LIMIT", 4)
    session = {"uploadId": "upload_2", "status": "uploading", "partSizeBytes": 8, "partCount": 2, "receivedParts": [0], "sizeBytes": 12}
    api.on("POST", "/uploads", reply(200, session))
    api.on("PUT", "/uploads/upload_2/parts/1", reply(200, {}))
    api.on("POST", "/uploads/upload_2/complete", reply(202, {**session, "status": "processing", "receivedParts": [0, 1]}))
    api.on("GET", "/uploads/upload_2", reply(200, {**session, "status": "processing"}), reply(200, {**session, "status": "completed", "documentId": "doc_2"}))
    api.on("GET", "/documents/doc_2", reply(200, document("doc_2")))
    doc = wf.documents.create(("scan.pdf", b"%PDF" + b"0" * 8), options={"idempotency_key": "resume-me-123"})
    assert doc.id == "doc_2"
    assert [s.path for s in api.seen if s.method == "PUT"] == ["/api/v2/uploads/upload_2/parts/1"]
    assert api.requests("POST", "/uploads")[0].headers["idempotency-key"] == "resume-me-123"


def test_an_already_stored_file_completes_at_once(wf: Wellfriend, api: FakeAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(transfers, "DIRECT_UPLOAD_LIMIT", 4)
    api.on("POST", "/uploads", reply(201, {"uploadId": "upload_3", "status": "completed", "documentId": "doc_dup"}))
    api.on("GET", "/documents/doc_dup", reply(200, document("doc_dup")))
    assert wf.documents.create(("a.pdf", PDF)).id == "doc_dup"
    assert not [s for s in api.seen if s.method == "PUT"]


def test_a_non_ascii_name_uses_the_resumable_upload(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/uploads", reply(201, {"uploadId": "upload_4", "status": "completed", "documentId": "doc_u"}))
    api.on("GET", "/documents/doc_u", reply(200, document("doc_u")))
    wf.documents.create(("résumé.pdf", PDF))
    assert api.requests("POST", "/uploads")[0].json()["filename"] == "résumé.pdf"


CONTENT = b"%PDF-1.7 output bytes"


def _download_route(api: FakeAPI, etag: str | None = None) -> None:
    headers = {
        "Content-Type": "application/pdf",
        "Content-Disposition": "attachment; filename=\"report.pdf\"; filename*=UTF-8''r%C3%A9port.pdf",
        "ETag": etag or f'"sha256:{hashlib.sha256(CONTENT).hexdigest()}"',
    }
    api.on("GET", "/documents/doc_1/versions/ver_1/content", reply(200, CONTENT, headers))


def test_download_streams_to_a_directory_with_the_server_file_name(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    _download_route(api)
    written = wf.document_versions.download("doc_1", "ver_1").save(tmp_path)
    assert written == str(tmp_path / "réport.pdf")
    assert Path(written).read_bytes() == CONTENT
    assert [p.name for p in tmp_path.iterdir()] == ["réport.pdf"]


def test_download_to_a_file_path_and_to_memory(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    _download_route(api)
    target = tmp_path / "nested" / "out.pdf"
    assert wf.document_versions.download("doc_1", "ver_1").save(target) == str(target)
    assert target.read_bytes() == CONTENT
    assert wf.document_versions.download("doc_1", "ver_1").read() == CONTENT
    assert b"".join(wf.document_versions.download("doc_1", "ver_1").iter_bytes(4)) == CONTENT


def test_a_corrupted_download_is_retried_then_refused_and_leaves_no_file(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    _download_route(api, etag='"sha256:' + "0" * 64 + '"')
    with pytest.raises(ConnectionError):
        wf.document_versions.download("doc_1", "ver_1").save(tmp_path / "out.pdf")
    assert os.listdir(tmp_path) == []
    assert len(api.requests("GET", "/documents/doc_1/versions/ver_1/content")) == 3


def test_documents_download_reads_the_current_version(wf: Wellfriend, api: FakeAPI, tmp_path: Path) -> None:
    _download_route(api)
    api.on("GET", "/documents/doc_1", reply(200, document("doc_1", "ver_1")))
    assert Path(wf.documents.download("doc_1").save(tmp_path / "x.pdf")).read_bytes() == CONTENT
