"""Shared metadata fallbacks for public rendering and editor previews."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import unquote, urlsplit

from sqlalchemy.orm import Session

from bragi.core.db import SessionLocal
from bragi.core.models.attachment import Attachment
from bragi.core.models.post import PostStatus
from bragi.core.models.site import Site
from bragi.core.profiles import ProfileView
from bragi.core.renditions import social_card_storage_key
from bragi.core.safe_urls import safe_external_url


def featured_image_url_for(
    *,
    item: Any,
    site: Any,
    db: Session | None = None,
) -> str | None:
    """Return the absolute URL for `item`'s featured image, or None.

    Resolution chain:

    1. `item.featured_image_id` if set.
    2. `site.default_featured_image_id` if set.
    3. None: callers omit the `og:image` / `twitter:image` meta.

    The returned URL is absolute (prefixed with
    `site.canonical_url`) because OG meta requires it. Returns
    None when neither the item nor the site has an image set,
    when `site.canonical_url` is empty, or when the resolved
    attachment row no longer exists.

    `db` is optional: pass an open session to share the
    surrounding transaction; otherwise a fresh `SessionLocal`
    handles the lookup.
    """
    if site is None or not getattr(site, "canonical_url", ""):
        return None
    attachment_id: int | None = (
        getattr(item, "featured_image_id", None) if item is not None else None
    )
    if attachment_id is None:
        attachment_id = getattr(site, "default_featured_image_id", None)
    if attachment_id is None:
        return None

    def _resolve(session: Session) -> str | None:
        attachment = session.get(Attachment, attachment_id)
        if attachment is None or not attachment.storage_key:
            return None
        # Prefer the middle-tier WebP rendition: it's a small,
        # universally-decodable variant sized for the dominant
        # social-card layouts (400-600 CSS px). Falls back to the
        # original when no done WebP rendition exists yet (just-
        # uploaded attachment, or an upload predating the rendition
        # pipeline).
        social_key = social_card_storage_key(session, attachment)
        bytes_key = social_key or attachment.storage_key
        return f"{site.base_url}/attachments/{bytes_key}"

    if db is not None:
        return _resolve(db)
    with SessionLocal() as owned:
        return _resolve(owned)


class MetadataItem(Protocol):
    """Fields shared by live content and delivery's working-copy views."""

    @property
    def title(self) -> str: ...
    @property
    def meta_title(self) -> str | None: ...
    @property
    def meta_description(self) -> str | None: ...
    @property
    def body_excerpt(self) -> str | None: ...
    @property
    def canonical_url(self) -> str | None: ...
    @property
    def noindex(self) -> bool: ...
    @property
    def featured_image_id(self) -> int | None: ...


@dataclass(frozen=True)
class EffectiveMetadata:
    title: str
    document_title: str
    description: str | None
    canonical_url: str | None
    image_url: str | None
    noindex: bool
    title_source: str
    description_source: str
    canonical_source: str
    image_source: str


def _same_page(a: str, b: str) -> bool:
    """Whether two absolute URLs reach the same page on this site.

    Ignores what the URL standard calls equivalent (scheme and host case,
    the default port), percent-encoding, credentials, fragments, and the trailing slash
    delivery treats as optional. A different scheme or query is a
    different URL.
    """

    def key(url: str) -> tuple[object, ...]:
        parts = urlsplit(url)
        port = parts.port or {"http": 80, "https": 443}.get(parts.scheme)
        return parts.scheme, parts.hostname, port, unquote(parts.path).rstrip("/"), parts.query

    try:
        return key(a) == key(b)
    except ValueError:  # Legacy overrides can be malformed.
        return False


def is_noindex(item: Any) -> bool:
    """Whether `item`'s page asks search engines not to list it.

    Unlisted means "publish by link, not by discovery", so it always does,
    whatever the item's own setting. `getattr` for the same reason as in
    `canonical_url_for`; pages have a status but are never unlisted.
    """
    unlisted = getattr(item, "status", None) == PostStatus.UNLISTED
    return unlisted or bool(getattr(item, "noindex", False))


def canonical_url_for(
    *, item: Any, site: Site | None, public_path: str | None, page_kind: str | None = None
) -> str | None:
    """The canonical URL `item`'s page declares, or None without an absolute address.

    An override that is only another spelling of the page's own address
    yields that address, so the head, sitemap and IndexNow repeat one
    clean string and never the operator's raw text. Blog indexes always
    self-canonicalize, so a stored override is ignored there. `getattr`
    because third-party content types need no SEO columns.
    """
    own = f"{site.base_url}{public_path}" if site and site.canonical_url and public_path else None
    override = None if page_kind == "post_index" else getattr(item, "canonical_url", None)
    if override and not (own and _same_page(override, own)):
        return str(override)
    return own


