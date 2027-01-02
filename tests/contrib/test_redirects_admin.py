"""Tests for the redirects admin Blueprint and the hit-count bump.

Covers:

- CRUD round-trip (new, edit, delete) through the admin client.
- Validation: required fields, source_path starts with '/', valid
  status_code / match_type.
- UNIQUE constraint surfaced as a flash, not a 500.
- Site filter on the list page.
- Pagination basics (PAGE_SIZE bound).
- hit_count + last_hit_at bump when the resolver serves a hit.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import urlencode

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.admin import create_admin_app
from bragi.apps.delivery import create_delivery_app
from bragi.contrib.auth_local.passwords import hash_password
from bragi.contrib.redirects.admin import PAGE_SIZE
from bragi.core.models.local_credential import LocalCredential
from bragi.core.models.redirect import MatchType, Redirect, RedirectSource
from bragi.core.models.site import Site
from bragi.core.models.user import User
from tests.conftest import csrf_token, form_values

EMAIL = "ada@example.com"
PASSWORD = "correct-horse-battery-staple"


@pytest.fixture
def admin_app(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    patched_session_locals: sessionmaker[Session],
) -> Iterator[Flask]:
    user = User(email=EMAIL, display_name="Ada", is_active=True)
    db_session.add(user)
    db_session.flush()
    db_session.add(LocalCredential(user_id=user.id, password_hash=hash_password(PASSWORD)))

    db_session.add_all(
        [
            Site(
                slug="blog",
                hostname="blog.example.com",
                title="Blog",
                canonical_url="https://blog.example.com",
                owner_user_id=user.id,
            ),
            Site(
                slug="other",
                hostname="other.example.com",
                title="Other",
                canonical_url="https://other.example.com",
                owner_user_id=user.id,
            ),
        ]
    )
    db_session.commit()

    yield create_admin_app()


@pytest.fixture
def delivery_app(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    patched_session_locals: sessionmaker[Session],
) -> Iterator[Flask]:
    """Delivery app with the same site seed as admin_app, so hit-count
    tests can drive resolves without also touching the admin fixture."""
    from tests.conftest import make_test_user

    owner = make_test_user(db_session)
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

    yield create_delivery_app()


def _login(client: FlaskClient) -> None:
    token = csrf_token(client)
    client.post(
        "/auth/login",
        data={"email": EMAIL, "password": PASSWORD, "_csrf_token": token},
    )


def _blog_id(db_session_factory: sessionmaker[Session]) -> int:
    with db_session_factory() as db:
        return db.execute(select(Site).where(Site.slug == "blog")).scalar_one().id


def test_list_requires_auth(admin_app: Flask) -> None:
    resp = admin_app.test_client().get("/admin/sites/blog/redirects/", follow_redirects=False)
    assert resp.status_code == 302
    assert "/auth/login" in resp.headers["Location"]


def test_list_empty(admin_app: Flask) -> None:
    client = admin_app.test_client()
    _login(client)
    resp = client.get("/admin/sites/blog/redirects/")
    assert resp.status_code == 200
    assert b"No redirects" in resp.data


def test_new_redirect_round_trip(
    admin_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    client = admin_app.test_client()
    _login(client)
    token = csrf_token(client, path="/admin/sites/blog/redirects/new")
    resp = client.post(
        "/admin/sites/blog/redirects/new",
        data={
            "source_path": "/old/",
            "target": "/new/",
            "status_code": "301",
            "match_type": "exact",
            "active": "on",
            "note": "From a typo",
            "_csrf_token": token,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    with db_session_factory() as db:
        row = db.execute(select(Redirect).where(Redirect.source_path == "/old/")).scalar_one()
    assert row.target == "/new/"
    assert row.status_code == 301
    assert row.match_type == MatchType.EXACT
    assert row.source == RedirectSource.MANUAL
    assert row.active is True
    assert row.note == "From a typo"


def test_new_get_prefills_from_query_args(admin_app: Flask) -> None:
    """P4 404-triage deep-link: a page like the 404 log can send an
    editor here with `source_path`/`target` pre-filled. Untrusted args
    only populate the form's inputs; nothing persists until POST."""
    client = admin_app.test_client()
    _login(client)
    resp = client.get("/admin/sites/blog/redirects/new?source_path=/old-path/&target=/new-target/")
    assert resp.status_code == 200
    assert b'value="/old-path/"' in resp.data
    assert b'value="/new-target/"' in resp.data


