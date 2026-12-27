"""Tag and archive pages: linked, self-canonical, described and in the sitemap.

A canonical tag and a sitemap entry only assert that a page matters; the
crawl below checks that a reader can actually get there.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urljoin, urlsplit
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup
from flask.testing import FlaskClient
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from tests.conftest import make_test_site, seed_blog_index
from tests.contrib.test_themes_in_tree import IN_TREE_THEMES

BASE = "https://blog.example.com"
HOST = {"Host": "blog.example.com"}
LISTINGS = {
    "topic/py/",
    "archive/",
    "archive/2025/",
    "archive/2025/12/",
    "archive/2026/",
    "archive/2026/03/",
}


@pytest.fixture
def site(patched_session_locals: sessionmaker[Session], db_session: Session) -> Site:
    site = make_test_site(
        db_session, slug="blog", hostname="blog.example.com", title="Blog", canonical_url=BASE
    )
    site.extra_settings = {"tag_segment": "topic"}
    seed_blog_index(db_session, site, slug="writing", commit=False)
    tags = {slug: Tag(site_id=site.id, slug=slug, label=slug.title()) for slug in ("py", "quiet")}
    tags["unused"] = Tag(site_id=site.id, slug="unused", label="Unused")
    db_session.add_all(tags.values())
    for slug, status, when, tag in (
        ("new", PostStatus.PUBLISHED, datetime(2026, 3, 9), "py"),
        ("old", PostStatus.PUBLISHED, datetime(2025, 12, 1), "py"),
        # Neither may give a listing an entry, or make its tag indexable.
        ("listed-nowhere", PostStatus.UNLISTED, datetime(2024, 1, 1), "quiet"),
        ("draft", PostStatus.DRAFT, None, "quiet"),
    ):
        post = Post(
            site_id=site.id,
            slug=slug,
            title=slug,
            body_markdown="x",
            body_html="<p>x</p>",
            body_excerpt="x",
            author_id=site.owner_user_id,
            status=status,
            published_at=when,
        )
        post.tags = [tags[tag]]
        db_session.add(post)
    db_session.commit()
    return site


@pytest.fixture
def client(site: Site) -> Iterator[FlaskClient]:
    yield create_delivery_app().test_client()


def _soup(client: FlaskClient, path: str) -> BeautifulSoup:
    resp = client.get(path, headers=HOST)
    assert resp.status_code == 200, path
    return BeautifulSoup(resp.data, "html.parser")


def _links(client: FlaskClient, path: str) -> set[str]:
    """Paths the page's content links to, resolved as a browser would."""
    return {
        urlsplit(urljoin(BASE + path, str(a["href"]))).path
        for a in _soup(client, path).select("main a[href]")
    }


