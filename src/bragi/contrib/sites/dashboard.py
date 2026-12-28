"""What a site's dashboard lists: writing in progress, and work other plugins report."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

from flask import current_app, url_for
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from bragi.api import AdminTask
from bragi.core.models.page import Page, PageStatus
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.site import Site
from bragi.core.permissions import has_role, permission_allows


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
    # A draft that also has staged edits is listed once, as staged edits.
    drafts = select(Post.updated_at, Post.title, Post.id).where(
        Post.site_id == site.id,
        Post.status == PostStatus.DRAFT,
        Post.id.not_in(select(PostWorkingCopy.post_id)),
    )
    if not is_editor:
        drafts = drafts.where(Post.author_id == user_id)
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


def open_tasks(db: Session, site: Site) -> list[AdminTask]:
    """Work the plugins report for `site` that the user may do, by label."""
    reported = current_app.extensions["plugin_manager"].hook.admin_tasks(site=site, session=db)
    return sorted(
        (
            task
            for tasks in reported
            for task in tasks
            if task.count and permission_allows(task.permission, site)
        ),
        key=lambda task: task.label,
    )
