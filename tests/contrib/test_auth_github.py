"""Tests for the GitHub OAuth flow (#8).

Most tests patch the Authlib client at the `client.get` /
`authorize_access_token` seam. The round-trip tests run the real
Authlib and fake only GitHub's HTTP responses, so an Authlib upgrade
that changes the flow shows up. Two test surfaces:

- Unit tests for `fetch_user_info` (uses a mocked client).
- Integration tests for the `/auth/github/callback` view.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests
from flask import Flask
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.admin import create_admin_app
from bragi.contrib.auth_github import client as gh_client
from bragi.contrib.auth_github import views as gh_views
from bragi.core.audit import AuditAction
from bragi.core.models.audit_log import AuditLog
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.core.models.user_identity import UserIdentity
from tests.conftest import make_test_user

# Sample GitHub /user response (trimmed to the fields the plugin reads).
GH_PROFILE = {
    "id": 42,
    "login": "ada",
    "name": "Ada Lovelace",
    "email": "ada@example.com",
    "avatar_url": "https://avatars.example/ada.png",
}


def _mock_authlib_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: dict[str, Any] = GH_PROFILE,
    token: dict[str, Any] | None = None,
) -> MagicMock:
    """Replace the Authlib client with a mock that serves canned
    GitHub responses. Returns the mock so tests can assert calls."""
    fake_token = token or {"access_token": "test-token", "token_type": "bearer"}
    fake_client = MagicMock()
    fake_client.authorize_access_token.return_value = fake_token

    def _get(url: str, token: Any = None) -> MagicMock:
        resp = MagicMock()
        if url == "user":
            resp.json.return_value = profile
        else:
            raise AssertionError(f"unexpected GitHub call: {url}")
        return resp

    fake_client.get.side_effect = _get
    # `gh_views` is imported at the top on purpose: if this function were
    # the first to import it, it would keep the mock for the whole run.
    # Patch every name binding: the views module imports the
    # functions by-name from `client`, so the local reference in
    # views.py is a fresh symbol the test must replace separately.
    monkeypatch.setattr(gh_client, "build_github_client", lambda: fake_client)
    monkeypatch.setattr(gh_views, "build_github_client", lambda: fake_client)
    # `fetch_user_info` calls `build_github_client()` internally, so
    # replacing it lazily through gh_client is enough; no extra
    # patch needed.
    return fake_client


# ============================================================
# Unit: fetch_user_info
# ============================================================


def test_fetch_user_info_uses_profile_email(monkeypatch: pytest.MonkeyPatch) -> None:
    _mock_authlib_client(monkeypatch)
    from bragi.contrib.auth_github.client import fetch_user_info

    ext = fetch_user_info({"access_token": "x"})
    assert ext.provider == "github"
    assert ext.provider_user_id == "42"
    assert ext.provider_username == "ada"
    assert ext.email == "ada@example.com"
    assert ext.raw["login"] == "ada"


# ============================================================
# Integration: /auth/github/callback
# ============================================================


@pytest.fixture
def admin_app(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    patched_session_locals: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Flask]:
    # Pre-seed an owner under a DIFFERENT email than the OAuth mock
    # profile (`ada@example.com`). After the SEC-H1 fix the callback
    # no longer auto-links a new OAuth identity onto a local User
    # whose email happens to match; a separate `seeded-owner` row
    # keeps the site shape valid for non-OAuth-callback tests while
    # leaving the OAuth profile's email free to auto-create.
    owner = make_test_user(db_session, email="seeded-owner@example.com")
    db_session.add(
        Site(
            slug="blog",
            hostname="blog.example.com",
            title="Blog",
            canonical_url="https://blog.example.com",
            owner_user_id=owner.id,
        )
    )
    db_session.commit()

    # Pretend client credentials are configured so the views don't
    # short-circuit with 503.
    monkeypatch.setattr("bragi.settings.settings.github_client_id", "test-client-id")
    monkeypatch.setattr("bragi.settings.settings.github_client_secret", "test-client-secret")
    monkeypatch.setattr(
        "bragi.contrib.auth_github.views.settings.github_client_id",
        "test-client-id",
    )
    monkeypatch.setattr(
        "bragi.contrib.auth_github.views.settings.github_client_secret",
        "test-client-secret",
    )

    yield create_admin_app()


@pytest.fixture
def linked_user(admin_app: Flask, db_session: Session) -> User:
    """A bragi user whose linked GitHub account is `GH_PROFILE`."""
    user = make_test_user(db_session, email="linked@example.com")
    db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=user.id,
            provider="github",
            provider_user_id="42",
            provider_username="old-login",
            raw={},
        )
    )
    db_session.commit()
    return user


def _assert_refused(client: Any, resp: Any) -> None:
    assert resp.status_code == 302
    assert urlsplit(resp.headers["Location"]).path == "/auth/login"
    with client.session_transaction() as sess:
        assert "user_id" not in sess
    assert b"GitHub" in client.get("/auth/login").data.split(b"<form")[0]  # says why


def test_callback_refuses_an_unknown_github_account(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Anyone can have a GitHub account; that alone must not create a login."""
    _mock_authlib_client(monkeypatch)
    with db_session_factory() as db:
        before = db.scalar(select(func.count(User.id)))
    client = admin_app.test_client()
    _assert_refused(client, client.get("/auth/github/callback?code=abc"))
    with db_session_factory() as db:
        assert db.scalar(select(func.count(User.id))) == before
        assert db.scalar(select(func.count(UserIdentity.id))) == 0
        failure = db.scalars(
            select(AuditLog).where(AuditLog.action == AuditAction.AUTH_LOGIN_FAILURE)
        ).one()
    assert failure.extra["reason"] == "github-not-linked"
    assert failure.extra["provider_username"] == "ada"


