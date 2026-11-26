"""Typed models over the API's camelCase JSON.

* :class:`Model` is the base of every generated and hand-written dataclass:
  snake_case attributes mapped from camelCase keys, with unknown keys kept in
  ``extra`` and the original JSON in ``to_dict()``.
* :class:`ApiObject` wraps a JSON object the API documents without a fixed
  shape. Read it with snake_case attributes (``obj.next_cursor`` reads
  ``nextCursor``) or by key (``obj["nextCursor"]``).
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timezone
from typing import Any, ClassVar, TypeVar

__all__ = ["Model", "ApiObject", "to_camel", "to_snake"]

_T = TypeVar("_T")
_M = TypeVar("_M", bound="Model")

_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])([A-Z])|(?<=[A-Z])([A-Z])(?=[a-z])")


def to_snake(name: str) -> str:
    """``outputDocumentId`` -> ``output_document_id``; ``rotate-secret`` -> ``rotate_secret``."""
    name = name.replace("-", "_").replace(".", "_")
    return _CAMEL_BOUNDARY.sub(lambda m: "_" + (m.group(1) or m.group(2)), name).lower()


def to_camel(name: str) -> str:
    """``output_document_id`` -> ``outputDocumentId``. Already-camel names are kept."""
    if "_" not in name:
        return name
    head, *rest = name.split("_")
    return head + "".join(part[:1].upper() + part[1:] for part in rest)


def parse_datetime(value: Any) -> Any:
    """An RFC 3339 string as an aware ``datetime``; anything else unchanged."""
    if not isinstance(value, str) or len(value) < 10:
        return value
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Python 3.10 reads at most 6 fractional digits.
    match = re.match(r"^(.*?\.)(\d+)(.*)$", text)
    if match and len(match.group(2)) > 6:
        text = match.group(1) + match.group(2)[:6] + match.group(3)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _int(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return value
    return value


def _float(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    return value


def _identity(value: Any) -> Any:
    return value


def _wrap(value: Any) -> Any:
    if isinstance(value, dict):
        return ApiObject(value)
    if isinstance(value, list):
        return [_wrap(item) for item in value]
    return value


class Conv:
    """Converters the generated models use for each field."""

    int_: ClassVar[Callable[[Any], Any]] = staticmethod(_int)
    float_: ClassVar[Callable[[Any], Any]] = staticmethod(_float)
    any_: ClassVar[Callable[[Any], Any]] = staticmethod(_identity)
    obj: ClassVar[Callable[[Any], Any]] = staticmethod(_wrap)
    dt: ClassVar[Callable[[Any], Any]] = staticmethod(parse_datetime)

    @staticmethod
    def list_(item: Callable[[Any], Any]) -> Callable[[Any], Any]:
        def convert(value: Any) -> Any:
            if isinstance(value, list):
                return [item(entry) for entry in value]
            return value

        return convert

    @staticmethod
    def model(cls: type[Model]) -> Callable[[Any], Any]:
        def convert(value: Any) -> Any:
            if isinstance(value, dict):
                return cls.from_json(value)
            return value

        return convert


class Model:
    """Base of the typed dataclass models.

    Subclasses are ``@dataclass(kw_only=True)`` classes that list their fields
    in ``__wf_fields__`` as ``(attribute, json_key, converter)``.
    """

    __wf_fields__: ClassVar[tuple[tuple[str, str, Callable[[Any], Any]], ...]] = ()

    extra: dict[str, Any]
    _raw: dict[str, Any]

    def __post_init__(self) -> None:
        if "extra" not in self.__dict__:
            object.__setattr__(self, "extra", {})
        if "_raw" not in self.__dict__:
            object.__setattr__(self, "_raw", {})

    @classmethod
    def from_json(cls: type[_M], data: Mapping[str, Any]) -> _M:
        """Builds the model from the API's JSON object."""
        values: dict[str, Any] = {}
        known: set[str] = set()
        for attribute, key, convert in cls.__wf_fields__:
            known.add(key)
            if key in data:
                raw = data[key]
                try:
                    values[attribute] = None if raw is None else convert(raw)
                except Exception:  # a value of an unexpected shape is kept as sent
                    values[attribute] = raw
        extra = {key: _wrap(value) for key, value in data.items() if key not in known}
        init: dict[str, Any] = {}
        for item in dataclasses.fields(cls):  # type: ignore[arg-type]
            if not item.init:
                continue
            if item.name in values:
                init[item.name] = values[item.name]
            elif item.default is dataclasses.MISSING and item.default_factory is dataclasses.MISSING:
                init[item.name] = None  # a required member the API left out
        instance = cls(**init)
        object.__setattr__(instance, "extra", extra)
        object.__setattr__(instance, "_raw", dict(data))
        return instance

    def to_dict(self) -> dict[str, Any]:
        """The JSON object exactly as the API sent it (camelCase keys)."""
        raw: dict[str, Any] = getattr(self, "_raw", {})
        return dict(raw)

    def __getattr__(self, name: str) -> Any:
        # Reached only for names that are not fields: read extra members by
        # their snake_case name.
        if name.startswith("_"):
            raise AttributeError(name)
        extra: dict[str, Any] = self.__dict__.get("extra") or {}
        if name in extra:
            return extra[name]
        camel = to_camel(name)
        if camel in extra:
            return extra[camel]
        raise AttributeError(f"{type(self).__name__} has no attribute {name!r}")


class ApiObject:
    """A JSON object of the API, read by snake_case attribute or by key.

    It is not a ``dict`` so that members named ``items`` or ``keys`` stay
    readable as attributes; ``to_dict()`` returns the plain JSON object.

    >>> obj = ApiObject({"nextCursor": None, "items": []})
    >>> obj.next_cursor is None
    True
    """

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[str, Any] | None = None) -> None:
        object.__setattr__(self, "_data", dict(data or {}))

    def __getattr__(self, name: str) -> Any:
        if name.startswith("__"):
            raise AttributeError(name)
        data: dict[str, Any] = object.__getattribute__(self, "_data")
        if name in data:
            return _wrap(data[name])
        camel = to_camel(name)
        if camel in data:
            return _wrap(data[camel])
        raise AttributeError(f"this object has no member {name!r} (members: {', '.join(sorted(data)) or 'none'})")

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("API objects are read-only; copy to_dict() to change values")

    def __getitem__(self, key: str) -> Any:
        return _wrap(self._data[key])

    def __iter__(self) -> Iterator[str]:
        return iter(self._data)

    def __len__(self) -> int:
        return len(self._data)

    def __contains__(self, key: object) -> bool:
        return key in self._data

    def __eq__(self, other: object) -> bool:
        if isinstance(other, ApiObject):
            return bool(self._data == other._data)
        if isinstance(other, Mapping):
            return bool(self._data == dict(other))
        return NotImplemented

    def __hash__(self) -> int:  # pragma: no cover - mappings are not hashable
        raise TypeError("ApiObject is not hashable")

    def __repr__(self) -> str:
        return f"ApiObject({self._data!r})"

    def __dir__(self) -> list[str]:
        return sorted({to_snake(key) for key in self._data})

    def to_dict(self) -> dict[str, Any]:
        """The JSON object as the API sent it (camelCase keys)."""
        return dict(self._data)
