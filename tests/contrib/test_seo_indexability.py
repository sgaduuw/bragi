"""Page heads, the sitemap and search must agree on what is indexable, and where.

The canonical tag is an assertion and the sitemap entry is another; each
theme's rendered head is compared with `/sitemap.xml` so they cannot drift.
"""

from __future__ import annotations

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
    "/writing/2026/plain/": f"{BASE}/writing/2026/plain/",
    "/writing/2026/hidden/": None,
    "/writing/2026/syndicated/": None,
    "/writing/2026/duplicate/": None,
    # An override naming the post's own address without the slash is still
    # self-canonical; the sitemap must repeat the tag's exact spelling.
    "/writing/2026/selfish/": f"{BASE}/writing/2026/selfish",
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
    # The blog index has no body to match; everything else does.
    assert hrefs == set(ADVERTISED) - {"/writing/"}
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
