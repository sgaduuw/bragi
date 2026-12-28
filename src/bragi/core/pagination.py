"""Request-arg helpers for paginated list views."""

from __future__ import annotations

from typing import Any

from flask import request

# SQLite refuses offsets above 64 bits; no list has this many pages.
_MAX_PAGE = 1_000_000_000


def page_arg(default: int = 1) -> int:
    """Return the `?page=` query arg as an int from 1 up to `_MAX_PAGE`.

    Missing or non-integer input falls back to `default` (also clamped
    to >= 1). This is the graceful-degradation shape shared by the admin
    list views and delivery search: a garbage `?page=foo` renders page 1
    rather than 500ing on the `int()`.

    The public post index deliberately does NOT use this. A canonical
    content URL shouldn't silently serve page 1 for a bad page arg, so
    that view 404s instead and keeps its own parse.
    """
    try:
        return min(max(1, int(request.args.get("page", ""))), _MAX_PAGE)
    except ValueError:
        return max(1, default)


def search_arg() -> str:
    """Return the `?q=` search text. SQLite refuses very long LIKE patterns."""
    return request.args.get("q", "").strip()[:200]


def last_page(total: int, per_page: int) -> int:
    """Return the number of the last page; an empty list still has page 1."""
    return max(1, -(-total // per_page))


def list_args() -> dict[str, Any]:
    """The admin list's filter, search and page, for links that must keep them.

    Row and bulk actions carry these in their own query string, so they
    return to the view they were used from.
    """
    return {k: v for k in ("status", "q", "page") if (v := request.args.get(k))}
