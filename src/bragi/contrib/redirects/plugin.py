"""Redirects plugin hook implementations.

Provides the canonical `resolve_redirect` hookimpl. Resolution
order against the `redirects` table (all site-scoped + active):

1. EXACT match on `source_path`.
2. PREFIX match, longest `source_path` first; the unmatched tail
   of the request path is appended to the target.
3. REGEX match, first row whose pattern fully matches the path;
   capture groups expand into the target via `\\1`, `\\2`, ...
4. No rule at all, or only ones from edits that go round in a circle: see
   `_address_in_blog`.

A bad regex (uncompilable pattern) is skipped with a warning so
one malformed row never 500s the resolver.

A match whose final target would leave the host its rule names gives
a 404 (see `_keeps_host`).

Rules used by a request get their `hit_count` and `last_hit_at`
updated at its end. This is best-effort: a DB failure logs and the
redirect is still served (a counter glitch never becomes a 500).
"""

from __future__ import annotations

import logging
import re
from typing import Any, cast
from urllib.parse import quote, unquote, urlsplit

from flask import Blueprint, Flask, Response, g, has_app_context
from sqlalchemy import func, select, update

from bragi.api import NavItem, RedirectTarget, hookimpl
from bragi.contrib.redirects.admin import bp as redirect_admin_bp
from bragi.core.db import SessionLocal, write_without_waiting
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.redirect import MatchType, Redirect, RedirectSource
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.redirects import (
    MAX_REDIRECT_HOPS,
    edit_rules_lead_to,
    redirect_home_page,
    redirect_posts_from_root,
    rules_by_hand,
    turn_off_outdated_rules,
    upsert_redirect,
)
from bragi.core.safe_urls import safe_external_url, safe_relative_path
from bragi.core.time import naive_utcnow
from bragi.core.url import (
    former_tag_segments,
    invalidate_post_index_cache,
    normalize_permalink_style,
    page_url_for,
    post_index_url_for,
    post_url_for,
    published_page_at,
    served_page_ids,
    tag_segment_for,
    valid_permalink_date_segments,
)

LOG = logging.getLogger(__name__)


@hookimpl
def on_app_init(app: Flask, registry: object) -> None:
    del registry
    app.after_request(_count_hits)


def _count_hits(response: Response) -> Response:
    """Count each rule this request used, once."""
    ids = g.pop("redirects_used", None)
    if ids:
        try:
            write_without_waiting(
                update(Redirect)
                .where(Redirect.id.in_(ids))
                .values(hit_count=Redirect.hit_count + 1, last_hit_at=naive_utcnow())
            )
        except Exception:
            LOG.exception("Failed to count hits for redirects %s", sorted(ids))
    return response


def _keeps_host(stored: str, resolved: str) -> bool:
    """Whether `resolved` leads to the host the rule was stored with.

    Prefix and regex targets contain part of the visitor's path, which could
    turn `/` into `//evil.example` or `https://new.example` into
    `https://new.example.evil.example`.
    """
    if not stored.startswith(("http://", "https://")):
        return safe_relative_path(resolved) is not None
    try:
        return (
            safe_external_url(resolved) is not None
            and urlsplit(resolved).netloc == urlsplit(stored).netloc
        )
    except ValueError:
        return False


def _resolve_exact(session: Any, site_id: int, path: str) -> Redirect | None:
    return cast(
        "Redirect | None",
        session.execute(
            select(Redirect).where(
                Redirect.site_id == site_id,
                Redirect.source_path == path,
                Redirect.match_type == MatchType.EXACT,
                Redirect.active.is_(True),
            )
        ).scalar_one_or_none(),
    )


def _quote_tail(tail: str) -> str:
    """A piece of a decoded path as part of a URL. Imported tags contain a `%`."""
    return re.sub("[%?#]", lambda m: quote(m[0]), tail)


