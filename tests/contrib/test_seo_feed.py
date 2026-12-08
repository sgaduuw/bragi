"""Tests for the Atom feed (#5).

Covers:
- /feed.xml renders valid Atom 1.0.
- Only published posts appear.
- Per-site isolation.
- Cap at the per-site `feed_entry_limit` (default FEED_ENTRY_LIMIT, 0 = no limit).
- Author display name lands in the <author><name> field.
- The feed parses with stdlib's ElementTree (sanity for XML well-formedness).
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from flask import Flask
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.contrib.seo.feed import FEED_ENTRY_LIMIT
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.user import User
from tests.conftest import seed_blog_index

ATOM_NS = "{http://www.w3.org/2005/Atom}"


@pytest.fixture
def delivery_app(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    patched_session_locals: sessionmaker[Session],
) -> Iterator[Flask]:
    author = User(email="ada@example.com", display_name="Ada Lovelace", is_active=True)
    db_session.add(author)
    db_session.flush()
    site = Site(
        slug="blog",
        hostname="blog.example.com",
        title="Blog Title",
        canonical_url="https://blog.example.com",
        owner_user_id=author.id,
    )
    other = Site(
        slug="other",
        hostname="other.example.com",
        title="Other",
        canonical_url="https://other.example.com",
        owner_user_id=author.id,
    )
    db_session.add_all([site, other])
    db_session.flush()
    seed_blog_index(db_session, site, commit=False)
    seed_blog_index(db_session, other, commit=False)

    base_dt = datetime(2026, 5, 14, 12, 0, 0, tzinfo=UTC)
    db_session.add_all(
        [
            Post(
                site_id=site.id,
                slug="post-a",
                title="Post A",
                body_markdown="A body",
                body_html="<p>A body</p>",
                body_excerpt="A excerpt",
                author_id=author.id,
                status=PostStatus.PUBLISHED,
                published_at=base_dt - timedelta(days=2),
            ),
            Post(
                site_id=site.id,
                slug="post-b",
                title="Post B",
                body_markdown="B body",
                body_html="<p>B body</p>",
                body_excerpt="B excerpt",
                author_id=author.id,
                status=PostStatus.PUBLISHED,
                published_at=base_dt - timedelta(days=1),
            ),
            Post(
                site_id=site.id,
                slug="draft",
                title="Hidden draft",
                body_markdown="hidden",
                body_html="<p>hidden</p>",
                body_excerpt="hidden",
                author_id=author.id,
                status=PostStatus.DRAFT,
            ),
            Post(
                site_id=other.id,
                slug="other-post",
                title="From other site",
                body_markdown="o",
                body_html="<p>o</p>",
                body_excerpt="o",
                author_id=author.id,
                status=PostStatus.PUBLISHED,
                published_at=base_dt,
            ),
        ]
    )
    db_session.commit()

    yield create_delivery_app()


def test_feed_xml_returns_atom_content_type(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    assert resp.status_code == 200
    assert resp.headers["Content-Type"].startswith("application/atom+xml")


def test_feed_xml_is_well_formed_atom(delivery_app: Flask) -> None:
    """The body parses as XML and is shaped as an Atom feed."""
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    root = ET.fromstring(resp.data)
    assert root.tag == f"{ATOM_NS}feed"
    title = root.find(f"{ATOM_NS}title")
    assert title is not None and title.text == "Blog Title"


def test_feed_xml_lists_only_published(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    root = ET.fromstring(resp.data)
    entries = root.findall(f"{ATOM_NS}entry")
    titles = {e.find(f"{ATOM_NS}title").text for e in entries}  # type: ignore[union-attr]
    assert "Post A" in titles
    assert "Post B" in titles
    assert "Hidden draft" not in titles
    # Other site's published post must not leak.
    assert "From other site" not in titles


def test_feed_xml_orders_newest_first(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    root = ET.fromstring(resp.data)
    entries = root.findall(f"{ATOM_NS}entry")
    titles = [e.find(f"{ATOM_NS}title").text for e in entries]  # type: ignore[union-attr]
    # B is more recent than A.
    assert titles == ["Post B", "Post A"]


def test_feed_xml_entry_has_author_name(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    root = ET.fromstring(resp.data)
    first = root.find(f"{ATOM_NS}entry")
    assert first is not None
    author = first.find(f"{ATOM_NS}author/{ATOM_NS}name")
    assert author is not None
    assert author.text == "Ada Lovelace"


def test_feed_xml_entry_carries_html_content(delivery_app: Flask) -> None:
    """Entry content is wrapped in CDATA, with type=html."""
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    body = resp.data.decode()
    assert "<![CDATA[<p>B body</p>]]>" in body
    assert 'type="html"' in body


def test_feed_xml_per_site_isolation(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "other.example.com"})
    root = ET.fromstring(resp.data)
    entries = root.findall(f"{ATOM_NS}entry")
    titles = {e.find(f"{ATOM_NS}title").text for e in entries}  # type: ignore[union-attr]
    assert "From other site" in titles
    assert "Post A" not in titles


def test_feed_xml_unknown_host_404s(delivery_app: Flask) -> None:
    resp = delivery_app.test_client().get("/feed.xml", headers={"Host": "nope.example.com"})
    assert resp.status_code == 404


def _seed_bulk_posts(
    db_session_factory: sessionmaker[Session], count: int, **settings: object
) -> None:
    """Add `count` published posts to the blog site, newest last, and set its extra_settings."""
    with db_session_factory() as db:
        site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
        author = db.execute(select(User).where(User.email == "ada@example.com")).scalar_one()
        site.extra_settings = {**site.extra_settings, **settings}
        base = datetime(2026, 5, 14, tzinfo=UTC)
        for i in range(count):
            db.add(
                Post(
                    site_id=site.id,
                    slug=f"bulk-{i}",
                    title=f"Bulk {i}",
                    body_markdown=str(i),
                    body_html=f"<p>{i}</p>",
                    body_excerpt=str(i),
                    author_id=author.id,
                    status=PostStatus.PUBLISHED,
                    published_at=base + timedelta(seconds=i),
                )
            )
        db.commit()


def _feed_titles(app: Flask) -> list[str]:
    resp = app.test_client().get("/feed.xml", headers={"Host": "blog.example.com"})
    root = ET.fromstring(resp.data)
    return [e.findtext(f"{ATOM_NS}title") or "" for e in root.findall(f"{ATOM_NS}entry")]


def test_feed_caps_at_limit(
    delivery_app: Flask,
    db_session_factory: sessionmaker[Session],
) -> None:
    """Default site: more than FEED_ENTRY_LIMIT posts, the feed shows exactly that many."""
    _seed_bulk_posts(db_session_factory, FEED_ENTRY_LIMIT + 5)
    assert len(_feed_titles(delivery_app)) == FEED_ENTRY_LIMIT


def test_feed_limit_zero_lists_every_published_post_newest_first(
    delivery_app: Flask,
    db_session_factory: sessionmaker[Session],
) -> None:
    n = FEED_ENTRY_LIMIT + 5
    _seed_bulk_posts(db_session_factory, n, feed_entry_limit=0)
    titles = _feed_titles(delivery_app)
    # The fixture adds two older published posts (A and B) to the same site.
    assert len(titles) == n + 2
    assert titles[0] == f"Bulk {n - 1}"
    assert titles[-1] == "Post A"


def test_feed_limit_n_lists_n_entries(
    delivery_app: Flask,
    db_session_factory: sessionmaker[Session],
) -> None:
    _seed_bulk_posts(db_session_factory, 10, feed_entry_limit=3)
    assert _feed_titles(delivery_app) == ["Bulk 9", "Bulk 8", "Bulk 7"]


@pytest.mark.parametrize("bad", ["abc", -5, None])
def test_feed_limit_bad_stored_value_falls_back_to_default(
    delivery_app: Flask,
    db_session_factory: sessionmaker[Session],
    bad: object,
) -> None:
    """A hand-edited extra_settings value must not 500 the feed or lift the cap."""
    _seed_bulk_posts(db_session_factory, FEED_ENTRY_LIMIT + 5, feed_entry_limit=bad)
    assert len(_feed_titles(delivery_app)) == FEED_ENTRY_LIMIT


def test_seo_plugin_registers_feed_entry_limit() -> None:
    from bragi.contrib.seo.plugin import _register_feed_entry_limit

    s = _register_feed_entry_limit()
    assert s.key == "feed_entry_limit"
    assert s.default == FEED_ENTRY_LIMIT
    adapter = TypeAdapter(s.type)
    assert adapter.validate_python(0) == 0
    with pytest.raises(ValidationError):
        adapter.validate_python(-1)
