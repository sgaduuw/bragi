"""HTTP cache policy helpers + invalidation signal.

Three small surfaces live here:

- `CACHE_POLICIES`: named `Cache-Control` strings. Views ask for
  a profile by name (`"default-html"`, `"feed"`, ...) so the
  per-route policy is easy to read and change in one place.
- `apply_cache_policy(response, name)`: sets the header on a
  Flask response unless one is already present (so a view that
  needs a one-off policy can override without being clobbered by
  a later `after_request` hook).
- `revalidate_by_content(response, request)`: ETag and 304 for
  every HTML page of the delivery app.

`on_cache_purge(scope, key)` is the corresponding plugin
hookspec (defined in `bragi.hookspecs`). The admin views fire it
after every commit on a content row so a future CDN-invalidation
plugin can listen. Core ships no subscribers; the hook is a
zero-cost pass-through until somebody wires it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from flask import Request
    from werkzeug.wrappers import Response


# Named policies. Short browser cache + longer shared cache by
# default so a CDN can absorb traffic while staying within ~5min
# of a publish. Operators who want stricter freshness can
# override per-route or via a future setting.
CACHE_POLICIES: dict[str, str] = {
    "default-html": "public, max-age=60, s-maxage=300",
    "feed": "public, max-age=600, s-maxage=600",
    "sitemap": "public, max-age=600, s-maxage=600",
    "robots": "public, max-age=86400",
    "security": "public, max-age=86400",
    "site-icon": "public, max-age=86400",
    "admin": "private, no-store",
    # `attachments` predates this module; the static immutable
    # policy lives in that route already. Keeping the name here
    # documents the surface even if no caller looks it up.
    "static-attachment": "public, max-age=31536000, immutable",
}


def apply_cache_policy(response: Response, name: str) -> Response:
    """Set `Cache-Control` from a named policy, unless the response
    already carries one. Returns the same response for chainability."""
    if name not in CACHE_POLICIES:
        raise KeyError(f"unknown cache policy {name!r}")
    if not response.headers.get("Cache-Control"):
        response.headers["Cache-Control"] = CACHE_POLICIES[name]
    return response


def revalidate_by_content(response: Response, request: Request) -> Response:
    """Give an HTML page an ETag of its bytes; answer a matching GET with a 304.

    A page shows far more than its own row: navigation, footer links, tags,
    the author, other posts. Hashing what was rendered covers all of it, at
    the price of rendering before every 304. There is no `Last-Modified`,
    because no single date covers all of that, so `If-Modified-Since` on
    its own gets the full page.
    """
    if response.status_code == 200 and response.mimetype == "text/html":
        # Weak, because a proxy may compress the body.
        response.add_etag(weak=True)
        etag = response.get_etag()[0]
        # Not `make_conditional`: it also honours `If-Match`, which a weak
        # ETag never satisfies, so anyone could get a 412 into a shared cache.
        if etag and request.method in {"GET", "HEAD"} and request.if_none_match.contains_weak(etag):
            response.status_code = 304
    return response