def _resolve_prefix(session: Any, site_id: int, path: str) -> tuple[Redirect, str] | None:
    """Find the longest active PREFIX rule whose source_path the
    request path starts with. Returns `(row, resolved_target)`
    where `resolved_target` is `row.target` with the unmatched
    tail of the request appended.

    The prefix-match predicate is pushed to SQL via
    `substr(:path, 1, length(source_path)) = source_path`. Using
    `substr` instead of `LIKE :prefix || '%'` avoids having to
    escape LIKE metacharacters (`%`, `_`) that could appear in a
    user-supplied source_path; SQL `substr` is byte-literal. With
    `ORDER BY length(source_path) DESC LIMIT 1`, we ask SQLite for
    the longest matching row directly instead of pulling every
    active prefix rule into memory.
    """
    row = cast(
        "Redirect | None",
        session.execute(
            select(Redirect)
            .where(
                Redirect.site_id == site_id,
                Redirect.match_type == MatchType.PREFIX,
                Redirect.active.is_(True),
                func.substr(path, 1, func.length(Redirect.source_path)) == Redirect.source_path,
            )
            .order_by(func.length(Redirect.source_path).desc())
            .limit(1)
        ).scalar_one_or_none(),
    )
    if row is None:
        return None
    return row, row.target + _quote_tail(path[len(row.source_path) :])


def _resolve_regex(session: Any, site_id: int, path: str) -> tuple[Redirect, str] | None:
    """First active REGEX rule whose pattern fully-matches the path
    wins. Capture groups expand into the target via `match.expand`.
    Uncompilable patterns are logged and skipped."""
    candidates = (
        session.execute(
            select(Redirect)
            .where(
                Redirect.site_id == site_id,
                Redirect.match_type == MatchType.REGEX,
                Redirect.active.is_(True),
            )
            .order_by(Redirect.id)
        )
        .scalars()
        .all()
    )
    for row in candidates:
        try:
            pattern = re.compile(row.source_path)
        except re.error as exc:
            LOG.warning(
                "Skipping redirect id=%s: bad regex %r (%s)",
                row.id,
                row.source_path,
                exc,
            )
            continue
        match = pattern.fullmatch(path)
        if match is None:
            continue
        try:
            resolved = match.expand(row.target)
        except (re.error, IndexError) as exc:
            LOG.warning(
                "Skipping redirect id=%s: target expand failed (%s)",
                row.id,
                exc,
            )
            continue
        return row, resolved
    return None


def _address_in_blog(session: Any, site: Any, path: str, *, in_circle: bool) -> str | None:
    """Where a post or tag is now, if the blog built its addresses differently before.

    Either the tag segment had another name, or a post's date parts differ: the
    blog got another permalink style, or a page with another one became the
    blog. Or the address is at `/`, from when the blog was the home page; a
    draft that replaced it left no rules. A post's slug is unique in its site.
    Of the addresses at `/` or `in_circle`, only the one with the tag's current
    slug is right; otherwise a rule may follow for a tag that was renamed later.
    """
    index = post_index_url_for(site, db=session)
    if index is None:
        return None
    at_root = not path.startswith(index)
    tail = path[1:] if at_root else path[len(index) :]
    first, _, rest = tail.partition("/")
    if at_root:
        # That page may come online here.
        page = select(Page.id).where(
            Page.site_id == site.id, Page.parent_id.is_(None), Page.slug == first
        )
        if session.scalar(page.limit(1)) is not None:
            return None
    segment = tag_segment_for(site)
    if rest and (first in former_tag_segments(site) or (at_root and first == segment)):
        tag = select(Tag.id).where(Tag.site_id == site.id, Tag.slug == rest.partition("/")[0])
        if (in_circle or at_root) and session.scalar(tag) is None:
            return None
        return f"{index}{segment}/{_quote_tail(rest)}"
    *dates, slug = tail.strip("/").split("/")
    if len(dates) > 3 or not valid_permalink_date_segments(dates):
        return None
    post = session.execute(
        select(Post.published_at).where(
            Post.site_id == site.id,
            Post.slug == slug,
            Post.status.in_((PostStatus.PUBLISHED, PostStatus.UNLISTED)),
        )
    ).first()
    if post is None:
        return None
    url = post_url_for(site, slug, published_at=post.published_at, db=session)
    return url if url is not None and unquote(url) != path else None


def _never_ends(session: Any, site_id: int, path: str) -> bool:
    """Whether the rules from `path` go round in a circle without passing a page."""
    found = edit_rules_lead_to(session, site_id, path)
    return (path in found or len(found) == MAX_REDIRECT_HOPS) and not any(
        published_page_at(session, site_id, unquote(address).strip("/").split("/"))
        for address in found
    )


