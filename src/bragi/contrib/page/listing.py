"""Head metadata for listing pages that have no content row of their own.

Tag and archive pages are computed from posts, so nothing carries a
meta title or canonical override for them; the views state both here.
"""

from __future__ import annotations

from typing import Any

from bragi.core.models.site import Site
from bragi.core.seo import canonical_url_for, featured_image_url_for


def listing_head(
    site: Site, *, title: str, description: str, path: str | None, empty: bool = False
) -> dict[str, Any]:
    """Template context for a listing's title, description, canonical and robots.

    `path` is the canonical path, not the requested one, so spelling
    variants (`/2026/3`, `/2026/03/`) all declare the same address. An
    `empty` listing is noindex: it has nothing to find, and the sitemap
    leaves it out.
    """
    return {
        "listing_title": title,
        "meta_description": description,
        "canonical_url": canonical_url_for(item=None, site=site, public_path=path),
        "noindex": empty,
        "og_image_url": featured_image_url_for(item=None, site=site),
    }
