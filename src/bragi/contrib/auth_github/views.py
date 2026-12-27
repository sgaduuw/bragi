"""GitHub OAuth views for bragi.

Three routes, mounted under `/auth/github/`:

- `login`: starts signing in. The post-callback redirect target
  (`next`) is kept in the session under `oauth_post_login_next`.
- `link`: starts linking a GitHub account to the current user, from
  the Connections page. A POST, and not one of the public endpoints,
  so the CSRF, login and change-password guards all apply.
- `callback`: consumes the code, fetches the GitHub profile, and
  finishes whichever of the two the OAuth state was made for. It never
  creates a user: anyone can have a GitHub account.
"""

from __future__ import annotations

import logging
import secrets

from authlib.common.errors import AuthlibBaseError
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    request,
    session,
    url_for,
)
from flask.typing import ResponseReturnValue
from requests import RequestException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from bragi.api import ExternalUser
from bragi.contrib.auth_github.client import build_github_client, fetch_user_info
from bragi.core.audit import AuditAction, audit
from bragi.core.db import SessionLocal
from bragi.core.middleware.sessions import rotate_sid
from bragi.core.models.user import User
from bragi.core.models.user_identity import UserIdentity
from bragi.core.safe_urls import safe_relative_path
from bragi.core.security import current_user
from bragi.settings import settings

LOG = logging.getLogger(__name__)

bp = Blueprint("auth_github", __name__, url_prefix="/auth/github")


def _send_to_github(purpose: str) -> ResponseReturnValue:
    """Redirect to GitHub with a state that starts with `purpose`.

    Authlib keeps the state in the session and refuses any other, so the
    callback can trust what it says. A flag in the session could not tell
    two tabs apart, or notice that another user signed in meanwhile.
    """
    if not settings.github_client_id or not settings.github_client_secret:
        abort(503)
    # Authlib's authorize_redirect returns a Flask Response; cast
    # for the typed view return.
    return build_github_client().authorize_redirect(  # type: ignore[no-any-return]
        url_for("auth_github.callback", _external=True),
        state=purpose + secrets.token_urlsafe(32),
    )


@bp.route("/login", methods=["GET"])
def login() -> ResponseReturnValue:
    # Restrict `next` to same-host relative paths to prevent open redirects.
    session["oauth_post_login_next"] = safe_relative_path(request.args.get("next")) or "/"
    return _send_to_github("login-")


@bp.route("/link", methods=["POST"])
def link() -> ResponseReturnValue:
    user = current_user()
    if user is None:
        abort(403)
    return _send_to_github(f"link-{user.id}-")