@hookimpl
def resolve_redirect(site: Any, path: str) -> RedirectTarget | None:
    """Look up `path` in the redirects table for the given site.

    Resolution order: exact -> longest prefix -> first regex match ->
    `_address_in_blog`.
    Returns None when nothing matches; the core middleware then
    falls through to a real 404. `site=None` short-circuits to
    None (no site context, nothing to look up against).
    """
    if site is None:
        return None
    with SessionLocal() as session:
        row = _resolve_exact(session, site.id, path)
        resolved_target: str | None = row.target if row is not None else None
        if row is None:
            prefix_hit = _resolve_prefix(session, site.id, path)
            if prefix_hit is not None:
                row, resolved_target = prefix_hit
        if row is None:
            regex_hit = _resolve_regex(session, site.id, path)
            if regex_hit is not None:
                row, resolved_target = regex_hit
        if row is None or row.source in RedirectSource.FROM_EDITS:
            url = _address_in_blog(session, site, path, in_circle=row is not None)
            # Something was renamed and renamed back, or a rule applies to its own
            # result. Checked last: it costs a query for every step.
            if url is not None and (row is None or _never_ends(session, site.id, path)):
                return RedirectTarget(
                    target=url, status_code=301, source=RedirectSource.SLUG_CHANGE
                )
        if row is None or resolved_target is None:
            return None
        # A 410 never sends its target to the browser.
        if row.status_code != 410 and not _keeps_host(row.target, resolved_target):
            return None
        result = RedirectTarget(
            target=resolved_target,
            status_code=row.status_code,
            source=row.source,
        )
        if has_app_context():
            g.setdefault("redirects_used", set()).add(row.id)
        return result


@hookimpl
def register_admin_blueprint() -> Blueprint:
    """Mount the redirects admin Blueprint at /admin/redirects."""
    return redirect_admin_bp


@hookimpl
def register_admin_nav() -> list[NavItem]:
    """Add a Redirects entry under the Manage section."""
    return [
        NavItem(
            label="Redirects",
            endpoint="redirect_admin.list_redirects",
            section="manage",
            weight=30,
            scope="site",
        ),
    ]


# The redirect-upsert primitive moved to `bragi.core.redirects` so
# non-redirect subsystems (tag renames/merges) can reuse it without
# crossing the contrib boundary. Kept as a module-local alias so this
# plugin's callers and their tests are unchanged.
_upsert_redirect = upsert_redirect


def _page_url_with_substituted_slug(session: Any, page: Page, leaf_slug: str) -> str:
    """Recompute a Page's URL using `leaf_slug` instead of the
    persisted slug on `page`.

    Walks the parent chain from `page.parent_id` upward (so the
    chain doesn't include the changed slug), then prepends
    `leaf_slug` at the end. Used to derive the pre-rename URL
    when only the new state is in hand.
    """
    parent_segments: list[str] = []
    cursor_id = page.parent_id
    seen: set[int] = set()
    while cursor_id is not None:
        if cursor_id in seen:
            break
        seen.add(cursor_id)
        parent = session.get(Page, cursor_id)
        if parent is None:
            break
        parent_segments.append(parent.slug)
        cursor_id = parent.parent_id
    parent_segments.reverse()
    chain = parent_segments + [leaf_slug]
    return "/" + "/".join(chain) + "/"


def _page_url_with_substituted_parent(session: Any, parent_id: int | None, leaf_slug: str) -> str:
    """Path a page would live at under `parent_id` with `leaf_slug`
    as its final segment.

    Walks the chain upward from `parent_id` (so passing the page's
    PRE-move parent id reconstructs its old URL even though the live
    row already points at the new parent), then appends `leaf_slug`.
    """
    parent_segments: list[str] = []
    cursor_id = parent_id
    seen: set[int] = set()
    while cursor_id is not None:
        if cursor_id in seen:
            break
        seen.add(cursor_id)
        parent = session.get(Page, cursor_id)
        if parent is None:
            break
        parent_segments.append(parent.slug)
        cursor_id = parent.parent_id
    parent_segments.reverse()
    return "/" + "/".join(parent_segments + [leaf_slug]) + "/"


