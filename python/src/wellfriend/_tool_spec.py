"""The shape of one tool, as the generated catalog describes it."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

__all__ = ["ToolSpec"]


@dataclass(frozen=True)
class ToolSpec:
    """One tool of the catalog: its inputs, its parameters and its asset files."""

    id: str
    name: str
    min_files: int = 1
    max_files: int = 1
    params: Mapping[str, str] = field(default_factory=dict)
    """snake_case parameter name -> the API's camelCase name."""
    string_choices: frozenset[str] = frozenset()
    """Parameters whose choices are numbers written as strings ("90")."""
    assets: Mapping[str, str] = field(default_factory=dict)
    """Asset parameter (camelCase) -> ``document`` (uploaded) or ``inline`` (sent as base64)."""
    object_items: frozenset[str] = frozenset()
    """Array parameters whose items are objects with camelCase keys."""

    @property
    def multi_input(self) -> bool:
        return self.max_files > 1
