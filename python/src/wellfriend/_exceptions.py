"""The Wellfriend error tree.

Every error the SDK raises is a :class:`WellfriendError`. Errors that carry an
HTTP response are :class:`APIError` subclasses chosen by status code.
"""

from __future__ import annotations

import builtins
import json
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import httpx

__all__ = [
    "WellfriendError",
    "APIError",
    "BadRequestError",
    "ValidationError",
    "AuthenticationError",
    "PermissionDeniedError",
    "NotFoundError",
    "ConflictError",
    "RateLimitError",
    "ServerError",
    "ConnectionError",
    "TimeoutError",
    "OperationFailedError",
    "WaitTimeoutError",
    "WebhookVerificationError",
]


class WellfriendError(Exception):
    """Base class of every error raised by this SDK."""

    message: str

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class APIError(WellfriendError):
    """The API answered with an error status.

    ``message`` is the API's ``error.message`` followed by
    ``(reference <referenceId>)``; quote the reference when you contact Support.
    """

    status: int
    code: str
    reference_id: str | None
    details: dict[str, Any]
    retryable: bool
    headers: Mapping[str, str]
    body: Any

    def __init__(
        self,
        message: str,
        *,
        status: int,
        code: str = "",
        reference_id: str | None = None,
        details: Mapping[str, Any] | None = None,
        retryable: bool = False,
        headers: Mapping[str, str] | None = None,
        body: Any = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.reference_id = reference_id
        self.details = dict(details or {})
        self.retryable = retryable
        self.headers = dict(headers or {})
        self.body = body

    def __repr__(self) -> str:
        return f"{type(self).__name__}(status={self.status}, code={self.code!r}, message={self.message!r})"


class BadRequestError(APIError):
    """400: the request was malformed or refused."""


class ValidationError(BadRequestError):
    """422, or a 400 whose code says an input or parameter is invalid."""


class AuthenticationError(APIError):
    """401: the API key is missing, invalid, revoked or for another environment."""


class PermissionDeniedError(APIError):
    """403: the key lacks a scope, or the plan does not include the feature."""


class NotFoundError(APIError):
    """404: the resource does not exist in this workspace and environment."""


class ConflictError(APIError):
    """409: the resource is in a state that does not allow the request."""


class RateLimitError(APIError):
    """429: too many requests. ``retry_after`` is the wait the API asked for, in seconds."""

    retry_after: float | None

    def __init__(self, message: str, *, retry_after: float | None = None, **kwargs: Any) -> None:
        super().__init__(message, **kwargs)
        self.retry_after = retry_after


class ServerError(APIError):
    """5xx: the API failed. Requests that are safe to repeat were already retried."""


class ConnectionError(WellfriendError, builtins.ConnectionError):  # noqa: A001
    """The request never got a response: DNS, TCP, TLS or a dropped connection."""


class TimeoutError(WellfriendError, builtins.TimeoutError):  # noqa: A001
    """No response (or no further response bytes) arrived within the request timeout."""


class OperationFailedError(WellfriendError):
    """An operation or workflow run ended ``failed`` or ``cancelled``.

    ``operation`` is the finished :class:`~wellfriend.Operation` (or
    :class:`~wellfriend.WorkflowRun` for a pipeline).
    """

    code: str
    operation: Any

    def __init__(self, message: str, *, code: str, operation: Any) -> None:
        super().__init__(message)
        self.code = code
        self.operation = operation


class WaitTimeoutError(WellfriendError):
    """The wait limit passed before the operation or run finished.

    The work goes on. Resume with ``wf.document_operations.wait(error.operation_id)``
    (or ``wf.workflow_runs.wait(...)`` for a pipeline run).
    """

    operation_id: str

    def __init__(self, message: str, *, operation_id: str) -> None:
        super().__init__(message)
        self.operation_id = operation_id


class WebhookVerificationError(WellfriendError):
    """A webhook delivery failed signature or timestamp verification."""


_STATUS_ERRORS: dict[int, type[APIError]] = {
    400: BadRequestError,
    401: AuthenticationError,
    403: PermissionDeniedError,
    404: NotFoundError,
    409: ConflictError,
    422: ValidationError,
    429: RateLimitError,
}

# A 400 with one of these code endings is a validation failure.
_VALIDATION_SUFFIXES = ("_INVALID", "_REQUIRED", "_UNSUPPORTED")


def parse_retry_after(value: str | None) -> float | None:
    """Seconds from a ``Retry-After`` header (delta seconds or an HTTP date)."""
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError, IndexError):
            return None
        seconds = when.timestamp() - time.time()
    return max(0.0, seconds)


def error_from_response(response: httpx.Response, body: bytes) -> APIError:
    """Builds the typed error for an error response whose body was read."""
    status = response.status_code
    parsed: Any = None
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        parsed = None
    envelope = parsed.get("error") if isinstance(parsed, dict) else None
    code = ""
    reference = response.headers.get("x-wellfriend-reference-id")
    details: dict[str, Any] = {}
    retryable = status >= 500 or status in (408, 429)
    if isinstance(envelope, dict):
        code = str(envelope.get("code") or "")
        text = str(envelope.get("message") or "") or f"HTTP {status}"
        reference = str(envelope.get("referenceId") or "") or reference
        if isinstance(envelope.get("details"), dict):
            details = dict(envelope["details"])
        if isinstance(envelope.get("retryable"), bool):
            retryable = envelope["retryable"]
    elif isinstance(parsed, dict) and isinstance(parsed.get("errors"), list):
        # A refused workflow graph answers with its list of issues.
        issues = [issue for issue in parsed["errors"] if isinstance(issue, dict)]
        code = str(issues[0].get("code") or "") if issues else ""
        text = "; ".join(f"{i.get('path', '')}: {i.get('message', '')}" for i in issues) or f"HTTP {status}"
        details = {"errors": issues}
    elif 300 <= status < 400:
        text = f"HTTP {status}: the API answered with a redirect to {response.headers.get('location', '?')}, which is not followed"
    else:
        snippet = body[:200].decode("utf-8", "replace").strip() if body else ""
        text = f"HTTP {status}" + (f": {snippet}" if snippet else "")
    message = f"{text} (reference {reference})" if reference else text
    cls = _STATUS_ERRORS.get(status)
    if cls is None:
        cls = ServerError if status >= 500 else APIError
    if cls is BadRequestError and code.endswith(_VALIDATION_SUFFIXES):
        cls = ValidationError
    headers = dict(response.headers)
    if cls is RateLimitError:
        retry_after = parse_retry_after(response.headers.get("retry-after"))
        if retry_after is None and isinstance(details.get("retryAfterSeconds"), (int, float)):
            retry_after = float(details["retryAfterSeconds"])
        return RateLimitError(
            message,
            retry_after=retry_after,
            status=status,
            code=code,
            reference_id=reference,
            details=details,
            retryable=retryable,
            headers=headers,
            body=parsed,
        )
    return cls(
        message,
        status=status,
        code=code,
        reference_id=reference,
        details=details,
        retryable=retryable,
        headers=headers,
        body=parsed,
    )
