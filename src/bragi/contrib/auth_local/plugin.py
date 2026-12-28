"""auth_local plugin hook implementations."""

from __future__ import annotations

import logging
from urllib.parse import unquote, urlsplit

import click
from flask import Blueprint, Flask, current_app, redirect, request, session, url_for
from flask.typing import ResponseReturnValue

from bragi.api import AuthMethodSpec, hookimpl
from bragi.contrib.auth_local.cli import user_group
from bragi.contrib.auth_local.views import bp as auth_local_bp
from bragi.contrib.auth_local.views import login as login_view
from bragi.core.htmx import is_htmx, wants_partial
from bragi.core.security import current_user
from bragi.settings import settings

LOG = logging.getLogger(__name__)


def _auth_redirect(target: str) -> ResponseReturnValue:
    """Send the browser to `target`, htmx-aware.

    A plain 302 is transparent to htmx: the browser follows it and htmx
    swaps the followed page into the request's target. For an admin that
    boosts its rail (swapping only `.admin-content`) or fires in-page
    partial requests, that means a swap of the chrome-less login page,
    which `hx-select=".admin-content"` can't find, blanking the column.
    `HX-Redirect` instead tells htmx to do a full client-side navigation
    to the login page. Non-htmx requests get the ordinary 302.
    """
    if is_htmx():
        return "", 204, {"HX-Redirect": target}
    return redirect(target)


def _return_path() -> str:
    """Where to go after signing in: a page the browser can open.

    A page visit returns to its own address. A form or an in-page htmx
    request can't: most form routes only accept a POST, and an in-page
    request answers with a fragment. Those return to the page they were
    sent from, or to the dashboard when that page is unknown, or was
    itself the answer to a POST.
    """
    if request.method == "GET" and not wants_partial():
        # Not `full_path`: that raises on a query that isn't UTF-8.
        query = request.query_string.decode(errors="replace")
        return f"{request.path}?{query}" if query else request.path
    try:
        page = urlsplit(request.referrer or "")
    except ValueError:
        return "/"
    can_open = current_app.url_map.bind("").test(unquote(page.path), method="GET")
    if page.netloc != request.host or not can_open:
        return "/"
    return page._replace(scheme="", netloc="").geturl() or "/"


# Endpoints that anonymous users may hit without being redirected
# to /login. Includes Flask's `static` and the login/logout views
# themselves (the redirect target would otherwise loop).
PUBLIC_ENDPOINTS: frozenset[str] = frozenset(
    {
        "auth_local.login",
        "auth_local.logout",
        "auth_github.login",
        "auth_github.callback",
        "static",
        # Admin chrome stylesheet and other admin-shell statics.
        # The Blueprint is named `admin_static`; its static endpoint
        # is `admin_static.static`. CSS must be reachable without a
        # session so the login page itself can reference the
        # stylesheet (future: once Task 8 moves the inline block).
        "admin_static.static",
        # The container healthcheck hits this without a session;
        # without the exemption the probe would 302 to /auth/login
        # and an unhealthy worker can't be distinguished from an
        # authenticated 200 on /auth/login.
        "_healthz",
    }
)

# Endpoints reachable while `session["must_change_password"]` is
# set. Anything else funnels back to the change-password form so a
# user with a generated bootstrap password can't snoop around
# before rotating.
MUST_CHANGE_ALLOWED_ENDPOINTS: frozenset[str] = frozenset(
    {
        "auth_local.change_password",
        "auth_local.logout",
        "static",
    }
)


def _require_authentication() -> ResponseReturnValue | None:
    """before_request guard on the admin app.

    Redirects anonymous users to /auth/login, with the page to
    return to as ?next= (see `_return_path`). Logged-in users pass
    through; the route or its 404 handler then runs. Users with a
    must-change flag are funnelled to /auth/change-password and only
    let off that page once they've rotated.
    """
    if request.endpoint in PUBLIC_ENDPOINTS:
        return None
    # `current_user()` consults `g._cached_user` first, which the
    # `bragi.contrib.api_tokens` bearer middleware populates on a
    # successful token verify. So a bearer-authenticated request
    # is accepted here without a session cookie. Sessioned users
    # still resolve through the same call (current_user reads
    # `session["user_id"]` when no g cache exists).
    if current_user() is None:
        return _auth_redirect(url_for("auth_local.login", next=_return_path()))
    if session.get("must_change_password"):
        if request.endpoint in MUST_CHANGE_ALLOWED_ENDPOINTS:
            return None
        return _auth_redirect(url_for("auth_local.change_password"))
    return None


@hookimpl
def on_app_init(app: Flask, registry: object) -> None:
    """Install the admin auth guard.

    Delivery doesn't need (or want) this guard; only the admin app
    requires login. The check is on `app.name` so the same plugin
    code can ship on both apps without protecting delivery.
    """
    del registry  # not used here; reserved for future plugin needs
    if app.name == "bragi-admin":
        app.before_request(_require_authentication)
        # The login throttle keys on remote_addr, which is only the real
        # per-client address when a trusted proxy is declared. With
        # hops=0 behind a proxy it would be one shared bucket (global
        # lockout), so the gate stays inactive there; warn in production
        # so the operator knows their throttle isn't running.
        if (
            settings.login_throttle_enabled
            and settings.trusted_proxy_hops == 0
            and settings.env == "production"
        ):
            LOG.warning(
                "Local-login throttle is enabled but trusted_proxy_hops=0, so "
                "request.remote_addr cannot be trusted as the client address; "
                "the throttle is INACTIVE. Set BRAGI_TRUSTED_PROXY_HOPS to the "
                "real proxy hop count to activate it."
            )


@hookimpl
def register_admin_blueprint() -> Blueprint:
    """Mount /auth/login and /auth/logout on the admin app."""
    return auth_local_bp


@hookimpl
def register_auth_method() -> AuthMethodSpec:
    """Advertise the local-password method (bootstrap=True)."""
    return AuthMethodSpec(
        name="local",
        label="Email + password",
        login_view=login_view,
        bootstrap=True,
    )


@hookimpl
def register_cli_command(group: click.Group) -> None:
    """Add `user` subcommands to the top-level `bragi` CLI group."""
    group.add_command(user_group)
