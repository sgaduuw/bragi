"""The admin must not link a member to a page their role cannot open."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from bs4 import BeautifulSoup
from flask import Flask, session
from flask.testing import FlaskClient
from sqlalchemy import event, select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.admin import create_admin_app
from bragi.core import admin_notices
from bragi.core.models.attachment import Attachment
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.core.models.user_site_role import UserSiteRole
from bragi.core.permissions import permission_allows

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
        ("admin", True, True),
        ("owner", True, True),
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


@pytest.mark.parametrize(
    ("role", "linked"), [("editor", False), ("admin", True), ("superuser", True)]
)
def test_in_page_site_settings_links_follow_access(
    admin_app: Flask, db_session: Session, role: str, linked: bool
) -> None:
    """The home-page hint and the attachment usage list both point at Site
    settings, which only site admins and up can open."""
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


@pytest.mark.parametrize(("role", "linked"), [("editor", False), ("admin", True), ("owner", True)])
def test_dashboard_offers_site_settings_to_those_who_can_open_it(
    admin_app: Flask, db_session: Session, role: str, linked: bool
) -> None:
    page = _client(admin_app, db_session, role).get("/admin/sites/blog/")
    links = BeautifulSoup(page.data, "html.parser").select(
        'a[href="/admin/sites/blog/current/edit"]'
    )
    labels = {a.get_text(strip=True).lstrip("!") for a in links}
    # The link beside the title, and the welcome notice.
    expected = {"Settings", "Visitors are seeing the default welcome page"}
    assert labels & expected == (expected if linked else set())


@pytest.fixture
def ids(admin_app: Flask, db_session: Session) -> dict[str, int]:
    """A post by the author and a page by the owner, both published."""
    site = db_session.execute(select(Site)).scalar_one()
    author = db_session.execute(select(User).where(User.display_name == "author")).scalar_one()
    common = {"site_id": site.id, "body_markdown": "", "body_html": "", "body_excerpt": ""}
    post = Post(slug="own", title="Own", author_id=author.id, status=PostStatus.PUBLISHED, **common)
    page = Page(
        slug="pg",
        title="Pg",
        author_id=site.owner_user_id,
        status=PageStatus.PUBLISHED,
        kind=PageKind.STATIC,
        **common,
    )
    db_session.add_all([post, page])
    db_session.commit()
    return {"post": post.id, "page": page.id, "site": site.id}


def _stage(client: FlaskClient, root: str, **extra: str) -> None:
    form = BeautifulSoup(client.get(f"{root}/edit").data, "html.parser").select_one(
        "form[data-editor-recovery]"
    )
    assert form is not None
    data = {
        str(i["name"]): str(i.get("value", ""))
        for i in form.select("input[name]")
        if i.get("type") != "checkbox"
    }
    data |= {"body_markdown": "", "status": "published"} | extra
    assert client.post(f"{root}/working-copy/stage", data=data).status_code == 302


def test_chrome_looks_a_role_up_once_however_many_items_declare_it(
    admin_app: Flask, db_session: Session, ids: dict[str, int]
) -> None:
    """Three rail items declare "editor" and one "admin". The view's own
    check and one per declared role make three lookups, not five."""
    client = _client(admin_app, db_session, "editor")
    url = f"/admin/sites/blog/pages/{ids['page']}/cell/title"
    assert client.get(url).status_code == 200
    seen: list[str] = []

    def record(conn: object, cursor: object, statement: str, *rest: object) -> None:
        seen.append(" ".join(statement.split()))

    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", record)
    try:
        assert client.get(url).status_code == 200
    finally:
        event.remove(bind, "before_cursor_execute", record)
    assert len([s for s in seen if s.startswith("SELECT sites.owner_user_id FROM sites")]) == 3


def test_site_admin_is_not_told_to_ask_an_administrator(
    admin_app: Flask, db_session: Session, ids: dict[str, int]
) -> None:
    site = db_session.get(Site, ids["site"])
    assert site is not None
    site.home_page_id = ids["page"]
    db_session.commit()
    text = (
        _client(admin_app, db_session, "admin")
        .get(f"/admin/sites/blog/pages/{ids['page']}/edit")
        .text
    )
    assert "This page is mapped to" in text
    assert "ask an administrator" not in text


@pytest.mark.parametrize("kind", ["post", "page"])
def test_unpublished_content_with_a_working_copy_is_not_called_live(
    admin_app: Flask, db_session: Session, ids: dict[str, int], kind: str
) -> None:
    client = _client(admin_app, db_session, "editor")
    root = f"/admin/sites/blog/{kind}s/{ids[kind]}"
    _stage(client, root, **({"kind": "static"} if kind == "page" else {}))
    row = db_session.get(Post if kind == "post" else Page, ids[kind])
    assert row is not None
    row.status = "draft"
    db_session.commit()
    text = client.get(f"{root}/edit").text
    assert "has a working copy with staged edits" in text
    assert f"shows the live {kind}" not in text


def test_author_page_list_hides_working_copies(
    admin_app: Flask, db_session: Session, ids: dict[str, int]
) -> None:
    editor = _client(admin_app, db_session, "editor")
    _stage(editor, f"/admin/sites/blog/pages/{ids['page']}", kind="static")
    assert "/working-copy" in editor.get("/admin/sites/blog/pages/").text
    author = _client(admin_app, db_session, "author").get("/admin/sites/blog/pages/")
    assert author.status_code == 200
    assert "/working-copy" not in author.text


def test_unknown_permission_is_refused_even_for_superusers(
    admin_app: Flask, db_session: Session, ids: dict[str, int]
) -> None:
    user_id = db_session.execute(select(User.id).where(User.is_superuser)).scalar_one()
    site = db_session.get(Site, ids["site"])
    with admin_app.test_request_context("/"):
        session["user_id"] = user_id
        assert permission_allows("superuser", None)
        assert not permission_allows("edtior", site)


@pytest.mark.parametrize(("role", "linked"), [("author", False), ("editor", True)])
def test_full_404_store_notice_links_only_editors(
    admin_app: Flask,
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    linked: bool,
) -> None:
    monkeypatch.setattr("bragi.contrib.notfound.plugin.settings.notfound_max_rows", 0)
    page = _client(admin_app, db_session, role).get("/admin/sites/blog/")
    soup = BeautifulSoup(page.data, "html.parser")
    cards = [c for c in soup.select(".notice-card") if "404" in c.text]
    assert len(cards) == 1
    assert bool(cards[0].select('a[href$="/not-found/"]')) is linked
