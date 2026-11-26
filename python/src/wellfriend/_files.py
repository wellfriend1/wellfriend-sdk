"""File inputs: paths, bytes, streams and existing documents."""

from __future__ import annotations

import io
import mimetypes
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any, Protocol, Union, cast, runtime_checkable

__all__ = ["FileInput", "DocumentRef", "File", "FileSource", "resolve_input", "content_type_for"]

_DOCUMENT_ID = re.compile(r"^doc_[A-Za-z0-9_-]{4,}$")

_EXTRA_TYPES = {
    ".pdf": "application/pdf",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif",
    ".tif": "image/tiff",
    ".tiff": "image/tiff",
    ".bmp": "image/bmp",
    ".svg": "image/svg+xml",
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".html": "text/html",
    ".htm": "text/html",
    ".xml": "application/xml",
    ".epub": "application/epub+zip",
    ".zip": "application/zip",
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xls": "application/vnd.ms-excel",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".ppt": "application/vnd.ms-powerpoint",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".rtf": "application/rtf",
    ".p12": "application/x-pkcs12",
    ".pfx": "application/x-pkcs12",
}

_MAGIC = (
    (b"%PDF-", ".pdf"),
    (b"\x89PNG\r\n\x1a\n", ".png"),
    (b"\xff\xd8\xff", ".jpg"),
    (b"GIF87a", ".gif"),
    (b"GIF89a", ".gif"),
    (b"II*\x00", ".tif"),
    (b"MM\x00*", ".tif"),
    (b"BM", ".bmp"),
    (b"PK\x03\x04", ".zip"),
)


def content_type_for(filename: str) -> str:
    """The media type for a file name, from its extension."""
    extension = os.path.splitext(filename)[1].lower()
    if extension in _EXTRA_TYPES:
        return _EXTRA_TYPES[extension]
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or "application/octet-stream"


def _sniff_extension(head: bytes) -> str:
    for magic, extension in _MAGIC:
        if head.startswith(magic):
            return extension
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[4:12] in (b"ftypavif", b"ftypavis"):
        return ".avif"
    return ""


@dataclass(frozen=True)
class DocumentRef:
    """An existing document (and optionally one immutable version of it)."""

    document_id: str
    version_id: str | None = None

    def as_document_ref(self) -> DocumentRef:
        return self


@runtime_checkable
class SupportsDocumentRef(Protocol):
    """Anything that names a stored document: a Document, an Output, a ToolResult."""

    def as_document_ref(self) -> DocumentRef: ...


@dataclass(frozen=True)
class File:
    """Bytes or a stream with an explicit file name (and optionally a media type).

    ``File(stream, "scan.png")`` uploads the stream as ``scan.png``.
    """

    content: bytes | bytearray | memoryview | IO[bytes] | str | os.PathLike[str]
    filename: str | None = None
    content_type: str | None = None


FileInput = Union[
    str,
    "os.PathLike[str]",
    bytes,
    bytearray,
    memoryview,
    IO[bytes],
    File,
    tuple[str, Any],
    SupportsDocumentRef,
]
"""A path, bytes, a binary stream, ``File(...)``, ``(filename, content)``, a
document id (``"doc_..."``) or a stored document/output/result."""


class FileSource:
    """A local file to upload: a name, a media type, a size and a reopenable stream."""

    filename: str
    content_type: str
    size: int

    def __init__(
        self,
        filename: str,
        content_type: str,
        size: int,
        opener: Callable[[], IO[bytes]],
        cleanup: Callable[[], None] | None = None,
    ) -> None:
        self.filename = filename
        self.content_type = content_type
        self.size = size
        self._opener = opener
        self._cleanup = cleanup

    def open(self) -> IO[bytes]:
        """A binary stream positioned at the first byte of the file."""
        return self._opener()

    def close(self) -> None:
        if self._cleanup is not None:
            self._cleanup()
            self._cleanup = None

    def read_range(self, offset: int, length: int) -> bytes:
        stream = self.open()
        try:
            stream.seek(offset)
            chunks: list[bytes] = []
            remaining = length
            while remaining > 0:
                chunk = stream.read(remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            return b"".join(chunks)
        finally:
            stream.close()

    def __repr__(self) -> str:
        return f"FileSource(filename={self.filename!r}, content_type={self.content_type!r}, size={self.size})"


def _from_path(path: str, filename: str | None, content_type: str | None) -> FileSource:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"No such file: {path}")
    name = filename or os.path.basename(path)
    size = os.path.getsize(path)
    return FileSource(name, content_type or content_type_for(name), size, lambda: open(path, "rb"))  # noqa: SIM115


