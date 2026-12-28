"""Internal hookspec definitions for bragi.

Plugin authors do NOT import from this module. Public spec types
and the `hookimpl` marker live in `bragi.api`.

Day-one hook surface (18 hooks across six concern areas). Each
spec's docstring documents its contract: what fires it, when,
expected return shape, and any composition rules (firstresult,
priority, etc.).

Bodies are `...` (the stub idiom) because pluggy replaces the
function with a dispatcher at registration time; the body is
never executed.
"""

from __future__ import annotations

from typing import Any

import click
import jinja2
import pluggy
from flask import Blueprint, Flask

from bragi.api import (
    AdminNotice,
    AdminTask,
    AnalyticsEvent,
    AuthMethodSpec,
    ContentTypeSpec,
    ImagePickerTab,
    ImageProcessorSpec,
    ImporterAdminTile,
    ImporterSpec,
    NavItem,
    OAuthProviderSpec,
    RedirectTarget,
    SearchBackendSpec,
    SiteSetting,
    StorageBackendSpec,
    ThemeSpec,
)
from bragi.core.registry import Registry
from bragi.core.render.transforms import TransformRegistry

hookspec = pluggy.HookspecMarker("bragi")


# ============================================================
# Lifecycle
# ============================================================


@hookspec
def on_app_init(app: Flask, registry: Registry) -> None:
    """Fired once after Flask app creation, before blueprint wiring.

    Plugins use this to register middleware, signal handlers,
    settings keys, or anything that must happen exactly once at
    boot. `app` is the Flask instance; `registry` is the project
    runtime registry that subsequent `register_*` hooks contribute
    to.
    """
    ...


@hookspec
def register_cli_command(group: click.Group) -> None:
    """Add subcommands to the admin app's CLI.

    The group passed in is `app.cli`, Flask's built-in CLI group on
    the admin Flask app. FlaskGroup's `list_commands` merges
    `app.cli.list_commands()` into the standalone `bragi` top-level
    listing, so commands added here appear as `bragi <subcommand>`
    (and also via the legacy `flask --app
    bragi.apps.admin:create_admin_app <subcommand>` form). Use
    `@group.command()` for a top-level command or
    `group.add_command(my_subgroup)` for a namespaced subgroup.
    """
    ...


@hookspec
def register_template_globals(env: jinja2.Environment) -> None:
    """Add Jinja globals, filters, or tests to the templating
    environment. Fired on both admin and delivery apps; plugins
    that contribute only to one should guard accordingly.
    """
    ...


@hookspec
def register_resume_admin_template() -> str | None:
    """Return a template path to include inside the resume page
    edit form, or None to contribute nothing.

    Resume-source plugins (LinkedIn, future Notion-CV, etc.)
    implement this to inject an upload widget or similar UI
    fragment. The page plugin aggregates all non-None responses
    and exposes the list via the `resume_admin_extras()` Jinja
    global, which the page_edit template iterates over inside a
    `{% if current_kind == 'resume' %}` guard.
    """
    ...


# ============================================================
# Content types
# ============================================================


@hookspec
def register_content_type() -> ContentTypeSpec:
    """Register a content type (Post, Page, custom). Return ONE
    spec per `@hookimpl` function; a plugin contributing multiple
    content types declares multiple decorated functions.
    """
    ...


# ============================================================
# Markdown / HTML rendering
# ============================================================


@hookspec
def register_markdown_extension() -> Any:
    """Return a markdown-it-py plugin or extension (used for
    shortcodes, container directives, custom inline syntax). The
    renderer registers each returned plugin on the shared
    markdown-it instance.
    """
    ...


@hookspec
def register_markdown_transform(registry: TransformRegistry) -> None:
    """Register pre/post-parse markdown text transforms via
    `registry.add(fn, name=..., priority=...)`. Priority is
    explicit so ordering is deterministic across machines and
    plugin discovery orders.
    """
    ...


