"""The admin must not link a member to a page their role cannot open."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.admin import create_admin_app
from bragi.core import admin_notices
from bragi.core.models.attachment import Attachment
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.core.models.user_site_role import UserSiteRole

EDITOR_LINKS = {"Tags", "404s", "Import"}


@pytest.fixture
def admin_app(
    patched_session_locals: sessionmaker[Session], db_session: Session
) -> Iterator[Flask]:
    """One site with no home page, so the welcome notice is showing, and
    one user per role. The owner is separate: owners are implicit admins."""
    users = {
        name: User(
            email=f"{name}@example.com",
            display_name=name,
            is_active=True,
            is_superuser=name == "superuser",
        )
        for name in ("owner", "author", "editor", "admin", "superuser")
    }
    db_session.add_all(users.values())
    db_session.flush()
    site = Site(
        slug="blog",
        hostname="blog.example.com",
        title="Blog",
        canonical_url="https://blog.example.com",
        owner_user_id=users["owner"].id,
    )
    db_session.add(site)
    db_session.flush()
    for role in ("author", "editor", "admin"):
        db_session.add(UserSiteRole(user_id=users[role].id, site_id=site.id, role=role))
    db_session.commit()
    admin_notices._cache_clear()
    yield create_admin_app()
    admin_notices._cache_clear()


def _client(app: Flask, db: Session, name: str) -> FlaskClient:
    user_id = db.execute(select(User.id).where(User.display_name == name)).scalar_one()
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = user_id
        s["user_email"] = f"{name}@example.com"
        s["user_display_name"] = name
    return client


@pytest.mark.parametrize("role", ["author", "editor", "admin", "owner", "superuser"])
def test_every_dashboard_link_opens(admin_app: Flask, db_session: Session, role: str) -> None:
    client = _client(admin_app, db_session, role)
    page = client.get("/admin/sites/blog/")
    assert page.status_code == 200
    # The notice is on the page for every role, linked or not.
    assert b"Visitors are seeing the default welcome page" in page.data

    soup = BeautifulSoup(page.data, "html.parser")
    hrefs = {str(a["href"]) for a in soup.select('a[href^="/admin/"]')}
    assert len(hrefs) >= 8
    refused = {h for h in hrefs if client.get(h, follow_redirects=True).status_code == 403}
    assert refused == set()


@pytest.mark.parametrize(
    ("role", "editor_links", "settings"),
    [
        ("author", False, False),
        ("editor", True, False),
        ("admin", True, False),
        ("owner", True, False),
        ("superuser", True, True),
    ],
)
def test_rail_still_offers_what_the_role_can_open(
    admin_app: Flask, db_session: Session, role: str, editor_links: bool, settings: bool
) -> None:
    client = _client(admin_app, db_session, role)
    soup = BeautifulSoup(client.get("/admin/sites/blog/posts/").data, "html.parser")
    labels = {a.get_text(strip=True) for a in soup.select("a.rail-link")}
    assert "Posts" in labels
    assert labels & EDITOR_LINKS == (EDITOR_LINKS if editor_links else set())
    assert ("Site settings" in labels) is settings


@pytest.mark.parametrize(("role", "linked"), [("editor", False), ("superuser", True)])
def test_in_page_site_settings_links_follow_access(
    admin_app: Flask, db_session: Session, role: str, linked: bool
) -> None:
    """The home-page hint and the attachment usage list both point at Site
    settings, which only superusers can open."""
    site = db_session.execute(select(Site)).scalar_one()
    home = Page(
        site_id=site.id,
        slug="home",
        title="Home",
        body_markdown="",
        body_html="",
        body_excerpt="",
        author_id=site.owner_user_id,
        status=PageStatus.PUBLISHED,
        kind=PageKind.STATIC,
    )
    image = Attachment(
        site_id=site.id,
        uploaded_by=site.owner_user_id,
        filename="cover.png",
        content_type="image/png",
        size_bytes=1,
        storage_key="cover",
    )
    db_session.add_all([home, image])
    db_session.flush()
    site.home_page_id = home.id
    site.default_featured_image_id = image.id
    db_session.commit()

    client = _client(admin_app, db_session, role)
    settings_link = '.admin-content a[href="/admin/sites/blog/current/edit"]'
    with client.session_transaction() as s:
        s["_csrf_token"] = "t"
    for method, path, marker in (
        ("GET", f"pages/{home.id}/edit", "This page is mapped to"),
        # The first POST only renders the usage review; nothing is deleted.
        ("POST", f"attachments/{image.id}/delete", "Default featured image"),
    ):
        resp = client.open(
            f"/admin/sites/blog/{path}",
            method=method,
            data={"_csrf_token": "t"} if method == "POST" else None,
        )
        assert resp.status_code == 200, path
        assert marker.lower() in resp.text.lower(), path
        found = BeautifulSoup(resp.data, "html.parser").select(settings_link)
        assert bool(found) is linked, path