def _redirect_pages_below(
    session: Any,
    site: Site,
    item: Page,
    old_path: str,
    old_parent_id: int | None,
    *,
    online: bool,
) -> None:
    """A rule for every page below `item`, which visitors opened at `old_path`.

    `online` is whether they could open `item` itself there. A page they
    can't open now, or couldn't there, only gets one from `_keep_address`.

    One PREFIX rule at `old_path` is not enough. Rules that earlier edits
    left further down are longer and win from it, and a former index has a
    PREFIX rule there that leads its old posts to the new index.
    """
    session.flush()  # callers may not have, and this reads the table
    served = served_page_ids(session, site)
    # Not `served`: that has a home page below a draft, whose children are offline.
    *parents, leaf = old_path.strip("/").split("/")
    if parents:
        parent = published_page_at(session, site.id, parents)
        online = online and parent is not None and parent.id == old_parent_id
    # Of two pages with one address, the older one answered.
    other = published_page_at(session, site.id, [*parents, leaf])
    online = online and (other is None or other.id > item.id)
    below = [(item, old_path, online)]
    offline: list[tuple[Page, str]] = []
    done: set[int] = set()
    for page, path, online in below:
        if page.id in done:  # the parents form a loop
            continue
        done.add(page.id)
        online = online and page.id in served
        if not online:
            offline.append((page, path))
        elif page is not item:
            new_path = page_url_for(page, db=session)
            # Edits may have left a rule that leads away from here. It would
            # win again when the page moves on without a rule of its own.
            session.execute(
                update(Redirect)
                .where(
                    Redirect.site_id == site.id,
                    Redirect.source_path == new_path,
                    Redirect.match_type == MatchType.EXACT,
                    Redirect.source.in_(RedirectSource.FROM_EDITS),
                )
                .values(active=False)
            )
            _upsert_redirect(
                session,
                site_id=site.id,
                source_path=path,
                target=new_path,
                match_type=(
                    MatchType.PREFIX if page.kind == PageKind.POST_INDEX else MatchType.EXACT
                ),
            )
        children = session.scalars(select(Page).where(Page.parent_id == page.id))
        below += [(child, f"{path}{child.slug}/", online) for child in children]
    if offline:
        # After the others, whose rules tell where an old address leads now.
        pages = session.scalars(select(Page).where(Page.site_id == site.id)).all()
        addresses = {"/", *(page_url_for(page, db=session) for page in pages)}
        for slug, published_at in session.execute(
            select(Post.slug, Post.published_at).where(Post.site_id == site.id)
        ):
            url = post_url_for(site, slug, published_at=published_at, db=session)
            addresses.add(url or "/")
        by_hand = rules_by_hand(session, site.id)
        for page, path in offline:
            if not by_hand(path):
                _keep_address(session, site, page, path, addresses)


def _keep_address(session: Any, site: Site, page: Page, old_path: str, addresses: set[str]) -> None:
    """A rule from `old_path` for a page visitors can't open now, but could before.

    Without one the address is lost once the page is online again. It doesn't
    replace a rule that leads to other content, or to the page already.
    `addresses` are those of all content.
    """
    new_path = page_url_for(page, db=session)
    if old_path == new_path or edit_rules_lead_to(session, site.id, old_path) & addresses:
        return
    was_public = select(PageRevision.id).where(
        PageRevision.page_id == page.id, PageRevision.status == PageStatus.PUBLISHED
    )
    # The former blog leads to a draft that took over its posts.
    is_target = select(Redirect.id).where(
        Redirect.site_id == site.id,
        Redirect.target == old_path,
        Redirect.source.in_(RedirectSource.FROM_EDITS),
        Redirect.active,
    )
    if (
        page.status == PageStatus.PUBLISHED
        or session.scalar(was_public.limit(1))
        or session.scalar(is_target.limit(1))
    ):
        _upsert_redirect(
            session,
            site_id=site.id,
            source_path=old_path,
            target=new_path,
            match_type=MatchType.PREFIX if page.kind == PageKind.POST_INDEX else MatchType.EXACT,
        )


def _redirect_home_page(session: Any, site: Site, item: Page) -> None:
    """Lead the home page's address to `/` if it changed along with `item`.

    Rules from its earlier addresses may lead there, and below a draft
    nothing else answers.
    """
    home = session.get(Page, site.home_page_id) if site.home_page_id else None
    if home is not None and page_url_for(home, db=session).startswith(
        page_url_for(item, db=session)
    ):
        # As the home page, a blog has its posts at `/` already.
        redirect_home_page(session, home, posts_move=False)