@hookspec
def register_html_transform(registry: TransformRegistry) -> None:
    """Register post-render HTML transforms (anchor IDs on
    headings, lazy-load attrs on images, etc.). Same priority
    model as `register_markdown_transform`.
    """
    ...


# ============================================================
# Importers
# ============================================================


@hookspec
def register_importer() -> ImporterSpec:
    """Register an importer (Hugo, Ghost, WordPress, ...). One spec
    per `@hookimpl`; the day-one importers are Hugo and Ghost.
    """
    ...


# ============================================================
# Auth
# ============================================================


@hookspec
def register_oauth_provider() -> OAuthProviderSpec:
    """Register an OAuth (or OIDC) provider. GitHub today;
    Authentik / Keycloak / Google ship under the same shape via
    Authlib.
    """
    ...


@hookspec
def register_auth_method() -> AuthMethodSpec:
    """Register a non-OAuth authentication method. Local password
    is the bootstrap method; magic-link, WebAuthn, etc. land
    later under the same shape.
    """
    ...


@hookspec
def on_user_login(user: Any, method: str, request: Any) -> None:
    """Fired after a successful login. Use for audit log,
    analytics tap, post-login redirects.
    """
    ...


# ============================================================
# Redirects
# ============================================================


@hookspec(firstresult=True)
def resolve_redirect(site: Any, path: str) -> RedirectTarget | None:
    """Compute a redirect dynamically. First non-None result wins;
    runs before the redirects-table lookup.

    The `bragi.contrib.redirects` plugin supplies the canonical
    table-lookup hookimpl. Other plugins can register their own
    hookimpls for legacy URL patterns too numerous to enumerate
    as DB rows.
    """
    ...


# ============================================================
# Home page dispatch
# ============================================================


@hookspec(firstresult=True)
def resolve_home(site: Any) -> Any:
    """Resolve the response for the site's `/` landing page.

    Returns a fully-formed Flask `Response`, or `None` to defer to
    the next impl. First non-None result wins. For an HTML page, the
    delivery app adds the `ETag` and answers conditional requests.

    The `bragi.contrib.page` plugin's tryfirst impl returns a
    rendered static homepage when `Site.home_page_id` is set; the
    `bragi.contrib.post` plugin's default-priority impl returns
    the paginated recent-posts index as the fallback. A site
    operator switches between the two by setting or clearing
    `home_page_id` on the site, no code change needed.

    Impls that don't apply (mismatched site, unpublished target,
    plugin not in scope) must return `None` so the next impl gets
    its turn.
    """
    ...


@hookspec(firstresult=True)
def claims_root_route(site: Any) -> bool | None:
    """Plugins (typically themes) return True if they handle ``/``
    for this site. Cheap predicate -- do NOT run rendering, DB
    queries, or anything expensive inside the impl; this hook is
    called from contexts that may not have a Flask request context
    and where heavy work would be wasteful.

    Used by ``bragi.contrib.admin_notices``'s welcome-fallback
    detector to suppress false positives for sites with
    theme-provided homes (the detector can't safely call
    ``resolve_home`` itself because that hookspec renders templates
    and may fail outside a delivery request).

    Return None for sites you don't claim. Return True for sites
    you handle. False is rarely useful and is actively risky here:
    with ``firstresult=True``, the first non-None return wins, so a
    False return blocks any later plugin from claiming the site.
    Prefer None for "not my concern" so multiple plugins compose
    cleanly.

    Stability: covered by bragi's two-step deprecation policy.
    """
    ...


# ============================================================
# Admin UI
# ============================================================


@hookspec
def register_admin_blueprint() -> Blueprint | list[Blueprint]:
    """Return a Flask Blueprint (or a list of them) to mount under
    the admin app. Only fires on the admin app; the delivery app
    does not call this hook.

    Most plugins return a single Blueprint. A plugin contributing
    multiple URL spaces with different prefixes (e.g.
    `bragi.contrib.api_tokens` exposing both a token-management
    UI and a JSON REST surface) may return a list, which the
    loader flattens.
    """
    ...