def test_callback_refuses_a_deactivated_user(
    admin_app: Flask,
    db_session: Session,
    linked_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    linked_user.is_active = False
    db_session.commit()
    _mock_authlib_client(monkeypatch)
    client = admin_app.test_client()
    _assert_refused(client, client.get("/auth/github/callback?code=abc"))


@pytest.fixture
def github_http(monkeypatch: pytest.MonkeyPatch) -> list[requests.PreparedRequest]:
    """Run the real Authlib against canned GitHub responses; returns the requests sent."""
    replies = {
        "https://github.com/login/oauth/access_token": {
            "access_token": "test-token",
            "token_type": "bearer",
        },
        "https://api.github.com/user": GH_PROFILE,
    }
    sent: list[requests.PreparedRequest] = []

    def send(
        self: requests.Session, request: requests.PreparedRequest, **kwargs: Any
    ) -> requests.Response:
        sent.append(request)
        response = requests.Response()
        response.status_code = 200
        response.request = request
        response.url = request.url or ""
        response.headers["Content-Type"] = "application/json"
        response._content = json.dumps(replies[response.url]).encode()
        return response

    monkeypatch.setattr(requests.Session, "send", send)
    return sent


def test_login_round_trip_through_authlib(
    admin_app: Flask,
    linked_user: User,
    github_http: list[requests.PreparedRequest],
) -> None:
    client = admin_app.test_client()
    location = urlsplit(client.get("/auth/github/login").headers["Location"])
    query = parse_qs(location.query)
    assert (location.netloc, location.path) == ("github.com", "/login/oauth/authorize")
    assert query["client_id"] == ["test-client-id"]
    assert query["scope"] == ["read:user"]

    resp = client.get(f"/auth/github/callback?code=abc&state={query['state'][0]}")
    assert resp.status_code == 302
    token_request, user_request = github_http
    form = parse_qs(str(token_request.body))
    assert form["code"] == ["abc"]
    assert form["redirect_uri"] == query["redirect_uri"]
    assert user_request.headers["Authorization"] == "Bearer test-token"
    with client.session_transaction() as sess:
        assert sess["user_id"] == linked_user.id
    assert client.get("/admin/account/profile").status_code == 200


def test_link_round_trip_then_sign_in(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    github_http: list[requests.PreparedRequest],
) -> None:
    """Link GitHub from Connections, then use it from a fresh browser."""
    user = make_test_user(db_session, email="linker@example.com")
    db_session.commit()
    uid = user.id

    def through_github(client: Any, start: str) -> Any:
        query = parse_qs(urlsplit(client.get(start).headers["Location"]).query)
        return client.get(f"/auth/github/callback?code=abc&state={query['state'][0]}")

    signed_in = admin_app.test_client()
    _login_as(signed_in, uid)
    resp = through_github(signed_in, "/auth/github/login?mode=link")
    assert urlsplit(resp.headers["Location"]).path == "/admin/account/connections/"

    fresh = admin_app.test_client()
    resp = through_github(fresh, "/auth/github/login?next=/admin/account/profile")
    assert resp.headers["Location"] == "/admin/account/profile"
    with fresh.session_transaction() as sess:
        assert sess["user_id"] == uid


def test_callback_with_a_foreign_state_does_not_log_in(
    admin_app: Flask,
    linked_user: User,
    github_http: list[requests.PreparedRequest],
) -> None:
    """Otherwise an attacker could sign a visitor in to the attacker's account."""
    client = admin_app.test_client()
    assert client.get("/auth/github/login").status_code == 302
    _assert_refused(client, client.get("/auth/github/callback?code=abc&state=foreign"))
    assert github_http == []


def test_cancelling_on_github_returns_to_the_login_page(
    admin_app: Flask, github_http: list[requests.PreparedRequest]
) -> None:
    client = admin_app.test_client()
    client.get("/auth/github/login")
    _assert_refused(client, client.get("/auth/github/callback?error=access_denied&state=x"))


def test_cancelling_a_link_returns_to_connections(
    admin_app: Flask, linked_user: User, github_http: list[requests.PreparedRequest]
) -> None:
    client = admin_app.test_client()
    _login_as(client, linked_user.id)
    client.get("/auth/github/login?mode=link")
    resp = client.get("/auth/github/callback?error=access_denied&state=x")
    assert urlsplit(resp.headers["Location"]).path == "/admin/account/connections/"
    with client.session_transaction() as sess:
        assert "oauth_link" not in sess


def test_github_being_unreachable_is_not_a_server_error(
    admin_app: Flask, linked_user: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _mock_authlib_client(monkeypatch)
    fake.authorize_access_token.side_effect = requests.ConnectionError("down")
    client = admin_app.test_client()
    _assert_refused(client, client.get("/auth/github/callback?code=abc"))


def test_sign_in_refreshes_the_linked_profile(
    admin_app: Flask,
    linked_user: User,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_authlib_client(monkeypatch)
    admin_app.test_client().get("/auth/github/callback?code=abc")
    with db_session_factory() as db:
        identity = db.scalars(select(UserIdentity)).one()
    assert identity.provider_username == "ada"
    assert identity.raw["login"] == "ada"


def test_callback_rejects_an_email_match_without_a_link(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-H1: a GitHub account with the operator's email must not
    become the operator."""
    make_test_user(db_session, email="ada@example.com")
    db_session.commit()
    _mock_authlib_client(monkeypatch)
    client = admin_app.test_client()
    _assert_refused(client, client.get("/auth/github/callback?code=abc"))
    with db_session_factory() as db:
        assert db.scalars(select(UserIdentity)).all() == []


def test_callback_sets_session_user_id(
    admin_app: Flask,
    linked_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _mock_authlib_client(monkeypatch)
    client = admin_app.test_client()
    client.get("/auth/github/callback?code=abc")
    with client.session_transaction() as sess:
        assert sess.get("user_id") == linked_user.id
        # The bragi address, not GitHub's: the admin menu hides without one.
        assert sess.get("user_email") == "linked@example.com"


def test_callback_rotates_session_id(
    admin_app: Flask,
    linked_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The OAuth callback rotates the sid at the privilege
    transition: an attacker who planted a pre-auth sid sees it
    invalidated. Mirrors the auth_local fix."""
    _mock_authlib_client(monkeypatch)
    client = admin_app.test_client()
    # Bootstrap an anonymous sid by hitting any page (which
    # populates the CSRF token / session cookie).
    client.get("/auth/login")
    pre_sid = client.get_cookie("bragi_sid")
    pre_sid_value = pre_sid.value if pre_sid else None

    client.get("/auth/github/callback?code=abc")
    post_sid = client.get_cookie("bragi_sid")
    assert post_sid is not None
    assert post_sid.value != pre_sid_value


def test_callback_fires_on_user_login_hook(
    admin_app: Flask,
    linked_user: User,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from bragi.api import hookimpl

    captured: list[dict[str, Any]] = []

    class _Recorder:
        @hookimpl
        def on_user_login(self, user: Any, method: str, request: Any) -> None:
            captured.append({"method": method, "email": user.email})

    pm = admin_app.extensions["plugin_manager"]
    rec = _Recorder()
    pm.register(rec)
    try:
        _mock_authlib_client(monkeypatch)
        client = admin_app.test_client()
        client.get("/auth/github/callback?code=abc")
    finally:
        pm.unregister(rec)

    assert len(captured) == 1
    assert captured[0]["method"] == "github"
    assert captured[0]["email"] == "linked@example.com"


def test_login_returns_503_when_credentials_unset(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    patched_session_locals: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No client id -> the OAuth flow can't even start."""
    monkeypatch.setattr("bragi.contrib.auth_github.views.settings.github_client_id", None)
    monkeypatch.setattr("bragi.contrib.auth_github.views.settings.github_client_secret", None)

    app = create_admin_app()
    client = app.test_client()
    resp = client.get("/auth/github/login")
    assert resp.status_code == 503


def test_github_oauth_provider_registered(admin_app: Flask) -> None:
    registry = admin_app.extensions["registry"]
    providers = {p.name for p in registry.oauth_providers}
    assert "github" in providers


def test_auth_github_blueprint_registered(admin_app: Flask) -> None:
    assert "auth_github" in admin_app.blueprints


# ============================================================
# First-class: provider spec, login button, link / unlink
# ============================================================

from bragi.contrib.auth_local.passwords import hash_password  # noqa: E402
from bragi.core.models.local_credential import LocalCredential  # noqa: E402
from tests.conftest import csrf_token  # noqa: E402


def _login_as(client: Any, user_id: int, *, link: bool = False) -> None:
    with client.session_transaction() as sess:
        sess["user_id"] = user_id
        if link:
            sess["oauth_link"] = True


def test_oauth_provider_spec_carries_login_endpoint_and_configured(admin_app: Flask) -> None:
    registry = admin_app.extensions["registry"]
    gh = next(p for p in registry.oauth_providers if p.name == "github")
    assert gh.login_endpoint == "auth_github.login"
    assert gh.is_configured() is True  # fixture sets client id/secret


def test_login_page_shows_github_button_when_configured(admin_app: Flask) -> None:
    resp = admin_app.test_client().get("/auth/login")
    assert resp.status_code == 200
    assert b"Sign in with GitHub" in resp.data
    assert b"/auth/github/login" in resp.data


def test_callback_link_attaches_identity_to_current_user(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = make_test_user(db_session, email="linker@example.com")
    db_session.commit()
    uid = user.id
    _mock_authlib_client(monkeypatch)  # GitHub id 42 / login "ada"
    client = admin_app.test_client()
    _login_as(client, uid, link=True)

    resp = client.get("/auth/github/callback?code=abc", follow_redirects=False)
    assert resp.status_code == 302
    assert "/admin/account/connections" in resp.headers["Location"]

    with db_session_factory() as db:
        idents = db.execute(select(UserIdentity)).scalars().all()
        ada = db.execute(select(User).where(User.email == "ada@example.com")).scalar_one_or_none()
    # Linked to the current user; no new "ada" user auto-created.
    assert ada is None
    assert len(idents) == 1
    assert idents[0].user_id == uid
    assert idents[0].provider_user_id == "42"


def test_callback_link_refuses_identity_owned_by_another_user(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = make_test_user(db_session, email="owner-a@example.com")
    db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=owner.id,
            provider="github",
            provider_user_id="42",
            provider_username="ada",
            raw={},
        )
    )
    other = make_test_user(db_session, email="other-b@example.com")
    db_session.commit()
    owner_id, other_id = owner.id, other.id

    _mock_authlib_client(monkeypatch)  # GitHub id 42 == owner's identity
    client = admin_app.test_client()
    _login_as(client, other_id, link=True)  # logged in as OTHER, tries to grab it

    resp = client.get("/auth/github/callback?code=abc", follow_redirects=False)
    assert resp.status_code == 302
    assert "/admin/account/connections" in resp.headers["Location"]

    with db_session_factory() as db:
        idents = db.execute(select(UserIdentity)).scalars().all()
    assert len(idents) == 1
    assert idents[0].user_id == owner_id  # not stolen


def test_connections_page_lists_github(admin_app: Flask, db_session: Session) -> None:
    user = make_test_user(db_session, email="conn@example.com")
    db_session.commit()
    client = admin_app.test_client()
    _login_as(client, user.id)
    resp = client.get("/admin/account/connections/")
    assert resp.status_code == 200
    assert b"GitHub" in resp.data
    assert b"Link" in resp.data  # not linked -> Link affordance


def test_unlink_removes_identity_when_password_present(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
) -> None:
    user = make_test_user(db_session, email="hasboth@example.com")
    db_session.flush()
    db_session.add(
        LocalCredential(user_id=user.id, password_hash=hash_password("pw-strong-enough"))
    )
    db_session.add(
        UserIdentity(
            user_id=user.id,
            provider="github",
            provider_user_id="42",
            provider_username="ada",
            raw={},
        )
    )
    db_session.commit()
    uid = user.id

    client = admin_app.test_client()
    _login_as(client, uid)
    token = csrf_token(client, path="/admin/account/connections/")
    resp = client.post("/admin/account/connections/github/unlink", data={"_csrf_token": token})
    assert resp.status_code == 302
    with db_session_factory() as db:
        idents = db.execute(select(UserIdentity).where(UserIdentity.user_id == uid)).scalars().all()
    assert idents == []


def test_unlink_refuses_last_sign_in_method(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
) -> None:
    # No password, only a GitHub identity: unlinking would lock the user out.
    user = make_test_user(db_session, email="onlygithub@example.com")
    db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=user.id,
            provider="github",
            provider_user_id="42",
            provider_username="ada",
            raw={},
        )
    )
    db_session.commit()
    uid = user.id

    client = admin_app.test_client()
    _login_as(client, uid)
    token = csrf_token(client, path="/admin/account/connections/")
    resp = client.post("/admin/account/connections/github/unlink", data={"_csrf_token": token})
    assert resp.status_code == 302  # bounced back with an error flash
    with db_session_factory() as db:
        idents = db.execute(select(UserIdentity).where(UserIdentity.user_id == uid)).scalars().all()
    assert len(idents) == 1  # NOT removed


def test_link_refuses_second_github_account(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user = make_test_user(db_session, email="hasgithub@example.com")
    db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=user.id,
            provider="github",
            provider_user_id="42",
            provider_username="ada",
            raw={},
        )
    )
    db_session.commit()
    uid = user.id

    # The OAuth flow now returns a DIFFERENT GitHub account (id 99).
    other = {"id": 99, "login": "grace", "name": "Grace", "email": "grace@example.com"}
    _mock_authlib_client(monkeypatch, profile=other)
    client = admin_app.test_client()
    _login_as(client, uid, link=True)

    resp = client.get("/auth/github/callback?code=abc", follow_redirects=False)
    assert resp.status_code == 302
    assert "/admin/account/connections" in resp.headers["Location"]
    with db_session_factory() as db:
        idents = db.execute(select(UserIdentity).where(UserIdentity.user_id == uid)).scalars().all()
    assert len(idents) == 1  # second account refused
    assert idents[0].provider_user_id == "42"  # original kept


def test_unlink_allowed_with_second_identity_and_no_password(
    admin_app: Flask,
    db_session: Session,
    db_session_factory: sessionmaker[Session],
) -> None:
    # No password, but two linked identities: unlinking one keeps the other,
    # so the last-credential guard must allow it.
    user = make_test_user(db_session, email="twoids@example.com")
    db_session.flush()
    db_session.add(
        UserIdentity(
            user_id=user.id,
            provider="github",
            provider_user_id="42",
            provider_username="ada",
            raw={},
        )
    )
    db_session.add(
        UserIdentity(
            user_id=user.id,
            provider="authentik",
            provider_user_id="sub-1",
            provider_username="ada2",
            raw={},
        )
    )
    db_session.commit()
    uid = user.id

    client = admin_app.test_client()
    _login_as(client, uid)
    token = csrf_token(client, path="/admin/account/connections/")
    resp = client.post("/admin/account/connections/github/unlink", data={"_csrf_token": token})
    assert resp.status_code == 302
    with db_session_factory() as db:
        remaining = (
            db.execute(select(UserIdentity).where(UserIdentity.user_id == uid)).scalars().all()
        )
    assert {i.provider for i in remaining} == {"authentik"}  # github removed, other kept
