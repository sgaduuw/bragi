"""HTTP cache policy helpers + invalidation signal.

Three small surfaces live here:

- `CACHE_POLICIES`: named `Cache-Control` strings. Views ask for
  a profile by name (`"default-html"`, `"feed"`, ...) so the
  per-route policy is easy to read and change in one place.
- `apply_cache_policy(response, name)`: sets the header on a
  Flask response unless one is already present (so a view that
  needs a one-off policy can override without being clobbered by
  a later `after_request` hook).
- `etag_for(...)` + `maybe_304(request, ...)`: compute a weak
  ETag and serve a 304 when the client's `If-None-Match` matches.

`on_cache_purge(scope, key)` is the corresponding plugin
hookspec (defined in `bragi.hookspecs`). The admin views fire it
after every commit on a content row so a future CDN-invalidation
plugin can listen. Core ships no subscribers; the hook is a
zero-cost pass-through until somebody wires it.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from email.utils import format_datetime
from typing import TYPE_CHECKING

from flask import g
from sqlalchemy import select

from bragi.core.db import SessionLocal
from bragi.core.models.user import User
from bragi.core.time import as_utc

if TYPE_CHECKING:
    from flask import Request
    from werkzeug.wrappers import Response


def fold_site_mtime(last_modified: datetime | None) -> datetime | None:
    """Fold the active site's and its owner's ``updated_at`` into a last-modified.

    A delivery content page renders site-level state (site settings like
    ``show_author_bio``, plus the title, theme, and nav), so a site edit must
    bust the page's conditional-GET validator even when the content row itself
    is untouched. Without this, a browser/proxy ``If-None-Match`` gets a 304 and
    keeps the stale render until the content is next saved (the 1.53.0
    show_author_bio toggle hit exactly this). The footer also shows the owner's
    profile links, which live on the ``User`` row. Reads ``g.site`` (set by the
    site-resolver middleware on every delivery request). Returns the latest of
    the timestamps that are not None.
    """
    site = g.get("site")
    if site is None:
        return last_modified
    with SessionLocal() as db:
        owner_mtime = db.scalar(select(User.updated_at).where(User.id == site.owner_user_id))
    mtimes = (last_modified, site.updated_at, owner_mtime)
    return max((mtime for mtime in mtimes if mtime is not None), default=None)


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


def etag_for(scope: str, identifier: object, updated_at: datetime | None) -> str:
    """Build a deterministic weak ETag for a content row.

    `scope` is the content-type name (`post`, `page`, `feed`, ...);
    `identifier` is the per-scope key (post id, site id, ...);
    `updated_at` is the row's last-mutation timestamp. Weak ETags
    are appropriate here: the byte representation can vary on
    template tweaks while the semantic content is unchanged, and
    the browser-cache use case doesn't need byte equality.
    """
    parts = f"{scope}|{identifier}|{updated_at.isoformat() if updated_at else ''}"
    digest = hashlib.sha256(parts.encode("utf-8")).hexdigest()[:16]
    return f'W/"{digest}"'


def _http_date(dt: datetime) -> str:
    """Format `dt` as an HTTP-date (RFC 7231)."""
    return format_datetime(as_utc(dt), usegmt=True)


def maybe_304(request: Request, *, etag: str) -> Response | None:
    """Return a 304 response when the client's `If-None-Match` matches.

    `If-Modified-Since` alone never gets a 304. A date cannot tell that
    tags, the page markup or stored HTML changed, because none of those
    move `updated_at`; only the ETag covers them.
    """
    from flask import make_response

    # Clients may send multiple ETags as a comma-separated list.
    candidates = {tag.strip() for tag in request.headers.get("If-None-Match", "").split(",")}
    if etag not in candidates and "*" not in candidates:
        return None
    resp = make_response("", 304)
    resp.headers["ETag"] = etag
    return resp


def attach_validators(
    response: Response,
    *,
    etag: str,
    last_modified: datetime | None,
) -> Response:
    """Set `ETag` and `Last-Modified` on a 200 response."""
    response.headers["ETag"] = etag
    if last_modified is not None:
        response.headers["Last-Modified"] = _http_date(last_modified)
    return response
