"""Site admins edit part of Site settings; the rest is superuser-only."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pluggy
import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.api import SiteSetting
from bragi.apps.admin import create_admin_app
from bragi.apps.delivery import create_delivery_app
from bragi.core import admin_notices
from bragi.core.models.attachment import Attachment
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.site_alias import SiteAlias
from bragi.core.models.tag import Tag
from bragi.core.models.user import User
from bragi.core.models.user_site_role import UserSiteRole

URL = "/admin/sites/blog/current/edit"
STORED_SETTINGS = {
    "tag_segment": "topic",
    "indexnow_key": "stored-key",
    "locked_flag": True,
    "unregistered": "kept",
    "show_author_bio": True,
}
SITE_ADMIN_FIELDS = {
    "title",
    "locale",
    "timezone",
    "theme",
    "home_page_id",
    "default_featured_image_id",
    "icon_image_id",
    "setting_feed_entry_limit",
    "setting_pinned_autoadvance_seconds",
    "setting_posts_per_page",
    "setting_related_posts_count",
    "setting_show_author_bio",
}
SUPERUSER_FIELDS = {
    "slug",
    "hostname",
    "canonical_url",
    "setting_indexnow_key",
    "setting_locked_flag",
    "setting_tag_segment",
}
# Every locked field, with a value that would pass validation.
CRAFTED = {
    "slug": "taken-over",
    "hostname": "evil.example",
    "canonical_url": "https://evil.example",
    "active": "",
    "owner_user_id": "1",
    "setting_tag_segment": "evil",
    "setting_indexnow_key": "evil",
}


class _LockedFlag:
    """A checkbox whose plugin did not open it to site admins."""

    @pluggy.HookimplMarker("bragi")
    def register_site_setting(self) -> SiteSetting:
        return SiteSetting(
            key="locked_flag", type=bool, default=False, label="Locked flag", help_text="-"
        )


@pytest.fixture
def ids(db_session: Session) -> dict[str, int]:
    users = {
        name: User(
            email=f"{name}@example.com",
            display_name=name,
            is_active=True,
            is_superuser=name == "superuser",
        )
        for name in ("owner", "author", "editor", "admin", "superuser", "other-admin")
    }
    db_session.add_all(users.values())
    db_session.flush()
    blog, other = (
        Site(
            slug=slug,
            hostname=f"{slug}.example.com",
            title=slug.title(),
            canonical_url="",
            owner_user_id=users["owner"].id,
            extra_settings=dict(STORED_SETTINGS),
        )
        for slug in ("blog", "other")
    )
    db_session.add_all([blog, other])
    db_session.flush()
    for name in ("author", "editor", "admin"):
        db_session.add(UserSiteRole(user_id=users[name].id, site_id=blog.id, role=name))
    db_session.add(UserSiteRole(user_id=users["other-admin"].id, site_id=other.id, role="admin"))
    alias = SiteAlias(site_id=blog.id, hostname="www.blog.example.com")
    db_session.add(alias)
    ids = {name: user.id for name, user in users.items()} | {"site": blog.id}
    for site in (blog, other):
        page = Page(
            site_id=site.id,
            slug="posts",
            title="Posts",
            body_markdown="",
            body_html="",
            body_excerpt="",
            author_id=users["owner"].id,
            status=PageStatus.PUBLISHED,
            kind=PageKind.POST_INDEX,
        )
        image = Attachment(
            site_id=site.id,
            uploaded_by=users["owner"].id,
            filename="cover.png",
            content_type="image/png",
            size_bytes=1,
            storage_key=f"cover-{site.slug}",
        )
        db_session.add_all([page, image])
        db_session.flush()
        ids |= {f"{site.slug}-page": page.id, f"{site.slug}-image": image.id}
    ids["alias"] = alias.id
    db_session.commit()
    return ids


@pytest.fixture
def admin_app(
    patched_session_locals: sessionmaker[Session], ids: dict[str, int]
) -> Iterator[Flask]:
    app = create_admin_app()
    pm = app.extensions["plugin_manager"]
    plugin = _LockedFlag()
    pm.register(plugin)
    admin_notices._cache_clear()
    yield app
    admin_notices._cache_clear()
    pm.unregister(plugin)


def _client(app: Flask, ids: dict[str, int], name: str) -> FlaskClient:
    client = app.test_client()
    with client.session_transaction() as s:
        s["user_id"] = ids[name]
        s["user_email"] = f"{name}@example.com"
        s["user_display_name"] = name
        s["_csrf_token"] = "t"
    return client


def _row(factory: sessionmaker[Session], slug: str = "blog") -> dict[str, Any]:
    with factory() as db:
        site = db.execute(select(Site).where(Site.slug == slug)).scalar_one()
        return {
            c.key: getattr(site, c.key) for c in Site.__table__.columns if c.key != "updated_at"
        }


def _valid(ids: dict[str, int]) -> dict[str, str]:
    """What a site admin's form sends, with every value changed. The
    author bio checkbox is unticked, so it is absent."""
    return {
        "_csrf_token": "t",
        "title": "New title",
        "locale": "nl",
        "timezone": "Europe/Amsterdam",
        "theme": "serif",
        "home_page_id": str(ids["blog-page"]),
        "default_featured_image_id": str(ids["blog-image"]),
        "icon_image_id": str(ids["blog-image"]),
        "setting_feed_entry_limit": "11",
        "setting_pinned_autoadvance_seconds": "12",
        "setting_posts_per_page": "13",
        "setting_related_posts_count": "14",
    }


@pytest.mark.parametrize(
    ("name", "status"),
    [
        ("author", 403),
        ("editor", 403),
        ("other-admin", 403),
        ("admin", 200),
        ("owner", 200),
        ("superuser", 200),
    ],
)
def test_who_can_open_and_save(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    ids: dict[str, int],
    name: str,
    status: int,
) -> None:
    client = _client(admin_app, ids, name)
    assert client.get(URL).status_code == status
    before = _row(db_session_factory)
    data = _valid(ids)
    if name == "superuser":
        data |= {"slug": "blog", "hostname": "blog.example.com"}
    resp = client.post(URL, data=data)
    assert resp.status_code == (302 if status == 200 else 403)
    assert (_row(db_session_factory) != before) is (status == 200)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("admin", SITE_ADMIN_FIELDS),
        ("owner", SITE_ADMIN_FIELDS),
        ("superuser", SITE_ADMIN_FIELDS | SUPERUSER_FIELDS),
    ],
)
def test_the_form_offers_only_what_the_user_can_change(
    admin_app: Flask, ids: dict[str, int], name: str, expected: set[str]
) -> None:
    client = _client(admin_app, ids, name)
    full = name == "superuser"
    invalid = _valid(ids) | {"title": "", "slug": "blog", "hostname": "blog.example.com"}
    # The form shown after an error must be the same one.
    for resp in (client.get(URL), client.post(URL, data=invalid)):
        assert resp.status_code == 200
        soup = BeautifulSoup(resp.data, "html.parser")
        form = soup.select_one(f'form[action="{URL}"]')
        assert form is not None
        names = {str(i["name"]) for i in form.select("[name]")} - {"_csrf_token"}
        assert names == expected
        content = soup.select_one(".admin-content")
        assert content is not None
        actions = {str(f["action"]) for f in content.select("form[method=post]")} - {URL}
        assert any("rebuild-excerpts" in a for a in actions) is full
        assert any("aliases" in a for a in actions) is full
        shown = {c.get_text() for c in content.select("code")}
        shown |= {str(i.get("value")) for i in content.select("input")}
        assert shown >= {"blog.example.com"}
        aliases = [td.get_text() for td in content.select(".aliases td:first-child")]
        assert aliases == (["www.blog.example.com"] if full else [])
        assert ("stored-key" in str(content)) is full


@pytest.mark.parametrize("name", ["admin", "owner"])
def test_a_crafted_request_cannot_change_a_locked_field(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    ids: dict[str, int],
    name: str,
) -> None:
    before, other = _row(db_session_factory), _row(db_session_factory, "other")
    client = _client(admin_app, ids, name)
    assert client.post(URL, data=_valid(ids) | CRAFTED).status_code == 302
    after = _row(db_session_factory)
    # Editable values are saved. Everything else, including the empty
    # canonical URL and the locked checkbox missing from the form, stays.
    assert after == before | {
        "title": "New title",
        "locale": "nl",
        "timezone": "Europe/Amsterdam",
        "theme": "serif",
        "home_page_id": ids["blog-page"],
        "default_featured_image_id": ids["blog-image"],
        "icon_image_id": ids["blog-image"],
        "extra_settings": STORED_SETTINGS
        | {
            "show_author_bio": False,
            "feed_entry_limit": 11,
            "pinned_autoadvance_seconds": 12,
            "posts_per_page": 13,
            "related_posts_count": 14,
        },
    }
    assert _row(db_session_factory, "other") == other


def test_invalid_locked_values_do_not_block_a_site_admin(
    admin_app: Flask, db_session_factory: sessionmaker[Session], ids: dict[str, int]
) -> None:
    """Nor do they reveal that another site has the hostname."""
    client = _client(admin_app, ids, "admin")
    data = _valid(ids) | {
        "slug": "other",
        "hostname": "other.example.com",
        "setting_tag_segment": "Not Valid!",
    }
    assert client.post(URL, data=data).status_code == 302
    assert _row(db_session_factory)["title"] == "New title"


@pytest.mark.parametrize("value", ["foreign", "999999", "9" * 30, "x"])
@pytest.mark.parametrize("field", ["home_page_id", "default_featured_image_id", "icon_image_id"])
def test_an_id_from_another_site_looks_like_one_that_does_not_exist(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    ids: dict[str, int],
    field: str,
    value: str,
) -> None:
    before = _row(db_session_factory)
    home = field == "home_page_id"
    if value == "foreign":
        value = str(ids["other-page" if home else "other-image"])
    resp = _client(admin_app, ids, "admin").post(URL, data=_valid(ids) | {field: value})
    assert resp.status_code == 200
    message = {
        "home_page_id": "Home page not found.",
        "default_featured_image_id": "Default featured image not found.",
        "icon_image_id": "Site icon not found.",
    }[field]
    assert message in resp.text
    assert _row(db_session_factory) == before


def test_a_head_request_does_not_save(
    admin_app: Flask, db_session_factory: sessionmaker[Session], ids: dict[str, int]
) -> None:
    before = _row(db_session_factory)
    assert _client(admin_app, ids, "admin").head(URL, data=_valid(ids)).status_code == 200
    assert _row(db_session_factory) == before


def test_an_anonymous_visitor_is_sent_to_the_login(
    admin_app: Flask, db_session_factory: sessionmaker[Session], ids: dict[str, int]
) -> None:
    before = _row(db_session_factory)
    client = admin_app.test_client()
    with client.session_transaction() as s:
        s["_csrf_token"] = "t"
    for resp in (client.get(URL), client.post(URL, data=_valid(ids))):
        assert resp.status_code == 302
        assert "/auth/login" in resp.location
    assert _row(db_session_factory) == before


@pytest.mark.parametrize("name", ["admin", "owner"])
def test_the_other_site_actions_stay_superuser_only(
    admin_app: Flask, db_session_factory: sessionmaker[Session], ids: dict[str, int], name: str
) -> None:
    client = _client(admin_app, ids, name)
    before = _row(db_session_factory)
    root = f"/admin/sites/{ids['site']}"
    assert client.get(f"{root}/edit").status_code == 403
    assert client.get("/admin/sites/new").status_code == 403
    data = _valid(ids) | CRAFTED
    for path in (
        f"{root}/edit",
        f"{root}/deactivate",
        f"{root}/activate",
        f"{root}/aliases",
        f"{root}/aliases/{ids['alias']}/remove",
        f"{root}/rebuild-excerpts",
        "/admin/sites/new",
    ):
        assert client.post(path, data=data).status_code == 403, path
    assert _row(db_session_factory) == before
    with db_session_factory() as db:
        assert db.execute(select(SiteAlias.hostname)).scalars().all() == ["www.blog.example.com"]


@pytest.mark.parametrize("name", ["admin", "superuser"])
def test_saving_returns_to_the_same_site(admin_app: Flask, ids: dict[str, int], name: str) -> None:
    client = _client(admin_app, ids, name)
    slug = "renamed" if name == "superuser" else "blog"
    data = _valid(ids) | {"slug": "renamed", "hostname": "blog.example.com"}
    resp = client.post(URL, data=data)
    assert resp.location == f"/admin/sites/{slug}/"
    assert client.get(resp.location).status_code == 200


def test_the_welcome_notice_goes_once_a_home_page_is_saved(
    admin_app: Flask, db_session: Session, ids: dict[str, int]
) -> None:
    page = db_session.get(Page, ids["blog-page"])
    assert page is not None
    page.kind = PageKind.STATIC
    db_session.commit()
    client = _client(admin_app, ids, "admin")
    notice = "Visitors are seeing the default welcome page"
    assert notice in client.get("/admin/sites/blog/").text
    resp = client.post(URL, data=_valid(ids), follow_redirects=True)
    assert "Site &#39;blog&#39; updated." in resp.text
    assert notice not in resp.text


@pytest.mark.parametrize(
    "key",
    ["feed_entry_limit", "pinned_autoadvance_seconds", "posts_per_page", "related_posts_count"],
)
def test_a_huge_number_cannot_break_the_site(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    ids: dict[str, int],
    key: str,
) -> None:
    with db_session_factory() as db:
        db.add(
            Post(
                site_id=ids["site"],
                slug="hello",
                title="Hello",
                body_markdown="",
                body_html="",
                body_excerpt="",
                author_id=ids["owner"],
                status=PostStatus.PUBLISHED,
                # Related posts are only looked up for a tagged post.
                tags=[Tag(site_id=ids["site"], slug="news", label="News")],
            )
        )
        db.commit()
    before = _row(db_session_factory)
    client = _client(admin_app, ids, "admin")
    resp = client.post(URL, data=_valid(ids) | {f"setting_{key}": "9" * 30})
    assert resp.status_code == 200
    assert "less than or equal to 1000" in resp.text
    assert _row(db_session_factory) == before
    delivery = create_delivery_app().test_client()
    for path in ("/", "/posts/", "/posts/hello/", "/feed.xml"):
        resp = delivery.get(path, headers={"Host": "blog.example.com"}, follow_redirects=True)
        assert resp.status_code < 500, path
