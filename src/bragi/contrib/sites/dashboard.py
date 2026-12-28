"""What a site's dashboard lists: writing in progress, and work other plugins report."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple

from flask import current_app, url_for
from sqlalchemy import select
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
    is_editor = has_role("editor", site.id)
    drafts = select(Post.updated_at, Post.title, Post.id).where(
        Post.site_id == site.id,
        Post.status == PostStatus.DRAFT,
        # Listed once, as staged edits.
        Post.id.not_in(select(PostWorkingCopy.post_id)),
    )
    if not is_editor:
        drafts = drafts.where(Post.author_id == user_id)
    found = [
        Writing(edited, "Post", title, url_for("post_admin.edit_post", post_id=id_), False)
        for edited, title, id_ in db.execute(drafts)
    ]
    if is_editor:
        found += [
            Writing(
                edited,
                "Post",
                title,
                url_for("post_admin.post_working_copy_editor", post_id=id_),
                True,
            )
            for edited, title, id_ in db.execute(
                select(PostWorkingCopy.updated_at, Post.title, Post.id)
                .join(Post, Post.id == PostWorkingCopy.post_id)
                .where(Post.site_id == site.id)
            )
        ]
        found += [
            Writing(edited, "Page", title, url_for("page_admin.edit_page", page_id=id_), False)
            for edited, title, id_ in db.execute(
                select(Page.updated_at, Page.title, Page.id).where(
                    Page.site_id == site.id,
                    Page.status == PageStatus.DRAFT,
                    Page.id.not_in(select(PageWorkingCopy.page_id)),
                )
            )
        ]
        found += [
            Writing(
                edited, "Page", title, url_for("page_admin.working_copy_editor", page_id=id_), True
            )
            for edited, title, id_ in db.execute(
                select(PageWorkingCopy.updated_at, Page.title, Page.id)
                .join(Page, Page.id == PageWorkingCopy.page_id)
                .where(Page.site_id == site.id)
            )
        ]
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
