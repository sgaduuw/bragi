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
from bragi.contrib.post.admin import _resolve_tags_from_csv
from bragi.contrib.tags_admin.admin import _redirect_tag_url
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.redirects import upsert_redirect
from bragi.core.url import post_index_page_for, post_url_for, tag_url_for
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
    db_session.query(Tag).one().label = "Python"
    db_session.commit()
    resp = client.get(
        "/writing/a/", headers={**HOST, "If-Modified-Since": "Fri, 01 Jan 2100 00:00:00 GMT"}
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


def _locs(client: FlaskClient) -> str:
    return client.get("/sitemap.xml", headers=HOST).text


@pytest.mark.parametrize("claim", ["post", "draft_parent"])
def test_unserved_noindex_claim_does_not_hide_live_listing(
    client: FlaskClient, db_session: Session, site: Site, claim: str
) -> None:
    index = db_session.query(Page).filter_by(slug="writing").one()
    if claim == "post":
        src = db_session.query(Post).one()
        db_session.add(
            Post(
                site_id=site.id,
                slug="archive",
                title="z",
                body_markdown="",
                body_html="",
                body_excerpt="",
                author_id=site.owner_user_id,
                status="published",
                published_at=src.published_at,
                noindex=True,
            )
        )
        path = "/writing/archive/"
    else:
        parent = _page(db_session, site, "tag", index.id)
        parent.status = "draft"
        _page(db_session, site, "py", parent.id, noindex=True)
        path = "/writing/tag/py/"
    db_session.commit()
    soup = BeautifulSoup(client.get(path, headers=HOST).data, "html.parser")
    assert soup.select_one('meta[property="og:type"]')["content"] == "website"
    assert soup.select_one('meta[name="robots"]') is None
    assert f"<loc>{BASE}{path}</loc>" in _locs(client)


def test_home_page_at_the_archive_address(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    index = db_session.query(Page).filter_by(slug="writing").one()
    site.home_page_id = _page(db_session, site, "archive", index.id).id
    db_session.commit()
    _assert_sitemap_agrees(client)


@pytest.mark.parametrize("slug", ["%e6%97%a5", "category:tech", "日本"])
def test_redirect_chain_through_encoded_tag_is_one_hop(
    client: FlaskClient, db_session: Session, site: Site, slug: str
) -> None:
    tag = db_session.query(Tag).one()
    _redirect_tag_url(db_session, site, "old", slug)
    tag.slug = slug
    db_session.commit()
    resp = client.get("/writing/tag/old/", headers=HOST)
    assert resp.status_code == 301
    assert client.get(resp.headers["Location"], headers=HOST).status_code == 200
    _redirect_tag_url(db_session, site, slug, "final")
    tag.slug = "final"
    db_session.commit()
    resp = client.get("/writing/tag/old/", headers=HOST)
    assert resp.headers["Location"] == "/writing/tag/final/"


@pytest.mark.parametrize("slug", ["category:tech", "日本", "%e6%97%a5", "py"])
def test_tag_feed_addresses(
    client: FlaskClient, db_session: Session, site: Site, slug: str
) -> None:
    db_session.query(Tag).one().slug = slug
    db_session.commit()
    path = tag_url_for(site, slug)
    page = BeautifulSoup(client.get(path, headers=HOST).data, "html.parser")
    feeds = [a["href"] for a in page.select('link[type="application/atom+xml"]')]
    assert feeds[1] == path + "feed.xml"
    r = client.get(feeds[1], headers=HOST)
    assert r.status_code == 200
    x = BeautifulSoup(r.data, "html.parser")
    assert x.find("id").text == BASE + path
    assert {link["href"] for link in x.find("feed").find_all("link", recursive=False)} == {
        BASE + path,
        BASE + path + "feed.xml",
    }


def test_category_tag_feed_id_is_unchanged(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    db_session.query(Tag).one().slug = "category:tech"
    db_session.commit()
    x = BeautifulSoup(
        client.get("/writing/tag/category:tech/feed.xml", headers=HOST).data, "html.parser"
    )
    assert x.find("id").text == f"{BASE}/writing/tag/category:tech/"


def test_cached_index_survives_closed_session(
    client: FlaskClient, site: Site, db_session_factory: Any
) -> None:
    with client.application.test_request_context():
        with db_session_factory() as db:
            tag_url_for(site, "x", db=db)
        assert post_index_page_for(site).extra_settings is not None
        assert tag_url_for(site, "x") == "/writing/tag/x/"


def test_loop_through_encoded_target_is_caught(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    for source, target in (
        ("/writing/tag/x/", "/writing/tag/%E6%97%A5/"),
        ("/writing/tag/日/", "/writing/tag/x/"),
    ):
        # By hand: a circle that edits left behind looks the same as no rule.
        upsert_redirect(
            db_session,
            site_id=site.id,
            source_path=source,
            target=target,
            match_type="exact",
            source="manual",
        )
    db_session.commit()
    assert client.get("/writing/tag/x/", headers=HOST).status_code == 500


def test_post_at_the_archive_address_is_listed_once(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    db_session.query(Post).one().slug = "archive"
    db_session.commit()
    assert _locs(client).count(f"<loc>{BASE}/writing/archive/</loc>") == 1


def test_label_shared_by_two_tags_keeps_the_one_on_the_post(
    db_session: Session, site: Site
) -> None:
    current = Tag(site_id=site.id, slug="category:py", label="Py")
    db_session.add(current)
    db_session.flush()

    def slugs(raw: str, now: list[Tag]) -> list[str]:
        return [tag.slug for tag in _resolve_tags_from_csv(db_session, raw, site.id, now)]

    assert slugs("Py", [current]) == ["category:py"]
    # A repeated label must not pull in the namesake.
    assert slugs("Py, Py", [current]) == ["category:py"]
    # Otherwise the tag bragi itself would have made for that label.
    assert slugs("Py", []) == ["py"]
    # Its own slug beats an older namesake, and an exact label beats a slug match
    # even for a tag already on the post.
    older = Tag(site_id=site.id, slug="category:go", label="Go")
    db_session.add(older)
    db_session.flush()
    golang = Tag(site_id=site.id, slug="go", label="Golang")
    db_session.add(golang)
    db_session.flush()
    assert slugs("Go", [golang]) == ["category:go"]
    golang.label = "Go"
    db_session.flush()
    assert slugs("Go", []) == ["go"]
    # Another spelling still finds the tag by slug, once.
    assert slugs("PY, py, , !!!, New", []) == ["py", "new"]


def test_post_with_same_named_tag_and_category_keeps_both(db_session: Session, site: Site) -> None:
    raw = {"slug": "news", "name": "News"}
    tags = list(wp_tags(db_session, {"tags": [raw], "categories": [raw]}, site.id).values())
    assert {t.slug for t in tags} == {"news", "category:news"}
    kept = _resolve_tags_from_csv(db_session, "News, News", site.id, tags)
    assert {t.slug for t in kept} == {"news", "category:news"}


def test_renamed_percent_encoded_post_keeps_its_import_redirect(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    """/archives/7/ (import) -> /writing/%e6%97%a5/ (raw slug) -> /writing/nihon/ (slug change)."""
    post = db_session.query(Post).one()
    old = post_url_for(site, "%e6%97%a5", db=db_session)
    new = post_url_for(site, "nihon", db=db_session)
    assert old and new
    post.slug = "nihon"
    for s, t in (("/archives/7/", old), (old, new)):
        upsert_redirect(db_session, site_id=site.id, source_path=s, target=t, match_type="exact")
    db_session.commit()
    resp = client.get("/archives/7/", headers=HOST, follow_redirects=True)
    assert resp.status_code == 200


@pytest.mark.parametrize("noindex", [True, False])
def test_unicode_page_at_tag_address(
    client: FlaskClient, db_session: Session, site: Site, noindex: bool
) -> None:
    index = db_session.query(Page).filter_by(slug="writing").one()
    parent = _page(db_session, site, "tag", index.id)
    _page(db_session, site, "日本", parent.id, noindex=noindex)
    db_session.query(Tag).one().slug = "日本"
    db_session.commit()
    _assert_sitemap_agrees(client)


@pytest.mark.parametrize(
    ("rules", "path", "expect"),
    [
        ([("/a/", "/b/?q=%2Fx#f", "exact")], "/a/", (301, "/b/?q=%2Fx#f")),
        (
            [("/a/", "https://x.example/%E6/?u=%2Fa%2F", "exact")],
            "/a/",
            (301, "https://x.example/%E6/?u=%2Fa%2F"),
        ),
        ([("/a/", "/b%zz/", "exact")], "/a/", (301, None)),
        ([("/a/", "/x%2Fy/", "exact"), ("/x/y/", "/c/", "exact")], "/a/", (301, "/c/")),
        ([("/a/", "/n%2525/", "exact"), ("/n%25/", "/c/", "exact")], "/a/", (301, "/c/")),
        (
            [("/old/", "/new/", "prefix"), ("/new/日/", "/c/", "exact")],
            "/old/%E6%97%A5/",
            (301, "/c/"),
        ),
        (
            [("/old/", "/new/", "prefix"), ("/new/a b/", "/c/", "exact")],
            "/old/a%20b/",
            (301, "/c/"),
        ),
        (
            [(r"/r/(.*)/", r"/q/\1/", "regex"), ("/q/日/", "/c/", "exact")],
            "/r/%E6%97%A5/",
            (301, "/c/"),
        ),
        ([("/a/", "/%E6/", "exact")], "/a/", (301, "/%E6/")),
        ([("/p q/", "/p%20q/", "exact")], "/p%20q/", (500, None)),
        ([("/p%20q/", "/p%20q/", "exact")], "/p%2520q/", (301, "/p%20q/")),
    ],
)
def test_redirect_targets_are_matched_decoded_and_sent_verbatim(
    client: FlaskClient,
    db_session: Session,
    site: Site,
    rules: list[tuple[str, str, str]],
    path: str,
    expect: tuple[int, str | None],
) -> None:
    for s, t, m in rules:
        upsert_redirect(
            db_session, site_id=site.id, source_path=s, target=t, match_type=m, source="manual"
        )
    db_session.commit()
    r = client.get(path, headers=HOST)
    assert r.status_code == expect[0]
    if expect[1]:
        assert r.headers["Location"] == expect[1]


def test_other_site_label_not_matched(db_session: Session, site: Site) -> None:
    other = Site(slug="o", hostname="o.example.com", title="O", owner_user_id=site.owner_user_id)
    other.canonical_url = ""
    db_session.add(other)
    db_session.flush()
    db_session.add(Tag(site_id=other.id, slug="z", label="Zed"))
    db_session.flush()
    got = _resolve_tags_from_csv(db_session, "Zed", site.id, [])
    assert [(t.site_id, t.slug) for t in got] == [(site.id, "zed")]
