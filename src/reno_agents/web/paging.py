"""Paging for list pages: 50 rows a page, with previous and next links that keep the filters."""

from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlencode

PAGE_SIZE = 50
MAX_PAGE = 100_000
T = TypeVar("T")


@dataclass(frozen=True)
class Pager:
    page: int
    pages: int
    total: int
    prev_url: str | None
    next_url: str | None


def page_url(path: str, params: dict[str, str], page: int) -> str:
    """``path`` with the filter ``params`` and, past the first page, ``page=<n>``."""
    query = {**params, **({"page": str(page)} if page > 1 else {})}
    return path + ("?" + urlencode(query) if query else "")


def make_pager(path: str, params: dict[str, str], page: int, total: int) -> Pager:
    """A page past the end is allowed (it shows no rows); its "previous" link goes to the last."""
    pages = max(1, -(-total // PAGE_SIZE))
    return Pager(
        page=page,
        pages=pages,
        total=total,
        prev_url=page_url(path, params, min(page - 1, pages)) if page > 1 else None,
        next_url=page_url(path, params, page + 1) if page < pages else None,
    )


def page_slice(items: list[T], page: int) -> list[T]:
    return items[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
