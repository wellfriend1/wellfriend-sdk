"""Typed models for documents, versions and tool outputs."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, ClassVar

from ._files import DocumentRef
from ._models import Conv, Model

__all__ = ["Document", "DocumentVersion", "Output", "Usage"]


@dataclass(kw_only=True, eq=True)
class DocumentVersion(Model):
    """One immutable version of a document."""

    id: str
    version_number: int | None = None
    operation: str | None = None
    mime_type: str | None = None
    size_bytes: int | None = None
    sha256: str | None = None
    page_count: int | None = None
    validation_state: str | None = None
    created_at: datetime | None = None

    __wf_fields__: ClassVar[tuple[tuple[str, str, Any], ...]] = (
        ("id", "id", str),
        ("version_number", "versionNumber", Conv.int_),
        ("operation", "operation", str),
        ("mime_type", "mimeType", str),
        ("size_bytes", "sizeBytes", Conv.int_),
        ("sha256", "sha256", str),
        ("page_count", "pageCount", Conv.int_),
        ("validation_state", "validationState", str),
        ("created_at", "createdAt", Conv.dt),
    )


@dataclass(kw_only=True, eq=True)
class Document(Model):
    """A stored document and its current version."""

    id: str
    title: str | None = None
    classification: str | None = None
    lifecycle_state: str | None = None
    environment: str | None = None
    current_version: DocumentVersion | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None

    __wf_fields__: ClassVar[tuple[tuple[str, str, Any], ...]] = (
        ("id", "id", str),
        ("title", "title", str),
        ("classification", "classification", str),
        ("lifecycle_state", "lifecycleState", str),
        ("environment", "environment", str),
        ("current_version", "currentVersion", Conv.model(DocumentVersion)),
        ("created_at", "createdAt", Conv.dt),
        ("updated_at", "updatedAt", Conv.dt),
    )

    def as_document_ref(self) -> DocumentRef:
        """This document at its current version, as a tool input."""
        version = self.current_version.id if self.current_version is not None else None
        return DocumentRef(self.id, version)


@dataclass(kw_only=True, eq=True)
class Output(Model):
    """One output of an operation: a stored document version."""

    document_id: str
    version_id: str | None = None
    filename: str | None = None
    content_type: str | None = None
    size_bytes: int | None = None
    index: int = 0

    __wf_fields__: ClassVar[tuple[tuple[str, str, Any], ...]] = (
        ("document_id", "documentId", str),
        ("version_id", "versionId", str),
        ("filename", "name", str),
        ("content_type", "mimeType", str),
        ("size_bytes", "sizeBytes", Conv.int_),
        ("index", "index", Conv.int_),
    )

    def as_document_ref(self) -> DocumentRef:
        """This output as the input of another tool."""
        return DocumentRef(self.document_id, self.version_id)


@dataclass(kw_only=True, eq=True)
class Usage(Model):
    """What a run spent, when the API reports it."""

    request_units: int | None = None
    credits: int | None = None

    __wf_fields__: ClassVar[tuple[tuple[str, str, Any], ...]] = (
        ("request_units", "requestUnits", Conv.int_),
        ("credits", "credits", Conv.int_),
    )
