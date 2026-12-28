"""Admin moderation: list, approve, reject received webmentions."""

from __future__ import annotations

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask.typing import ResponseReturnValue
from sqlalchemy import ColumnElement, and_, or_, select, true

from bragi.api import Crumb, set_breadcrumbs
from bragi.core.db import SessionLocal
from bragi.core.list_filters import Filters, filter_tabs
from bragi.core.models.post import Post
from bragi.core.models.user_site_role import Role
from bragi.core.models.webmention import Webmention, WebmentionStatus
from bragi.core.pagination import last_page, list_args, page_arg, search_arg
from bragi.core.permissions import has_role, require_role, resolve_site_or_abort

bp = Blueprint(
    "webmentions_admin",
    __name__,
    template_folder="templates",
    url_prefix="/admin/sites/<string:site_slug>/webmentions",
)

PAGE_SIZE = 50

# The same test as the public post page: both must hold for a mention to show.
_APPROVED = and_(Webmention.approved.is_(True), Webmention.status == WebmentionStatus.VERIFIED)

_FILTERS: Filters = {
    "": (
        "To review",
        and_(
            Webmention.status.in_([WebmentionStatus.PENDING, WebmentionStatus.VERIFIED]),
            ~_APPROVED,
        ),
    ),
    "approved": ("Approved", _APPROVED),
    "rejected": ("Rejected", Webmention.status == WebmentionStatus.REJECTED),
    "failed": ("Failed", Webmention.status == WebmentionStatus.FAILED),
    "all": ("All", true()),
}


@bp.route("/", methods=["GET"])
def list_webmentions(site_slug: str) -> ResponseReturnValue:
    """The mentions that need a decision, or those of another filter; newest first."""
    set_breadcrumbs(Crumb("Webmentions", None))
    query = search_arg()

    with SessionLocal() as db:
        site = resolve_site_or_abort(db, site_slug)
        found: list[ColumnElement[bool]] = [Webmention.site_id == site.id]
        if query:
            found.append(
                or_(
                    Webmention.source_url.contains(query, autoescape=True),
                    Webmention.target_url.contains(query, autoescape=True),
                    Webmention.author_name.contains(query, autoescape=True),
                    Webmention.content_text.contains(query, autoescape=True),
                )
            )
        tabs, status, total = filter_tabs(db, Webmention, found, _FILTERS)
        found.append(_FILTERS[status][1])
        pages = last_page(total, PAGE_SIZE)
        page = min(page_arg(), pages)
        rows = db.scalars(
            select(Webmention)
            .where(*found)
            .order_by(Webmention.created_at.desc(), Webmention.id.desc())
            .limit(PAGE_SIZE)
            .offset((page - 1) * PAGE_SIZE)
        ).all()
        post_titles = {
            post_id: title
            for post_id, title in db.execute(
                select(Post.id, Post.title).where(Post.id.in_([row.post_id for row in rows]))
            )
        }
        is_editor = has_role(Role.EDITOR, site.id)

    return render_template(
        "admin/webmentions/list.html",
        rows=rows,
        is_editor=is_editor,
        post_titles=post_titles,
        tabs=tabs,
        status=status,
        query=query,
        page=page,
        pages=pages,
        list_args=list_args(),
    )


def _moderate(site_slug: str, ids: list[int], *, approve: bool) -> int:
    """Approve or reject the site's mentions among `ids`; return how many.

    Editors only: what appears under a post is a decision about the site,
    also when an author wrote that post. A rejected mention stays in the
    list and can still be approved. One that was never verified cannot: its
    source was not seen to link here. `verified_at` decides that and not the
    status, because rejecting replaces the status.
    """
    with SessionLocal() as db:
        site = resolve_site_or_abort(db, site_slug)
        require_role(Role.EDITOR, site.id)
        found = select(Webmention).where(Webmention.site_id == site.id, Webmention.id.in_(ids))
        if approve:
            found = found.where(Webmention.verified_at.is_not(None))
        rows = db.scalars(found).all()
        for row in rows:
            row.approved = approve
            row.status = WebmentionStatus.VERIFIED if approve else WebmentionStatus.REJECTED
        db.commit()
    return len(rows)


def _moderate_one(site_slug: str, row_id: int, *, approve: bool) -> ResponseReturnValue:
    if not _moderate(site_slug, [row_id], approve=approve):
        abort(404)
    flash("Webmention approved." if approve else "Webmention rejected.", "success")
    return redirect(url_for("webmentions_admin.list_webmentions", **list_args()))


def _moderate_selected(site_slug: str, *, approve: bool) -> ResponseReturnValue:
    verb = "approved" if approve else "rejected"
    count = _moderate(site_slug, request.form.getlist("ids", type=int), approve=approve)
    if count:
        flash(f"{verb.capitalize()} {count} webmention{'s' if count != 1 else ''}.", "success")
    else:
        flash(f"No webmentions selected that can be {verb}.", "warning")
    return redirect(url_for("webmentions_admin.list_webmentions", **list_args()))


@bp.route("/<int:row_id>/approve", methods=["POST"])
def approve(site_slug: str, row_id: int) -> ResponseReturnValue:
    return _moderate_one(site_slug, row_id, approve=True)


@bp.route("/<int:row_id>/reject", methods=["POST"])
def reject(site_slug: str, row_id: int) -> ResponseReturnValue:
    return _moderate_one(site_slug, row_id, approve=False)


@bp.route("/bulk/approve", methods=["POST"])
def bulk_approve(site_slug: str) -> ResponseReturnValue:
    return _moderate_selected(site_slug, approve=True)


@bp.route("/bulk/reject", methods=["POST"])
def bulk_reject(site_slug: str) -> ResponseReturnValue:
    return _moderate_selected(site_slug, approve=False)
