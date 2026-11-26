"""Streaming uploads (direct and resumable) and streaming downloads."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import time
import urllib.parse
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import TYPE_CHECKING, Any

import anyio
import anyio.to_thread
import httpx

from ._base_client import Request, RequestOptions, backoff_delay
from ._core_models import Document
from ._exceptions import APIError, ConnectionError, TimeoutError, WellfriendError
from ._files import FileSource

if TYPE_CHECKING:
    from ._base_client import AsyncAPIClient, SyncAPIClient

__all__ = ["BinaryContent", "AsyncBinaryContent", "DIRECT_UPLOAD_LIMIT"]

DIRECT_UPLOAD_LIMIT = 50 * 1024 * 1024
"""Files up to this size go up in one request; larger ones use the resumable
upload. It is the API's own threshold: above it a checksum is required."""

CHUNK = 1024 * 1024
_TERMINAL_UPLOAD_FAILURES = ("failed", "cancelled", "expired")


def _safe_header_text(text: str) -> bool:
    return text.isascii() and all(32 <= ord(char) < 127 for char in text)


def _sha256_file(source: FileSource) -> str:
    digest = hashlib.sha256()
    stream = source.open()
    try:
        while True:
            chunk = stream.read(CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    finally:
        stream.close()
    return digest.hexdigest()


def _derived_options(options: RequestOptions, key: str | None) -> RequestOptions:
    derived: RequestOptions = {k: v for k, v in options.items() if k != "idempotency_key"}  # type: ignore[assignment]
    if key is not None:
        derived["idempotency_key"] = key
    return derived


def _upload_failure(upload: Mapping[str, Any]) -> WellfriendError:
    status = str(upload.get("status") or "")
    error = upload.get("error") if isinstance(upload.get("error"), dict) else {}
    assert isinstance(error, dict)
    message = str(error.get("message") or f"The upload ended {status}.")
    code = str(error.get("code") or f"UPLOAD_{status.upper()}")
    return WellfriendError(f"Upload {upload.get('uploadId')} {status}: {message} ({code})")


def _missing_parts(error: APIError) -> bool:
    return error.status == 409 and error.code == "UPLOAD_INCOMPLETE"


def filename_from_disposition(value: str | None) -> str | None:
    """The file name of a ``Content-Disposition`` header (``filename*`` first)."""
    if not value:
        return None
    star = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", value, re.IGNORECASE)
    name: str | None = None
    if star:
        name = urllib.parse.unquote(star.group(2).strip().strip('"'), encoding=star.group(1) or "utf-8")
    else:
        plain = re.search(r'filename\s*=\s*"([^"]*)"|filename\s*=\s*([^;]+)', value, re.IGNORECASE)
        if plain:
            name = (plain.group(1) or plain.group(2) or "").strip()
    if not name:
        return None
    name = os.path.basename(name.replace("\\", "/"))
    return name if name not in ("", ".", "..") else None


def _target_path(path: str | os.PathLike[str], suggested: str | None) -> str:
    text = os.fspath(path)
    if os.path.isdir(text) or text.endswith((os.sep, "/")):
        os.makedirs(text, exist_ok=True)
        return os.path.join(text, suggested or "download")
    parent = os.path.dirname(os.path.abspath(text))
    os.makedirs(parent, exist_ok=True)
    return text


def _expected_sha256(response: httpx.Response) -> str | None:
    match = re.fullmatch(r'(?:W/)?"sha256:([0-9a-fA-F]{64})"', response.headers.get("etag", "").strip())
    return match.group(1).lower() if match else None


# ---------------------------------------------------------------------------
# Sync


def upload_sync(
    client: SyncAPIClient,
    source: FileSource,
    *,
    title: str | None = None,
    options: RequestOptions | None = None,
) -> Document:
    """Uploads a local file and returns the stored document."""
    opts: RequestOptions = options or {}
    try:
        direct = source.size <= DIRECT_UPLOAD_LIMIT and _safe_header_text(source.filename) and (
            title is None or _safe_header_text(title)
        )
        if direct and source.size > 0:
            return _direct_sync(client, source, title, opts)
        return _resumable_sync(client, source, title, opts)
    finally:
        source.close()


def _direct_sync(client: SyncAPIClient, source: FileSource, title: str | None, options: RequestOptions) -> Document:
    def body() -> Iterator[bytes]:
        stream = source.open()
        try:
            while True:
                chunk = stream.read(CHUNK)
                if not chunk:
                    return
                yield chunk
        finally:
            stream.close()

    headers = {
        "Content-Type": source.content_type,
        "Content-Length": str(source.size),
        "X-Wellfriend-Filename": source.filename,
    }
    if title:
        headers["X-Wellfriend-Title"] = title
    raw = client.request_json(
        Request("POST", "/documents", content=body, headers=headers, idempotency="header"), options
    )
    return Document.from_json(raw["document"])


def _resumable_sync(client: SyncAPIClient, source: FileSource, title: str | None, options: RequestOptions) -> Document:
    body: dict[str, Any] = {
        "filename": source.filename,
        "contentType": source.content_type,
        "sizeBytes": source.size,
        "sha256": _sha256_file(source),
    }
    if title:
        body["title"] = title
    upload = client.request_json(Request("POST", "/uploads", json=body, idempotency="header"), options)
    upload_id = str(upload["uploadId"])
    try:
        return _finish_sync(client, source, upload, options)
    except BaseException:
        if not options.get("idempotency_key"):
            # Not resumable without the caller's key: free the upload slot.
            try:
                client.request_json(Request("DELETE", f"/uploads/{upload_id}", json={}), {"max_retries": 0})
            except Exception:  # best effort
                pass
        raise


def _finish_sync(client: SyncAPIClient, source: FileSource, upload: Any, options: RequestOptions) -> Document:
    upload_id = str(upload["uploadId"])
    request_options: RequestOptions = _derived_options(options, None)
    for _ in range(4):
        status = str(upload.get("status") or "")
        if status == "completed":
            return _uploaded_document_sync(client, upload, request_options)
        if status in _TERMINAL_UPLOAD_FAILURES:
            raise _upload_failure(upload)
        if status == "uploading":
            part_size = int(upload["partSizeBytes"])
            count = int(upload["partCount"])
            received = {int(index) for index in upload.get("receivedParts") or []}
            for index in range(count):
                if index in received:
                    continue
                data = source.read_range(index * part_size, min(part_size, source.size - index * part_size))
                client.request_json(
                    Request(
                        "PUT",
                        f"/uploads/{upload_id}/parts/{index}",
                        content=data,
                        headers={
                            "Content-Type": "application/octet-stream",
                            "X-Part-SHA256": hashlib.sha256(data).hexdigest(),
                        },
                        retry_safe=True,
                    ),
                    request_options,
                )
            try:
                result = client.request_json(
                    Request("POST", f"/uploads/{upload_id}/complete", json={}, retry_safe=True), request_options
                )
            except APIError as error:
                if _missing_parts(error):
                    upload = client.request_json(Request("GET", f"/uploads/{upload_id}"), request_options)
                    continue
                raise
            if isinstance(result, dict) and isinstance(result.get("document"), dict):
                return Document.from_json(result["document"])
            upload = result
            continue
        # processing: the parts are being assembled
        upload = _poll_upload_sync(client, upload_id, request_options)
    raise WellfriendError(f"Upload {upload_id} did not complete")


def _poll_upload_sync(client: SyncAPIClient, upload_id: str, options: RequestOptions) -> Any:
    deadline = time.monotonic() + client.wait_timeout
    delay = 0.5
    while True:
        upload = client.request_json(Request("GET", f"/uploads/{upload_id}"), options)
        if str(upload.get("status")) != "processing":
            return upload
        if time.monotonic() >= deadline:
            raise WellfriendError(f"Upload {upload_id} is still being assembled; poll GET /uploads/{upload_id}")
        time.sleep(delay)
        delay = min(delay * 1.5, 5.0)


def _uploaded_document_sync(client: SyncAPIClient, upload: Any, options: RequestOptions) -> Document:
    document_id = upload.get("documentId")
    if not document_id:
        raise WellfriendError(f"Upload {upload.get('uploadId')} completed without a document")
    raw = client.request_json(Request("GET", f"/documents/{document_id}"), options)
    document = raw.get("document", raw) if isinstance(raw, dict) else raw
    return Document.from_json(document)


class BinaryContent:
    """A binary response that streams when you read it.

    ``save(path)`` streams to disk (``path`` may be a directory), ``read()``
    returns the bytes, and ``iter_bytes()`` yields chunks.
    """

    def __init__(
        self,
        client: SyncAPIClient,
        request: Request,
        options: RequestOptions | None = None,
        *,
        filename: str | None = None,
    ) -> None:
        self._client = client
        self._request = request
        self._options: RequestOptions = options or {}
        self.filename = filename

    def iter_bytes(self, chunk_size: int = 64 * 1024) -> Iterator[bytes]:
        with self._client.stream(self._request, self._options) as response:
            try:
                yield from response.iter_bytes(chunk_size)
            except httpx.TimeoutException as error:
                raise TimeoutError(f"The download stalled: {error}") from error
            except httpx.TransportError as error:
                raise ConnectionError(f"The download broke off: {error}") from error

    def read(self) -> bytes:
        return b"".join(self.iter_bytes())

    def save(self, path: str | os.PathLike[str]) -> str:
        """Streams the content to ``path`` (a file, or a directory to keep the
        server's file name) and returns the path written."""
        attempts = self._client._max_retries(self._options) + 1
        for attempt in range(attempts):
            try:
                return self._save_once(path)
            except (ConnectionError, TimeoutError):
                if attempt + 1 >= attempts:
                    raise
                time.sleep(backoff_delay(attempt))
        raise AssertionError("unreachable")

    def _save_once(self, path: str | os.PathLike[str]) -> str:
        with self._client.stream(self._request, self._options) as response:
            suggested = filename_from_disposition(response.headers.get("content-disposition")) or self.filename
            target = _target_path(path, suggested)
            temporary = f"{target}.{secrets.token_hex(4)}.part"
            digest = hashlib.sha256()
            try:
                with open(temporary, "wb") as handle:
                    try:
                        for chunk in response.iter_bytes(CHUNK):
                            handle.write(chunk)
                            digest.update(chunk)
                    except httpx.TimeoutException as error:
                        raise TimeoutError(f"The download stalled: {error}") from error
                    except httpx.TransportError as error:
                        raise ConnectionError(f"The download broke off: {error}") from error
                expected = _expected_sha256(response)
                if expected is not None and expected != digest.hexdigest():
                    raise ConnectionError("The downloaded bytes do not match the checksum the API sent")
                os.replace(temporary, target)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
            return target


# ---------------------------------------------------------------------------
# Async


async def upload_async(
    client: AsyncAPIClient,
    source: FileSource,
    *,
    title: str | None = None,
    options: RequestOptions | None = None,
) -> Document:
    """Uploads a local file and returns the stored document."""
    opts: RequestOptions = options or {}
    try:
        direct = source.size <= DIRECT_UPLOAD_LIMIT and _safe_header_text(source.filename) and (
            title is None or _safe_header_text(title)
        )
        if direct and source.size > 0:
            return await _direct_async(client, source, title, opts)
        return await _resumable_async(client, source, title, opts)
    finally:
        source.close()


async def _direct_async(
    client: AsyncAPIClient, source: FileSource, title: str | None, options: RequestOptions
) -> Document:
    async def body() -> AsyncIterator[bytes]:
        stream = await anyio.to_thread.run_sync(source.open)
        try:
            while True:
                chunk = await anyio.to_thread.run_sync(stream.read, CHUNK)
                if not chunk:
                    return
                yield chunk
        finally:
            stream.close()

    headers = {
        "Content-Type": source.content_type,
        "Content-Length": str(source.size),
        "X-Wellfriend-Filename": source.filename,
    }
    if title:
        headers["X-Wellfriend-Title"] = title
    raw = await client.request_json(
        Request("POST", "/documents", content=body, headers=headers, idempotency="header"), options
    )
    return Document.from_json(raw["document"])


async def _resumable_async(
    client: AsyncAPIClient, source: FileSource, title: str | None, options: RequestOptions
) -> Document:
    body: dict[str, Any] = {
        "filename": source.filename,
        "contentType": source.content_type,
        "sizeBytes": source.size,
        "sha256": await anyio.to_thread.run_sync(_sha256_file, source),
    }
    if title:
        body["title"] = title
    upload = await client.request_json(Request("POST", "/uploads", json=body, idempotency="header"), options)
    upload_id = str(upload["uploadId"])
    try:
        return await _finish_async(client, source, upload, options)
    except BaseException:
        if not options.get("idempotency_key"):
            try:
                await client.request_json(Request("DELETE", f"/uploads/{upload_id}", json={}), {"max_retries": 0})
            except Exception:  # best effort
                pass
        raise


async def _finish_async(client: AsyncAPIClient, source: FileSource, upload: Any, options: RequestOptions) -> Document:
    upload_id = str(upload["uploadId"])
    request_options: RequestOptions = _derived_options(options, None)
    for _ in range(4):
        status = str(upload.get("status") or "")
        if status == "completed":
            return await _uploaded_document_async(client, upload, request_options)
        if status in _TERMINAL_UPLOAD_FAILURES:
            raise _upload_failure(upload)
        if status == "uploading":
            part_size = int(upload["partSizeBytes"])
            count = int(upload["partCount"])
            received = {int(index) for index in upload.get("receivedParts") or []}
            for index in range(count):
                if index in received:
                    continue
                offset = index * part_size
                data = await anyio.to_thread.run_sync(source.read_range, offset, min(part_size, source.size - offset))
                await client.request_json(
                    Request(
                        "PUT",
                        f"/uploads/{upload_id}/parts/{index}",
                        content=data,
                        headers={
                            "Content-Type": "application/octet-stream",
                            "X-Part-SHA256": hashlib.sha256(data).hexdigest(),
                        },
                        retry_safe=True,
                    ),
                    request_options,
                )
            try:
                result = await client.request_json(
                    Request("POST", f"/uploads/{upload_id}/complete", json={}, retry_safe=True), request_options
                )
            except APIError as error:
                if _missing_parts(error):
                    upload = await client.request_json(Request("GET", f"/uploads/{upload_id}"), request_options)
                    continue
                raise
            if isinstance(result, dict) and isinstance(result.get("document"), dict):
                return Document.from_json(result["document"])
            upload = result
            continue
        upload = await _poll_upload_async(client, upload_id, request_options)
    raise WellfriendError(f"Upload {upload_id} did not complete")


async def _poll_upload_async(client: AsyncAPIClient, upload_id: str, options: RequestOptions) -> Any:
    deadline = time.monotonic() + client.wait_timeout
    delay = 0.5
    while True:
        upload = await client.request_json(Request("GET", f"/uploads/{upload_id}"), options)
        if str(upload.get("status")) != "processing":
            return upload
        if time.monotonic() >= deadline:
            raise WellfriendError(f"Upload {upload_id} is still being assembled; poll GET /uploads/{upload_id}")
        await anyio.sleep(delay)
        delay = min(delay * 1.5, 5.0)


async def _uploaded_document_async(client: AsyncAPIClient, upload: Any, options: RequestOptions) -> Document:
    document_id = upload.get("documentId")
    if not document_id:
        raise WellfriendError(f"Upload {upload.get('uploadId')} completed without a document")
    raw = await client.request_json(Request("GET", f"/documents/{document_id}"), options)
    document = raw.get("document", raw) if isinstance(raw, dict) else raw
    return Document.from_json(document)


class AsyncBinaryContent:
    """A binary response that streams when you read it (async)."""

    def __init__(
        self,
        client: AsyncAPIClient,
        request: Request,
        options: RequestOptions | None = None,
        *,
        filename: str | None = None,
    ) -> None:
        self._client = client
        self._request = request
        self._options: RequestOptions = options or {}
        self.filename = filename

    async def iter_bytes(self, chunk_size: int = 64 * 1024) -> AsyncIterator[bytes]:
        async with self._client.stream(self._request, self._options) as response:
            try:
                async for chunk in response.aiter_bytes(chunk_size):
                    yield chunk
            except httpx.TimeoutException as error:
                raise TimeoutError(f"The download stalled: {error}") from error
            except httpx.TransportError as error:
                raise ConnectionError(f"The download broke off: {error}") from error

    async def read(self) -> bytes:
        return b"".join([chunk async for chunk in self.iter_bytes()])

    async def save(self, path: str | os.PathLike[str]) -> str:
        """Streams the content to ``path`` (a file or a directory) and returns the path written."""
        attempts = self._client._max_retries(self._options) + 1
        for attempt in range(attempts):
            try:
                return await self._save_once(path)
            except (ConnectionError, TimeoutError):
                if attempt + 1 >= attempts:
                    raise
                await anyio.sleep(backoff_delay(attempt))
        raise AssertionError("unreachable")

    async def _save_once(self, path: str | os.PathLike[str]) -> str:
        async with self._client.stream(self._request, self._options) as response:
            suggested = filename_from_disposition(response.headers.get("content-disposition")) or self.filename
            target = _target_path(path, suggested)
            temporary = f"{target}.{secrets.token_hex(4)}.part"
            digest = hashlib.sha256()
            try:
                handle = await anyio.open_file(temporary, "wb")
                try:
                    try:
                        async for chunk in response.aiter_bytes(CHUNK):
                            await handle.write(chunk)
                            digest.update(chunk)
                    except httpx.TimeoutException as error:
                        raise TimeoutError(f"The download stalled: {error}") from error
                    except httpx.TransportError as error:
                        raise ConnectionError(f"The download broke off: {error}") from error
                finally:
                    await handle.aclose()
                expected = _expected_sha256(response)
                if expected is not None and expected != digest.hexdigest():
                    raise ConnectionError("The downloaded bytes do not match the checksum the API sent")
                os.replace(temporary, target)
            except BaseException:
                try:
                    os.unlink(temporary)
                except OSError:
                    pass
                raise
            return target
