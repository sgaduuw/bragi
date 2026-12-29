"""Public plugin API for bragi.

Plugin authors import `hookimpl` and the spec dataclasses from this
module. It is the public contract; `bragi.hookspecs` is internal
implementation detail and may be reshuffled without notice.

The spec types are plain dataclasses with callable fields where
behaviour is required. This keeps plugin authoring concrete (build
a value, return it) and avoids forcing every plugin to define a
class.

## Stability boundary (#190)

What's covered:

- The `hookimpl` marker and the hook signatures documented in
  `bragi/hookspecs.py`. Hook names, parameter names, and
  parameter types are stable. Internal call-ordering and
  bracketing helpers are not.
- The spec types defined below: `AdminNotice`, `AdminTask`, `FieldSpec`,
  `ContentTypeSpec`, `ImporterSpec`, `NavItem`,
  `OAuthProviderSpec`, `AuthMethodSpec`, `RedirectTarget`,
  `TransformRegistry`, `SearchBackendSpec`, `ThemeSpec`,
  `StorageBackendSpec`, `ImageProcessorSpec`, `ImagePickerTab`,
  `ImporterAdminTile`, `InternalLinkResolution`, `NavNode`, `Crumb`,
  `ResumeData`, `ResumeHeader`, `Position`, `Project`,
  `Education`, `SiteSetting`, `SkillGroup`, `Certification`, `Language`,
  `ProfileLink`, `ChangeProposal`, `ImportPlan`,
  `ImportResult`.
- The `admin_notices`, `admin_tasks` and `claims_root_route` hookspecs (see
  `bragi/hookspecs.py`).
- The `invalidate_admin_notices(site) -> None` helper,
  re-exported from `bragi.core.admin_notices` as the public
  escape hatch for plugins that resolve an ``action_required``
  notice via a known admin action and need to evict the cache
  immediately rather than waiting for the next TTL boundary.
- The `set_breadcrumbs(*crumbs: Crumb) -> None` helper,
  re-exported from `bragi.core.breadcrumbs` so admin views in
  third-party plugins can declare their breadcrumb chains
  through the same public surface used by the in-tree views.
- The `bragi.plugins` entry-point group as the plugin-discovery
  contract (see `bragi/plugins.py`).

What's NOT covered:

- `bragi.hookspecs` (internal; structure may change between
  patch versions as hooks are added).
- `bragi.core.*` (DB, models, render, middleware, registry —
  every internal helper). Plugins that reach in here are
  pinned to a bragi version.
- `bragi.contrib.*` (in-tree plugins exist as reference
  implementations; their internal layout may shift). Plugin
  authors must not import from a sibling contrib package; the
  boundary is enforced architecturally (CLAUDE.md "Contrib
  plugin boundary").

## Deprecation policy

Best-effort: hook signatures and spec fields will not be
removed within a minor version. Additions are always safe (new
optional fields, new hookspecs, new spec types). When a removal
becomes necessary it lands across two minor versions:

1. The field / hook is marked deprecated in the docstring with
   the target removal version, and a runtime warning logged on
   use if the deprecation surface is reachable.
2. Removal in the named release, with the CHANGELOG entry
   pointing back at the deprecation notice.

No automated tooling enforces this today; the rule is
discipline-on-author plus the `cms plugins list` introspection
surface so operators can grep what's installed before bumping
bragi.

Future tightening (capability-discovery API, per-field
stability attributes) is premature without a third-party
plugin to test against. The shape stays open to amend once a
real consumer surfaces. See CONTEXT.md "Plugin architecture
and 'built-ins are plugins'" for the broader rationale.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import uuid4

import jinja2
import pluggy
from pydantic import (
    BaseModel,
    Field,
    HttpUrl,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from bragi.core.admin_notices import invalidate_admin_notices
from bragi.core.breadcrumbs import Crumb, set_breadcrumbs

hookimpl = pluggy.HookimplMarker("bragi")


# ============================================================
# Content types
# ============================================================


@dataclass
class FieldSpec:
    """A single field on a content-type edit form."""

    name: str  # column / attribute name
    label: str  # admin label
    field_type: str  # 'text'|'markdown'|'image'|'datetime'|'tags'|'custom'
    required: bool = False
    help: str | None = None
    widget: str | None = None  # admin renderer override


@dataclass
class InternalLinkResolution:
    """Resolution of an internal link target.

    `entity_id` is the stable typed ID stored in `data-bragi-link`
    on the rendered anchor; `href` is the current canonical path
    (relative to the site root). Resolvers return this both at
    save time (turning `[text](post:my-slug)` or
    `[text](post:42)` into the persisted anchor shape) and at
    delivery time (rewriting an existing anchor's href when the
    target's slug has since changed).
    """

    entity_id: int
    href: str


@dataclass
class ContentTypeSpec:
    """Registration record for a content type (Post, Page, custom)."""

    name: str  # 'post', 'page', 'recipe'
    label: str  # 'Post' (singular)
    label_plural: str  # 'Posts'
    model: type  # SQLAlchemy model class
    url_for: Callable[[Any], str | None]  # canonical public URL builder; None when unreachable
    render: Callable[[Any, Any], str]  # delivery-side template render
    admin_list_columns: list[str]  # admin table view columns
    admin_edit_fields: list[FieldSpec]  # admin edit form fields
    json_ld_type: str | None = None  # 'BlogPosting', 'WebPage', etc.
    feed_eligible: bool = True  # included in RSS/Atom feeds
    sitemap_eligible: bool = True  # included in sitemap.xml
    # Internal-link resolution: opt-in by setting both fields. The
    # prefix is what an author writes before the colon in the
    # markdown shorthand: `[text](post:my-slug)` => prefix="post".
    # The resolver accepts (key, site_id) where `key` is a numeric
    # id-as-string or a current slug (resolver decides), and
    # returns the canonical (entity_id, href) pair, or None if the
    # key resolves to nothing within `site_id`. Same-site only by
    # construction. See `bragi.contrib.internal_links`.
    internal_link_prefix: str | None = None
    resolve_internal_link: Callable[[str, int], InternalLinkResolution | None] | None = None


# ============================================================
# Importers
# ============================================================


@dataclass(frozen=True)
class ChangeProposal:
    """One concrete change proposed by an importer's plan phase.

    Stable `id` (computed by the importer from
    section+match_key+payload) lets the operator's selection
    survive plan-file edits or admin-form posts. `apply` defaults
    to True so a plan file can be applied unchanged if the
    operator trusts the diff.
    """

    id: str
    section: str  # e.g. 'experience', 'education', 'header', 'body', 'skills'
    kind: str  # 'add' | 'update' | 'remove'
    summary: str  # human-readable, shown on the review page / dry-run output
    payload: dict[str, Any] = field(default_factory=dict)
    apply: bool = True


@dataclass
class ImportPlan:
    """Result of an importer's dry-run plan().

    Importers that emit per-change review proposals populate
    `proposals` (e.g. `bragi.contrib.import_linkedin`); importers
    that run as single-shot (Hugo / Ghost / WordPress) leave it
    empty.
    """

    counts: dict[str, int]  # {'posts': 142, 'pages': 8, ...}
    warnings: list[str]  # human-readable warnings
    redirects: int = 0  # redirect rows that would be inserted
    proposals: list[ChangeProposal] = field(default_factory=list)


@dataclass
class ImportResult:
    """Result of an importer's apply()."""

    counts: dict[str, int]
    warnings: list[str]
    redirects_inserted: int = 0
    duration_seconds: float = 0.0


@dataclass
class ImporterSpec:
    """Registration record for an importer."""

    name: str  # 'hugo', 'ghost', 'wordpress'
    description: str
    detect: Callable[[Any], bool]  # True if path looks like this source
    plan: Callable[..., ImportPlan]  # dry-run; arity varies by importer
    apply: Callable[[Any, Any, dict[str, Any]], ImportResult]
    # apply signature: (src_path, site, options) -> ImportResult


# ============================================================
# Auth
# ============================================================


@dataclass
class ExternalUser:
    """Profile fetched from an external auth provider."""

    provider: str  # 'github', 'authentik'
    provider_user_id: str  # GitHub user id, OIDC subject
    provider_username: str  # for display
    email: str | None = None
    avatar_url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


def _always_configured() -> bool:
    return True


@dataclass
class OAuthProviderSpec:
    """Registration record for an OAuth (or OIDC) provider.

    `login_endpoint` is the Flask endpoint that starts the provider's
    OAuth flow (e.g. ``"auth_github.login"``); the login page builds its
    button from it via ``url_for``, and the account "Connections" page
    does the same with `link_endpoint`, so a provider is surfaced
    generically without the UI knowing its name. `is_configured` returns whether the provider has
    its credentials set, so the login page only shows a button that
    will actually work (an unconfigured provider's login route 503s).
    `login_endpoint` and `is_configured` were added when GitHub OAuth became first-class (login-page
    button + account linking); older single-field construction still
    works because `is_configured` defaults to "always".
    """

    name: str  # 'github', 'authentik', 'google'
    label: str  # 'GitHub', 'Authentik'
    authlib_client_factory: Callable[[], Any]  # builds an Authlib client
    fetch_user_info: Callable[[dict[str, Any]], ExternalUser]
    # given a token dict, return a profile
    login_endpoint: str  # Flask endpoint that starts the flow
    is_configured: Callable[[], bool] = _always_configured
    # POST endpoint that links an account to the signed-in user. Without
    # one, the Connections page offers no Link button.
    link_endpoint: str | None = None


@dataclass
class AuthMethodSpec:
    """Registration record for a non-OAuth auth method."""

    name: str  # 'local'
    label: str
    login_view: Callable[..., Any]  # Flask view function for login form
    bootstrap: bool = False  # only the local-password method = True


# ============================================================
# Admin UI
# ============================================================


@dataclass
class NavItem:
    """An entry in the admin sidebar navigation."""

    label: str
    endpoint: str  # Flask endpoint name
    icon: str | None = None
    # rail group: write|reach|manage (site) / platform (global);
    # "account" peels into the user menu (see _admin_nav.html).
    section: str = "manage"
    weight: int = 100  # sort order within section (lower = earlier)
    # Who sees the item: None (everyone), a minimum site role ("author",
    # "editor", "admin"), "site_owner" or "superuser". Match what the
    # endpoint enforces; unknown strings hide the item.
    permission: str | None = None
    # 'global' items show at the root admin chrome (/admin/sites/,
    # /admin/sessions/, /admin/account/...). 'site' items show only
    # when the user is in a site context (URL contains <site_slug>),
    # and their endpoint resolves with site_slug from the request.
    scope: str = "global"


@dataclass(frozen=True)
class AdminNotice:
    """A site-scoped notice rendered in the admin chrome.

    Plugins return notices when something needs operator attention
    (``action_required``), is in flight (``status``), or warrants a
    heads-up (``warn`` / ``info``). Return an empty list when nothing's
    pressing.

    Notices are cached per (site, plugin) for a short TTL, so hookimpls
    run roughly once per (site, plugin, ~30s) per worker rather than
    once per admin request — but should still be cheap (a few ms each)
    since the cache is per-worker.

    Stability: covered by bragi's two-step deprecation policy.
    """

    key: str
    """Unique stable key, conventionally ``<plugin>.<kind>``
    (e.g. ``zelda.rom_required``, ``sites.welcome_fallback``,
    ``webmentions.pending_count``). Used by the dismissal table;
    changing the key resurfaces a dismissed notice."""

    severity: Literal["info", "warn", "action_required", "status"]
    """``info``: passing FYI. ``warn``: something is off but the site
    is working. ``action_required``: operator must act. ``status``: a
    job is in flight; notice resolves when the job completes."""

    title: str
    """Short headline (~60 chars), plain text. Rendered escaped."""

    body: str | None = None
    """Optional one or two sentences, plain text. Rendered escaped.
    For progress/status notices, this is where ``Hugo import 45/120``
    goes."""

    cta_label: str | None = None
    """Button text, if the notice has an action. Pair with
    ``cta_endpoint``."""

    cta_endpoint: str | None = None
    """Flask endpoint name to ``url_for``. Resolved with
    ``cta_endpoint_kwargs``."""

    cta_endpoint_kwargs: dict[str, Any] = field(default_factory=dict)
    """kwargs for ``url_for(cta_endpoint, **kwargs)``. Typically
    carries ``site_slug`` or ``site_id``."""

    dismissible: bool = True
    """Whether the chrome renders dismiss/snooze controls. The
    framework still won't drop ``dismissible=False`` notices even if
    a dismissal row exists; this is the broken-site escape hatch."""

    cta_permission: str | None = None
    """Who gets the link, with the same values as
    ``NavItem.permission``. Everyone else sees the notice as plain
    text. Set it to what ``cta_endpoint`` enforces."""


@dataclass(frozen=True)
class AdminTask:
    """A number of things waiting on a site, shown on its dashboard.

    For routine work, such as webmentions to review. Something that is
    wrong with the site is an ``AdminNotice``.
    """

    label: str  # e.g. "Webmentions to review"
    # Count with the same condition as the list behind `endpoint`, so both
    # agree. A task with nothing waiting is left out.
    count: int
    endpoint: str  # a site-scoped Flask endpoint
    endpoint_kwargs: dict[str, Any] = field(default_factory=dict)
    # Who can do the work, with the same values as `NavItem.permission`.
    permission: str | None = None


class ImagePickerTab(BaseModel):
    """Dataclass returned by `register_image_picker_tab` hookimpls.

    Lets a plugin contribute a tab to the unified attachments picker
    dialog. The picker renders a tab nav when any plugins contribute
    a tab; the dialog body shows the picked tab's `template_path`.

    Return `None` from the hookimpl to opt out (e.g. when a plugin's
    required configuration is missing); the picker filters None out.
    """

    label: str
    """Display text on the tab header."""

    slug: str
    """URL-safe id for the tab pane (becomes the `aria-controls`
    target and a CSS hook). Must be unique across contributing
    plugins; if two plugins contribute the same slug, the later
    one is dropped with a warning."""

    template_path: str
    """Jinja path rendered inside the tab pane. The picker passes
    the same context that the host template receives."""

    enabled: bool = True
    """Set False to hide the tab (the picker filters disabled tabs
    out). Useful for plugins that load but only activate when
    configured."""


class ImporterAdminTile(BaseModel):
    """Card shown on the site-scoped import index page
    (`/admin/sites/<slug>/import/`).

    Plugins contributing an importer-admin surface return a tile
    via `register_importer_admin_tile`; plugins without admin
    wiring return `None` and don't show up on the index.
    """

    label: str
    """Display title on the card."""

    slug: str
    """URL-safe id (e.g. `"ghost"`). Used as a CSS hook and an
    in-DOM id; must be unique across contributing plugins."""

    description: str
    """One-sentence summary of what the importer does. Rendered
    under the title on the card."""

    start_endpoint: str
    """Flask endpoint name to `url_for` for the card's
    primary-action link (e.g. `"ghost_admin.upload"`). The
    endpoint must accept `site_slug` as a route variable; the
    index template passes it implicitly."""

    enabled: bool = True
    """Set to False to hide the card. Useful for plugins that
    load but only activate when configured (e.g. an importer
    that needs an API key)."""


class SiteSetting(BaseModel):
    """A plugin-contributed key in `Site.extra_settings`.

    bragi unwraps `type` via `pydantic.TypeAdapter` to validate
    incoming form values and pick the admin input widget.
    Constraints (ranges, regex, enums) ride along inside
    `Annotated[..., Field(...)]`.

    The declared `default` is validated against `type` at
    construction time via a model validator so a plugin
    shipping `default=-5` with `type=Annotated[int, Field(ge=0)]`
    fails fast at import time, not silently at save time.

    Plugins with multiple settings register one hookimpl per
    setting using `@hookimpl(specname="register_site_setting")`
    on distinctly-named functions.
    """

    key: str
    """Unique key in extra_settings dict. Convention:
    `^[a-z_][a-z0-9_]*$`."""

    type: Any
    """Python type or `Annotated[type, Field(...)]`. Used by the
    admin form to pick the input widget (`int` -> number,
    `bool` -> checkbox, `str` -> text) and to coerce + validate
    incoming form values."""

    default: Any
    """Value used at render time when the key is absent from
    `Site.extra_settings`. Validated against `type` at
    SiteSetting construction time (unless enabled=False)."""

    label: str
    """Form field label (display)."""

    help_text: str
    """Rendered below the input."""

    site_admin_can_edit: bool = False
    """Whether site admins see and change this setting. By default only
    superusers do; open it when a wrong value cannot affect other sites,
    credentials or the site's addresses."""

    enabled: bool = True
    """Set to False to suppress the row and skip default-against-
    type validation. Useful for plugins that load but only
    activate when configured elsewhere."""

    @model_validator(mode="after")
    def _validate_default_against_type(self) -> SiteSetting:
        if not self.enabled:
            return self
        try:
            TypeAdapter(self.type).validate_python(self.default)
        except ValidationError as exc:
            raise ValueError(
                f"SiteSetting {self.key!r}: default {self.default!r} "
                f"does not satisfy declared type: {exc}"
            ) from exc
        return self


# ============================================================
# Redirects
# ============================================================


@dataclass
class RedirectTarget:
    """Resolution result from `resolve_redirect`."""

    target: str  # path or absolute URL
    status_code: int = 301  # 301/302/307/308/410
    source: str = "dynamic"  # audit trail; e.g., 'plugin:legacy_urls'


# ============================================================
# Media / storage
# ============================================================


@dataclass
class StorageBackendSpec:
    """Registration record for an attachment storage backend.

    A backend stores blob bytes content-addressed by SHA-256 and
    serves them back to a delivery / admin caller. The default
    `local` backend writes under `Settings.attachments_root`; an
    S3 / R2 / GCS backend ships as a plugin that returns its own
    spec from `register_storage_backend`.

    `folder` is `Site.upload_folder`: unique per site, and the same
    for as long as the site exists. Keep the files of each folder apart:
    `remove` for one folder must not affect the same bytes in another.

    `store` is idempotent: the same bytes produce the same key
    and the second call short-circuits. `remove` is also
    idempotent (missing key is fine). Plugins call `store` after
    `bragi.core.storage_refs.lock_site_files`, and `remove_unused_files`
    from there instead of `remove`.
    """

    name: str  # 'local', 's3', 'r2'
    store: Callable[[str, bytes], tuple[str, int]]
    # (folder, data) -> (storage_key, size_bytes)
    read: Callable[[str, str], bytes]
    # (folder, storage_key) -> bytes; FileNotFoundError on miss
    remove: Callable[[str, str], None]
    # (folder, storage_key) -> None; missing key is a no-op


@dataclass
class ImageMetadata:
    """Image dimensions + format extracted by `ImageProcessorSpec.probe`."""

    width: int
    height: int
    format: str | None = None  # 'JPEG', 'PNG', 'WEBP', ...


@dataclass
class ImageProcessorSpec:
    """Registration record for an image processor.

    `probe` is required; it returns a width / height / format
    triple or None for non-image blobs.

    `resize` is optional: returns the rescaled bytes (preserving
    aspect ratio, fitting within `target_width`) or None if the
    processor declines (e.g. plugin only implements probe, or the
    source is smaller than target). The `bragi.contrib.attachments`
    plugin uses this on upload to generate the rendition ladder
    declared in `Settings.attachment_rendition_widths`.
    """

    name: str  # 'pillow', 'libvips'
    can_process: Callable[[str], bool]  # given a content_type, True if we handle it
    probe: Callable[[bytes], ImageMetadata | None]
    resize: Callable[[bytes, int], bytes | None] | None = None
    # (source_bytes, target_width) -> rescaled bytes or None


# ============================================================
# Search
# ============================================================


@dataclass
class SearchHit:
    """One result row from a search backend.

    The `scope` field discriminates posts from pages (and from
    any future indexable content type) so a mixed result list
    can dispatch URL building correctly. Backends leave `url`
    unset; the search view fills it in from the content type.
    """

    scope: str  # 'post' | 'page' | ...
    entity_id: int  # primary key in the scope's content table
    site_id: int
    title: str
    slug: str
    snippet: str  # query-aware excerpt with <mark> markers
    score: float  # lower is better (bm25 convention)
    url: str | None = None  # public path; None when unreachable


@dataclass
class SearchResults:
    """A paginated bundle of search hits."""

    hits: list[SearchHit] = field(default_factory=list)
    total: int = 0  # total matches across all pages
    page: int = 1
    page_size: int = 20
    query: str = ""


@dataclass
class SearchBackendSpec:
    """Registration record for a search backend.

    A backend is responsible for maintaining its own index in
    response to `index` / `remove` calls fired from the content
    lifecycle, and serving paginated results from `search`.
    `reindex_all` is the operator-facing path used by the
    `cms search reindex` CLI; backends free to implement it as a
    bulk-load over the same `index` machinery.

    The contract is intentionally minimal so a future Meilisearch
    or Tantivy plugin can drop in by implementing the four
    callables.
    """

    name: str  # 'sqlite-fts5', 'meilisearch', 'tantivy'
    index: Callable[[str, int, dict[str, Any]], None]
    # (scope, entity_id, fields) -> None; idempotent upsert
    remove: Callable[[str, int], None]
    # (scope, entity_id) -> None; missing rows are a no-op
    search: Callable[[int, str, int, int], SearchResults]
    # (site_id, query, page, page_size) -> SearchResults
    reindex_all: Callable[[int | None], dict[str, int]]
    # (optional site_id filter) -> {"posts": n, "pages": m}


# ============================================================
# Themes
# ============================================================


@dataclass
class ThemeSpec:
    """Registration record for a file-based theme.

    A theme is a Python package (or in-tree subpackage during
    bootstrap) shipping Jinja templates and optionally a
    `static/` directory of CSS / JS / fonts. Operators select a
    theme per-Site through `Site.theme` (NULL means "use the
    default plugin templates with no theme override").

    `template_loader` is consulted before the bragi default
    template chain on every request for a site that picked this
    theme, so the theme can shadow any template name a plugin
    or the core publishes. Theme template paths mirror the
    plugin layout the operator wants to override
    (`delivery/post.html`, `delivery/_search_results.html`,
    etc.); the theme need only ship the templates it actually
    overrides, the rest fall through.

    `static_dir` is optional; when set, the delivery app
    exposes its contents at `/theme/<slug>/static/<path>`.
    Database-stored templates were explicitly rejected
    (CONTEXT.md "Deferred surfaces") so themes ARE filesystem
    packages, full stop.

    `content_width` and `rendition_widths` are mutually-exclusive
    declarations for the per-theme image-rendition target set
    (see `bragi.core.themes.resolved_widths`). A theme that sets
    neither falls back to `Settings.attachment_rendition_widths`.
    """

    slug: str  # 'minimal', 'fediverse', operator-installable name
    display_name: str  # human-readable label for the admin dropdown
    template_loader: jinja2.BaseLoader
    static_dir: Path | None = None
    content_width: int | None = None
    rendition_widths: list[int] | None = None


# ============================================================
# Analytics
# ============================================================


@dataclass
class AnalyticsEvent:
    """A single event recorded by `record_analytics_event`."""

    site_id: int
    event_type: str  # 'pageview'|'login'|'publish'|'redirect_hit'
    path: str | None = None
    referrer: str | None = None
    user_agent_class: str | None = None  # 'browser'|'bot'|'feed-reader'
    user_id: int | None = None
    occurred_at: datetime | None = None  # filled by sink if not set
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NavNode:
    """A node in the auto-derived site navigation tree.

    Returned by the `site_nav_tree()` Jinja global registered by
    `bragi.contrib.nav`. Themes and third-party plugins read this
    shape when rendering a custom nav surface.

    `page` is the SQLAlchemy `Page` row; kept as `Any` here to
    preserve `bragi.api`'s independence from `bragi.core.models`
    (matching the precedent set by `ContentTypeSpec.url_for`).
    `children` is a list of direct children only; the tree is
    capped at one level by the builder.
    """

    page: Any
    children: list[NavNode]


# ============================================================
# Resume page schema (public; consumed by resume-source plugins)
# ============================================================

# YYYY-MM, month-precision dates. Matches the author's CV idiom
# ("Apr 2024 - Present") and HTML5 `<input type="month">` output.
# Day precision was rejected (authors don't know exact start days);
# free-form strings were rejected (no semantic value for microdata).
YearMonth = Annotated[
    str,
    StringConstraints(pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
]


def _new_id() -> str:
    """12-char hex from a UUID4: short enough to read in the DOM,
    long enough for collision-free per-row identity on a single
    resume. Used as the stable per-row id on resume entries
    (`Position.id`, `Project.id`, etc.) so cross-references like
    `Project.linked_position_id` survive reordering."""
    return uuid4().hex[:12]


class ProfileLink(BaseModel):
    """Single external profile link (e.g. LinkedIn, GitHub)."""

    label: str
    url: HttpUrl


class ResumeHeader(BaseModel):
    """Singleton header block. Name comes from `page.title`."""

    tagline: str | None = None
    location: str | None = None
    profile_links: list[ProfileLink] = Field(default_factory=list)


class Position(BaseModel):
    """One work experience entry."""

    id: str = Field(default_factory=_new_id)
    company: str
    role: str
    location: str | None = None
    start_date: YearMonth | None = None
    end_date: YearMonth | None = None  # None = "Present"
    description_markdown: str = ""
    impacts: list[str] = Field(default_factory=list)


class Project(BaseModel):
    """One project entry. Can optionally link to a Position via
    `linked_position_id` (the linked Position's `id`); the delivery
    template renders the annotation 'at <company>' and an anchor
    link when set."""

    id: str = Field(default_factory=_new_id)
    name: str
    role: str | None = None
    url: HttpUrl | None = None
    linked_position_id: str | None = None
    location: str | None = None
    start_date: YearMonth | None = None
    end_date: YearMonth | None = None
    description_markdown: str = ""
    impacts: list[str] = Field(default_factory=list)


class Education(BaseModel):
    """One education entry. All date / location fields optional."""

    id: str = Field(default_factory=_new_id)
    institution: str
    degree: str
    location: str | None = None
    start_date: YearMonth | None = None
    end_date: YearMonth | None = None
    description_markdown: str = ""


class SkillGroup(BaseModel):
    """One grouped skills entry: a label plus an ordered list of items."""

    id: str = Field(default_factory=_new_id)
    group_label: str
    items: list[str]


class Certification(BaseModel):
    """One certification (or course; courses fold in here in v1)."""

    id: str = Field(default_factory=_new_id)
    name: str
    issuer: str | None = None
    year: int | None = None
    url: HttpUrl | None = None


class Language(BaseModel):
    """One language entry. `level` is free-form (`Native`, `C1`,
    `Conversational`) so authors are not forced into a taxonomy."""

    id: str = Field(default_factory=_new_id)
    name: str
    level: str


class ResumeData(BaseModel):
    """The full structured payload for a resume page.

    Stored at `pages.resume_data`. The narrative Summary lives
    separately in `pages.body_markdown` (the existing column,
    repurposed for resume kind).
    """

    header: ResumeHeader = Field(default_factory=ResumeHeader)
    highlights: list[str] = Field(default_factory=list)
    experience: list[Position] = Field(default_factory=list)
    projects: list[Project] = Field(default_factory=list)
    education: list[Education] = Field(default_factory=list)
    skills: list[SkillGroup] = Field(default_factory=list)
    certifications: list[Certification] = Field(default_factory=list)
    languages: list[Language] = Field(default_factory=list)
    # Display: when True, position headings render as
    # "<role> — <company>" instead of "<company> — <role>".
    # Visible-order only; JSON-LD semantics (Organization.name =
    # company, jobTitle = role) are unchanged.
    lead_with_role: bool = False


__all__ = [
    "hookimpl",
    "AdminNotice",
    "AdminTask",
    "AnalyticsEvent",
    "AuthMethodSpec",
    "Certification",
    "ChangeProposal",
    "ContentTypeSpec",
    "Crumb",
    "Education",
    "ExternalUser",
    "FieldSpec",
    "ImageMetadata",
    "ImagePickerTab",
    "ImageProcessorSpec",
    "ImporterAdminTile",
    "ImportPlan",
    "ImportResult",
    "ImporterSpec",
    "Language",
    "NavItem",
    "NavNode",
    "OAuthProviderSpec",
    "Position",
    "ProfileLink",
    "Project",
    "RedirectTarget",
    "ResumeData",
    "ResumeHeader",
    "SearchBackendSpec",
    "SearchHit",
    "SearchResults",
    "invalidate_admin_notices",
    "set_breadcrumbs",
    "SiteSetting",
    "SkillGroup",
    "StorageBackendSpec",
    "ThemeSpec",
    "YearMonth",
]
