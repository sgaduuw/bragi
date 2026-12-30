"""Redirect write helpers shared across the core and its plugins.

The `bragi.contrib.redirects` plugin owns redirect *resolution* (the
`resolve_redirect` hook + middleware) and the admin UI, but the write
primitive lives here so any subsystem that needs to record a 301 (slug
renames, tag renames/merges, future movers) can reuse it without crossing
the contrib boundary (a plugin may import `bragi.core.*` but not a sibling
`bragi.contrib.*`).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

from sqlalchemy import func, select

from bragi.core.models.page import Page, PageKind
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.redirect import MatchType, Redirect, RedirectSource
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.url import page_url_for, post_index_url_for, post_url_for, tag_url_for


def upsert_redirect(
    session: Any,
    *,
    site_id: int,
    source_path: str,
    target: str,
    match_type: str,
    source: str = RedirectSource.SLUG_CHANGE,
    posts_move: bool = True,
) -> None:
    """Insert or update a 301 redirect with the given `source` label.

    Idempotent on (site_id, source_path, match_type): a churn of
    foo -> bar -> foo -> qux updates the row in place rather than
    crashing the UNIQUE constraint or stacking dead rules. The
    `source` label distinguishes slug-change, tag-change, kind-change,
    and home-page-change rows in the redirects admin.

    Flushes but does NOT commit: the caller (the content/admin request
    handler) owns the single commit after the full hook chain, so the
    content row, FTS index, redirect, and internal-links edges land in
    one transaction (issue #430). The flush makes this row visible to a
    later `upsert_redirect` call's collision SELECT within the same
    request (the session has autoflush off), so two overlapping upserts
    can't stack a duplicate.

    A PREFIX rule turns off the EXACT rules earlier edits left for the
    content that moves along, see `_turn_off_outdated_rules`. Pass
    `posts_move=False` if the posts were not below `source_path`.
    """
    if match_type == MatchType.PREFIX:
        _turn_off_outdated_rules(session, site_id, source_path, target, posts_move)
    existing = session.execute(
        select(Redirect).where(
            Redirect.site_id == site_id,
            Redirect.source_path == source_path,
            Redirect.match_type == match_type,
        )
    ).scalar_one_or_none()
    if existing is not None:
        changed = existing.target != target or not existing.active or existing.source != source
        if changed:
            existing.target = target
            existing.status_code = 301
            existing.active = True
            existing.source = source
            session.flush()
        return
    session.add(
        Redirect(
            site_id=site_id,
            source_path=source_path,
            target=target,
            status_code=301,
            match_type=match_type,
            source=source,
            active=True,
        )
    )
    session.flush()


def _turn_off_outdated_rules(
    session: Any, site_id: int, old: str, new: str, posts_move: bool
) -> None:
    """Turn off rules left by edits for content that moves from `old` to `new`.

    A post renamed and renamed back has one at its own address. It does
    nothing while the post answers there, but would win from the PREFIX rule
    once the blog moves, and lead to where the post was in between. The rule
    of a post that did move on stays. Pages: `_redirect_pages_below`.
    """
    session.flush()  # callers may not have, and this reads the tables
    rules = session.scalars(
        select(Redirect).where(
            Redirect.site_id == site_id,
            func.substr(Redirect.source_path, 1, len(old)) == old,
            Redirect.match_type == MatchType.EXACT,
            Redirect.source.in_(RedirectSource.FROM_EDITS),
            Redirect.active,
        )
    ).all()
    urls: list[str | None] = [new]
    site = session.get(Site, site_id)
    if posts_move and rules and site is not None and post_index_url_for(site, db=session) == new:
        posts = select(Post.slug, Post.published_at).where(
            Post.site_id == site_id,
            Post.status.in_((PostStatus.PUBLISHED, PostStatus.UNLISTED)),
        )
        for slug, published_at in session.execute(posts):
            urls.append(post_url_for(site, slug, published_at=published_at, db=session))
        for slug in session.scalars(select(Tag.slug).where(Tag.site_id == site_id)):
            urls.append(tag_url_for(site, slug, db=session))
    # Rules hold decoded addresses, except for posts imported with an encoded slug.
    moved = {unquote(url) for url in urls if url}
    for rule in rules:
        if unquote(new + rule.source_path[len(old) :]) in moved:
            rule.active = False
    session.flush()


def redirect_home_page(session: Any, page: Page, *, posts_move: bool = True) -> None:
    """Lead the own address of the home page to `/`, so it has one address.

    An index gets a PREFIX rule: its posts and tags move to `/` too.
    """
    upsert_redirect(
        session,
        site_id=page.site_id,
        source_path=page_url_for(page, db=session),
        target="/",
        match_type=MatchType.PREFIX if page.kind == PageKind.POST_INDEX else MatchType.EXACT,
        source=RedirectSource.HOME_PAGE_CHANGE,
        posts_move=posts_move,
    )
