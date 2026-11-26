"""Live tests against the real API. Skipped unless WELLFRIEND_API_KEY is set.

Run: WELLFRIEND_API_KEY=wf_v2_test_... WELLFRIEND_FIXTURES=./fixtures pytest -m live -s
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from wellfriend import Document, ToolResult, ValidationError, Wellfriend

pytestmark = pytest.mark.live

FIXTURES = Path(os.environ.get("WELLFRIEND_FIXTURES", "fixtures"))


@pytest.fixture(scope="module")
def live() -> Iterator[Wellfriend]:
    if not os.environ.get("WELLFRIEND_API_KEY"):
        pytest.skip("WELLFRIEND_API_KEY is not set")
    if not FIXTURES.is_dir():
        pytest.skip(f"no fixtures at {FIXTURES}")
    # Test plans allow a few spending requests per minute: ride out 429s.
    client = Wellfriend(max_retries=8, wait_timeout=600)
    yield client
    client.close()


def _is_pdf(path: Path) -> bool:
    data = path.read_bytes()
    return data.startswith(b"%PDF-") and b"%%EOF" in data[-2048:]


def test_compress_a_real_pdf_to_a_smaller_valid_pdf(live: Wellfriend, tmp_path: Path) -> None:
    source = FIXTURES / "attention-is-all-you-need.pdf"
    out = tmp_path / "compressed.pdf"
    result = live.tools.compress_pdf(source, profile="medium")
    written = result.save(out)
    assert written == str(out)
    assert _is_pdf(out)
    before, after = source.stat().st_size, out.stat().st_size
    print(f"\ncompress-pdf: {before} -> {after} bytes ({100 * after / before:.1f}%), operation {result.operation.id}, output {result.outputs[0].filename}")
    assert after < before


def test_an_image_tool(live: Wellfriend, tmp_path: Path) -> None:
    source = FIXTURES / "jpeg-example-flower.jpg"
    result = live.tools.resize_image(source, width=200)
    out = Path(result.save(tmp_path))
    data = out.read_bytes()
    print(f"\nresize-image: {source.stat().st_size} -> {len(data)} bytes, saved as {out.name} ({result.outputs[0].content_type})")
    assert data[:3] == b"\xff\xd8\xff" or data[:8] == b"\x89PNG\r\n\x1a\n" or data[8:12] == b"WEBP"
    assert len(data) < source.stat().st_size


def test_a_two_step_pipeline(live: Wellfriend, tmp_path: Path) -> None:
    source = FIXTURES / "attention-is-all-you-need.pdf"
    pipeline = live.pipeline([("compress-pdf", {"profile": "medium"}), ("rotate-pdf", {"angle": 90})])
    result = pipeline.run(source)
    assert isinstance(result, ToolResult) and result.operation.tool_id == "rotate-pdf"
    out = tmp_path / "pipeline.pdf"
    result.save(out)
    assert _is_pdf(out)
    print(f"\npipeline: compress-pdf -> rotate-pdf, last operation {result.operation.id} {result.operation.state}, source {result.operation.source.to_dict() if result.operation.source else None}, {source.stat().st_size} -> {out.stat().st_size} bytes")


def test_a_list_call_pages(live: Wellfriend) -> None:
    page = live.documents.list(limit=2)
    assert page.items and all(isinstance(d, Document) for d in page.items)
    walked = []
    for document in page:
        walked.append(document.id)
        if len(walked) == 5:
            break
    print(f"\ndocuments.list: first page {len(page.items)} items, next_cursor={'yes' if page.next_cursor else 'no'}, walked {len(walked)} across pages")
    assert len(walked) == len(set(walked))


def test_a_bad_tool_parameter_is_a_validation_error(live: Wellfriend) -> None:
    stored = live.documents.list(limit=1).items[0]
    with pytest.raises(ValidationError) as caught:
        live.tools.run("rotate-pdf", stored, {"angle": "45"})
    print(f"\nbad parameter: {type(caught.value).__name__} {caught.value.status} {caught.value.code}: {caught.value}")
    assert caught.value.status == 400 and caught.value.code == "OPERATION_INPUT_INVALID"
