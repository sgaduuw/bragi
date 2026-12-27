"""Tag and archive addresses that collide, need encoding or must stay unlisted."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup
from flask.testing import FlaskClient
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.contrib.import_ghost.importer import _build_tag_lookup as ghost_tags
from bragi.contrib.import_wordpress._upsert import _build_tag_lookup as wp_tags
from bragi.contrib.tags_admin.admin import _redirect_tag_url
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.url import tag_url_for
from tests.conftest import make_test_site, seed_blog_index

BASE = "https://blog.example.com"
HOST = {"Host": "blog.example.com"}


@pytest.fixture
def site(patched_session_locals: sessionmaker[Session], db_session: Session) -> Site:
    site = make_test_site(
        db_session, slug="blog", hostname="blog.example.com", title="Blog", canonical_url=BASE
    )
    seed_blog_index(db_session, site, slug="writing", commit=False)
    post = Post(
        site_id=site.id,
        slug="a",
        title="a",
        body_markdown="x",
        body_html="<p>x</p>",
        body_excerpt="x",
        author_id=site.owner_user_id,
        status=PostStatus.PUBLISHED,
        published_at=datetime(2026, 3, 9),
    )
    post.tags = [Tag(site_id=site.id, slug="py", label="Py")]
    db_session.add(post)
    db_session.commit()
    return site


@pytest.fixture
def client(site: Site) -> Iterator[FlaskClient]:
    yield create_delivery_app().test_client()


def _page(db: Session, site: Site, slug: str, parent: int | None, **kw: Any) -> Page:
    page = Page(
        site_id=site.id,
        slug=slug,
        title=slug,
        body_markdown="x",
        body_html="<p>x</p>",
        body_excerpt="x",
        author_id=site.owner_user_id,
        status=PageStatus.PUBLISHED,
        kind=PageKind.STATIC,
        parent_id=parent,
        **kw,
    )
    db.add(page)
    db.flush()
    return page


def _assert_sitemap_agrees(client: FlaskClient) -> None:
    """Every entry is unique, served, self-canonical and indexable."""
    tree = ElementTree.fromstring(client.get("/sitemap.xml", headers=HOST).data)
    locs = [str(e.text) for e in tree.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert locs
    wrong = [f"duplicate {u}" for u in set(locs) if locs.count(u) > 1]
    for url in locs:
        resp = client.get(url.removeprefix(BASE), headers=HOST)
        soup = BeautifulSoup(resp.data, "html.parser")
        canonical = soup.select_one('link[rel="canonical"]')
        if resp.status_code != 200:
            wrong.append(f"{resp.status_code} {url}")
        elif canonical is None or canonical["href"] != url:
            wrong.append(f"canonical elsewhere {url}")
        elif soup.select_one('meta[name="robots"]'):
            wrong.append(f"noindex {url}")
    assert wrong == []


@pytest.mark.parametrize("home", [False, True])
@pytest.mark.parametrize(
    "seo", [{}, {"noindex": True}, {"canonical_url": "https://other.example/x/"}]
)
def test_real_page_at_the_archive_address_wins(
    client: FlaskClient, db_session: Session, site: Site, home: bool, seo: dict[str, Any]
) -> None:
    index = db_session.query(Page).filter_by(slug="writing").one()
    if home:
        site.home_page_id = index.id
    _page(db_session, site, "archive", None if home else index.id, **seo)
    db_session.commit()
    _assert_sitemap_agrees(client)


def test_real_page_at_a_tag_address_wins(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    index = db_session.query(Page).filter_by(slug="writing").one()
    parent = _page(db_session, site, "tag", index.id)
    _page(db_session, site, "py", parent.id, noindex=True)
    db_session.commit()
    _assert_sitemap_agrees(client)


def test_tag_segment_archive_does_not_advertise_dead_years(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    site.extra_settings = {"tag_segment": "archive"}
    db_session.commit()
    _assert_sitemap_agrees(client)


def test_wordpress_percent_encoded_tag_is_reachable(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    raw = {"slug": "%e6%97%a5%e6%9c%ac", "name": "日本"}  # as WXR's wp:tag_slug has it
    lookup = wp_tags(db_session, {"tags": [raw], "categories": []}, site.id)
    db_session.query(Post).one().tags = list(lookup.values())
    db_session.commit()
    soup = BeautifulSoup(client.get("/writing/a/", headers=HOST).data, "html.parser")
    link = soup.select_one('a[rel="tag"]')
    assert link is not None and link.text == "日本"
    assert client.get(urlsplit(str(link["href"])).path, headers=HOST).status_code == 200
    _assert_sitemap_agrees(client)


def test_ghost_internal_tag_is_not_published(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    raw = {
        "id": "1",
        "slug": "hash-newsletter-q3",
        "name": "#newsletter-q3",
        "visibility": "internal",
    }
    lookup = ghost_tags(db_session, {"tags": [raw]}, site.id)
    db_session.query(Post).one().tags = list(lookup.values())
    db_session.commit()
    soup = BeautifulSoup(client.get("/writing/a/", headers=HOST).data, "html.parser")
    assert [a.text for a in soup.select('a[rel="tag"]')] == []
    assert "hash-newsletter-q3" not in client.get("/sitemap.xml", headers=HOST).text


def test_retag_reaches_if_modified_since_client(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    first = client.get("/writing/a/", headers=HOST)
    db_session.query(Tag).one().label = "Python"
    db_session.commit()
    resp = client.get(
        "/writing/a/", headers={**HOST, "If-Modified-Since": first.headers["Last-Modified"]}
    )
    assert resp.status_code == 200


def test_index_does_not_link_to_an_empty_archive(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    db_session.query(Post).one().published_at = None
    db_session.commit()
    archive = BeautifulSoup(client.get("/writing/archive/", headers=HOST).data, "html.parser")
    assert archive.select_one('meta[name="robots"]') is not None
    index = BeautifulSoup(client.get("/writing/", headers=HOST).data, "html.parser")
    assert index.select_one(".archive-link") is None


@pytest.mark.parametrize("segment", ["archive", "page"])
def test_tag_segment_cannot_shadow_archive_or_pagination(site: Site, segment: str) -> None:
    site.extra_settings = {"tag_segment": segment}
    assert tag_url_for(site, "2026") == "/writing/tag/2026/"


def test_ghost_internal_tag_page_is_noindex(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    tag = db_session.query(Tag).one()
    tag.slug, tag.label = "hash-news", "#news"
    db_session.commit()
    resp = client.get("/writing/tag/hash-news/", headers=HOST)
    robots = BeautifulSoup(resp.data, "html.parser").select_one('meta[name="robots"]')
    assert robots is not None and robots["content"] == "noindex"


def test_undated_post_adds_no_archive_entry(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    db_session.query(Post).one().published_at = None
    db_session.commit()
    assert "/archive/" not in client.get("/sitemap.xml", headers=HOST).text
    _assert_sitemap_agrees(client)


def test_archive_link_survives_when_every_post_is_pinned(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    db_session.query(Post).one().is_pinned = True
    db_session.commit()
    index = BeautifulSoup(client.get("/writing/", headers=HOST).data, "html.parser")
    assert index.select_one(".archive-link a") is not None


def test_slug_only_rename_reaches_cached_post_pages(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    first = client.get("/writing/a/", headers=HOST)
    db_session.query(Tag).one().slug = "python"
    db_session.commit()
    resp = client.get("/writing/a/", headers={**HOST, "If-None-Match": first.headers["ETag"]})
    assert resp.status_code == 200
    assert "/writing/tag/python/" in resp.text


def test_tag_label_is_escaped(client: FlaskClient, db_session: Session, site: Site) -> None:
    label = '<b>"&'
    db_session.query(Tag).one().label = label
    db_session.commit()
    for path in ("/writing/a/", "/writing/tag/py/"):
        resp = client.get(path, headers=HOST)
        assert "<b>" not in resp.text, path
        assert label in BeautifulSoup(resp.data, "html.parser").text, path


def test_sitemap_queries_do_not_grow_with_tags(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    """Under a nested index each address walks the page tree."""
    index = db_session.query(Page).filter_by(slug="writing").one()
    index.parent_id = _page(db_session, site, "section", None).id
    db_session.commit()

    def queries() -> int:
        seen: list[str] = []

        def count(*args: Any) -> None:
            seen.append(args[2])

        engine = db_session.get_bind()
        event.listen(engine, "before_cursor_execute", count)
        try:
            text = client.get("/sitemap.xml", headers=HOST).text
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert "/section/writing/tag/py/" in text
        return len(seen)

    before = queries()
    post = db_session.query(Post).one()
    post.tags += [Tag(site_id=site.id, slug=f"t{n}", label=f"T{n}") for n in range(20)]
    db_session.commit()
    assert queries() == before


def test_renaming_an_encoded_tag_redirects_its_old_address(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    tag = db_session.query(Tag).one()
    tag.slug = "%e6%97%a5"
    db_session.commit()
    old = tag_url_for(site, tag.slug)
    assert old is not None and client.get(old, headers=HOST).status_code == 200
    _redirect_tag_url(db_session, site, tag.slug, "nihon")
    tag.slug = "nihon"
    db_session.commit()
    resp = client.get(old, headers=HOST)
    assert (resp.status_code, resp.headers["Location"]) == (301, "/writing/tag/nihon/")


def test_hash_label_typed_in_bragi_is_not_internal(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    db_session.query(Tag).one().label = "#python"
    db_session.commit()
    soup = BeautifulSoup(client.get("/writing/a/", headers=HOST).data, "html.parser")
    assert [a.text for a in soup.select('a[rel="tag"]')] == ["#python"]
