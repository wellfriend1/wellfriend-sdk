"""Configuration, headers, retries, idempotency and the error tree."""

from __future__ import annotations

import socket
import time

import httpx
import pytest

import wellfriend
from wellfriend import (
    APIError,
    AuthenticationError,
    BadRequestError,
    ConflictError,
    NotFoundError,
    PermissionDeniedError,
    RateLimitError,
    ServerError,
    ValidationError,
    Wellfriend,
)
from wellfriend._base_client import BACKOFF_CAP, user_agent

from .conftest import KEY, FakeAPI, error, operation, reply


def test_missing_key_fails_at_first_request_with_where_to_create_one(api: FakeAPI) -> None:
    client = Wellfriend(base_url=api.base_url)
    with pytest.raises(AuthenticationError) as caught:
        client.documents.list()
    assert "https://wellfriend.dev/dashboard/developer-api/keys" in str(caught.value)
    assert caught.value.code == "API_KEY_MISSING"
    assert api.seen == []


def test_key_and_base_url_come_from_the_environment(api: FakeAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WELLFRIEND_API_KEY", "wf_v2_test_env")
    monkeypatch.setenv("WELLFRIEND_BASE_URL", api.base_url + "/")
    api.on("GET", "/documents", reply(200, {"items": [], "nextCursor": None}))
    client = Wellfriend()
    client.documents.list()
    assert api.seen[0].headers["authorization"] == "Bearer wf_v2_test_env"
    assert client.base_url == api.base_url


def test_plain_http_is_refused_except_for_loopback_hosts() -> None:
    with pytest.raises(ValueError, match="https"):
        Wellfriend(api_key="k", base_url="http://wellfriend.dev/api/v2")
    assert Wellfriend(api_key="k", base_url="http://127.0.0.1:8091/api/v2").base_url.startswith("http://127.0.0.1")


def test_redirects_are_not_followed(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", reply(302, {}, {"Location": "https://elsewhere.example/steal"}))
    with pytest.raises(APIError) as caught:
        wf.usage.get()
    assert caught.value.status == 302


def test_default_base_url() -> None:
    assert Wellfriend(api_key="k").base_url == "https://wellfriend.dev/api/v2"


def test_every_request_sends_the_sdk_user_agent(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/capabilities", reply(200, {"items": []}))
    wf.platform.capabilities.list()
    headers = api.seen[0].headers
    assert headers["user-agent"].startswith(f"wellfriend-sdk-python/{wellfriend.__version__} python/")
    assert headers["user-agent"] == user_agent()
    assert headers["authorization"] == f"Bearer {KEY}"


def test_reads_are_retried_on_5xx_and_then_succeed(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/documents/doc_1", error(503, "UNAVAILABLE"), error(502, "BAD_GATEWAY"), reply(200, {"id": "doc_1", "title": "a.pdf"}))
    document = wf.documents.get("doc_1")
    assert document.id == "doc_1" and document.title == "a.pdf"
    assert len(api.requests("GET", "/documents/doc_1")) == 3


def test_edge_timeouts_are_retried(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", reply(524, b"<html>origin timeout</html>"), reply(522, b""), reply(200, {"units": 1}))
    assert wf.usage.get().units == 1
    assert len(api.requests("GET", "/usage")) == 3


def test_retries_stop_after_max_retries(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/documents/doc_1", error(500, "BROKEN"))
    with pytest.raises(ServerError) as caught:
        wf.documents.get("doc_1")
    assert len(api.requests("GET", "/documents/doc_1")) == 3  # 1 + max_retries (2)
    assert caught.value.status == 500


def test_a_keyed_write_reuses_one_idempotency_key_across_retries(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/document-operations", error(500, "OPERATION_CREATE_FAILED"), reply(202, {"accepted": True, "operation": operation("queued")}))
    op = wf.document_operations.create(tool_id="compress-pdf", document_id="doc_1", parameters={"profile": "medium"})
    assert op.id == "WF-JOB-1" and op.state == "queued"
    first, second = api.requests("POST", "/document-operations")
    assert first.json()["idempotencyKey"] == second.json()["idempotencyKey"]
    assert first.headers["idempotency-key"] == second.headers["idempotency-key"] == first.json()["idempotencyKey"]
    assert first.json()["toolId"] == "compress-pdf" and first.json()["documentId"] == "doc_1"


def test_an_explicit_idempotency_key_is_used(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/document-operations", reply(202, {"operation": operation("queued")}))
    wf.document_operations.create(tool_id="rotate-pdf", document_id="doc_1", options={"idempotency_key": "order-1234-rotate"})
    assert api.seen[0].json()["idempotencyKey"] == "order-1234-rotate"


def test_an_unkeyed_write_is_not_retried(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/keys", error(500, "KEY_CREATE_FAILED"))
    with pytest.raises(ServerError):
        wf.keys.create(name="ci", scopes=["documents.read"], expires_in_days=30)
    assert len(api.requests("POST", "/keys")) == 1
    assert "idempotency-key" not in api.seen[0].headers


def test_429_honours_retry_after_and_reports_it(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", error(429, "RATE_LIMITED", details={"retryAfterSeconds": 10}))
    with pytest.raises(RateLimitError) as caught:
        wf.usage.get()
    assert caught.value.retry_after == 10.0
    assert len(api.requests("GET", "/usage")) == 3


def test_an_exhausted_balance_429_is_not_retried(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", reply(429, {"error": {"code": "REQUEST_UNITS_EXHAUSTED", "message": "The balance is exhausted.", "referenceId": "r", "retryable": False}}))
    with pytest.raises(RateLimitError) as caught:
        wf.usage.get()
    assert caught.value.retryable is False
    assert len(api.requests("GET", "/usage")) == 1


def test_retry_after_header_is_used(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", reply(429, {"error": {"code": "RATE_LIMITED", "message": "slow", "referenceId": "r"}}, {"Retry-After": "0"}), reply(200, {"requestUnits": 1}))
    assert wf.usage.get().request_units == 1


@pytest.mark.parametrize(
    ("status", "code", "cls"),
    [
        (400, "REQUEST_MALFORMED", BadRequestError),
        (400, "OPERATION_INPUT_INVALID", ValidationError),
        (422, "OPERATION_UNSUPPORTED", ValidationError),
        (401, "AUTHENTICATION_REQUIRED", AuthenticationError),
        (403, "API_KEY_TOOL_NOT_ALLOWED", PermissionDeniedError),
        (404, "OPERATION_NOT_FOUND", NotFoundError),
        (409, "WORKFLOW_RUN_TERMINAL", ConflictError),
        (418, "TEAPOT", APIError),
    ],
)
def test_error_statuses_map_to_the_error_tree(wf: Wellfriend, api: FakeAPI, status: int, code: str, cls: type[APIError]) -> None:
    api.on("GET", "/document-operations/op_1", error(status, code, "The thing failed."))
    with pytest.raises(cls) as caught:
        wf.document_operations.get("op_1")
    assert type(caught.value) is cls
    assert caught.value.status == status and caught.value.code == code
    assert caught.value.reference_id == "ref_test"
    assert str(caught.value) == "The thing failed. (reference ref_test)"
    assert isinstance(caught.value, wellfriend.WellfriendError)


def test_validation_errors_are_bad_requests() -> None:
    assert issubclass(ValidationError, BadRequestError)


def test_a_non_json_error_body_still_raises_a_typed_error(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("GET", "/usage", reply(502, b"<html>bad gateway</html>"))
    with pytest.raises(ServerError) as caught:
        wf.usage.get()
    assert "HTTP 502" in str(caught.value)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_connection_errors_are_retried_then_raised() -> None:
    client = Wellfriend(api_key=KEY, base_url=f"http://127.0.0.1:{_closed_port()}/api/v2", max_retries=1)
    with pytest.raises(wellfriend.ConnectionError) as caught:
        client.usage.get()
    assert isinstance(caught.value, ConnectionError)  # also the builtin
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


def test_request_timeout_raises_timeout_error(wf: Wellfriend, api: FakeAPI) -> None:
    def slow(_: object) -> object:
        time.sleep(0.6)
        return reply(200, {})(_)  # type: ignore[arg-type]

    api.on("GET", "/usage", slow)  # type: ignore[arg-type]
    client = Wellfriend(api_key=KEY, base_url=api.base_url, timeout=0.2, max_retries=0)
    with pytest.raises(wellfriend.TimeoutError):
        client.usage.get()


def test_snake_case_arguments_become_camel_case_json(wf: Wellfriend, api: FakeAPI) -> None:
    api.on("POST", "/secure-links", reply(201, {"link": {"id": "lnk_1"}}))
    api.on("GET", "/esign/envelopes", reply(200, {"items": []}))
    link = wf.secure_links.create(document_id="doc_1", authentication_mode="PUBLIC_UNLISTED", maximum_views=3)
    assert link.link.id == "lnk_1"
    body = api.requests("POST", "/secure-links")[0].json()
    assert body["documentId"] == "doc_1" and body["authenticationMode"] == "PUBLIC_UNLISTED" and body["maximumViews"] == 3
    assert body["idempotencyKey"].startswith("sdk-")
    wf.esign.envelopes.list(document_id="doc_9")
    assert api.requests("GET", "/esign/envelopes")[0].query == {"documentId": "doc_9"}


def test_with_options_shares_the_pool(wf: Wellfriend) -> None:
    copy = wf.with_options(max_retries=5, timeout=3)
    assert copy.max_retries == 5 and copy._http is wf._http and copy.api_key == wf.api_key


def test_backoff_has_full_jitter_and_a_cap() -> None:
    from .conftest import ORIGINAL_BACKOFF as backoff_delay

    for attempt in range(12):
        assert 0 <= backoff_delay(attempt) <= BACKOFF_CAP
    assert backoff_delay(0, retry_after=3) == 3
    assert backoff_delay(0, retry_after=600) == 60


def test_context_manager_closes_the_pool(api: FakeAPI) -> None:
    with Wellfriend(api_key=KEY, base_url=api.base_url) as client:
        pass
    assert client._http.is_closed
