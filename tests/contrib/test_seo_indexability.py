"""Page heads, the sitemap and search must agree on what is indexable, and where.

The canonical tag is an assertion and the sitemap entry is another; each
theme's rendered head is compared with `/sitemap.xml` so they cannot drift.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Iterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.orm import Session, sessionmaker

from bragi.api import SearchHit, SearchResults
from bragi.apps.delivery import create_delivery_app
from bragi.contrib.search.backend import (
    index_page_in_session,
    index_post_in_session,
    invalidate_search_total_cache,
)
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.seo import indexable_url
from tests.conftest import make_test_site, seed_blog_index
from tests.contrib.test_themes_in_tree import IN_TREE_THEMES

BASE = "https://blog.example.com"
HOST = {"Host": "blog.example.com"}

# Every published URL on the fixture site, mapped to the address that may be
# advertised for it (None: must stay out of the sitemap).
ADVERTISED: dict[str, str | None] = {
    "/": f"{BASE}/",
    "/about/": f"{BASE}/about/",
    "/about/team/": f"{BASE}/about/team/",
    "/hidden-page/": None,
    "/writing/": f"{BASE}/writing/",
    "/writing/archive/": f"{BASE}/writing/archive/",
    "/writing/archive/2026/": f"{BASE}/writing/archive/2026/",
    "/writing/archive/2026/03/": f"{BASE}/writing/archive/2026/03/",
    "/writing/2026/plain/": f"{BASE}/writing/2026/plain/",
    "/writing/2026/hidden/": None,
    "/writing/2026/syndicated/": None,
    "/writing/2026/duplicate/": None,
    # An override naming the post's own address without the slash is still
    # self-canonical; the tag and the sitemap both use the real address.
    "/writing/2026/selfish/": f"{BASE}/writing/2026/selfish/",
}


@pytest.fixture(params=[slug for slug, _label in IN_TREE_THEMES])
def client(
    request: pytest.FixtureRequest,
    patched_session_locals: sessionmaker[Session],
    db_session: Session,
) -> Iterator[FlaskClient]:
    invalidate_search_total_cache()
    site = make_test_site(
        db_session,
        slug="blog",
        hostname="blog.example.com",
        title="Blog",
        locale="nl",
        canonical_url=f"{BASE}/",
        theme=request.param,
    )

    def page(slug: str, **kw: Any) -> Page:
        row = Page(
            site_id=site.id,
            slug=slug,
            title=f"Page {slug}",
            body_markdown="zebra",
            body_html="<p>zebra</p>",
            body_excerpt="zebra",
            author_id=site.owner_user_id,
            status=PageStatus.PUBLISHED,
            **kw,
        )
        db_session.add(row)
        db_session.flush()
        index_page_in_session(db_session, row)
        return row

    site.home_page_id = page("home").id
    about = page("about")
    page("team", parent_id=about.id)
    page("hidden-page", noindex=True)
    # Not /posts/, and dated: a guessed `/posts/<slug>/` cannot pass.
    index = seed_blog_index(db_session, site, slug="writing", commit=False)
    index.extra_settings = {"permalink_style": "year"}
    # Blog indexes always self-canonicalize, so a stored override is ignored.
    index.canonical_url = "https://elsewhere.example/blog/"
    assert index.kind == PageKind.POST_INDEX

    for slug, kw in {
        "plain": {},
        "hidden": {"noindex": True},
        "syndicated": {"canonical_url": "https://elsewhere.example/x/"},
        "duplicate": {"canonical_url": f"{BASE}/about/"},
        "selfish": {"canonical_url": f"{BASE}/writing/2026/selfish"},
    }.items():
        post = Post(
            site_id=site.id,
            slug=slug,
            title=f"Post {slug}",
            body_markdown="zebra",
            body_html="<p>zebra</p>",
            body_excerpt="zebra",
            author_id=site.owner_user_id,
            status=PostStatus.PUBLISHED,
            published_at=datetime(2026, 3, 9),
            **kw,
        )
        db_session.add(post)
        db_session.flush()
        index_post_in_session(db_session, post)
    db_session.commit()

    app: Flask = create_delivery_app()
    yield app.test_client()


def _head(client: FlaskClient, path: str) -> tuple[str | None, bool]:
    """(canonical href, noindex) from the rendered page."""
    resp = client.get(path, headers=HOST)
    assert resp.status_code == 200, path
    soup = BeautifulSoup(resp.data, "html.parser")
    canonical = soup.select_one('link[rel="canonical"]')
    robots = soup.select_one('meta[name="robots"]')
    return (
        str(canonical["href"]) if canonical else None,
        robots is not None and "noindex" in str(robots["content"]).split(","),
    )


def test_sitemap_lists_exactly_the_self_canonical_indexable_pages(client: FlaskClient) -> None:
    tree = ElementTree.fromstring(client.get("/sitemap.xml", headers=HOST).data)
    locs = [e.text for e in tree.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    assert len(locs) == len(set(locs))
    assert set(locs) == {url for url in ADVERTISED.values() if url}

    for path, advertised in ADVERTISED.items():
        canonical, noindex = _head(client, path)
        if advertised is None:
            assert noindex or canonical != f"{BASE}{path}", path
        else:
            assert (canonical, noindex) == (advertised, False), path


def test_search_hits_link_to_live_pages(client: FlaskClient) -> None:
    resp = client.get("/search?q=zebra", headers=HOST)
    soup = BeautifulSoup(resp.data, "html.parser")
    hrefs = {str(a["href"]) for a in soup.select("#search-results li a")}
    # The blog index and its archive have no body to match; everything else does.
    listings = {path for path in ADVERTISED if path == "/writing/" or "/archive/" in path}
    assert len(listings) == 4
    assert hrefs == set(ADVERTISED) - listings
    for href in hrefs:
        assert client.get(href, headers=HOST).status_code == 200, href


@pytest.mark.parametrize("path", ["/search", "/search?q=zebra"])
def test_search_page_keeps_site_chrome_and_stays_out_of_indexes(
    client: FlaskClient, path: str
) -> None:
    soup = BeautifulSoup(client.get(path, headers=HOST).data, "html.parser")
    assert soup.html is not None
    assert soup.html["lang"] == "nl"
    brand = soup.select_one("header.site a.brand")
    assert brand is not None and brand.text == "Blog"
    assert soup.select_one("nav.site-nav") is not None
    robots = soup.select_one('meta[name="robots"]')
    assert robots is not None and robots["content"] == "noindex"


def _site(canonical_url: str = BASE) -> Any:
    return SimpleNamespace(canonical_url=canonical_url, base_url=canonical_url.rstrip("/"))


def test_indexable_url_accepts_third_party_models_without_seo_fields() -> None:
    assert indexable_url(item=object(), site=_site(), public_path="/r/1/") == f"{BASE}/r/1/"


def test_indexable_url_needs_an_absolute_public_address() -> None:
    assert indexable_url(item=object(), site=_site(""), public_path="/r/1/") is None
    assert indexable_url(item=object(), site=_site(), public_path=None) is None


def _about_page(db: Session, *, site_url: str = BASE, override: str | None = None) -> Page:
    site = make_test_site(
        db, slug="blog", hostname="blog.example.com", title="Blog", canonical_url=site_url
    )
    row = Page(
        site_id=site.id,
        slug="about",
        title="About",
        body_markdown="",
        body_html="",
        body_excerpt="",
        author_id=site.owner_user_id,
        status=PageStatus.PUBLISHED,
        canonical_url=override,
    )
    db.add(row)
    db.commit()
    return row


@pytest.mark.parametrize(
    ("site_url", "override", "count"),
    [
        (BASE, "https://Blog.Example.com/about/", 1),
        ("https://Blog.Example.com", f"{BASE}/about/", 1),
        (BASE, "HTTPS://blog.example.com/about/", 1),
        (BASE, f"{BASE}:443/about/", 1),
        (BASE, f"{BASE}/about/#top", 1),
        (BASE, "https://user:secret@blog.example.com/about/", 1),
        (BASE, f" {BASE}/about/", 1),
        # The Ghost importer does not validate canonicals.
        (BASE, f"\x01{BASE}/about/", 1),
        # Different resources, or not an address at all.
        (BASE, "http://blog.example.com/about/", 0),
        (BASE, "http://blog.example.com:443/about/", 0),
        (BASE, f"{BASE}:8443/about/", 0),
        (BASE, f"{BASE}/about/?page=2", 0),
        (BASE, f"{BASE}/About/", 0),
        (BASE, f"{BASE}:bad/about/", 0),
    ],
)
def test_equivalent_self_canonical_stays_in_sitemap(
    patched_session_locals: sessionmaker[Session],
    db_session: Session,
    site_url: str,
    override: str,
    count: int,
) -> None:
    _about_page(db_session, site_url=site_url, override=override)
    client = create_delivery_app().test_client()
    tree = ElementTree.fromstring(client.get("/sitemap.xml", headers=HOST).data)
    locs = [e.text for e in tree.iter("{http://www.sitemaps.org/schemas/sitemap/0.9}loc")]
    # Never the operator's raw text: always the address itself, or nothing.
    assert locs == [f"{site_url}/about/"] * count
    if count:
        assert _head(client, "/about/") == (f"{site_url}/about/", False)


def test_unresolvable_hits_do_not_break_search(
    patched_session_locals: sessionmaker[Session],
    db_session: Session,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = _about_page(db_session)
    row_id, site_id = row.id, row.site_id
    app = create_delivery_app()
    registry = app.extensions["registry"]

    def broken(_item: Any) -> str:
        raise RuntimeError("plugin bug")

    recipe = dataclasses.replace(registry.content_type("page"), name="recipe", url_for=broken)
    real = registry.content_type
    monkeypatch.setattr(registry, "content_type", lambda n: recipe if n == "recipe" else real(n))
    hits = [
        SearchHit(
            scope=scope,
            entity_id=entity_id,
            site_id=site_id,
            title=title,
            slug="about",
            snippet="",
            score=0.0,
        )
        for scope, entity_id, title in (
            ("recipe", row_id, "raises"),
            ("unregistered", row_id, "no type"),
            ("page", row_id + 999, "row gone"),
            ("page", row_id, "fine"),
        )
    ]
    backend = dataclasses.replace(
        registry.search_backend(),
        search=lambda _sid, q, p, n: SearchResults(
            hits=hits, total=len(hits), page=p, page_size=n, query=q
        ),
    )
    monkeypatch.setattr(registry, "search_backend", lambda: backend)
    app.config["PROPAGATE_EXCEPTIONS"] = False
    resp = app.test_client().get("/search?q=x", headers=HOST)
    assert resp.status_code == 200
    links = BeautifulSoup(resp.data, "html.parser").select("#search-results li a")
    assert [(a.text.strip(), a.get("href")) for a in links] == [
        ("raises", None),
        ("no type", None),
        ("row gone", None),
        ("fine", "/about/"),
    ]
