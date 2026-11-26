"""Webhook verification against the shared signature vectors."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any

import pytest

from wellfriend import WebhookVerificationError, Wellfriend, verify_webhook
from wellfriend._generated.events import EVENT_TYPES, DocumentOperationCompletedV2Event, WebhookEvent

VECTORS = Path(__file__).resolve().parents[3] / "shared" / "contracts" / "webhooks" / "signature-vectors.json"


def _vectors() -> list[dict[str, Any]]:
    if not VECTORS.exists():
        pytest.skip("the shared signature vectors are not in this checkout")
    return list(json.loads(VECTORS.read_text())["standardWebhooks"]["vectors"])


def test_every_shared_vector() -> None:
    vectors = _vectors()
    assert len(vectors) >= 10
    for vector in vectors:
        headers = {"webhook-id": vector["id"], "webhook-timestamp": vector["timestamp"], "webhook-signature": vector["signature"]}
        if vector["expect"] == "valid":
            event = verify_webhook(vector["body"], headers, vector["secret"], now=vector["now"])
            assert isinstance(event, WebhookEvent), vector["name"]
        else:
            with pytest.raises(WebhookVerificationError):
                verify_webhook(vector["body"], headers, vector["secret"], now=vector["now"])


SECRET = "whsec_" + base64.b64encode(bytes(range(32))).decode()
BODY = json.dumps(
    {
        "specversion": "1.0",
        "id": "evt_1",
        "source": "wellfriend://workspaces/ws_1",
        "type": "com.wellfriend.document-operation.completed.v2",
        "time": "2026-11-24T08:00:00.000Z",
        "datacontenttype": "application/json",
        "data": {"operationId": "WF-JOB-1", "state": "completed", "outputDocumentId": "doc_1", "brandNew": 1},
        "wellfriend": {"sequence": "4"},
    },
    separators=(",", ":"),
).encode()


def _sign(secret: str, body: bytes, timestamp: int, message_id: str = "evt_1") -> str:
    key = base64.b64decode(secret.removeprefix("whsec_"))
    digest = hmac.new(key, f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def test_returns_the_typed_event_and_keeps_unknown_fields() -> None:
    now = int(time.time())
    headers = {"Webhook-Id": "evt_1", "Webhook-Timestamp": str(now), "Webhook-Signature": _sign(SECRET, BODY, now)}
    event = verify_webhook(BODY, headers, SECRET)
    assert isinstance(event, DocumentOperationCompletedV2Event)
    assert event.data is not None and event.data.operation_id == "WF-JOB-1" and event.data.output_document_id == "doc_1"
    assert event.data.extra == {"brandNew": 1} and event.data.brand_new == 1
    assert event.time is not None and event.time.year == 2026
    assert len(EVENT_TYPES) > 100


def test_rotation_accepts_any_listed_secret() -> None:
    now = int(time.time())
    old = "whsec_" + base64.b64encode(b"o" * 32).decode()
    headers = [("webhook-id", "evt_1"), ("webhook-timestamp", str(now)), ("webhook-signature", _sign(old, BODY, now))]
    assert verify_webhook(BODY, headers, [SECRET, old]).id == "evt_1"
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, headers, [SECRET])


def test_stale_and_tampered_deliveries_are_refused() -> None:
    now = int(time.time())
    stale = {"webhook-id": "evt_1", "webhook-timestamp": str(now - 301), "webhook-signature": _sign(SECRET, BODY, now - 301)}
    with pytest.raises(WebhookVerificationError, match="tolerance"):
        verify_webhook(BODY, stale, SECRET)
    good = {"webhook-id": "evt_1", "webhook-timestamp": str(now), "webhook-signature": _sign(SECRET, BODY, now)}
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY + b" ", good, SECRET)
    with pytest.raises(WebhookVerificationError, match="Missing"):
        verify_webhook(BODY, {}, SECRET)


def test_ed25519_v1a_signatures_verify_with_the_public_key() -> None:
    ed25519 = pytest.importorskip("cryptography.hazmat.primitives.asymmetric.ed25519")
    from cryptography.hazmat.primitives import serialization

    private = ed25519.Ed25519PrivateKey.generate()
    public = base64.b64encode(
        private.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    now = int(time.time())
    signature = "v1a," + base64.b64encode(private.sign(f"evt_1.{now}.".encode() + BODY)).decode()
    headers = {"webhook-id": "evt_1", "webhook-timestamp": str(now), "webhook-signature": signature}
    assert verify_webhook(BODY, headers, public).type == "com.wellfriend.document-operation.completed.v2"
    other = base64.b64encode(
        ed25519.Ed25519PrivateKey.generate().public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    ).decode()
    with pytest.raises(WebhookVerificationError):
        verify_webhook(BODY, headers, other)


def test_client_verify_uses_the_configured_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    now = int(time.time())
    headers = {"webhook-id": "evt_1", "webhook-timestamp": str(now), "webhook-signature": _sign(SECRET, BODY, now)}
    assert Wellfriend(api_key="k", webhook_secret=SECRET).webhooks.verify(BODY, headers).id == "evt_1"
    monkeypatch.setenv("WELLFRIEND_WEBHOOK_SECRET", SECRET)
    assert Wellfriend(api_key="k").webhooks.verify(BODY.decode(), headers).id == "evt_1"
    monkeypatch.delenv("WELLFRIEND_WEBHOOK_SECRET")
    with pytest.raises(WebhookVerificationError, match="No signing secret"):
        Wellfriend(api_key="k").webhooks.verify(BODY, headers)
