"""What a site's dashboard lists: writing in progress, and work other plugins report."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, NamedTuple

from flask import current_app, url_for
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from bragi.core.models.page import Page, PageStatus
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.site import Site
from bragi.core.permissions import has_role, permission_allows

log = logging.getLogger(__name__)


class Writing(NamedTuple):
    """An unfinished post or page."""

    edited: datetime
    kind: str
    title: str
    url: str
    staged: bool


def writing_in_progress(db: Session, site: Site, user_id: int) -> list[Writing]:
    """Drafts and staged edits the user can open, last edited first.

    Follows the editors' own rules: below editor, a user opens only their
    own posts, and neither pages nor working copies.
    """
    found: list[Writing] = []

    def add(kind: str, endpoint: str, staged: bool, query: Select[datetime, str, int]) -> None:
        for edited, title, id_ in db.execute(query):
            key: dict[str, Any] = {f"{kind.lower()}_id": id_}
            found.append(Writing(edited, kind, title, url_for(endpoint, **key), staged))

    is_editor = has_role("editor", site.id)
    # Whoever sees staged edits gets a draft that has them once, as staged
    # edits. An author does not see them, but can still open the draft.
    drafts = select(Post.updated_at, Post.title, Post.id).where(
        Post.site_id == site.id,
        Post.status == PostStatus.DRAFT,
        Post.id.not_in(select(PostWorkingCopy.post_id)) if is_editor else Post.author_id == user_id,
    )
    add("Post", "post_admin.edit_post", False, drafts)
    if is_editor:
        add(
            "Post",
            "post_admin.post_working_copy_editor",
            True,
            select(PostWorkingCopy.updated_at, Post.title, Post.id)
            .join(Post, Post.id == PostWorkingCopy.post_id)
            .where(Post.site_id == site.id),
        )
        add(
            "Page",
            "page_admin.edit_page",
            False,
            select(Page.updated_at, Page.title, Page.id).where(
                Page.site_id == site.id,
                Page.status == PageStatus.DRAFT,
                Page.id.not_in(select(PageWorkingCopy.page_id)),
            ),
        )
        add(
            "Page",
            "page_admin.working_copy_editor",
            True,
            select(PageWorkingCopy.updated_at, Page.title, Page.id)
            .join(Page, Page.id == PageWorkingCopy.page_id)
            .where(Page.site_id == site.id),
        )
    return sorted(found, reverse=True)


class Task(NamedTuple):
    """Work waiting on the site, ready to show."""

    label: str
    waiting: int
    url: str


def open_tasks(db: Session, site: Site) -> list[Task]:
    """Work the plugins report for `site` that the user may do, by label.

    A plugin that fails is logged and skipped, as for notices: this is the
    page people land on after signing in.
    """
    found: list[Task] = []
    given = {"site": site, "session": db}
    for impl in current_app.extensions["plugin_manager"].hook.admin_tasks.get_hookimpls():
        try:
            found += [
                Task(
                    str(task.label), int(task.count), url_for(task.endpoint, **task.endpoint_kwargs)
                )
                for task in impl.function(**{name: given[name] for name in impl.argnames}) or ()
                if task.count and permission_allows(task.permission, site)
            ]
        except Exception:
            # A failed write would make every later query on the session fail.
            db.rollback()
            log.warning("admin_tasks in plugin %r failed; skipped", impl.plugin_name, exc_info=True)
    return sorted(found)
