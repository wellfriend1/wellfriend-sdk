"""A scripted local API server for the offline tests."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))  # runnable without installing
from pytest_httpserver import HTTPServer
from werkzeug.wrappers import Request as WRequest
from werkzeug.wrappers import Response as WResponse

import wellfriend._base_client as base_client
import wellfriend._operations as operations
from wellfriend import AsyncWellfriend, Wellfriend

KEY = "wf_v2_test_offline"
ORIGINAL_BACKOFF = base_client.backoff_delay


@dataclass
class Seen:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body)


Responder = Callable[[Seen], WResponse]


def reply(status: int = 200, body: Any = None, headers: dict[str, str] | None = None) -> Responder:
    def respond(_: Seen) -> WResponse:
        if isinstance(body, (bytes, bytearray)):
            return WResponse(bytes(body), status=status, headers=headers or {})
        return WResponse(json.dumps(body if body is not None else {}), status=status, headers=headers, content_type="application/json")

    return respond


def error(status: int, code: str, message: str = "Refused.", **extra: Any) -> Responder:
    envelope = {"error": {"code": code, "message": message, "referenceId": "ref_test", "retryable": status >= 500 or status == 429, **extra}}
    return reply(status, envelope)


@dataclass
class FakeAPI:
    """Routes (method, path regex) to a queue of responders; the last one repeats."""

    server: HTTPServer
    routes: list[tuple[str, re.Pattern[str], list[Responder]]] = field(default_factory=list)
    seen: list[Seen] = field(default_factory=list)

    @property
    def base_url(self) -> str:
        return self.server.url_for("/api/v2")

    def on(self, method: str, path: str, *responders: Responder) -> None:
        self.routes.append((method.upper(), re.compile("^/api/v2" + path + "$"), list(responders)))

    def requests(self, method: str, path: str) -> list[Seen]:
        pattern = re.compile("^/api/v2" + path + "$")
        return [s for s in self.seen if s.method == method.upper() and pattern.match(s.path)]

    def handle(self, request: WRequest) -> WResponse:
        seen = Seen(request.method, request.path, dict(request.args), {k.lower(): v for k, v in request.headers.items()}, request.get_data())
        self.seen.append(seen)
        for method, pattern, responders in self.routes:
            if method == request.method and pattern.match(request.path):
                responder = responders.pop(0) if len(responders) > 1 else responders[0]
                return responder(seen)
        return WResponse(json.dumps({"error": {"code": "NO_ROUTE", "message": f"no route {request.method} {request.path}", "referenceId": "ref_x", "retryable": False}}), status=404, content_type="application/json")


@pytest.fixture(autouse=True)
def fast_retries(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> None:
    if request.node.get_closest_marker("live"):
        return  # live calls keep the real backoff and Retry-After waits
    monkeypatch.setattr(base_client, "backoff_delay", lambda attempt, retry_after=None: 0.0 if retry_after is None else min(retry_after, 0.05))
    monkeypatch.setattr(operations, "POLL_START", 0.01)
    monkeypatch.setattr(operations, "POLL_CAP", 0.02)
    monkeypatch.delenv("WELLFRIEND_API_KEY", raising=False)
    monkeypatch.delenv("WELLFRIEND_BASE_URL", raising=False)
    monkeypatch.delenv("WELLFRIEND_WEBHOOK_SECRET", raising=False)


@pytest.fixture
def api(httpserver: HTTPServer) -> Iterator[FakeAPI]:
    fake = FakeAPI(httpserver)
    httpserver.expect_request(re.compile(".*")).respond_with_handler(fake.handle)
    yield fake


@pytest.fixture
def wf(api: FakeAPI) -> Iterator[Wellfriend]:
    client = Wellfriend(api_key=KEY, base_url=api.base_url, timeout=5)
    yield client
    client.close()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def awf(api: FakeAPI) -> Any:
    client = AsyncWellfriend(api_key=KEY, base_url=api.base_url, timeout=5)
    yield client
    await client.close()


# Canned API objects -----------------------------------------------------------


def document(doc_id: str = "doc_input1", version: str = "ver_input1", title: str = "in.pdf") -> dict[str, Any]:
    return {
        "id": doc_id,
        "title": title,
        "lifecycleState": "READY",
        "currentVersion": {"id": version, "versionNumber": 1, "mimeType": "application/pdf", "sizeBytes": "13264"},
        "createdAt": "2026-11-24T08:11:02.969555606Z",
    }


def operation(state: str, op_id: str = "WF-JOB-1", tool: str = "compress-pdf", **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": op_id,
        "toolId": tool,
        "state": state,
        "documentId": "doc_input1",
        "inputVersionId": "ver_input1",
        "parameters": {},
        "result": {},
        "createdAt": "2026-11-24T08:12:14.014Z",
    }
    if state == "completed":
        body.update(
            outputDocumentId="doc_input1",
            outputVersionId="ver_output1",
            outputKind="version",
            result={"fileName": "compressed.pdf", "mimeType": "application/pdf", "sizeBytes": 9},
        )
    body.update(extra)
    return body


PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF\n"
