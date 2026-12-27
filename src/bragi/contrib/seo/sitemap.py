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

Entries are sorted by `updated_at` descending across all content
types so the most recently changed URLs appear first (the
sitemaps.org spec doesn't require ordering, but it's the
friendlier signal to crawlers).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from xml.sax.saxutils import escape

from flask import Blueprint, Response, abort, current_app, g
from flask.typing import ResponseReturnValue
from sqlalchemy import select

from bragi.core.cache import apply_cache_policy
from bragi.core.db import SessionLocal
from bragi.core.seo import indexable_url
from bragi.core.url import prewarm_page_url_cache

bp = Blueprint("seo_sitemap", __name__)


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

    entries: list[tuple[Any, str]] = []
    with SessionLocal() as db:
        # Bulk-load the site's pages so every per-row `url_for`'s
        # parent-chain walk hits the session identity map rather
        # than the DB. See module docstring for the cost model.
        prewarm_page_url_cache(db, site.id)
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
                try:
                    path = spec.url_for(row)
                except Exception:  # noqa: BLE001 -- third-party url_for is user code
                    # A misbehaving content-type plugin shouldn't
                    # take the whole sitemap out; skip and move on.
                    continue
                url = indexable_url(item=row, site=site, public_path=path)
                if url is not None:
                    entries.append((row.updated_at, url))

    # Sort newest-first across all content types so the
    # most-recently-changed URLs appear at the top of the file.
    entries.sort(key=lambda e: e[0], reverse=True)

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for updated_at, url in entries:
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