def test_new_requires_source_to_start_with_slash(admin_app: Flask) -> None:
    client = admin_app.test_client()
    _login(client)
    token = csrf_token(client, path="/admin/sites/blog/redirects/new")
    resp = client.post(
        "/admin/sites/blog/redirects/new",
        data={
            "source_path": "no-slash",
            "target": "/somewhere/",
            "status_code": "301",
            "match_type": "exact",
            "_csrf_token": token,
        },
    )
    assert resp.status_code == 200
    assert b"must start with" in resp.data.lower()


def test_new_rejects_absolute_url_target(admin_app: Flask) -> None:
    """SEC-M1 regression (audit pass 4): an editor-rank user must
    not be able to insert `target=https://evil.example/phish`. The
    redirect resolver follows the chain, breaks on absolute targets,
    then serves the absolute URL as the 301 destination. Without
    the admin-form constraint, the redirects table is an
    open-redirect / phishing primitive against the site's readers.
    Importers and slug-change hooks always construct relative
    targets, so the constraint only affects the human-facing form.
    """
    client = admin_app.test_client()
    _login(client)
    for bad_target in (
        "https://evil.example/phish",
        "http://evil.example/phish",
        "//evil.example/phish",  # protocol-relative
        # Pass-5 regression: WHATWG URL parser normalises `\` to `/`
        # in special-scheme URLs before parsing, so `/\evil.example/x`
        # becomes `//evil.example/x` in the browser and lands
        # off-domain. The startswith('//') gate misses this; the
        # `safe_relative_path` helper rejects the backslash directly.
        "/\\evil.example/phish",
        "\\evil.example/phish",
        "/path\\with\\backslashes",
    ):
        token = csrf_token(client, path="/admin/sites/blog/redirects/new")
        resp = client.post(
            "/admin/sites/blog/redirects/new",
            data={
                "source_path": "/popular/",
                "target": bad_target,
                "status_code": "301",
                "match_type": "exact",
                "_csrf_token": token,
            },
        )
        assert resp.status_code == 200, f"{bad_target} should re-render with error"
        body = resp.data.lower()
        assert b"target must" in body or b"protocol-relative" in body


def test_new_rejects_invalid_status_code(admin_app: Flask) -> None:
    client = admin_app.test_client()
    _login(client)
    token = csrf_token(client, path="/admin/sites/blog/redirects/new")
    resp = client.post(
        "/admin/sites/blog/redirects/new",
        data={
            "source_path": "/x/",
            "target": "/y/",
            "status_code": "999",
            "match_type": "exact",
            "_csrf_token": token,
        },
    )
    assert resp.status_code == 200
    assert b"status code must be one of" in resp.data.lower()


