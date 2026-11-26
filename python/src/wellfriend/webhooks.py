"""Webhook signature verification.

Wellfriend signs every delivery with the Standard Webhooks headers
``webhook-id``, ``webhook-timestamp`` and ``webhook-signature``. The signed
content is ``{webhook-id}.{webhook-timestamp}.{raw body}``:

* ``v1,<base64 HMAC-SHA256>`` with the endpoint's ``whsec_...`` signing secret;
* ``v1a,<base64 Ed25519>`` for endpoints created with ``signatureScheme``
  ``ED25519``, verified with the endpoint's ``publicKey`` (needs the optional
  ``cryptography`` package: ``pip install "wellfriend-document-sdk[ed25519]"``).

Pass several secrets during a rotation: the delivery is accepted when any of
them matches any signature in the header.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import time
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ._exceptions import WebhookVerificationError
from ._generated.events import WebhookEvent, parse_event

__all__ = ["verify_webhook", "WebhookEvent", "DEFAULT_TOLERANCE_SECONDS"]

DEFAULT_TOLERANCE_SECONDS = 300
_HMAC_PREFIX = "whsec_"


def _header(headers: Mapping[str, str] | Iterable[tuple[str, str]], name: str) -> str:
    items = headers.items() if isinstance(headers, Mapping) else headers
    for key, value in items:
        if key.lower() == name:
            return value.decode() if isinstance(value, bytes) else str(value)
    return ""


def _lenient_b64(text: str) -> bytes | None:
    normalized = text.strip().rstrip("=").replace("-", "+").replace("_", "/")
    normalized += "=" * (-len(normalized) % 4)
    try:
        return base64.b64decode(normalized, validate=True)
    except (binascii.Error, ValueError):
        return None


def _strict_b64(text: str) -> bytes | None:
    try:
        return base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None


def _hmac_key(secret: str) -> bytes | None:
    trimmed = secret.strip()
    encoded = trimmed[len(_HMAC_PREFIX) :] if trimmed.startswith(_HMAC_PREFIX) else trimmed
    key = _lenient_b64(encoded)
    return key if key is not None and len(key) >= 16 else None


def _ed25519_key(secret: str) -> bytes | None:
    trimmed = secret.strip()
    if trimmed.startswith(_HMAC_PREFIX):
        return None
    key = _lenient_b64(trimmed)
    return key if key is not None and len(key) == 32 else None


def _ed25519_verify(public_key: bytes, signature: bytes, message: bytes) -> bool:
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as error:  # pragma: no cover - depends on the environment
        raise WebhookVerificationError(
            "This delivery is signed with Ed25519 (v1a). Install the optional dependency to verify it: "
            'pip install "wellfriend-document-sdk[ed25519]"'
        ) from error
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, message)
    except (InvalidSignature, ValueError):
        return False
    return True


def verify_webhook(
    payload: bytes | str,
    headers: Mapping[str, str] | Iterable[tuple[str, str]],
    secret: str | Sequence[str],
    *,
    tolerance: int = DEFAULT_TOLERANCE_SECONDS,
    now: float | None = None,
) -> WebhookEvent:
    """Verifies a delivery and returns the typed event.

    ``payload`` is the raw request body, exactly as received. ``headers`` are
    the request headers (any case). ``secret`` is the endpoint's ``whsec_...``
    signing secret or Ed25519 ``publicKey``, or a list of them during a
    rotation. Raises :class:`~wellfriend.WebhookVerificationError` when the
    signature does not match or the timestamp is more than ``tolerance``
    seconds away from the current time.
    """
    body = payload.encode("utf-8") if isinstance(payload, str) else bytes(payload)
    message_id = _header(headers, "webhook-id")
    timestamp_text = _header(headers, "webhook-timestamp")
    signature_header = _header(headers, "webhook-signature")
    if not message_id or not timestamp_text or not signature_header:
        raise WebhookVerificationError("Missing webhook-id, webhook-timestamp or webhook-signature header")
    try:
        timestamp = int(timestamp_text)
    except ValueError as error:
        raise WebhookVerificationError("webhook-timestamp is not a Unix time in seconds") from error
    current = time.time() if now is None else now
    if abs(current - timestamp) > tolerance:
        raise WebhookVerificationError(
            f"webhook-timestamp is outside the {tolerance} s tolerance; check the server clock or replay the delivery"
        )
    secrets = [secret] if isinstance(secret, str) else list(secret)
    if not secrets:
        raise WebhookVerificationError("No signing secret was given")
    signed = f"{message_id}.{timestamp}.".encode() + body
    candidates = [entry.split(",", 1) for entry in signature_header.split() if "," in entry]
    for candidate in secrets:
        hmac_key = _hmac_key(candidate)
        public_key = _ed25519_key(candidate)
        expected = hmac.new(hmac_key, signed, hashlib.sha256).digest() if hmac_key is not None else None
        for version, encoded in candidates:
            decoded = _strict_b64(encoded)
            if decoded is None:
                continue
            if version == "v1" and expected is not None and hmac.compare_digest(expected, decoded):
                return _event(body)
            if version == "v1a" and public_key is not None and len(decoded) == 64:
                if _ed25519_verify(public_key, decoded, signed):
                    return _event(body)
    raise WebhookVerificationError("No webhook-signature matches the signing secret")


def _event(body: bytes) -> WebhookEvent:
    try:
        data: Any = json.loads(body)
    except ValueError as error:
        raise WebhookVerificationError("The verified body is not JSON") from error
    if not isinstance(data, dict):
        raise WebhookVerificationError("The verified body is not a JSON object")
    return parse_event(data)