@bp.route("/callback", methods=["GET"])
def callback() -> ResponseReturnValue:
    if not settings.github_client_id or not settings.github_client_secret:
        abort(503)
    # Only trusted once Authlib has accepted it; see `_send_to_github`.
    state = request.args.get("state", "")
    linking = state.startswith("link-")
    try:
        token = build_github_client().authorize_access_token()
        external = fetch_user_info(token)
    except (AuthlibBaseError, RequestException, ValueError) as exc:
        # The visitor cancelled, the state is stale or not theirs, or GitHub
        # refused or did not answer. %r, because the text can come from the URL.
        LOG.warning("GitHub sign-in did not complete: %r", str(exc))
        flash("GitHub sign-in did not complete. Please try again.", "error")
        if linking and current_user() is not None:
            return redirect(url_for("account_connections.list_connections"))
        return redirect(url_for("auth_local.login"))

    if linking:
        me = current_user()
        if me is None:
            flash("Your session expired; sign in again to link GitHub.", "error")
            return redirect(url_for("auth_local.login"))
        if not state.startswith(f"link-{me.id}-"):
            flash("You signed in as someone else meanwhile. GitHub was not linked.", "error")
            return redirect(url_for("account_connections.list_connections"))
        with SessionLocal() as db:
            return _link_identity(db, external, me.id)

    with SessionLocal() as db:
        # Only the linked GitHub id counts. Never match on email: whoever
        # registers a GitHub account with the operator's address would
        # become the operator (SEC-H1).
        row = db.execute(
            select(UserIdentity, User)
            .join(User, User.id == UserIdentity.user_id)
            .where(
                UserIdentity.provider == external.provider,
                UserIdentity.provider_user_id == external.provider_user_id,
                User.is_active.is_(True),
            )
        ).one_or_none()
        if row is None:
            audit(
                AuditAction.AUTH_LOGIN_FAILURE,
                extra={
                    "method": "github",
                    "reason": "github-not-linked",
                    "provider_username": external.provider_username,
                },
            )
            flash(
                "That GitHub account is not linked to an active user. Sign in with "
                "your password, then link GitHub from Connections in your account menu.",
                "error",
            )
            return redirect(url_for("auth_local.login"))
        identity, user = row

        # Refresh display fields each callback so a renamed
        # GitHub login or new avatar URL stays current.
        identity.provider_username = external.provider_username
        identity.raw = external.raw

        db.commit()
        user_id = user.id
        email = user.email
        display_name = user.display_name

    # Rotate the sid at the privilege transition (defends against
    # session-fixation: a planted pre-auth sid is invalidated).
    rotate_sid()
    # The session may hold a forced password change of whoever was signed in before.
    session.pop("must_change_password", None)
    session.pop("post_change_next", None)
    session["user_id"] = user_id
    session["user_email"] = email
    session["user_display_name"] = display_name

    audit(
        AuditAction.AUTH_LOGIN_SUCCESS,
        target_type="user",
        target_id=user_id,
        extra={"method": "github", "provider_username": external.provider_username},
    )

    pm = current_app.extensions["plugin_manager"]
    pm.hook.on_user_login(user=user, method="github", request=request)

    next_url = safe_relative_path(session.pop("oauth_post_login_next", None)) or "/"
    flash(f"Welcome, {display_name}.", "success")
    return redirect(next_url)


def _link_identity(db: Session, external: ExternalUser, user_id: int) -> ResponseReturnValue:
    """Attach `external`'s identity to the logged-in user (link flow).

    Refuses to steal an identity already linked to a different bragi
    user (the `(provider, provider_user_id)` unique key), which is what
    keeps linking from becoming an account-takeover of whoever owns that
    GitHub account.
    """
    connections_url = url_for("account_connections.list_connections")
    existing = db.execute(
        select(UserIdentity).where(
            UserIdentity.provider == external.provider,
            UserIdentity.provider_user_id == external.provider_user_id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        if existing.user_id == user_id:
            flash("Your GitHub account is already linked.", "success")
        else:
            audit(
                AuditAction.IDENTITY_LINK_FAILURE,
                target_type="user",
                target_id=user_id,
                extra={"provider": "github", "reason": "owned-by-other-user"},
            )
            flash(
                "That GitHub account is already linked to a different bragi user.",
                "error",
            )
        return redirect(connections_url)

    # One identity per provider per user: refuse a second GitHub account so
    # the Connections lookup stays single-valued (a second row would 500 the
    # unlink's scalar_one_or_none and wedge the page).
    already = db.execute(
        select(UserIdentity).where(
            UserIdentity.user_id == user_id,
            UserIdentity.provider == external.provider,
        )
    ).scalar_one_or_none()
    if already is not None:
        flash(
            "You already have a GitHub account linked. Unlink it first to link a different one.",
            "error",
        )
        return redirect(connections_url)

    db.add(
        UserIdentity(
            user_id=user_id,
            provider=external.provider,
            provider_user_id=external.provider_user_id,
            provider_username=external.provider_username,
            raw=external.raw,
        )
    )
    try:
        db.commit()
    except IntegrityError:
        # Concurrent double-submit of the same identity: the
        # (provider, provider_user_id) unique key rejects the second write.
        # Treat as already-linked rather than 500.
        db.rollback()
        flash("Your GitHub account is already linked.", "success")
        return redirect(connections_url)
    audit(
        AuditAction.IDENTITY_LINKED,
        target_type="user",
        target_id=user_id,
        extra={"provider": "github", "provider_username": external.provider_username},
    )
    flash("Linked your GitHub account.", "success")
    return redirect(connections_url)