@hookspec
def register_delivery_blueprint() -> Blueprint:
    """Return a Flask Blueprint to mount under the delivery app.

    Content-type plugins own their public URL space and register
    the Blueprint that resolves a slug to an entity and renders it
    via `ContentTypeSpec.render`. Only fires on the delivery app;
    the admin app does not call this hook.
    """
    ...


@hookspec
def register_admin_nav() -> list[NavItem]:
    """Return navigation entries for the admin sidebar. A plugin
    contributing multiple sections returns multiple NavItems in
    one list.
    """
    ...


@hookspec
def admin_notices(site: Any) -> list[AdminNotice]:
    """Return zero or more AdminNotice records for this site.

    Called by the admin chrome to render per-site notices on:
    - the per-site dashboard (full cards),
    - the list of sites (aggregated counts per site),
    - the sticky notice rail on per-site admin pages
      (``action_required`` + ``status`` only).

    Returns are cached per (site, plugin) for ~30s; plugins should
    still keep hookimpls cheap because the cache is per-worker.

    Return an empty list (NOT ``None``) when nothing's pressing.

    Stability: covered by bragi's two-step deprecation policy.
    """
    ...


@hookspec
def admin_tasks(site: Any, session: Any) -> list[AdminTask]:
    """Return the work waiting on this site, for its dashboard.

    Called on every view of the dashboard, uncached, so keep it to a
    cheap count. Query through the supplied `session` and do not write.
    A plugin that raises is logged and left out. Hook wrappers are not
    supported: each plugin is called on its own.
    """
    ...


# ============================================================
# Content lifecycle
# ============================================================


@hookspec
def on_post_published(item: Any, session: Any) -> None:
    """Any content type becoming published. Use for cache
    invalidation, search indexing, webhook fans, sitemap rebuild
    trigger.
    """
    ...


@hookspec
def on_post_updated(item: Any, before: dict[str, Any], after: dict[str, Any], session: Any) -> None:
    """Update events with a field-level diff. The slug-change
    auto-redirect insertion is wired against this hook (compares
    `before['slug']` vs `after['slug']`).
    """
    ...


@hookspec
def on_post_deleted(item: Any, session: Any) -> None:
    """Delete events. Use for tombstone (410) creation,
    cache flush, related-content cleanup.
    """
    ...


# ============================================================
# Cache invalidation
# ============================================================


@hookspec
def on_cache_purge(scope: str, key: str) -> None:
    """Fired by core lifecycle code after a content row's commit.

    `scope` names the bucket being invalidated
    (`post` / `page` / `site` / `feed` / `sitemap`); `key` is the
    per-scope identifier (post id as string, site slug, etc.).

    Subscribers wire this to a CDN purge API (Cloudflare, Fastly,
    Caddy's cache.handler, ...). Core ships no implementation;
    the hook is a zero-cost pass-through until plugins listen.
    """
    ...


# ============================================================
# Media / storage
# ============================================================


@hookspec
def register_storage_backend() -> StorageBackendSpec:
    """Register an attachment storage backend.

    A backend stores blob bytes content-addressed by SHA-256.
    Day-one ships `bragi.contrib.attachments` with the `local`
    backend (writes under `Settings.attachments_root`); S3 / R2 /
    GCS backends land as separate plugins.

    Multiple registrations are allowed; `core.storage.resolve()`
    returns the first non-`local` backend if any, else the local
    fallback. Selecting a non-default backend on a per-Site basis
    lands in a later phase.
    """
    ...