def _from_bytes(data: bytes, filename: str | None, content_type: str | None) -> FileSource:
    name = filename or ("upload" + (_sniff_extension(data[:16]) or ".bin"))
    return FileSource(name, content_type or content_type_for(name), len(data), lambda: io.BytesIO(data))


def _from_stream(stream: IO[bytes], filename: str | None, content_type: str | None) -> FileSource:
    raw_name = getattr(stream, "name", None)
    name = filename or (os.path.basename(raw_name) if isinstance(raw_name, str) and raw_name else None)
    seekable = False
    start = 0
    try:
        seekable = stream.seekable()
        if seekable:
            start = stream.tell()
    except (AttributeError, OSError, ValueError):
        seekable = False
    if seekable:
        end = stream.seek(0, os.SEEK_END)
        stream.seek(start)
        size = end - start
        head = stream.read(16)
        stream.seek(start)
        resolved = name or ("upload" + (_sniff_extension(head) or ".bin"))

        def reopen() -> IO[bytes]:
            stream.seek(start)
            return cast(IO[bytes], _Borrowed(stream))

        return FileSource(resolved, content_type or content_type_for(resolved), size, reopen)
    # A one-way stream is spooled to a temporary file so that it can be
    # measured, hashed and re-sent on a retry without holding it in memory.
    spool = tempfile.NamedTemporaryFile(prefix="wellfriend-", delete=False)  # noqa: SIM115
    try:
        shutil.copyfileobj(stream, spool, 1024 * 1024)
    finally:
        spool.close()
    with open(spool.name, "rb") as handle:
        head = handle.read(16)
    resolved = name or ("upload" + (_sniff_extension(head) or ".bin"))
    path = spool.name

    def remove() -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    return FileSource(
        resolved, content_type or content_type_for(resolved), os.path.getsize(path), lambda: open(path, "rb"), remove  # noqa: SIM115
    )


class _Borrowed(io.BufferedIOBase):
    """A view of a caller's stream whose ``close()`` leaves the stream open."""

    def __init__(self, inner: IO[bytes]) -> None:
        super().__init__()
        self._inner = inner

    def read(self, size: int | None = -1) -> bytes:
        return self._inner.read(-1 if size is None else size)

    def read1(self, size: int = -1) -> bytes:
        return self._inner.read(size)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        return self._inner.seek(offset, whence)

    def tell(self) -> int:
        return self._inner.tell()

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def close(self) -> None:  # the caller owns the stream
        pass


def resolve_input(value: Any) -> FileSource | DocumentRef:
    """Turns a ``FileInput`` into a local source to upload or a stored document."""
    if isinstance(value, DocumentRef):
        return value
    if isinstance(value, SupportsDocumentRef) and not isinstance(value, (str, bytes)):
        return value.as_document_ref()
    filename: str | None = None
    content_type: str | None = None
    if isinstance(value, File):
        filename, content_type, value = value.filename, value.content_type, value.content
    elif isinstance(value, tuple):
        if len(value) not in (2, 3) or not isinstance(value[0], str):
            raise TypeError("a tuple input is (filename, content) or (filename, content, content_type)")
        filename = value[0]
        content_type = value[2] if len(value) == 3 else None
        value = value[1]
    if isinstance(value, os.PathLike):
        return _from_path(os.fspath(value), filename, content_type)
    if isinstance(value, str):
        if os.path.isfile(value) or filename is not None:
            return _from_path(value, filename, content_type)
        if _DOCUMENT_ID.match(value):
            return DocumentRef(value)
        raise FileNotFoundError(f"No such file: {value!r} (a stored document is named by its doc_... id)")
    if isinstance(value, (bytes, bytearray, memoryview)):
        return _from_bytes(bytes(value), filename, content_type)
    if hasattr(value, "read"):
        return _from_stream(value, filename, content_type)
    raise TypeError(
        f"unsupported input {type(value).__name__}: pass a path, bytes, a binary stream, "
        "File(...), a doc_... id or a stored document"
    )
