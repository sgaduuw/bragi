"""Integration tests for cache headers on the live apps (#33).

Exercises the after_request wiring on both apps plus the per-view
ETag handling on the post and page delivery views.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from flask import Flask
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.admin import create_admin_app
from bragi.apps.delivery import create_delivery_app
from bragi.contrib.auth_local.passwords import hash_password
from bragi.core.models.local_credential import LocalCredential
from bragi.core.models.page import Page, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.user import User
from tests.conftest import seed_blog_index

EMAIL = "ada@example.com"
PASSWORD = "correct-horse-battery-staple"


# ============================================================
# Delivery side
# ============================================================


@pytest.fixture
def delivery_app(
    patched_session_locals: sessionmaker[Session],
    db_session: Session,
    db_session_factory: sessionmaker[Session],
) -> Iterator[Flask]:
    user = User(email=EMAIL, display_name="Ada", is_active=True)
    db_session.add(user)
    db_session.flush()
    site = Site(
        slug="blog",
        hostname="blog.example.com",
        title="Blog",
        canonical_url="https://blog.example.com",
        owner_user_id=user.id,
    )
    db_session.add(site)
    db_session.flush()
    seed_blog_index(db_session, site, commit=False)
    db_session.add(
        Post(
            site_id=site.id,
            slug="hello",
            title="Hello",
            body_markdown="h",
            body_html="<p>h</p>",
            body_excerpt="h",
            author_id=user.id,
            status=PostStatus.PUBLISHED,
            published_at=datetime(2026, 5, 14, tzinfo=UTC),
        )
    )
    db_session.add(
        Page(
            site_id=site.id,
            slug="about",
            title="About",
            body_markdown="a",
            body_html="<p>a</p>",
            body_excerpt="a",
            author_id=user.id,
            status=PageStatus.PUBLISHED,
        )
    )
    db_session.commit()

    yield create_delivery_app()


def test_post_response_has_cache_control_and_validators(delivery_app: Flask) -> None:
    client = delivery_app.test_client()
    resp = client.get("/posts/hello/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=60, s-maxage=300"
    assert resp.headers["ETag"].startswith('W/"')
    assert "Last-Modified" not in resp.headers


def test_post_revalidation_returns_304(delivery_app: Flask) -> None:
    client = delivery_app.test_client()
    first = client.get("/posts/hello/", headers={"Host": "blog.example.com"})
    etag = first.headers["ETag"]
    second = client.get(
        "/posts/hello/",
        headers={"Host": "blog.example.com", "If-None-Match": etag},
    )
    assert second.status_code == 304
    assert second.headers["ETag"] == etag
    # 304 carries no body.
    assert second.data == b""


def test_page_response_has_cache_control_and_validators(delivery_app: Flask) -> None:
    client = delivery_app.test_client()
    resp = client.get("/about/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=60, s-maxage=300"
    assert resp.headers["ETag"].startswith('W/"')


def test_page_revalidation_returns_304(delivery_app: Flask) -> None:
    client = delivery_app.test_client()
    first = client.get("/about/", headers={"Host": "blog.example.com"})
    etag = first.headers["ETag"]
    second = client.get(
        "/about/",
        headers={"Host": "blog.example.com", "If-None-Match": etag},
    )
    assert second.status_code == 304


def test_site_change_busts_post_conditional_get(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """A site edit must change the post's ETag so a stale conditional GET no
    longer 304s. Regression for 1.53.0: a site setting (show_author_bio)
    changed the rendered body but not the ETag, so browsers/proxies kept a stale
    render behind If-None-Match until the post itself was re-saved."""
    from sqlalchemy import select

    client = delivery_app.test_client()
    old_etag = client.get("/posts/hello/", headers={"Host": "blog.example.com"}).headers["ETag"]

    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        site.title = "Renamed"
        db.commit()

    revalidate = client.get(
        "/posts/hello/",
        headers={"Host": "blog.example.com", "If-None-Match": old_etag},
    )
    assert revalidate.status_code == 200, "stale ETag must not 304 after a site change"
    assert revalidate.headers["ETag"] != old_etag


def test_site_change_busts_page_conditional_get(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """The same for a static page."""
    from sqlalchemy import select

    client = delivery_app.test_client()
    old_etag = client.get("/about/", headers={"Host": "blog.example.com"}).headers["ETag"]

    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        site.title = "Renamed"
        db.commit()

    revalidate = client.get(
        "/about/",
        headers={"Host": "blog.example.com", "If-None-Match": old_etag},
    )
    assert revalidate.status_code == 200
    assert revalidate.headers["ETag"] != old_etag


def test_site_change_busts_static_home_conditional_get(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """The STATIC home page (`/`) renders via a separate path (resolve_home).
    Home is the most-visited URL, so a site
    change must not pin it behind a 304."""
    from sqlalchemy import select

    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        about = db.execute(select(Page).where(Page.slug == "about")).scalar_one()
        site.home_page_id = about.id
        db.commit()

    client = delivery_app.test_client()
    old_etag = client.get("/", headers={"Host": "blog.example.com"}).headers["ETag"]

    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        site.title = "Renamed"
        db.commit()

    revalidate = client.get("/", headers={"Host": "blog.example.com", "If-None-Match": old_etag})
    assert revalidate.status_code == 200
    assert revalidate.headers["ETag"] != old_etag


HTML_PATHS = ["/", "/about/", "/bio/", "/posts/", "/posts/hello/"] + [
    f"/posts/archive/{rest}" for rest in ("", "2026/", "2026/05/")
]


@pytest.fixture
def every_kind(delivery_app: Flask, db_session: Session) -> Flask:
    """A static home page, a profile page and an owner who wrote nothing."""
    from sqlalchemy import select

    author = db_session.scalars(select(User)).one()
    owner = User(email="owner@example.com", display_name="Owner", is_active=True)
    db_session.add(owner)
    db_session.flush()
    site = db_session.scalars(select(Site)).one()
    pages = [
        Page(
            site_id=site.id,
            author_id=author.id,
            slug=slug,
            title=slug,
            kind=kind,
            status="published",
        )
        for slug, kind in (("home", "static"), ("bio", "profile"))
    ]
    db_session.add_all(pages)
    db_session.flush()
    site.home_page_id, site.owner_user_id = pages[0].id, owner.id
    db_session.commit()
    return delivery_app


@pytest.mark.parametrize("path", HTML_PATHS)
def test_new_profile_links_reach_cached_pages(
    every_kind: Flask, db_session_factory: sessionmaker[Session], path: str
) -> None:
    """The footer links come from the site owner, not from the page or its author."""
    from sqlalchemy import select

    client = every_kind.test_client()
    host = {"Host": "blog.example.com"}
    first = client.get(path, headers=host)
    assert first.status_code == 200
    cached = {**host, "If-None-Match": first.headers["ETag"]}
    assert client.get(path, headers=cached).status_code == 304
    with db_session_factory() as db:
        owner = db.scalars(select(User).where(User.email == "owner@example.com")).one()
        owner.profile_links = [{"label": "GitHub", "url": "https://github.com/new-link"}]
        db.commit()
    again = client.get(path, headers=cached)
    assert again.status_code == 200
    assert "https://github.com/new-link" in again.text


@pytest.mark.parametrize("path", HTML_PATHS)
def test_edited_content_reaches_cached_pages(
    every_kind: Flask, db_session_factory: sessionmaker[Session], path: str
) -> None:
    from sqlalchemy import select

    client = every_kind.test_client()
    host = {"Host": "blog.example.com"}
    cached = {**host, "If-None-Match": client.get(path, headers=host).headers["ETag"]}
    with db_session_factory() as db:
        for item in [*db.scalars(select(Page)), *db.scalars(select(Post))]:
            item.title += " edited"
        db.commit()
    assert client.get(path, headers=cached).status_code == 200


@pytest.mark.parametrize("path", HTML_PATHS)
def test_a_304_repeats_the_cache_policy(every_kind: Flask, path: str) -> None:
    client = every_kind.test_client()
    host = {"Host": "blog.example.com"}
    first = client.get(path, headers=host)
    again = client.get(path, headers={**host, "If-None-Match": first.headers["ETag"]})
    assert again.status_code == 304
    assert again.headers["Cache-Control"] == first.headers["Cache-Control"]


@pytest.mark.parametrize("change", ["html", "nav"])
def test_changes_outside_the_page_date_reach_cached_pages(
    every_kind: Flask, db_session_factory: sessionmaker[Session], change: str
) -> None:
    """A migration rewrites stored HTML without a new date; the menu is other pages."""
    from sqlalchemy import select, text

    client = every_kind.test_client()
    host = {"Host": "blog.example.com"}
    cached = {**host, "If-None-Match": client.get("/about/", headers=host).headers["ETag"]}
    with db_session_factory() as db:
        if change == "html":
            db.execute(text("UPDATE pages SET body_html = '<h2>x</h2>' WHERE slug = 'about'"))
        else:
            db.scalars(select(Page).where(Page.slug == "bio")).one().title = "New menu name"
        db.commit()
    assert client.get("/about/", headers=cached).status_code == 200


@pytest.mark.parametrize("path", HTML_PATHS)
@pytest.mark.parametrize("own", [True, False])
def test_if_match_gets_the_page(every_kind: Flask, path: str, own: bool) -> None:
    """A 412 would carry the page's cache policy and end up in shared caches."""
    client = every_kind.test_client()
    host = {"Host": "blog.example.com"}
    etag = client.get(path, headers=host).headers["ETag"] if own else '"nope"'
    assert client.get(path, headers={**host, "If-Match": etag}).status_code == 200


