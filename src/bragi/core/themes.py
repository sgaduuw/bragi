"""Per-request theme-aware Jinja loader.

The delivery app wraps its existing loader chain with
`ThemeAwareLoader`, which on every template lookup resolves the
active site's theme slug (`g.site.theme`, or `"default"` when
NULL) through the registry and tries the theme's
`template_loader` first. Misses fall through to the fallback
chain (`bragi/templates/`, then plugin templates), so a theme
that overrides only one or two templates still picks up
everything else.

The in-tree `bragi.contrib.theme_default` package registers the
`"default"` slug and owns the canonical site shell. A site with
`theme=NULL` is treated as "use the default" rather than "no
theme dispatch"; disable `theme_default` via entry-points to
test the truly-unthemed path.

The admin app does NOT wrap its loader: only delivery is
themable in v1. The admin's job re: themes is exposing the
per-site dropdown, not theming itself.

## Cache invalidation when the active theme changes

Jinja's `Environment` keeps a process-wide compiled-template
cache keyed on template name. Once `delivery/base.html` is
compiled for site A (theme="alpha"), the next request from
site B (theme="beta") asks Jinja for the same template name
and Jinja returns the cached alpha compile without consulting
this loader. The compose-time `delivery_app` factory pairs
this loader with `app.jinja_env.auto_reload = True` so Jinja
honours the `uptodate` callable each `get_source` returns;
this loader's `uptodate` then forces a reload whenever the
active site's effective theme has a different source for the
template than the cached one. Without that pairing, switching
themes in the admin appears to do nothing.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import jinja2
from flask import current_app, g

if TYPE_CHECKING:
    # Quoted parameter annotation on `resolved_widths` below; resolving
    # the name at type-check time only keeps runtime free of a
    # `bragi.api` import here. `bragi.api` doesn't import from
    # `bragi.core` today, but the asymmetry is worth preserving: the
    # public surface should stay imported by callers, not by core.
    from bragi.api import ThemeSpec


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

    def _active_theme_slug(self) -> str | None:
        """Return the effective theme slug for the current request.

        Mirrors the resolution `_theme_loader` does so cache keys
        line up with whichever loader actually produced the
        source. Returns the registered slug (either the site's
        own pick or the `"default"` fallback) or None when no
        theme dispatch is in play (no site on the request, or no
        theme registered at all).
        """
        try:
            site = g.get("site")
        except RuntimeError:
            return None
        if site is None:
            return None
        try:
            registry = current_app.extensions.get("registry")
        except RuntimeError:
            return None
        if registry is None:
            return None
        slug = getattr(site, "theme", None)
        spec = registry.theme(slug) if slug else None
        if spec is None:
            spec = registry.theme("default")
        if spec is None:
            return None
        return cast(str, spec.slug)

    def _theme_loader(self) -> jinja2.BaseLoader | None:
        # `g` and `current_app` raise RuntimeError outside a request
        # / app context; that's a normal "no theme dispatch" state.
        try:
            site = g.get("site")
        except RuntimeError:
            return None
        if site is None:
            return None
        try:
            registry = current_app.extensions.get("registry")
        except RuntimeError:
            return None
        if registry is None:
            return None
        # Resolve to a theme in this order: the site's explicit slug,
        # then the implicit "default" slug. The fallback covers both
        # `Site.theme=NULL` (the common case: "use the default") and
        # `Site.theme="<uninstalled-slug>"` (the operator uninstalled
        # a theme without first un-picking it on every site). Only
        # when "default" itself isn't registered do we give up and
        # fall through to the chain (i.e. theme_default was disabled
        # via entry-points and no replacement was installed).
        slug = getattr(site, "theme", None)
        spec = registry.theme(slug) if slug else None
        if spec is None:
            spec = registry.theme("default")
        if spec is None:
            return None
        return cast(jinja2.BaseLoader, spec.template_loader)

    def _resolve(
        self, environment: jinja2.Environment, template: str
    ) -> tuple[str, str | None, Callable[[], bool] | None]:
        theme_loader = self._theme_loader()
        if theme_loader is not None:
            try:
                return theme_loader.get_source(environment, template)
            except jinja2.TemplateNotFound:
                pass
        return self.fallback.get_source(environment, template)

    def get_source(
        self, environment: jinja2.Environment, template: str
    ) -> tuple[str, str | None, Any]:
        loaded_slug = self._active_theme_slug()
        source, filename, inner = self._resolve(environment, template)

        def uptodate() -> bool:
            if self._active_theme_slug() != loaded_slug:
                # Most templates are the same in every theme: compile again
                # only if this theme's differs. Reading it is much cheaper.
                try:
                    return self._resolve(environment, template)[0] == source
                except jinja2.TemplateNotFound:
                    return False
            return inner is None or inner()

        return source, filename, uptodate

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
