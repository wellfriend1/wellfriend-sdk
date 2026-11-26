"""Pages of list results and auto-paging iteration.

``for doc in wf.documents.list():`` walks every page; ``page.items`` is one
page and ``page.next_page()`` fetches the next. The async form is
``async for doc in wf.documents.list():`` (or ``await`` it for one page).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Generator, Iterator
from typing import Any, Generic, TypeVar

__all__ = ["SyncPage", "AsyncPage", "AsyncPaginator"]

T = TypeVar("T")


def _parse(raw: Any, item: Callable[[Any], T]) -> tuple[list[T], str | None]:
    if isinstance(raw, list):
        return [item(entry) for entry in raw], None
    if not isinstance(raw, dict):
        return [], None
    items = raw.get("items")
    if not isinstance(items, list):
        items = []
    cursor = raw.get("nextCursor")
    return [item(entry) for entry in items], cursor if isinstance(cursor, str) and cursor else None


class SyncPage(Generic[T]):
    """One page of a list; iterating it walks every following page too."""

    items: list[T]
    next_cursor: str | None

    def __init__(self, raw: Any, item: Callable[[Any], T], fetch: Callable[[str], SyncPage[T]] | None) -> None:
        self.items, self.next_cursor = _parse(raw, item)
        self._fetch = fetch if self.next_cursor else None

    def has_next_page(self) -> bool:
        return self._fetch is not None and self.next_cursor is not None

    def next_page(self) -> SyncPage[T] | None:
        """The next page, or ``None`` after the last one."""
        if self._fetch is None or self.next_cursor is None:
            return None
        return self._fetch(self.next_cursor)

    def iter_pages(self) -> Iterator[SyncPage[T]]:
        page: SyncPage[T] | None = self
        while page is not None:
            yield page
            page = page.next_page()

    def __iter__(self) -> Iterator[T]:
        for page in self.iter_pages():
            yield from page.items

    def __len__(self) -> int:
        return len(self.items)

    def __repr__(self) -> str:
        return f"SyncPage(items={len(self.items)}, next_cursor={self.next_cursor!r})"


class AsyncPage(Generic[T]):
    """One page of a list (async)."""

    items: list[T]
    next_cursor: str | None

    def __init__(
        self, raw: Any, item: Callable[[Any], T], fetch: Callable[[str], Awaitable[AsyncPage[T]]] | None
    ) -> None:
        self.items, self.next_cursor = _parse(raw, item)
        self._fetch = fetch if self.next_cursor else None

    def has_next_page(self) -> bool:
        return self._fetch is not None and self.next_cursor is not None

    async def next_page(self) -> AsyncPage[T] | None:
        if self._fetch is None or self.next_cursor is None:
            return None
        return await self._fetch(self.next_cursor)

    async def iter_pages(self) -> AsyncIterator[AsyncPage[T]]:
        page: AsyncPage[T] | None = self
        while page is not None:
            yield page
            page = await page.next_page()

    async def __aiter__(self) -> AsyncIterator[T]:
        async for page in self.iter_pages():
            for entry in page.items:
                yield entry

    def __len__(self) -> int:
        return len(self.items)

    def __repr__(self) -> str:
        return f"AsyncPage(items={len(self.items)}, next_cursor={self.next_cursor!r})"


class AsyncPaginator(Generic[T]):
    """``await`` it for the first page, or ``async for`` over every item."""

    def __init__(self, first: Callable[[], Awaitable[AsyncPage[T]]]) -> None:
        self._first = first

    def __await__(self) -> Generator[Any, None, AsyncPage[T]]:
        return self._first().__await__()

    async def __aiter__(self) -> AsyncIterator[T]:
        page = await self._first()
        async for entry in page:
            yield entry