@pytest.mark.parametrize("path", HTML_PATHS)
def test_a_date_alone_never_gets_a_304(every_kind: Flask, path: str) -> None:
    client = every_kind.test_client()
    host = {"Host": "blog.example.com"}
    dated = {**host, "If-Modified-Since": "Fri, 01 Jan 2100 00:00:00 GMT"}
    assert client.get(path, headers=dated).status_code == 200


def test_site_change_busts_archive_conditional_get(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """Archive pages show the site title too."""
    from sqlalchemy import select

    client = delivery_app.test_client()
    old_etag = client.get("/posts/archive/", headers={"Host": "blog.example.com"}).headers["ETag"]

    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        site.title = "Renamed"
        db.commit()

    revalidate = client.get(
        "/posts/archive/",
        headers={"Host": "blog.example.com", "If-None-Match": old_etag},
    )
    assert revalidate.status_code == 200
    assert revalidate.headers["ETag"] != old_etag


def test_feed_uses_feed_cache_policy(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=600, s-maxage=600"


def test_sitemap_uses_sitemap_cache_policy(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/sitemap.xml", headers={"Host": "blog.example.com"})
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=600, s-maxage=600"


def test_robots_uses_long_cache(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/robots.txt", headers={"Host": "blog.example.com"})
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "public, max-age=86400"


def test_404_response_is_not_cached(delivery_app: Flask) -> None:
    """A 404 might be in flux (a slug-change redirect could land any
    moment), so error pages are explicitly `no-store`: the 2xx-only
    content cache policy never applies to them, and `render_error`
    sets `no-store` so intermediaries don't heuristically cache them."""
    resp = delivery_app.test_client().get("/posts/nope/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 404
    assert resp.headers.get("Cache-Control") == "no-store"


# ============================================================
# Admin side
# ============================================================


@pytest.fixture
def admin_app(
    patched_session_locals: sessionmaker[Session],
    db_session: Session,
    db_session_factory: sessionmaker[Session],
) -> Iterator[Flask]:
    user = User(email=EMAIL, display_name="Ada", is_active=True, is_superuser=True)
    db_session.add(user)
    db_session.flush()
    db_session.add(LocalCredential(user_id=user.id, password_hash=hash_password(PASSWORD)))
    db_session.add(
        Site(
            slug="blog",
            hostname="blog.example.com",
            title="Blog",
            canonical_url="https://blog.example.com",
            owner_user_id=user.id,
        )
    )
    db_session.commit()

    yield create_admin_app()


def test_admin_login_page_is_no_store(admin_app: Flask) -> None:
    resp = admin_app.test_client().get("/auth/login")
    assert resp.status_code == 200
    assert resp.headers["Cache-Control"] == "private, no-store"


def test_admin_redirect_is_no_store(admin_app: Flask) -> None:
    """Even 302s from the auth guard must carry no-store; an
    intermediary caching the redirect would pin the user on the
    login page forever."""
    resp = admin_app.test_client().get("/admin/sites/blog/posts/", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["Cache-Control"] == "private, no-store"
