"""Per-site sitemap.xml builder.

Iterates `registry.content_types` and emits a sitemaps.org-
compliant entry for every published row of every
`sitemap_eligible=True` spec. The query is generic
(`select(model).where(model.site_id == site.id, model.status ==
"published")`) so a third-party plugin that registers a new
content type with the same shape gets sitemap coverage for free.

URL building goes through `spec.url_for(item)`, which returns a
relative path; `bragi.core.seo.indexable_url` turns it into the
address the page's own head declares, and drops rows that are
noindex or canonical elsewhere. Pages' `url_for` walks the parent-slug chain via
`_resolve_segments`, which would otherwise issue one query per
ancestor depth per page. We call `prewarm_page_url_cache(db,
site.id)` before the loop so every page's parent walk hits
SQLAlchemy's identity map instead of the DB; sitemap generation
on a deep-doc tree (#172) drops from `K * depth` queries to one
query for the whole page table.

Tag and archive pages have no content row, so `_listing_entries`
derives them from the published posts they list.

Entries are sorted by `updated_at` descending across all content
types so the most recently changed URLs appear first (the
sitemaps.org spec doesn't require ordering, but it's the
friendlier signal to crawlers).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from urllib.parse import unquote
from xml.sax.saxutils import escape

from flask import Blueprint, Response, abort, current_app, g
from flask.typing import ResponseReturnValue
from sqlalchemy import extract, func, select
from sqlalchemy.orm import Session

from bragi.core.cache import apply_cache_policy
from bragi.core.db import SessionLocal
from bragi.core.models.page import Page
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.seo import indexable_url
from bragi.core.url import (
    archive_url_for,
    page_url_for,
    prewarm_page_url_cache,
    published_page_at,
    served_page_ids,
    tag_url_for,
)

bp = Blueprint("seo_sitemap", __name__)


def _listing_entries(db: Session, site: Site) -> list[tuple[Any, str | None]]:
    """`(updated_at, path)` for every tag and archive page with a published post.

    Matches what the views render: a listing without posts is a 404 or
    noindex, and an internal tag's page is noindex.
    """
    published = (Post.site_id == site.id, Post.status == PostStatus.PUBLISHED)
    changed = func.max(Post.updated_at)
    entries: list[tuple[Any, str | None]] = [
        (updated_at, tag_url_for(site, tag.slug, db=db))
        for tag, updated_at in db.execute(
            select(Tag, changed).join(Post.tags).where(*published).group_by(Tag.id)
        )
        if not tag.is_internal
    ]
    year, month = extract("year", Post.published_at), extract("month", Post.published_at)
    archive: dict[tuple[int, ...], Any] = {}
    for y, m, updated_at in db.execute(
        select(year, month, changed)
        .where(*published, Post.published_at.is_not(None))
        .group_by(year, month)
    ):
        for key in ((), (y,), (y, m)):
            archive[key] = max(archive.get(key, updated_at), updated_at)
    entries += [
        (updated_at, archive_url_for(site, *key, db=db)) for key, updated_at in archive.items()
    ]
    return entries


@bp.route("/sitemap.xml", methods=["GET"])
def sitemap_xml() -> ResponseReturnValue:
    site = g.get("site")
    if site is None:
        abort(404)

    registry = current_app.extensions.get("registry")
    specs = (
        [s for s in registry.content_types if getattr(s, "sitemap_eligible", True)]
        if registry is not None
        else []
    )

    # Keyed by URL: a post can share its address with the archive.
    entries: dict[str, Any] = {}
    with SessionLocal() as db:
        # Bulk-load the site's pages so every per-row `url_for`'s
        # parent-chain walk hits the session identity map rather
        # than the DB. See module docstring for the cost model.
        prewarm_page_url_cache(db, site.id)
        served = served_page_ids(db, site)
        for spec in specs:
            model = spec.model
            rows: Sequence[Any] = (
                db.execute(
                    select(model).where(
                        model.site_id == site.id,
                        model.status == "published",
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                if isinstance(row, Page) and row.id not in served:
                    continue  # below a draft
                try:
                    path = spec.url_for(row)
                except Exception:  # noqa: BLE001 -- third-party url_for is user code
                    # A misbehaving content-type plugin shouldn't
                    # take the whole sitemap out; skip and move on.
                    continue
                url = indexable_url(item=row, site=site, public_path=path)
                if url is not None:
                    entries[url] = row.updated_at
        pages = db.execute(select(Page).where(Page.site_id == site.id)).scalars()
        page_paths = {page_url_for(page, db=db) for page in pages}
        for updated_at, path in _listing_entries(db, site):
            # Delivery serves a real page in place of a listing at the same
            # address, and that page may be noindex or redirect. Few paths
            # collide, so the chain walk is not run for every listing.
            page_path = unquote(path or "")
            if page_path in page_paths and published_page_at(
                db, site.id, page_path.strip("/").split("/")
            ):
                continue
            url = indexable_url(item=None, site=site, public_path=path)
            if url is not None:
                entries.setdefault(url, updated_at)

    # Sort newest-first across all content types so the
    # most-recently-changed URLs appear at the top of the file.
    newest_first = sorted(entries.items(), key=lambda e: e[1], reverse=True)

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for url, updated_at in newest_first:
        loc = escape(url)
        lastmod = updated_at.strftime("%Y-%m-%d")
        lines.append("  <url>")
        lines.append(f"    <loc>{loc}</loc>")
        lines.append(f"    <lastmod>{lastmod}</lastmod>")
        lines.append("  </url>")
    lines.append("</urlset>")
    response = Response("\n".join(lines), mimetype="application/xml")
    apply_cache_policy(response, "sitemap")
    return response
