"""Redirect write helpers shared across the core and its plugins.

The `bragi.contrib.redirects` plugin owns redirect *resolution* (the
`resolve_redirect` hook + middleware) and the admin UI, but the write
primitive lives here so any subsystem that needs to record a 301 (slug
renames, tag renames/merges, future movers) can reuse it without crossing
the contrib boundary (a plugin may import `bragi.core.*` but not a sibling
`bragi.contrib.*`).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import suppress
from typing import Any
from urllib.parse import quote, unquote

from sqlalchemy import and_, func, or_, select

from bragi.core.models.page import Page, PageKind
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.redirect import MatchType, Redirect, RedirectSource
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.url import (
    _permalink_date_segments,
    former_tag_segments,
    normalize_permalink_style,
    page_url_for,
    permalink_style_for,
    post_index_url_for,
    post_url_for,
    tag_segment_for,
    tag_url_for,
)

# Far more than a page is renamed in practice, so a chain that gets here
# has no end.
MAX_REDIRECT_HOPS = 20

_PUBLIC = (PostStatus.PUBLISHED, PostStatus.UNLISTED)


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
    content that moves along, see `turn_off_outdated_rules`. Pass
    `posts_move=False` if the posts were not below `source_path`.
    """
    if match_type == MatchType.PREFIX:
        turn_off_outdated_rules(session, site_id, source_path, target, posts_move)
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


def turn_off_outdated_rules(
    session: Any,
    site_id: int,
    old: str,
    new: str,
    posts_move: bool = True,
    *,
    keep_working: bool = False,
) -> None:
    """Turn off rules left by edits for content that moves from `old` to `new`.

    A post renamed and renamed back has one at its own address. It does
    nothing while the post answers there, but would win from the PREFIX rule
    once the blog moves, and lead to where the post was in between. The rule
    of a post that did move on stays. So a draft's address only counts if the
    rule there leads back to it.
    With `keep_working`, so does one that leads to a post or tag.
    Pages: `_redirect_pages_below`.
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
    offline: set[str] = set()
    site = session.get(Site, site_id)
    if posts_move and rules and site is not None and post_index_url_for(site, db=session) == new:
        posts = select(Post.slug, Post.published_at, Post.status).where(Post.site_id == site_id)
        for slug, published_at, status in session.execute(posts):
            url = post_url_for(site, slug, published_at=published_at, db=session)
            if status in _PUBLIC:
                urls.append(url)
            elif url:
                offline.add(unquote(url))
        for slug in session.scalars(select(Tag.slug).where(Tag.site_id == site_id)):
            urls.append(tag_url_for(site, slug, db=session))
    # Rules hold decoded addresses, except for posts imported with an encoded slug.
    moved = {unquote(url) for url in urls if url}
    for rule in rules:
        url = unquote(new + rule.source_path[len(old) :])
        if url in moved and not keep_working:
            rule.active = False
        elif url in moved or url in offline:
            led_to = edit_rules_lead_to(session, site_id, rule.source_path)
            if keep_working and led_to & moved:
                continue
            if url in moved or rule.source_path in led_to:
                rule.active = False
    session.flush()


def edit_rules_lead_to(session: Any, site_id: int, path: str) -> set[str]:
    """Every address the rules left by edits lead to from `path`, one after another."""
    found: set[str] = set()
    while True:
        row = session.execute(
            select(Redirect.source_path, Redirect.target)
            .where(
                Redirect.site_id == site_id,
                Redirect.active,
                Redirect.source.in_(RedirectSource.FROM_EDITS),
                or_(
                    and_(Redirect.match_type == MatchType.EXACT, Redirect.source_path == path),
                    and_(
                        Redirect.match_type == MatchType.PREFIX,
                        func.substr(path, 1, func.length(Redirect.source_path))
                        == Redirect.source_path,
                    ),
                ),
            )
            .order_by(Redirect.match_type, func.length(Redirect.source_path).desc())  # exact first
            .limit(1)
        ).first()
        if row is None:
            return found
        path = row.target + path[len(row.source_path) :]
        # A prefix rule can apply to its own result and make it longer.
        if path in found or len(found) == MAX_REDIRECT_HOPS:
            return found
        found.add(path)


def rules_by_hand(session: Any, site_id: int) -> Callable[[str], bool]:
    """A test for whether a rule no edit wrote applies to an address."""
    rules = session.execute(
        select(Redirect.match_type, Redirect.source_path).where(
            Redirect.site_id == site_id,
            Redirect.active,
            Redirect.source.not_in(RedirectSource.FROM_EDITS),
        )
    ).all()
    exact = {source for kind, source in rules if kind == MatchType.EXACT}
    prefixes = tuple(source for kind, source in rules if kind == MatchType.PREFIX)
    patterns = []
    for kind, source in rules:
        if kind == MatchType.REGEX:
            with suppress(re.error):  # the resolver skips and logs those
                patterns.append(re.compile(source))
    return lambda path: (
        path in exact or path.startswith(prefixes) or any(p.fullmatch(path) for p in patterns)
    )


def redirect_posts_from_root(
    session: Any, site: Site, *, style: str | None = None, blog: Page | None = None
) -> None:
    """Rules for posts and tags that were at `/`, when the blog stops being home.

    One each: a PREFIX rule for `/` would catch every address of the site.
    Rules made by hand stay. If another page is the blog now, pass it as `blog`
    and the permalink style the posts had as `style`. A draft counts too: the
    rules work once it is published.
    """
    session.flush()  # callers may not have, and this reads the tables
    index = post_index_url_for(site, db=session)
    new_style = permalink_style_for(site, db=session)
    if index is None and blog is not None:
        index = page_url_for(blog, db=session)
        new_style = normalize_permalink_style(blog.extra_settings.get("permalink_style"))
    if index is None or index == "/":
        return
    if style is None:
        style = new_style
    by_hand = rules_by_hand(session, site.id)

    def add(old: str, new: str, match_type: str = MatchType.EXACT) -> None:
        if not by_hand(old):
            upsert_redirect(
                session,
                site_id=site.id,
                source_path=old,
                target=new,
                match_type=match_type,
                source=RedirectSource.HOME_PAGE_CHANGE,
                posts_move=False,
            )

    posts = select(Post.slug, Post.published_at, Post.status).where(
        Post.site_id == site.id,
        or_(Post.status.in_(_PUBLIC), Post.published_at.is_not(None)),
    )
    for slug, published_at, status in session.execute(posts).all():
        old, tail = (
            "/".join([*_permalink_date_segments(published_at, s), slug]) + "/"
            for s in (style, new_style)
        )
        old = f"/{old}"
        # An offline post may not take over the old address of another one.
        if status in _PUBLIC or not edit_rules_lead_to(session, site.id, old):
            add(old, index + tail)
    segment = tag_segment_for(site)
    for slug in session.scalars(select(Tag.slug).where(Tag.site_id == site.id)).all():
        add(f"/{segment}/{slug}/", f"{index}{segment}/{quote(slug, safe=':')}/")
    # The feeds of the tags, and the archive. A page may have had that name.
    for name in (segment, *former_tag_segments(site), "archive"):
        page_moved = select(Redirect.id).where(
            Redirect.site_id == site.id,
            Redirect.source_path == f"/{name}/",
            Redirect.source != RedirectSource.HOME_PAGE_CHANGE,
            Redirect.active,
        )
        if session.scalar(page_moved.limit(1)) is None:
            add(f"/{name}/", f"{index}{name}/", MatchType.PREFIX)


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