@hookspec
def register_image_processor() -> ImageProcessorSpec:
    """Register an image processor (Pillow, libvips, ...).

    Phase 1: probe-only. The processor reports image dimensions
    and format on upload so the Attachment row can record them.

    Phase 2 extends the spec with resize / format-convert hooks
    for rendition generation; existing probe-only impls get
    default-skip behaviour for the new operations.

    Resolution: the first processor whose `can_process(content_type)`
    returns True wins; Pillow (registered by
    `bragi.contrib.attachments`) is the fallback.
    """
    ...


@hookspec
def register_image_picker_tab() -> ImagePickerTab | None:
    """Add a tab to the unified attachments-picker dialog.

    Plugins return an `ImagePickerTab` to contribute; return `None`
    to opt out (e.g. when the plugin's required configuration is
    not set). The picker template renders a tab nav when any
    plugin contributes a non-None tab; otherwise the dialog stays
    single-pane (no chrome cost).

    Stability: covered by bragi's two-step deprecation policy
    (see `bragi/api.py` top-of-module docstring).
    """
    ...


@hookspec
def register_importer_admin_tile() -> ImporterAdminTile | None:
    """Contribute a tile to the site-scoped import index page.

    Return an `ImporterAdminTile` to appear in the list; return
    `None` to opt out (typical for importers that have a CLI but
    not yet an admin form). The index renders only contributed-
    and-enabled tiles.

    Stability: covered by bragi's two-step deprecation policy
    (see `bragi/api.py` top-of-module docstring).
    """
    ...


@hookspec
def register_site_setting() -> SiteSetting | None:
    """Contribute one `Site.extra_settings` key to the admin
    settings page.

    Plugins with multiple keys register one hookimpl per key
    using `@hookimpl(specname="register_site_setting")` on
    distinctly-named functions:

        @hookimpl(specname="register_site_setting")
        def _register_posts_per_page() -> SiteSetting:
            return SiteSetting(...)

        @hookimpl(specname="register_site_setting")
        def _register_pinned_autoadvance() -> SiteSetting:
            return SiteSetting(...)

    Only superusers see and change a setting, unless it is declared
    with `site_admin_can_edit=True`.

    Return `None` to opt out at runtime (e.g., the plugin loads
    but the operator hasn't configured a prerequisite).

    Stability: covered by bragi's two-step deprecation policy
    (see `bragi/api.py` top-of-module docstring).
    """
    ...


# ============================================================
# Search
# ============================================================


@hookspec
def register_search_backend() -> SearchBackendSpec:
    """Register a search backend.

    The day-one default is SQLite FTS5 (shipped by
    `bragi.contrib.search`); Meilisearch / Tantivy / Elasticsearch
    backends ship as separate plugins returning their own spec
    from this hook. Resolution: the first non-`sqlite-fts5`
    backend if any (installing a third-party one signals operator
    intent), else the FTS5 fallback.
    """
    ...


# ============================================================
# Themes
# ============================================================


@hookspec
def register_theme() -> ThemeSpec:
    """Register a file-based theme.

    Themes are filesystem packages (Python or in-tree subpackages)
    that ship Jinja templates and optionally a `static/` directory;
    a `pip install bragi-theme-foo` is enough to make the theme
    selectable from the admin's per-Site dropdown.

    Resolution at request time: if the active site has a non-null
    `theme` matching a registered ThemeSpec.slug, the theme's
    `template_loader` is consulted before the bragi default
    chain. Sites with `theme=NULL` render with the plugin /
    default templates exactly as before (back-compat preserved).

    Database-stored templates remain rejected (CONTEXT.md "Deferred
    surfaces"); themes are filesystem packages, no exceptions.
    """
    ...


# ============================================================
# Analytics
# ============================================================


@hookspec
def record_analytics_event(event: AnalyticsEvent) -> None:
    """Fired for each pageview / login / publish / redirect-hit.
    The default sink (in `bragi.contrib.analytics`) writes to
    `analytics_events`; plugins can add others (Plausible,
    PostHog, ...).
    """
    ...
