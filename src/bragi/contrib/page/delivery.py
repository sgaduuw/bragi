"""Delivery Blueprint for Pages.

This Blueprint mounts a catch-all `/<path:slug_path>/` route that
dispatches the entire public URL space (except specific routes
owned by other plugins: `/feed.xml`, `/sitemap.xml`, `/admin/`,
`/auth/`, `/static/`, `/.well-known/*`). The page plugin owns
this responsibility because post URLs derive from the site's
POST_INDEX page; without consolidation, posts and pages would
need separate prefix conventions.

Dispatch order on each incoming request:
1. Exact match against `pages` (any kind). A STATIC page renders
   `delivery/page.html`; a POST_INDEX page renders the paginated
   recent-posts listing wrapped in the page's chrome.
2. If the matched page is also the site's home, the slug-derived
   URL 301s to `/` so a single canonical URL is in play.
3. If no exact page match, peel the last segment off and try
   `<rest>` as a page chain ending in a POST_INDEX page; if so,
   the peeled segment is a post slug and the post renders.
4. If `<rest>` ends with `tag/<tag-slug>` (singular `tag` to
   disambiguate from a post named `tags`), render the tag's
   listing.
5. No match: 404; the redirects subsystem already had its turn
   before this view fires.

A draft page yields 404 publicly. The author previews drafts
through the admin app. Posts with `status != PUBLISHED` are
similarly invisible to the dispatcher.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, cast

from flask import (
    Blueprint,
    abort,
    current_app,
    g,
    make_response,
    redirect,
    render_template,
    request,
)
from flask.typing import ResponseReturnValue
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session
from werkzeug.wrappers import Response

from bragi.contrib.page.archive import (
    render_archive_index,
    render_archive_month,
    render_archive_year,
)
from bragi.contrib.page.listing import listing_head
from bragi.core.cache import attach_validators, etag_for, fold_site_mtime, maybe_304
from bragi.core.db import SessionLocal
from bragi.core.feed import build_atom_feed
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.models.user import User
from bragi.core.seo import effective_metadata
from bragi.core.time import naive_utcnow
from bragi.core.url import (
    archive_url_for,
    page_url_for,
    permalink_depth,
    permalink_style_for,
    post_index_page_for,
    tag_segment_for,
    tag_url_for,
    valid_permalink_date_segments,
)

DEFAULT_POSTS_PER_PAGE = 10

DEFAULT_PINNED_AUTOADVANCE_SECONDS = 7


def _pinned_autoadvance_seconds(site: Site) -> int:
    """Resolve `Site.extra_settings.pinned_autoadvance_seconds`.

    Returns the per-site override (int), the default 7, or 0 to
    disable. Malformed values (non-int, negative) fall back to the
    default rather than 500-ing the public page; no admin UI exists
    yet so the safest posture is "ignore garbage".
    """
    raw = site.extra_settings.get("pinned_autoadvance_seconds")
    if raw is None:
        return DEFAULT_PINNED_AUTOADVANCE_SECONDS
    try:
        value = int(raw)
    except TypeError, ValueError:
        return DEFAULT_PINNED_AUTOADVANCE_SECONDS
    if value < 0:
        return DEFAULT_PINNED_AUTOADVANCE_SECONDS
    return value


bp = Blueprint(
    "page_delivery",
    __name__,
    template_folder="templates",
    static_folder="static",
    # Namespace the blueprint's static prefix: Flask auto-registers an
    # app-level `/static/<path>` from the bragi package's static folder,
    # which would shadow this blueprint's static endpoint (registration
    # order wins in werkzeug's URL map). `/static/page/<path>` keeps
    # the two distinct. Same shape as `theme_static`'s `/theme/<slug>/static/`.
    static_url_path="/static/page",
)


# ============================================================
# Chain resolution
# ============================================================


def _resolve_page_chain(db: Session, site_id: int, slugs: list[str]) -> Page | None:
    """Walk slugs left-to-right, each step rooted at the previous
    page's id. Returns the leaf Page or None if the chain breaks.

    Tree depth is small in practice (CMS pages rarely nest beyond
    2-3 levels), so a per-step query is fine; CONTEXT.md's mention
    of a future LRU cache applies here too if profiles ever flag
    it.
    """
    parent_id: int | None = None
    page: Page | None = None
    for slug in slugs:
        stmt = select(Page).where(
            Page.site_id == site_id,
            Page.slug == slug,
            Page.status == PageStatus.PUBLISHED,
        )
        stmt = (
            stmt.where(Page.parent_id.is_(None))
            if parent_id is None
            else stmt.where(Page.parent_id == parent_id)
        )
        page = db.execute(stmt).scalar_one_or_none()
        if page is None:
            return None
        parent_id = page.id
    return page


# ============================================================
# Renderers (each returns a complete Response or None to defer)
# ============================================================


def _posts_per_page(site: Site) -> int:
    """Resolve per-site listing page size, with a sensible default."""
    raw = getattr(site, "extra_settings", {}).get("posts_per_page", DEFAULT_POSTS_PER_PAGE)
    try:
        n = int(raw)
    except TypeError, ValueError:
        return DEFAULT_POSTS_PER_PAGE
    return n if n > 0 else DEFAULT_POSTS_PER_PAGE


def _render_static_page(page: Page) -> Response:
    """Render a STATIC page using the page content-type Spec."""
    last_modified = fold_site_mtime(page.updated_at)
    etag = etag_for("page", page.id, last_modified)
    not_modified = maybe_304(request, etag=etag, last_modified=last_modified)
    if not_modified is not None:
        return not_modified
    registry = current_app.extensions["registry"]
    spec = registry.content_type("page")
    body = cast(str, spec.render(page, request))
    response = make_response(body)
    attach_validators(response, etag=etag, last_modified=last_modified)
    return response


def _render_profile_page(page: Page) -> Response:
    """Render a PROFILE page with an author-aware cache validator.

    A profile page's content is the *author's* profile, which changes
    independently of the page row, so the last-modified spans both: an
    edit to the author's profile must bust the cache even when the page
    itself is untouched.
    """
    last_modified: datetime | None = page.updated_at
    with SessionLocal() as db:
        if page.author_id:
            author = db.get(User, page.author_id)
            if author is not None and author.updated_at is not None:
                last_modified = max(page.updated_at, author.updated_at)
    last_modified = fold_site_mtime(last_modified)
    etag = etag_for("profile", page.id, last_modified)
    not_modified = maybe_304(request, etag=etag, last_modified=last_modified)
    if not_modified is not None:
        return not_modified
    registry = current_app.extensions["registry"]
    spec = registry.content_type("page")
    body = cast(str, spec.render(page, request))
    response = make_response(body)
    attach_validators(response, etag=etag, last_modified=last_modified)
    return response


def _paginated_index_url(index_base: str, page_n: int) -> str:
    """Page-N URL for a post index whose page-1 URL is `index_base`.

    Page 1 lives at the bare index URL (`/` or `/blog/`); pages 2+ take the
    Ghost-style `<base>page/<n>/` suffix.
    """
    return index_base if page_n <= 1 else f"{index_base}page/{page_n}/"


def render_post_index_page(site: Site, page: Page, page_n: int = 1) -> Response:
    """Render a POST_INDEX page: the page's chrome + paginated posts.

    `page` provides title, intro (`body_html`), and meta-tag data;
    the listing below it is computed from PUBLISHED Post rows for
    `site`, sorted by `published_at DESC`. `page_n` is the 1-based page
    number, supplied by the router (`/` and `/<index>/` are page 1;
    `/page/<n>/` and `/<index>/page/<n>/` carry N). Out-of-range values
    404. Legacy `?page=N` is 301'd to the path form upstream, in
    `render_or_redirect_post_index`.
    """
    if page_n < 1:
        abort(404)

    per_page = _posts_per_page(site)
    with SessionLocal() as db:
        now = naive_utcnow()

        # Pinned set, scoped to site, only on page 1. Posts are
        # "currently pinned" when is_pinned AND no expiry has passed.
        pinned_posts: list[Post] = []
        if page_n == 1:
            pinned_posts = list(
                db.execute(
                    select(Post)
                    .where(
                        Post.site_id == site.id,
                        Post.status == PostStatus.PUBLISHED,
                        Post.is_pinned.is_(True),
                        or_(
                            Post.pinned_until.is_(None),
                            Post.pinned_until > now,
                        ),
                    )
                    .order_by(Post.published_at.desc())
                )
                .scalars()
                .all()
            )
        pinned_ids = {p.id for p in pinned_posts}

        base = select(Post).where(
            Post.site_id == site.id,
            Post.status == PostStatus.PUBLISHED,
        )
        if pinned_ids:
            base = base.where(Post.id.notin_(pinned_ids))

        total = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()
        total_pages = max(1, (total + per_page - 1) // per_page)
        if page_n > total_pages and total > 0:
            abort(404)
        if total == 0 and page_n > 1:
            abort(404)

        posts = (
            db.execute(
                base.order_by(Post.published_at.desc())
                .limit(per_page)
                .offset((page_n - 1) * per_page)
            )
            .scalars()
            .all()
        )

        # ETag inputs include pinned_posts' updated_at (they're rendered
        # on page 1) plus a minute-truncated min(pinned_until) so the
        # cached response invalidates when an expiry passes.
        candidates = [p.updated_at for p in posts] + [page.updated_at]
        candidates.extend(p.updated_at for p in pinned_posts)
        last_modified = fold_site_mtime(max(candidates))

        expiry_key = ""
        pinned_with_expiry = [p.pinned_until for p in pinned_posts if p.pinned_until]
        if pinned_with_expiry:
            min_exp = min(pinned_with_expiry)
            expiry_key = min_exp.strftime("%Y%m%d%H%M")

        etag = etag_for(
            "post_index",
            f"v2|{site.id}|{page.id}|{page_n}|{per_page}|{expiry_key}|aa{_pinned_autoadvance_seconds(site)}",
            last_modified,
        )
        not_modified = maybe_304(request, etag=etag, last_modified=last_modified)
        if not_modified is not None:
            return not_modified

        # The post-index page is served at "/" when it's the home (its
        # slug-derived URL 301s to root), so its page-1 base is the root
        # there rather than page_url_for's "//" (an empty slug chain joins
        # to a bare "//"). base_url drops the stored trailing slash so we
        # don't stack a third. Each paginated page self-canonicalises to its
        # own /page/N/ URL, and prev/next carry the same path form.
        index_base = "/" if site.home_page_id == page.id else page_url_for(page, db=db)
        index_path = _paginated_index_url(index_base, page_n)
        metadata = effective_metadata(
            item=page, site=site, public_path=index_path, db=db, page_kind=page.kind
        )
        body = render_template(
            "delivery/post_index.html",
            site=site,
            page=page,
            posts=posts,
            pinned_posts=pinned_posts,
            archive_url=archive_url_for(site)
            if any(post.published_at for post in (*posts, *pinned_posts))
            else None,
            pinned_autoadvance_seconds=_pinned_autoadvance_seconds(site),
            page_n=page_n,
            total_pages=total_pages,
            has_prev=page_n > 1,
            has_next=page_n < total_pages,
            prev_url=_paginated_index_url(index_base, page_n - 1),
            next_url=_paginated_index_url(index_base, page_n + 1),
            metadata=metadata,
            meta_description=metadata.description,
            canonical_url=metadata.canonical_url,
            noindex=metadata.noindex,
            og_image_url=metadata.image_url,
        )
        response = make_response(body)
        attach_validators(response, etag=etag, last_modified=last_modified)
        return response


def _redirect_legacy_page_param(site: Site, index_page: Page, raw: str) -> Response:
    """301 a legacy `?page=N` index URL to the canonical `/page/N/` form.

    A non-integer or `<1` value collapses to page 1 (the bare index URL).
    """
    try:
        n = max(1, int(raw))
    except TypeError, ValueError:
        n = 1
    base = "/" if site.home_page_id == index_page.id else page_url_for(index_page)
    return redirect(_paginated_index_url(base, n), code=301)


def render_or_redirect_post_index(site: Site, index_page: Page) -> Response:
    """Render a POST_INDEX at page 1, or 301 a legacy `?page=N` to `/page/N/`.

    The shared entry point for the two page-1 routes (`/` via
    `resolve_home` and `/<index>/` via the dispatcher); the `/page/<n>/`
    routes go through `_render_index_pagination` instead.
    """
    raw = request.args.get("page")
    if raw is not None:
        return _redirect_legacy_page_param(site, index_page, raw)
    return render_post_index_page(site, index_page, 1)


def _render_index_pagination(site: Site, prefix: list[str], page_n: int) -> Response:
    """Render `<index>/page/<n>/` (or `/page/<n>/` at home).

    `prefix` is the path ahead of the `page/<n>` suffix; it must equal the
    post index's own URL segments (empty when the index is the home page).
    Page 1 has no `/page/1/` form, so it 301s to the bare index URL.
    """
    if page_n < 1:
        abort(404)
    index_page = post_index_page_for(site)
    if index_page is None:
        abort(404)
    if site.home_page_id == index_page.id:
        base, index_segments = "/", []
    else:
        base = page_url_for(index_page)
        index_segments = [s for s in base.split("/") if s]
    if prefix != index_segments:
        abort(404)
    if page_n == 1:
        return redirect(base, code=301)
    return render_post_index_page(site, index_page, page_n)


def render_post(site: Site, post_slug: str, *, require_dateless: bool = False) -> Response | None:
    """Look up `post_slug` under `site` and render it via Post Spec.

    Returns None when the post isn't reachable (missing, draft,
    scheduled, archived). The dispatcher treats None as "defer"
    and falls through to 404.

    `require_dateless` serves the flat-URL fallback for a published post
    that has no `published_at`: such a post has no date to build a dated
    permalink from, so `post_url_for` emits its flat URL even under a
    dated style, and this lets that flat URL resolve. A post that DOES
    have a date returns None here (its real URL is the dated one, so its
    flat URL is the accepted 404 fallout).
    """
    with SessionLocal() as db:
        post = db.execute(
            select(Post).where(
                Post.site_id == site.id,
                Post.slug == post_slug,
                # UNLISTED posts resolve by direct URL (this is the only
                # public read path that includes them); every listing /
                # feed / sitemap / search / federation surface stays on
                # `== PUBLISHED` and excludes them.
                Post.status.in_((PostStatus.PUBLISHED, PostStatus.UNLISTED)),
            )
        ).scalar_one_or_none()
        if post is None:
            return None
        if require_dateless and post.published_at is not None:
            return None
        last_modified = fold_site_mtime(post.updated_at)
        # The page lists the post's tags, and neither retagging a post nor
        # renaming a tag moves `post.updated_at`. Only the ETag can tell, so
        # a date-only precondition is never answered with a 304.
        tags = [(tag.slug, tag.label) for tag in post.tags]
        etag = etag_for("post", (post.id, tags), last_modified)
        not_modified = maybe_304(request, etag=etag, last_modified=None)
        if not_modified is not None:
            return not_modified
        registry = current_app.extensions["registry"]
        spec = registry.content_type("post")
        body = cast(str, spec.render(post, request))
        response = make_response(body)
        attach_validators(response, etag=etag, last_modified=last_modified)
        return response


def render_tag(site: Site, tag_slug: str) -> Response | None:
    """Render the tag listing under the site's post_index URL.

    Returns None when no Tag with `tag_slug` exists on the site.
    """
    with SessionLocal() as db:
        tag = db.execute(
            select(Tag).where(Tag.site_id == site.id, Tag.slug == tag_slug)
        ).scalar_one_or_none()
        if tag is None:
            return None
        posts = (
            db.execute(
                select(Post)
                .where(
                    Post.site_id == site.id,
                    Post.status == PostStatus.PUBLISHED,
                    Post.tags.any(Tag.id == tag.id),
                )
                .order_by(Post.published_at.desc())
            )
            .scalars()
            .all()
        )
        body = render_template(
            "delivery/tag_list.html",
            site=site,
            tag=tag,
            posts=posts,
            tag_feed_url=tag_url_for(site, tag.slug),
            **listing_head(
                site,
                title=f'Posts tagged "{tag.label}"',
                description=f'Posts on {site.title} tagged "{tag.label}".',
                path=tag_url_for(site, tag.slug),
                noindex=not posts or tag.is_internal,
            ),
        )
        return cast(Response, make_response(body))


TAG_FEED_ENTRY_LIMIT = 50


def render_tag_feed(site: Site, tag_slug: str) -> Response | None:
    """Atom 1.0 feed for posts tagged with `tag_slug` on `site`.

    Same envelope / entry shape as the site-wide `/feed.xml`, just
    filtered by tag. Returns None when no Tag with `tag_slug`
    exists; the dispatcher converts that to a 404.
    """
    base = site.base_url
    with SessionLocal() as db:
        tag = db.execute(
            select(Tag).where(Tag.site_id == site.id, Tag.slug == tag_slug)
        ).scalar_one_or_none()
        if tag is None:
            return None
        posts = (
            db.execute(
                select(Post)
                .where(
                    Post.site_id == site.id,
                    Post.status == PostStatus.PUBLISHED,
                    Post.tags.any(Tag.id == tag.id),
                )
                .order_by(Post.published_at.desc())
                .limit(TAG_FEED_ENTRY_LIMIT)
            )
            .scalars()
            .all()
        )
        author_ids = {p.author_id for p in posts if p.author_id is not None}
        authors_by_id: dict[int, str] = {}
        if author_ids:
            for u in db.execute(select(User).where(User.id.in_(author_ids))).scalars():
                authors_by_id[u.id] = u.display_name

    tag_path = tag_url_for(site, tag.slug) or "/"
    alternate_url = f"{base}{tag_path}"
    body = build_atom_feed(
        site,
        list(posts),
        authors_by_id,
        title=f"{site.title} - posts tagged {tag.label!r}",
        self_url=f"{alternate_url}feed.xml",
        alternate_url=alternate_url,
        feed_id=alternate_url,
    )
    response = make_response(body)
    response.mimetype = "application/atom+xml"
    return response


# ============================================================
# Working-copy preview (issue #414, Task 3)
# ============================================================


@bp.route("/_preview/<token>", methods=["GET"])
def preview_working_copy(token: str) -> ResponseReturnValue:
    """Render a page OR post working copy from a signed token (read-only).

    This is the one delivery route that bypasses the published-only filter:
    it renders STAGED content for a page/post that may itself be a draft.
    The *only* gate is the signed, time-limited, site-scoped token. Every
    failure mode collapses to a flat 404 (no oracle); the one exception is
    a valid page token whose staged kind has no preview path (POST_INDEX),
    which is a documented 400. The render is strictly read-only: no
    lifecycle hooks, no analytics, no hit-counter, no writes.

    The token's signed `kind` selects the branch. `verify_preview_token` is
    pinned per-kind, so a page-kind token can't render a post and a
    post-kind token can't render a page: each verify returns `None` for the
    wrong kind, and we try page then post, both opaque on failure.

    Werkzeug ranks this static-prefixed rule above the catch-all
    `/<path:slug_path>` converter, so `/_preview/<token>` is matched here
    and never reaches the page/post dispatcher.
    """
    from bragi.contrib.page.preview import verify_preview_token
    from bragi.core.preview_token import KIND_POST
    from bragi.core.preview_token import verify_preview_token as verify_core_token
    from bragi.settings import settings

    site = g.get("site")
    if site is None:
        abort(404)

    ttl = settings.working_copy_preview_ttl_seconds

    # Page-kind token: render through the page seam.
    page_payload = verify_preview_token(token, max_age=ttl)
    if page_payload is not None:
        return _render_page_preview(page_payload, site)

    # Post-kind token: render through the post seam (still owned here, see
    # the post-preview block in `bragi.contrib.page.preview`).
    post_payload = verify_core_token(token, kind=KIND_POST, max_age=ttl)
    if post_payload is not None:
        return _render_post_preview_response(post_payload, site)

    # Tampered, expired, malformed, or a kind we don't render. Flat 404.
    abort(404)


def _preview_response(body: str) -> Response:
    """Wrap a rendered preview body in the read-only, no-index response.

    Shared by the page and post preview branches so the crawler-exclusion
    and no-shared-cache headers are identical for both.
    """
    response = make_response(body)
    # Belt-and-suspenders crawler exclusion: the header keeps the preview
    # out of any index even though the URL is unguessable and short-lived.
    # noindex (don't index this URL) + nofollow (don't crawl its links).
    response.headers["X-Robots-Tag"] = "noindex, nofollow"
    # Never let a shared cache (CDN, reverse proxy) retain a preview: it is
    # per-token, short-lived, and shows unpublished content.
    response.headers["Cache-Control"] = "no-store, private"
    return cast(Response, response)


def _render_page_preview(payload: dict[str, Any], site: Site) -> ResponseReturnValue:
    """Render a verified page-kind preview payload (read-only, noindex)."""
    from bragi.contrib.page.preview import (
        PagePreviewView,
        PreviewUnsupportedKind,
        render_preview,
    )
    from bragi.core.models.page_working_copy import PageWorkingCopy

    # Site-scoping, defence in depth (two independent checks):
    # 1. The token's embedded site_id must match the resolved host's site,
    #    so a token minted for site A cannot render on site B's host.
    if payload["site_id"] != site.id:
        abort(404)

    with SessionLocal() as db:
        wc = db.get(PageWorkingCopy, payload["wc_id"])
        if wc is None:
            abort(404)
        # 2. The loaded working copy's own site_id must match the resolved
        #    host too (the token's site_id and the WC's site_id must agree
        #    AND both equal g.site.id), so a forged-but-somehow-valid token
        #    pointing at another tenant's WC can't render either.
        if wc.site_id != site.id:
            abort(404)
        live = db.get(Page, wc.page_id)
        if live is None or live.site_id != site.id:
            abort(404)

        view = PagePreviewView(wc, live)
        try:
            body = render_preview(view, request)
        except PreviewUnsupportedKind:
            # Valid token, but the staged kind (POST_INDEX) has no preview
            # path in v1. 400, not 404: the token was fine, the kind isn't.
            abort(400)

    return _preview_response(body)


def _render_post_preview_response(payload: dict[str, Any], site: Site) -> ResponseReturnValue:
    """Render a verified post-kind preview payload (read-only, noindex).

    The post-preview render seam (`PostPreviewView` / `render_post_preview`)
    lives in `bragi.contrib.page.preview` because the page plugin already
    owns public post rendering; it reads only core models, so this stays in
    the page plugin without crossing into the post plugin. Tags are resolved
    from the working copy's `tag_ids` to `Tag` objects for display (a plain
    read; the live `post_tags` junction is never touched).
    """
    from bragi.contrib.page.preview import (
        PostPreviewView,
        render_post_preview,
        resolve_staged_tags,
    )
    from bragi.core.models.post import Post
    from bragi.core.models.post_working_copy import PostWorkingCopy

    # Triple site-scope: token site_id, WC site_id, and live post site_id
    # must all equal the Host-resolved site. Same defence-in-depth as the
    # page branch.
    if payload["site_id"] != site.id:
        abort(404)

    with SessionLocal() as db:
        wc = db.get(PostWorkingCopy, payload["wc_id"])
        if wc is None or wc.site_id != site.id:
            abort(404)
        live = db.get(Post, wc.post_id)
        if live is None or live.site_id != site.id:
            abort(404)

        staged_tags = resolve_staged_tags(db, site.id, wc.tag_ids)
        view = PostPreviewView(wc, live, staged_tags=staged_tags)
        body = render_post_preview(view, request)

    return _preview_response(body)


# ============================================================
# Dispatcher
# ============================================================


@bp.route("/<path:slug_path>/", methods=["GET"])
@bp.route("/<path:slug_path>", methods=["GET"])
def show_page(slug_path: str) -> ResponseReturnValue:
    """Dispatch a request path through the page/post/tag rules.

    See module docstring for the full order. Each helper returns
    either a full Response (cache validators already attached) or
    None to defer to the next branch.
    """
    site = g.get("site")
    if site is None:
        abort(404)
    slugs = [s for s in slug_path.split("/") if s]
    if not slugs:
        abort(404)

    # Ghost-style pagination: `<index>/page/<n>/` renders page N of the post
    # index. Detected before content resolution so `page/<int>` is reserved
    # for pagination (Ghost does the same); `/page/1/` 301s to the bare URL.
    if len(slugs) >= 2 and slugs[-2] == "page" and slugs[-1].isascii() and slugs[-1].isdigit():
        return _render_index_pagination(site, slugs[:-2], int(slugs[-1]))

    with SessionLocal() as db:
        # 1. Exact page-chain match wins.
        page = _resolve_page_chain(db, site.id, slugs)
        if page is not None:
            # 2. Promoted-home shadowing: a page reachable at `/`
            #    via home_page_id should not also serve at its
            #    slug-derived URL. 301 to `/` instead.
            if site.home_page_id == page.id:
                return redirect("/", code=301)
            kind = page.kind
            db.expunge(page)
        else:
            kind = None

    if page is not None and kind in (PageKind.STATIC, PageKind.RESUME):
        return _render_static_page(page)
    if page is not None and kind == PageKind.PROFILE:
        return _render_profile_page(page)
    if page is not None and kind == PageKind.POST_INDEX:
        return render_or_redirect_post_index(site, page)

    # 3. No exact page match. Try interpreting the path as a post
    #    or tag URL under a POST_INDEX page.
    post_index = post_index_page_for(site)
    if post_index is None:
        abort(404)

    # The post_index's effective URL is "/" when it's the home,
    # else its slug-derived chain. Posts and tags live under that.
    if site.home_page_id == post_index.id:
        index_segments: list[str] = []
    else:
        with SessionLocal() as db:
            index_page = db.get(Page, post_index.id)
            if index_page is None:
                abort(404)
            index_url = page_url_for(index_page, db=db)
        index_segments = [s for s in index_url.split("/") if s]

    # The request must start with the post_index segments to be
    # eligible as a post-or-tag URL under it.
    if len(slugs) <= len(index_segments):
        abort(404)
    if slugs[: len(index_segments)] != index_segments:
        abort(404)
    remainder = slugs[len(index_segments) :]

    # 4. Tag listing: `<index>/<tag-segment>/<tag-slug>/`. The
    #    segment is per-site (default `tag`), so a site setting
    #    `tag_segment` to `category` makes the dispatcher match
    #    `<index>/category/<slug>/` and 404 the old `tag/...`.
    tag_segment = tag_segment_for(site)
    if len(remainder) == 2 and remainder[0] == tag_segment:
        response = render_tag(site, remainder[1])
        if response is None:
            abort(404)
        return response

    # 4b. Per-tag Atom feed:
    #     `<index>/<tag-segment>/<tag-slug>/feed.xml` (#140).
    if len(remainder) == 3 and remainder[0] == tag_segment and remainder[2] == "feed.xml":
        response = render_tag_feed(site, remainder[1])
        if response is None:
            abort(404)
        return response

    # 4c. Chronological archive (#144).
    #     `<index>/archive/` / `<index>/archive/<year>/`
    #     / `<index>/archive/<year>/<month>/`.
    if remainder and remainder[0] == "archive":
        if len(remainder) == 1:
            return render_archive_index(site)
        if len(remainder) == 2:
            try:
                year = int(remainder[1])
            except ValueError:
                abort(404)
            return render_archive_year(site, year)
        if len(remainder) == 3:
            try:
                year = int(remainder[1])
                month = int(remainder[2])
            except ValueError:
                abort(404)
            return render_archive_month(site, year, month)
        abort(404)

    # 5. Post permalink: `<index>/[<Y>[/<M>[/<D>]]/]<post-slug>/`. The
    #    number of leading date segments is set by the blog index's
    #    `permalink_style` (flat = none, the historical shape). The slug
    #    is always the last segment and is unique per site, so the date
    #    parts are validated for shape but not matched against the post
    #    (the on-page canonical link dedupes an off-date URL). A flat URL
    #    under a dated style does not resolve: a 404 is the accepted
    #    fallout when the operator switches structure.
    depth = permalink_depth(permalink_style_for(site))
    if len(remainder) == depth + 1 and valid_permalink_date_segments(remainder[:depth]):
        response = render_post(site, remainder[-1])
        if response is None:
            abort(404)
        return response

    # Flat-URL fallback for a published post with no publish date: it has
    # no dated URL to advertise, so `post_url_for` emits its flat
    # `<index>/<slug>/` even under a dated style. Resolve that here (only
    # when the post is genuinely dateless) so a post's advertised URL
    # always works. A dated post's own flat URL still 404s (the fallout).
    if depth > 0 and len(remainder) == 1:
        response = render_post(site, remainder[0], require_dateless=True)
        if response is not None:
            return response

    abort(404)
