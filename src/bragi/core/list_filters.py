"""The filter tabs above an admin list, with the number of rows behind each."""

from __future__ import annotations

from typing import Any

from flask import request
from sqlalchemy import ColumnElement, func, select
from sqlalchemy.orm import Session

# Key in `?status=` -> (label, condition). The key "" is the list's default view.
Filters = dict[str, tuple[str, ColumnElement[bool]]]


def filter_tabs(
    db: Session, model: Any, found: list[ColumnElement[bool]], filters: Filters
) -> tuple[list[tuple[str, str, int]], str, int]:
    """Return the tabs to show, the chosen filter and how many rows it holds.

    `found` limits the counts to the site and the search. Empty filters are
    left out, except the default one and the one in use.
    """
    counts = db.execute(
        select(*(func.count().filter(condition) for _, condition in filters.values()))
        .select_from(model)
        .where(*found)
    ).one()
    status = request.args.get("status", "")
    if status not in filters:
        status = ""
    tabs = [
        (key, label, count)
        for (key, (label, _)), count in zip(filters.items(), counts, strict=True)
        if count or key in ("", status)
    ]
    return tabs, status, next(count for key, _, count in tabs if key == status)