def _posts_come_online(session: Any, site: Site, index: Page) -> None:
    """Turn off outdated rules for the posts of a blog that is published now.

    Rules that led here from a former address or a former blog could not do
    that: posts have no address while their blog is a draft.
    """
    url = post_index_url_for(site, db=session)
    if url is None or url != page_url_for(index, db=session):
        return
    sources = session.scalars(
        select(Redirect.source_path).where(
            Redirect.site_id == site.id,
            Redirect.match_type == MatchType.PREFIX,
            Redirect.source.in_(RedirectSource.FROM_EDITS),
            Redirect.active,
        )
    ).all()
    for source in sources:
        if url in edit_rules_lead_to(session, site.id, source):
            turn_off_outdated_rules(session, site.id, source, url, keep_working=True)


@hookimpl
def on_post_updated(item: Any, before: dict[str, Any], after: dict[str, Any], session: Any) -> None:
    """Insert 301s when content slugs or page kinds change.

    Handles both Post and Page rows (the hookspec fires for either).
    Two distinct triggers:

    * Slug change. For posts, the new URL derives from the active
      site's POST_INDEX page via `post_url_for`. For pages, the
      URL is the slug-derived chain; a STATIC page gets an EXACT
      301 from old chain → new, while a POST_INDEX page gets a
      PREFIX 301 so its post subtree (`<old>/<post-slug>/`,
      `<old>/tag/<tag-slug>/`) follows in one rule. Pages below it
      that visitors could open get a 301 each. When the home page's
      address changes this way, the new one gets a 301 to `/`.

    * Kind change. When a Page is demoted from POST_INDEX to STATIC
      (typically because another page was promoted in the same
      transaction), the demoted page's URL prefix is no longer
      where posts and tags live; a PREFIX 301 carries the subtree
      onto the new POST_INDEX page. The demoted page itself stays
      at its own URL (the resolve order is content-first, so the
      page response wins over the empty-tail prefix hop).

    Writes the redirect on the SUPPLIED `session`, never a fresh
    `SessionLocal()`: a sibling in-session hookimpl (search FTS,
    internal_links) writes on this connection and holds SQLite's
    single write lock, so a second connection's INSERT deadlocks on
    it ("database is locked", surfaced v1.34.x on parent moves). This
    is the CLAUDE.md "lifecycle hookimpls MUST use the supplied
    session" rule; the redirects hook was the last violator (search
    was fixed in 2026-06-10). See MEMORY 2026-06-14.

    Out of scope (per #130): demotion with no replacement
    POST_INDEX page leaves posts orphaned; a 410 Gone per orphan
    post is appropriate but tracked separately. Home_page_id
    changes are handled by the site admin handler inline, not by
    this hook.
    """
    if not item or not getattr(item, "site_id", None):
        return
    old_slug = (before or {}).get("slug")
    new_slug = (after or {}).get("slug")
    old_kind = (before or {}).get("kind")
    new_kind = (after or {}).get("kind")
    old_parent_id = (before or {}).get("parent_id")
    new_parent_id = (after or {}).get("parent_id")
    slug_changed = bool(old_slug and new_slug and old_slug != new_slug)
    kind_changed = bool(old_kind and new_kind and old_kind != new_kind)
    parent_changed = bool(
        "parent_id" in (before or {})
        and "parent_id" in (after or {})
        and old_parent_id != new_parent_id
    )
    blog_online = (
        new_kind == PageKind.POST_INDEX
        and (before or {}).get("status") != PageStatus.PUBLISHED
        and (after or {}).get("status") == PageStatus.PUBLISHED
    )
    if not (slug_changed or kind_changed or parent_changed or blog_online):
        return

    site_id = int(item.site_id)

    # Anything that touches the post_index page's URL needs the
    # per-request cache invalidated so the new URL is used for
    # downstream computations.
    invalidate_post_index_cache()

    site = session.get(Site, site_id)
    if site is None:
        return

    if isinstance(item, Post):
        if not slug_changed:
            return
        # The publish date doesn't change on a slug edit, so both the old
        # and new dated paths share `item.published_at`.
        old_path = post_url_for(site, str(old_slug), published_at=item.published_at)
        new_path = post_url_for(site, str(new_slug), published_at=item.published_at)
        if old_path is None or new_path is None or old_path == new_path:
            # No post_index page on this site (no public URL
            # exists), or the URL didn't actually change.
            return
        _upsert_redirect(
            session,
            site_id=site_id,
            source_path=old_path,
            target=new_path,
            match_type=MatchType.EXACT,
        )
        return

    if isinstance(item, Page):
        was_published = (before or {}).get("status") == PageStatus.PUBLISHED
        if parent_changed:
            # A move changes the page's URL and every descendant's
            # URL. One PREFIX rule from the old subtree path to the
            # new one carries them all (same shape as the
            # POST_INDEX demotion case below). Only published pages
            # had a live URL; for others, see `_keep_address`.
            # The move is the authoritative redirect for this edit,
            # so we never also run the slug-only branch (its
            # old-path math walks the CURRENT, already-moved parent
            # chain and would be wrong). The early return also skips
            # the kind-demotion branch below: if a POST_INDEX page
            # is moved AND self-demoted to STATIC in one save, the
            # subtree-to-new-post-index redirect is not emitted. The
            # move PREFIX already carries this page's own subtree to
            # its new location, and that double-action in one save is
            # rare; the move redirect takes precedence here.
            old_leaf = str((before or {}).get("slug") or item.slug)
            old_path = _page_url_with_substituted_parent(session, old_parent_id, old_leaf)
            new_path = page_url_for(item, db=session)
            if old_path != new_path:
                if was_published:
                    _upsert_redirect(
                        session,
                        site_id=site_id,
                        source_path=old_path,
                        target=new_path,
                        match_type=MatchType.PREFIX,
                        source=RedirectSource.PARENT_MOVE,
                        posts_move=old_kind == PageKind.POST_INDEX,
                    )
                _redirect_pages_below(
                    session, site, item, old_path, old_parent_id, online=was_published
                )
            _redirect_home_page(session, site, item)
            if blog_online:
                _posts_come_online(session, site, item)
            return
        if slug_changed:
            old_path = _page_url_with_substituted_slug(session, item, str(old_slug))
            new_path = page_url_for(item, db=session)
            if old_path != new_path:
                # POST_INDEX pages move a subtree (the page
                # itself, all posts under it, and tag listings).
                # One PREFIX rule covers them all.
                match_type = (
                    MatchType.PREFIX if item.kind == PageKind.POST_INDEX else MatchType.EXACT
                )
                _upsert_redirect(
                    session,
                    site_id=site_id,
                    source_path=old_path,
                    target=new_path,
                    match_type=match_type,
                    posts_move=old_kind == PageKind.POST_INDEX,
                )
                _redirect_pages_below(
                    session, site, item, old_path, item.parent_id, online=was_published
                )
                _redirect_home_page(session, site, item)
        if blog_online:
            _posts_come_online(session, site, item)
        if kind_changed and old_kind == PageKind.POST_INDEX and new_kind != PageKind.POST_INDEX:
            # Demotion: the page's subtree no longer hosts
            # posts/tags. Insert a PREFIX redirect to the
            # current POST_INDEX URL so old links resolve to
            # the new blog home. When no POST_INDEX exists
            # (the swap-with-nothing case), skip; the orphan-
            # post 410 path is deferred per issue.
            # Read the post_index on the SUPPLIED session, not a fresh
            # SessionLocal: since issue #430 the handler commits ONCE
            # after the hook chain, so the just-promoted POST_INDEX page
            # is only pending in this session (uncommitted). A separate
            # connection (the no-`db` path) wouldn't see it and the
            # demotion 301 would silently not insert.
            # It may be a draft. The rule works once that is published; by
            # then nothing tells which page was the blog before.
            new_post_index = session.scalar(
                select(Page)
                .where(Page.site_id == site_id, Page.kind == PageKind.POST_INDEX)
                .order_by(Page.status != PageStatus.PUBLISHED)
                .limit(1)
            )
            if new_post_index is not None and new_post_index.id != item.id:
                old_prefix_path = page_url_for(item, db=session)
                new_index_path = (
                    "/"
                    if site.home_page_id == new_post_index.id
                    else page_url_for(new_post_index, db=session)
                )
                if old_prefix_path != new_index_path:
                    _upsert_redirect(
                        session,
                        site_id=site_id,
                        source_path=old_prefix_path,
                        target=new_index_path,
                        match_type=MatchType.PREFIX,
                        source=RedirectSource.KIND_CHANGE,
                        posts_move=site.home_page_id != item.id,
                    )
                if site.home_page_id == item.id:
                    style = normalize_permalink_style(item.extra_settings.get("permalink_style"))
                    redirect_posts_from_root(session, site, style=style)