def indexable_url(*, item: Any, site: Site, public_path: str | None) -> str | None:
    """The URL to advertise to search engines for `item`, or None to stay silent.

    None when the page says noindex, declares another page canonical, or has
    no absolute address. Anything that announces a URL (sitemap, IndexNow)
    must ask here rather than join `base_url` and a path itself, so it can
    never contradict the page's own head. Publication status is the
    caller's concern.
    """
    if is_noindex(item):
        return None
    canonical = canonical_url_for(
        item=item, site=site, public_path=public_path, page_kind=getattr(item, "kind", None)
    )
    return canonical if canonical == f"{site.base_url}{public_path}" else None


def effective_metadata(
    *,
    item: MetadataItem,
    site: Site | None,
    public_path: str | None,
    db: Session,
    page_kind: str | None = None,
    profile: ProfileView | None = None,
    page_n: int = 1,
) -> EffectiveMetadata:
    """Resolve the same values for public heads and illustrative admin cards."""
    title = item.meta_title or item.title
    if page_n > 1:  # Later pages of a blog index need a title of their own.
        title = f"{title}, page {page_n}"
    description = item.meta_description or None
    description_source = "Meta description" if description else "Body excerpt"
    if not description and page_kind == "profile" and profile and profile.bio_text:
        description = profile.bio_text
        description_source = "Author profile biography"
    description = description or item.body_excerpt or None
    canonical = canonical_url_for(
        item=item, site=site, public_path=public_path, page_kind=page_kind
    )
    overridden = page_kind != "post_index" and item.canonical_url
    canonical_source = "Canonical override" if overridden else "Public address"
    image = featured_image_url_for(item=item, site=site, db=db)
    image_source = "Featured image" if item.featured_image_id else "Site default image"
    if page_kind == "profile" and profile and profile.avatar_url:
        image = profile.avatar_url
        image_source = "Author profile avatar"
    return EffectiveMetadata(
        title=title,
        document_title=f"{title} · {site.title}" if site else title,
        description=description,
        canonical_url=canonical,
        image_url=image,
        noindex=is_noindex(item),
        title_source="Meta title" if item.meta_title else "Content title",
        description_source=description_source if description else "No description",
        canonical_source=canonical_source if canonical else "No absolute public address",
        image_source=image_source if image else "No social image",
    )


_METADATA_TEXT_FIELDS = ("meta_title", "meta_description", "canonical_url")


def metadata_form(item: MetadataItem | None) -> dict[str, str]:
    return {
        **{key: str(getattr(item, key, None) or "") for key in _METADATA_TEXT_FIELDS},
        "noindex": "1" if item and item.noindex else "",
    }


def submitted_metadata(values: Mapping[str, str]) -> dict[str, str]:
    """Omitted legacy fields preserve stored values; explicit blanks clear them."""
    form = {key: values[key] for key in _METADATA_TEXT_FIELDS if key in values}
    if "_metadata_fields" in values or "noindex" in values:
        form["noindex"] = "1" if values.get("noindex") == "1" else ""
    # Blog indexes always self-canonicalize. Keep any stored override for a
    # later kind change, even if a client submits a forged override here.
    if values.get("kind", "").strip() == "post_index":
        form.pop("canonical_url", None)
    return form


def apply_metadata_form(item: Any, form: Mapping[str, str]) -> None:
    for key in _METADATA_TEXT_FIELDS:
        if key in form:
            setattr(item, key, form[key] or None)
    if "noindex" in form:
        item.noindex = form["noindex"] == "1"


def validate_metadata_form(form: Mapping[str, str]) -> str | None:
    for key in ("meta_title", "canonical_url"):
        if len(form.get(key, "")) > 255:
            return f"{key.replace('_', ' ').capitalize()} must be at most 255 characters."
    canonical = form.get("canonical_url")
    if canonical:
        try:
            if safe_external_url(canonical):
                return None
        except ValueError:
            pass
        return "Canonical URL must be an absolute HTTP or HTTPS address without control characters."
    return None


def metadata_image_src(value: str | None) -> str | None:
    """Legacy URLs can be malformed; never put an unsafe URL in an admin image."""
    try:
        return safe_external_url(value)
    except ValueError:
        return None