def test_new_uniqueness_check(admin_app: Flask, db_session_factory: sessionmaker[Session]) -> None:
    site_id = _blog_id(db_session_factory)
    with db_session_factory() as db:
        db.add(
            Redirect(
                site_id=site_id,
                source_path="/seen/",
                target="/elsewhere/",
                status_code=301,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.commit()

    client = admin_app.test_client()
    _login(client)
    token = csrf_token(client, path="/admin/sites/blog/redirects/new")
    resp = client.post(
        "/admin/sites/blog/redirects/new",
        data={
            "source_path": "/seen/",
            "target": "/whatever/",
            "status_code": "302",
            "match_type": "exact",
            "_csrf_token": token,
        },
    )
    assert resp.status_code == 200
    assert b"already exists" in resp.data


def test_edit_redirect_round_trip(
    admin_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _blog_id(db_session_factory)
    with db_session_factory() as db:
        db.add(
            Redirect(
                site_id=site_id,
                source_path="/before/",
                target="/temp/",
                status_code=302,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.commit()
        rid = db.execute(select(Redirect).where(Redirect.source_path == "/before/")).scalar_one().id

    client = admin_app.test_client()
    _login(client)
    token = csrf_token(client, path=f"/admin/sites/blog/redirects/{rid}/edit")
    resp = client.post(
        f"/admin/sites/blog/redirects/{rid}/edit",
        data={
            "source_path": "/before/",
            "target": "/after/",
            "status_code": "301",
            "match_type": "exact",
            "active": "on",
            "_csrf_token": token,
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    with db_session_factory() as db:
        row = db.get(Redirect, rid)
        assert row is not None
        assert row.target == "/after/"
        assert row.status_code == 301


def test_delete_redirect(admin_app: Flask, db_session_factory: sessionmaker[Session]) -> None:
    site_id = _blog_id(db_session_factory)
    with db_session_factory() as db:
        db.add(
            Redirect(
                site_id=site_id,
                source_path="/zap/",
                target="/elsewhere/",
                status_code=301,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.commit()
        rid = db.execute(select(Redirect).where(Redirect.source_path == "/zap/")).scalar_one().id

    client = admin_app.test_client()
    _login(client)
    token = csrf_token(client, path="/admin/sites/blog/redirects/")
    resp = client.post(
        f"/admin/sites/blog/redirects/{rid}/delete",
        data={"_csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    with db_session_factory() as db:
        assert db.get(Redirect, rid) is None


def test_list_filters_by_site(admin_app: Flask, db_session_factory: sessionmaker[Session]) -> None:
    """Each site's URL scope is its own list; the old ?site= filter is gone
    because the site is now part of the URL path (P2 / #78)."""
    with db_session_factory() as db:
        blog = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        other = db.execute(select(Site).where(Site.slug == "other")).scalar_one()
        db.add(
            Redirect(
                site_id=blog.id,
                source_path="/blog-rule/",
                target="/x/",
                status_code=301,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.add(
            Redirect(
                site_id=other.id,
                source_path="/other-rule/",
                target="/y/",
                status_code=301,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.commit()

    client = admin_app.test_client()
    _login(client)
    resp = client.get("/admin/sites/blog/redirects/")
    body = resp.data.decode()
    assert "/blog-rule/" in body
    assert "/other-rule/" not in body

    resp2 = client.get("/admin/sites/other/redirects/")
    body2 = resp2.data.decode()
    assert "/other-rule/" in body2
    assert "/blog-rule/" not in body2


def test_pagination_caps_at_page_size(
    admin_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _blog_id(db_session_factory)
    with db_session_factory() as db:
        for i in range(PAGE_SIZE + 5):
            db.add(
                Redirect(
                    site_id=site_id,
                    source_path=f"/p/{i}/",
                    target="/x/",
                    status_code=301,
                    match_type=MatchType.EXACT,
                    source=RedirectSource.MANUAL,
                )
            )
        db.commit()

    client = admin_app.test_client()
    _login(client)
    resp = client.get("/admin/sites/blog/redirects/")
    body = resp.data.decode()
    # Page 1: PAGE_SIZE rows, "Next" link visible.
    # Count the per-row delete buttons as a proxy for row count.
    assert body.count("/delete") == PAGE_SIZE
    assert "Next" in body

    resp2 = client.get("/admin/sites/blog/redirects/?page=2")
    body2 = resp2.data.decode()
    # Page 2: remaining 5 rows, no "Next".
    assert body2.count("/delete") == 5
    assert "Next" not in body2


def test_hit_count_bumps_on_resolve(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        db.add(
            Redirect(
                site_id=site.id,
                source_path="/track/",
                target="/elsewhere/",
                status_code=301,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.commit()

    client = delivery_app.test_client()
    pre = datetime.now(UTC).replace(tzinfo=None)
    resp = client.get("/track/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/elsewhere/")

    with db_session_factory() as db:
        row = db.execute(select(Redirect).where(Redirect.source_path == "/track/")).scalar_one()
    assert row.hit_count == 1
    assert row.last_hit_at is not None
    assert row.last_hit_at >= pre


def test_hit_count_increments_on_repeated_resolves(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        db.add(
            Redirect(
                site_id=site.id,
                source_path="/many/",
                target="/elsewhere/",
                status_code=301,
                match_type=MatchType.EXACT,
                source=RedirectSource.MANUAL,
            )
        )
        db.commit()

    client = delivery_app.test_client()
    for _ in range(3):
        client.get("/many/", headers={"Host": "blog.example.com"})

    with db_session_factory() as db:
        row = db.execute(select(Redirect).where(Redirect.source_path == "/many/")).scalar_one()
    assert row.hit_count == 3


def test_redirects_nav_entry_registered(admin_app: Flask) -> None:
    registry = admin_app.extensions["registry"]
    labels = {item.label for item in registry.admin_nav}
    assert "Redirects" in labels


def test_redirects_plugin_registers_admin_blueprint(admin_app: Flask) -> None:
    assert "redirect_admin" in admin_app.blueprints


@pytest.mark.parametrize(
    ("match_type", "typed", "stored"),
    [
        ("exact", "/caf%C3%A9/", "/caf\u00e9/"),
        ("prefix", "/caf%c3%a9/", "/caf\u00e9/"),
        ("exact", "/50%/", "/50%/"),
        ("exact", "/bad%FF/", "/bad\ufffd/"),
        ("regex", "/a%20b/(.*)", "/a%20b/(.*)"),
    ],
)
def test_a_pasted_source_path_is_stored_decoded(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    match_type: str,
    typed: str,
    stored: str,
) -> None:
    """A browser copies an address encoded, and requests are matched decoded."""
    client = admin_app.test_client()
    _login(client)
    url = "/admin/sites/blog/redirects/new"
    data = {
        "_csrf_token": csrf_token(client, path=url),
        "source_path": typed,
        "target": "/new/",
        "status_code": "301",
        "match_type": match_type,
        "active": "on",
    }
    assert client.post(url, data=data).status_code == 302
    with db_session_factory() as db:
        assert db.scalars(select(Redirect.source_path)).all() == [stored]
    if match_type != "regex":
        resp = create_delivery_app().test_client().get(typed, base_url="https://blog.example.com")
        assert (resp.status_code, resp.location) == (301, "/new/")


@pytest.mark.parametrize("match_type", ["exact", "prefix", "regex"])
@pytest.mark.parametrize("source", ["/tag/caf%c3%a9/", "/a%25b/", "/50%/", "/caf\u00e9/"])
def test_saving_the_form_unchanged_keeps_the_source_path(
    admin_app: Flask, db_session_factory: sessionmaker[Session], source: str, match_type: str
) -> None:
    """Tags of an old import have a literal escape in their address."""
    client = admin_app.test_client()
    _login(client)
    selector = "form:has([name=source_path])"
    query = urlencode({"source_path": source, "match_type": match_type, "target": "/new/"})
    data = form_values(client, f"/admin/sites/blog/redirects/new?{query}", selector)
    assert client.post("/admin/sites/blog/redirects/new", data=data).status_code == 302
    with db_session_factory() as db:
        row = db.scalars(select(Redirect)).one()
        assert row.source_path == source
        url = f"/admin/sites/blog/redirects/{row.id}/edit"
    data = form_values(client, url, selector)
    invalid = client.post(url, data=data | {"target": ""})
    shown = BeautifulSoup(invalid.data, "html.parser").select_one("#source_path")
    assert shown is not None and shown["value"] == data["source_path"]
    assert client.post(url, data=data).status_code == 302
    with db_session_factory() as db:
        assert db.scalars(select(Redirect.source_path)).one() == source
