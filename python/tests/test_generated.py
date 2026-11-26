"""The generated surface: naming, models and the method manifest."""

from __future__ import annotations

import json
import re
from pathlib import Path

import wellfriend
from wellfriend import ApiObject, Document, Upload, Wellfriend

PACKAGE = Path(wellfriend.__file__).parent
MANIFEST = PACKAGE.parents[1] / "api-manifest.json"


def test_naming_rule_maps_operation_ids_to_snake_case_namespaces() -> None:
    wf = Wellfriend(api_key="k")
    assert callable(wf.documents.list)
    assert callable(wf.document_versions.download)
    assert callable(wf.webhooks.endpoints.rotate_secret)
    assert callable(wf.secure_links.recipients.add)
    assert callable(wf.connectors.import_)
    assert callable(wf.uploads.parts.put)
    assert callable(wf.webhooks.verify) and callable(wf.webhooks.verify_remote)
    assert not hasattr(wf, "document_chains")
    assert not hasattr(wf, "mcp")


def test_manifest_lists_every_operation_without_deprecated_ones() -> None:
    manifest = json.loads(MANIFEST.read_text())
    ids = {entry["operationId"] for entry in manifest["operations"]}
    assert "documents.list" in ids and "document-operations.create" in ids
    assert not any(i.startswith("document-chains.") for i in ids)
    assert "mcp.invoke" not in ids
    assert set(manifest["skippedDeprecated"]) >= {"document-chains.create"}
    assert len(manifest["tools"]) == 49
    assert "pdf-edit" not in {entry["toolId"] for entry in manifest["tools"]}


def test_models_map_camel_case_and_keep_unknown_fields() -> None:
    upload = Upload.from_json({"uploadId": "u1", "status": "uploading", "partSizeBytes": 8388608, "partCount": 3, "brandNew": True})
    assert upload.upload_id == "u1" and upload.part_size_bytes == 8388608
    assert upload.extra == {"brandNew": True} and upload.brand_new is True
    assert upload.to_dict()["uploadId"] == "u1"
    doc = Document.from_json({"id": "doc_1", "currentVersion": {"id": "ver_1", "sizeBytes": "12136"}})
    assert doc.current_version is not None and doc.current_version.size_bytes == 12136
    obj = ApiObject({"nextCursor": None, "items": [{"documentId": "d"}]})
    assert obj.next_cursor is None and obj.items[0].document_id == "d" and obj["items"][0]["documentId"] == "d"


def test_shipped_code_has_no_internal_words() -> None:
    banned = re.compile(r"\b(QF-\d+|parity|legacy|retired|IBM|Cloudflare|Frappe|platform_v2|wellfriend_sdk)\b")
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        hit = banned.search(text)
        assert hit is None, f"{path.name}: {hit.group(0) if hit else ''}"
