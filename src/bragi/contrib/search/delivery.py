"""Delivery Blueprint for the search plugin.

Mounted under `/search` on the delivery app. Resolves the active
search backend through `bragi.core.registry.Registry`; rendering
hands the result list to a Jinja template (full page for cold
loads / crawlers, partial for htmx swaps).

A hit's `scope` names a registered content type, and that type's
`url_for` builds the link: the address depends on the blog index,
the permalink style, parent pages and the home page, none of which
a slug can tell you.
"""

from __future__ import annotations

import logging

from flask import Blueprint, abort, current_app, g, render_template, request
from flask.typing import ResponseReturnValue

from bragi.api import SearchHit, SearchResults
from bragi.core.cache import apply_cache_policy
from bragi.core.db import SessionLocal
from bragi.core.htmx import is_htmx
from bragi.core.pagination import page_arg
from bragi.core.registry import Registry

LOG = logging.getLogger(__name__)

bp = Blueprint("search", __name__, template_folder="templates")


def _resolve_urls(hits: list[SearchHit], registry: Registry) -> None:
    """Set each hit's `url`; a hit without a public address keeps None."""
    with SessionLocal() as db:
        for hit in hits:
            spec = registry.content_type(hit.scope)
            # ponytail: one lookup per hit, at most a page of 20.
            row = db.get(spec.model, hit.entity_id) if spec else None
            if spec is None or row is None:
                continue
            try:
                hit.url = spec.url_for(row)
            except Exception as exc:  # noqa: BLE001 -- url_for is plugin-defined
                LOG.warning("search: url_for failed for %r: %s", row, exc)


@bp.route("/search", methods=["GET"])
def search() -> ResponseReturnValue:
    site = g.get("site")
    if site is None:
        abort(404)

    query = (request.args.get("q") or "").strip()
    page = page_arg()

    registry = current_app.extensions.get("registry")
    backend = registry.search_backend() if registry is not None else None
    if registry is None or backend is None or not query:
        results = SearchResults(query=query, page=page, page_size=20)
    else:
        results = backend.search(site.id, query, page, 20)
        _resolve_urls(results.hits, registry)

    template = "delivery/_search_results.html" if is_htmx() else "delivery/search.html"
    response = current_app.make_response(
        render_template(template, site=site, results=results, query=query, noindex=True)
    )
    # Search results are query-dependent and per-site; a short
    # shared cache is fine for crawlers but the bias is freshness,
    # not edge-cacheability. Default-html policy gives 60s browser,
    # 300s shared, which covers the "F5 by an impatient operator"
    # case without making CDNs cling to stale state.
    apply_cache_policy(response, "default-html")
    return response
