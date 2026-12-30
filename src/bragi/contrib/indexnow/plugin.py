"""indexnow plugin hook implementations.

Subscribes to the three post lifecycle hooks (which fire for
pages too: `bragi.contrib.page.admin` reuses `on_post_*` rather
than carrying its own set). For each fire:

- Resolve the item's site and read the per-site IndexNow key
  from `Site.extra_settings`.
- Find the matching `ContentTypeSpec` in the registry and use
  its `url_for` to build the public path. Falls back gracefully
  when neither lookup succeeds (e.g. a plugin-defined custom
  content type that didn't register a spec).
- ENQUEUE the absolute URL as a debounced ping on the supplied
  session (no inline HTTP). The `bragi-tasks` worker drains the
  queue a few minutes later via `bragi.contrib.indexnow.sender`.
  Taking the HTTP POST off the request path keeps publish latency
  flat and coalesces N edits to a URL within the window into one
  ping (issue #443).
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

import click
from flask import Blueprint, current_app
from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from bragi.api import SiteSetting, hookimpl
from bragi.contrib.indexnow.cli import indexnow_group
from bragi.contrib.indexnow.views import bp as indexnow_bp
from bragi.core.models.indexnow_ping import IndexNowPing
from bragi.core.models.page import Page
from bragi.core.models.post import Post
from bragi.core.models.site import Site
from bragi.core.seo import indexable_url
from bragi.core.time import naive_utcnow
from bragi.core.url import page_path_preview, post_url_for, served_page_ids
from bragi.settings import settings

LOG = logging.getLogger(__name__)


def _push_url_for_item(
    item: Any, session: Any, *, recrawl: bool = False, before: dict[str, Any] | None = None
) -> None:
    """Resolve site + URL + key, then enqueue a debounced ping on
    the supplied session.

    Only indexable URLs are pushed, unless `recrawl` says the engine
    may hold a copy that just went stale (unpublished, or newly
    noindex / canonical elsewhere) and must fetch it again to
    find out. `before` pushes the address the item had at that
    snapshot instead of its current one. Quiet on every miss path so
    a missing key, a missing site, or a missing content-type spec
    never raises into the calling lifecycle hook."""
    site_id = getattr(item, "site_id", None)
    if not isinstance(site_id, int):
        return
    site = session.get(Site, site_id)
    if site is None or not (site.canonical_url or "").strip():
        return
    key = (site.extra_settings or {}).get("indexnow_key")
    if not key:
        return

    registry = current_app.extensions.get("registry")
    if registry is None:
        return
    spec = None
    for candidate in registry.content_types:
        if isinstance(item, candidate.model):
            spec = candidate
            break
    if spec is None:
        return

    before = before or {}
    path: str | None
    if isinstance(item, Page):
        # On this session: `url_for` opens its own, which can't see a parent
        # renamed in the same save. Snapshots of edits that cannot move a
        # page have no parent.
        path = page_path_preview(
            session,
            site=site,
            parent_id=before.get("parent_id", item.parent_id),
            slug=before.get("slug", item.slug),
            page_id=item.id,
        )
    elif before and isinstance(item, Post):
        slug = before.get("slug", item.slug)
        path = post_url_for(site, slug, published_at=item.published_at, db=session)
    else:
        try:
            path = spec.url_for(item)
        except Exception as exc:  # noqa: BLE001 -- url_for is plugin-defined
            LOG.warning("IndexNow: url_for failed for %r: %s", item, exc)
            return
    if path is None:
        # No public URL on this site (e.g. a post when the site
        # has no POST_INDEX page). Nothing to enqueue.
        return

    url = indexable_url(item=item, site=site, public_path=path)
    if url is None:
        if not recrawl:
            return
        url = f"{site.base_url}{path}"

    # Enqueue a debounced ping on the SUPPLIED session (#430): no
    # fresh SessionLocal(), no inline HTTP, and no separate commit;
    # the row commits atomically with the content change the request
    # handler owns.
    #
    # INSERT ... ON CONFLICT (site_id, url) DO NOTHING gives us two
    # properties at once:
    #   - Leading-edge coalesce: an existing pending row keeps its
    #     not_before, so the ping fires ~window after the FIRST edit
    #     and covers every edit within the window.
    #   - Race-safety: a concurrent or duplicate enqueue is a silent
    #     no-op rather than a UNIQUE violation, so this statement can
    #     NEVER raise and break the content commit it rides on.
    not_before = naive_utcnow() + timedelta(seconds=settings.indexnow_debounce_seconds)
    stmt = (
        insert(IndexNowPing)
        .values(site_id=site_id, url=url, not_before=not_before)
        .on_conflict_do_nothing(index_elements=["site_id", "url"])
    )
    session.execute(stmt)


def _served_pages(item: Any, session: Any) -> set[int]:
    """Ids of the pages on the item's site that visitors can open.

    A published page below a draft gives a 404, so it wants no ping. Empty
    without an IndexNow key, when nothing is pushed anyway.
    """
    session.flush()  # callers may not have, and this reads the table
    site = session.get(Site, item.site_id)
    if site is None or not (site.extra_settings or {}).get("indexnow_key"):
        return set()
    return served_page_ids(session, site)


def _push_with_pages_below(page: Page, session: Any, served: set[int]) -> None:
    """Ping for a page that just opened, and for those that open with it."""
    opened = [page]
    for page in opened:
        if page.id in served:
            served.remove(page.id)  # once each, also if the parents form a loop
            _push_url_for_item(page, session)
            opened += session.scalars(select(Page).where(Page.parent_id == page.id))


def _is_published(state: Any) -> bool:
    """True if the post/page (or before/after snapshot) was published.

    Accepts either the live model instance or a `{"status": ...}`
    dict snapshot. Status is a plain string column on both Post and
    Page; the literal `"published"` is the canonical value.
    """
    status = state.get("status") if isinstance(state, dict) else getattr(state, "status", None)
    return status == "published"


def _declared(state: dict[str, Any]) -> str | None:
    """What a snapshot's page tells engines: None for noindex, else its override.

    Snapshots from writers that cannot touch these fields omit them, so
    both sides compare equal and read as "unchanged".
    """
    if state.get("noindex"):
        return None
    # A blog index ignores its stored override.
    return "" if state.get("kind") == "post_index" else state.get("canonical_url") or ""


@hookimpl
def on_post_published(item: Any, session: Any) -> None:
    # Fires only on transition-to-published, so any indexable item
    # wants a ping.
    if isinstance(item, Page):
        _push_with_pages_below(item, session, _served_pages(item, session))
    else:
        _push_url_for_item(item, session)


@hookimpl
def on_post_updated(item: Any, before: dict[str, Any], after: dict[str, Any], session: Any) -> None:
    # Ping in three cases:
    # 1) The item is currently published and indexable (any edit
    #    wants the search engine to re-crawl).
    # 2) The item *was* published and just got unpublished (so the
    #    search engine re-crawls and updates its index with the new
    #    404 / 410, instead of keeping a stale snapshot live).
    # 3) The item *was* published and its noindex, canonical
    #    override or page kind changed: the engine only learns that by fetching
    #    the page again. Later edits of a noindex item stay silent.
    # A draft→draft edit (typo fix on a never-published post) is
    # silent: pinging IndexNow with a URL that 404s in delivery
    # wastes quota and trains the engine to downweight the host.
    # Unlisting is case 2: the page stays up but turns noindex, and only
    # a re-crawl drops it from an index that already lists it.
    if not _is_published(after) and not _is_published(before):
        return
    if isinstance(item, Page) and _is_published(after):
        served = _served_pages(item, session)
        old_parent = before.get("parent_id")
        moved = old_parent != after.get("parent_id")
        if item.id not in served:
            # Moved below a draft: its old address stopped working.
            opened_before = old_parent is None or old_parent in served
            if moved and _is_published(before) and opened_before:
                _push_url_for_item(item, session, recrawl=True, before=before)
            return
        if moved or before.get("slug") != after.get("slug"):
            _push_with_pages_below(item, session, served)
    recrawl = _is_published(before) and (
        _declared(before) != _declared(after) or not _is_published(after)
    )
    # Engines know the address the item had while published, not one it got
    # in the same save as it was taken down.
    left = None if _is_published(after) else before
    _push_url_for_item(item, session, recrawl=recrawl, before=left)


@hookimpl
def on_post_deleted(item: Any, session: Any) -> None:
    # Fires BEFORE the row is deleted, so url_for still works.
    # Only indexable items are pinged; there is no other status filter,
    # because a deletion wants the search engine to recrawl and confirm
    # the 404. (Draft deletions are almost no-ops because the URL was
    # never crawled in the first place, but pinging is harmless and
    # avoids a stale-cache edge case if a draft was ever published.)
    _push_url_for_item(item, session)


@hookimpl
def register_delivery_blueprint() -> Blueprint:
    return indexnow_bp


@hookimpl
def register_cli_command(group: click.Group) -> None:
    group.add_command(indexnow_group)


@hookimpl
def register_site_setting() -> SiteSetting:
    return SiteSetting(
        key="indexnow_key",
        type=str,
        default="",
        label="IndexNow key",
        help_text=(
            "API key for push-crawl pings (Bing, Yandex, Seznam). "
            "Unset disables the plugin. Use `bragi indexnow setup` "
            "to generate one."
        ),
    )


__all__ = [
    "on_post_deleted",
    "on_post_published",
    "on_post_updated",
    "register_cli_command",
    "register_delivery_blueprint",
    "register_site_setting",
]
