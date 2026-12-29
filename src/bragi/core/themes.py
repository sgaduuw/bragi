"""Per-request theme-aware Jinja loader.

The delivery app wraps its existing loader chain with
`ThemeAwareLoader`, which on every template lookup resolves the
active site's theme slug (`g.site.theme`, or `"default"` when
NULL) through the registry and tries the theme's
`template_loader` first. Misses fall through to the fallback
chain (`bragi/templates/`), and Flask looks in the plugins' own
templates last, so a theme that overrides only one or two
templates still picks up everything else.

The in-tree `bragi.contrib.theme_default` package registers the
`"default"` slug and owns the canonical site shell. A site with
`theme=NULL` is treated as "use the default" rather than "no
theme dispatch"; disable `theme_default` via entry-points to
test the truly-unthemed path.

The admin app does NOT wrap its loader: only delivery is
themable in v1. The admin's job re: themes is exposing the
per-site dropdown, not theming itself.

## Compiled templates per theme

Jinja keeps one process-wide cache of compiled templates, keyed on
template name: after `delivery/base.html` was compiled for a site with
theme "alpha", a site with theme "beta" would get that one too. The
`delivery_app` factory therefore replaces it with `ThemeTemplateCache`,
which keeps the templates of each theme apart. That includes templates
that themes share, because Jinja stores what a template imports on the
compiled template.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import jinja2
from flask import current_app, g
from jinja2.utils import LRUCache

if TYPE_CHECKING:
    # Quoted parameter annotation on `resolved_widths` below; resolving
    # the name at type-check time only keeps runtime free of a
    # `bragi.api` import here. `bragi.api` doesn't import from
    # `bragi.core` today, but the asymmetry is worth preserving: the
    # public surface should stay imported by callers, not by core.
    from bragi.api import ThemeSpec


def _active_theme() -> ThemeSpec | None:
    """The theme of the current request's site, or None without one.

    The site's explicit slug, then the implicit "default" slug. The
    fallback covers both `Site.theme=NULL` (the common case: "use the
    default") and `Site.theme="<uninstalled-slug>"` (the operator
    uninstalled a theme without first un-picking it on every site).
    None when "default" itself isn't registered (theme_default was
    disabled via entry-points and no replacement was installed).
    """
    # `g` and `current_app` raise RuntimeError outside a request
    # / app context; that's a normal "no theme dispatch" state.
    try:
        site = g.get("site")
        registry = current_app.extensions.get("registry")
    except RuntimeError:
        return None
    if site is None or registry is None:
        return None
    slug = getattr(site, "theme", None)
    spec = registry.theme(slug) if slug else None
    return cast("ThemeSpec | None", spec or registry.theme("default"))


class ThemeTemplateCache(LRUCache):
    """Jinja's template cache, with a separate entry per theme.

    Only the two methods that `jinja2.Environment` uses, directly and
    through `get`, take the theme into account. `Environment.overlay()`
    gives the overlay a plain cache, which would mix themes.
    """

    @staticmethod
    def _key(key: Any) -> tuple[str | None, Any]:
        theme = _active_theme()
        return (theme.slug if theme else None, key)

    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(self._key(key))

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(self._key(key), value)


class ThemeAwareLoader(jinja2.BaseLoader):
    """A Jinja loader that defers to the active site's theme.

    Wraps a fallback loader (the existing plugin + default
    chain). On every `get_source`, if the request has a site with
    a registered theme, the theme's template loader is consulted
    first; a `TemplateNotFound` from the theme falls back to the
    chain. Outside a request context (e.g. CLI rendering, tests
    that don't push a request) the loader behaves as the fallback
    alone, so admin commands and unit tests are unaffected.
    """

    def __init__(self, fallback: jinja2.BaseLoader) -> None:
        self.fallback = fallback

    def get_source(
        self, environment: jinja2.Environment, template: str
    ) -> tuple[str, str | None, Callable[[], bool] | None]:
        theme = _active_theme()
        if theme is not None:
            try:
                return theme.template_loader.get_source(environment, template)
            except jinja2.TemplateNotFound:
                pass
        return self.fallback.get_source(environment, template)

    def list_templates(self) -> list[str]:
        # The list is used by Jinja's autoescape / introspection
        # paths, not by rendering. Returning the fallback's list is
        # accurate enough: themes shadow names that already exist.
        return self.fallback.list_templates()


def resolved_widths(theme: ThemeSpec | None) -> list[int]:
    """Final width list for a theme.

    Explicit `rendition_widths` wins; otherwise `content_width`
    derives a three-tier retina ladder
    [content_width // 2, content_width, content_width * 2]. With
    neither set (or `theme is None`), falls back to the global
    `Settings.attachment_rendition_widths`.
    """
    from bragi.settings import settings as _settings

    if theme is None:
        return list(_settings.attachment_rendition_widths)
    if theme.rendition_widths is not None:
        return list(theme.rendition_widths)
    if theme.content_width is not None:
        w = theme.content_width
        return [w // 2, w, w * 2]
    return list(_settings.attachment_rendition_widths)


def rendition_target_content_type(format_slug: str, source_content_type: str) -> str:
    """Content-type to record on a pending rendition row.

    `'avif'` -> `image/avif`, `'webp'` -> `image/webp`, `'original'`
    -> the source's own content_type so the worker re-encodes in
    the same format the upload arrived as. Lives in
    `bragi.core.themes` because three callers (the attachments
    admin upload path, the `cms media` CLI, and the sites admin
    theme-switch hook) all need it and the contrib boundary
    forbids them sharing through one of the contrib plugins.
    """
    if format_slug == "avif":
        return "image/avif"
    if format_slug == "webp":
        return "image/webp"
    return source_content_type