def _sitemap(client: FlaskClient) -> set[str]:
    tree = ElementTree.fromstring(client.get("/sitemap.xml", headers=HOST).data)
    return {str(e.text) for e in tree.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")}


def _meta(soup: BeautifulSoup, name: str) -> Any:
    tag = soup.select_one(f'meta[name="{name}"], meta[property="{name}"]')
    return tag["content"] if tag else None


@pytest.mark.parametrize("home", [False, True])
def test_listings_are_linked_and_in_the_sitemap(
    client: FlaskClient, db_session: Session, site: Site, home: bool
) -> None:
    prefix = "/" if home else "/writing/"
    if home:
        from bragi.core.models.page import Page

        site.home_page_id = db_session.query(Page).filter_by(slug="writing").one().id
        db_session.commit()
    seen: set[str] = set()
    todo = {prefix}
    while todo:
        path = todo.pop()
        seen.add(path)
        todo |= _links(client, path) - seen
    listings = {prefix + tail for tail in LISTINGS}
    posts = {prefix + "new/", prefix + "old/"}
    assert seen == {prefix} | listings | posts
    assert _sitemap(client) == {BASE + path for path in seen}


@pytest.mark.parametrize("theme", [slug for slug, _label in IN_TREE_THEMES])
def test_listing_heads_are_complete(
    client: FlaskClient, db_session: Session, site: Site, theme: str
) -> None:
    site.theme = theme
    db_session.commit()
    descriptions = set()
    for tail in LISTINGS:
        soup = _soup(client, f"/writing/{tail}")
        url = f"{BASE}/writing/{tail}"
        canonical = soup.select_one('link[rel="canonical"]')
        assert canonical is not None and canonical["href"] == url
        assert _meta(soup, "robots") is None
        description = _meta(soup, "description")
        assert description and "Blog" in description
        descriptions.add(description)
        assert _meta(soup, "og:url") == url
        assert _meta(soup, "og:type") == "website"
        assert _meta(soup, "og:title") == _meta(soup, "twitter:title")
        assert soup.title is not None
        assert soup.title.text == f"{_meta(soup, 'og:title')} · Blog"
        assert _meta(soup, "og:description") == _meta(soup, "twitter:description") == description
        assert _meta(soup, "twitter:card") == "summary"
    assert len(descriptions) == len(LISTINGS)


@pytest.mark.parametrize(
    ("variant", "canonical"),
    [
        ("topic/py", "topic/py/"),
        ("archive", "archive/"),
        ("archive/2026", "archive/2026/"),
        ("archive/2026/03", "archive/2026/03/"),
        ("archive/2026/3/", "archive/2026/03/"),
        ("archive/2026/3", "archive/2026/03/"),
    ],
)
def test_url_variants_share_one_canonical_and_working_links(
    client: FlaskClient, variant: str, canonical: str
) -> None:
    tag = _soup(client, f"/writing/{variant}").select_one('link[rel="canonical"]')
    assert tag is not None and tag["href"] == f"{BASE}/writing/{canonical}"
    links = _links(client, f"/writing/{variant}")
    assert links == _links(client, f"/writing/{canonical}")
    assert links
    for link in links:
        assert client.get(link, headers=HOST).status_code == 200, link


@pytest.mark.parametrize("slug", ["unused", "quiet"])
def test_tag_without_published_posts_is_noindex(client: FlaskClient, slug: str) -> None:
    soup = _soup(client, f"/writing/topic/{slug}/")
    assert _meta(soup, "robots") == "noindex"
    assert f"{BASE}/writing/topic/{slug}/" not in _sitemap(client)


def test_empty_blog_does_not_advertise_its_archive(
    client: FlaskClient, db_session: Session
) -> None:
    for post in db_session.query(Post):
        post.status = PostStatus.DRAFT
    db_session.commit()
    assert _meta(_soup(client, "/writing/archive/"), "robots") == "noindex"
    assert _sitemap(client) == {f"{BASE}/writing/"}
    assert _links(client, "/writing/") == set()


def test_tag_changes_reach_cached_post_pages(client: FlaskClient, db_session: Session) -> None:
    """Tags live in their own tables, so `post.updated_at` does not move."""
    post = db_session.query(Post).filter_by(slug="new").one()
    updated_at = post.updated_at

    def revalidate(etag: str) -> Any:
        return client.get("/writing/new/", headers={**HOST, "If-None-Match": etag})

    first = client.get("/writing/new/", headers=HOST)
    links = BeautifulSoup(first.data, "html.parser").select('main a[rel="tag"]')
    assert [(a.text, a["href"]) for a in links] == [("Py", "/writing/topic/py/")]
    assert revalidate(first.headers["ETag"]).status_code == 304

    post.tags[0].label = "Python"
    db_session.commit()
    renamed = revalidate(first.headers["ETag"])
    assert renamed.status_code == 200
    assert "Python" in renamed.text

    post.tags = []
    db_session.commit()
    removed = revalidate(renamed.headers["ETag"])
    assert removed.status_code == 200
    assert 'rel="tag"' not in removed.text
    db_session.refresh(post)
    assert post.updated_at == updated_at
