"""Base classes and helpers for the resource namespaces."""

from __future__ import annotations

import urllib.parse
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._base_client import AsyncAPIClient, SyncAPIClient

__all__ = ["SyncAPIResource", "AsyncAPIResource"]


class SyncAPIResource:
    def __init__(self, client: SyncAPIClient) -> None:
        self._client = client

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


class AsyncAPIResource:
    def __init__(self, client: AsyncAPIClient) -> None:
        self._client = client

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


def _seg(value: Any) -> str:
    """One path segment, percent-encoded."""
    text = str(value)
    if not text:
        raise ValueError("an id in the request path is empty")
    return urllib.parse.quote(text, safe="")


def _body(fields: Mapping[str, Any], extra: Mapping[str, Any] | None) -> dict[str, Any]:
    """The JSON body: the fields that were given, then ``extra_body``."""
    body = {key: value for key, value in fields.items() if value is not None}
    if extra:
        body.update(extra)
    return body


def _unwrap(raw: Any, key: str) -> Any:
    if isinstance(raw, Mapping) and isinstance(raw.get(key), Mapping):
        return raw[key]
    return raw


def camelize(value: Any, spec: Any) -> Any:
    """Maps snake_case keys of nested objects to the API's names, following
    the key map generated from the request schema. Unknown keys pass through."""
    if spec is None or value is None:
        return value
    if isinstance(value, Mapping) and "p" in spec:
        out: dict[str, Any] = {}
        for key, item in value.items():
            entry = spec["p"].get(key)
            if entry is None:
                out[key] = item
            else:
                out[entry[0]] = camelize(item, entry[1])
        return out
    if isinstance(value, (list, tuple)) and "i" in spec:
        return [camelize(item, spec["i"]) for item in value]
    return value
