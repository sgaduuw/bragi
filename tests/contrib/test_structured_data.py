"""Structured data on delivery pages: dates, post image and author, resume jobs."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from bs4 import BeautifulSoup, Tag
from flask.testing import FlaskClient
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.models.attachment import Attachment
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag as PostTag
from bragi.core.models.user import User
from tests.conftest import seed_blog_index

BASE = "https://blog.example.com"
PUBLISHED = datetime(2026, 5, 14, 12, 0)
HOST = {"Host": "blog.example.com"}


@pytest.fixture
def site(db_session: Session) -> Site:
    author = User(email="ada@example.com", display_name="Ada", is_active=True)
    db_session.add(author)
    db_session.flush()
    site = Site(
        slug="blog",
        hostname="blog.example.com",
        title="Blog",
        canonical_url=BASE,
        owner_user_id=author.id,
    )
    db_session.add(site)
    db_session.flush()
    seed_blog_index(db_session, site, commit=False)
    for i, slug in enumerate(("one", "two")):
        db_session.add(
            Post(
                site_id=site.id,
                slug=slug,
                title=slug,
                body_markdown="hi",
                body_html="<p>hi</p>",
                body_excerpt="hi",
                author_id=author.id,
                status=PostStatus.PUBLISHED,
                published_at=PUBLISHED - timedelta(days=i),
                updated_at=PUBLISHED + timedelta(days=3),
                tags=[PostTag(site_id=site.id, slug="py", label="py")] if not i else [],
            )
        )
    db_session.commit()
    return site


@pytest.fixture
def client(site: Site, patched_session_locals: sessionmaker[Session]) -> Iterator[FlaskClient]:
    yield create_delivery_app().test_client()


def _page(db: Session, site: Site, slug: str, kind: str, **fields: Any) -> Page:
    page = Page(
        site_id=site.id,
        slug=slug,
        title=slug,
        body_markdown="",
        body_html="",
        body_excerpt="",
        kind=kind,
        status=PageStatus.PUBLISHED,
        author_id=site.owner_user_id,
        **fields,
    )
    db.add(page)
    db.commit()
    return page


def _soup(client: FlaskClient, path: str) -> BeautifulSoup:
    resp = client.get(path, headers=HOST)
    assert resp.status_code == 200, path
    return BeautifulSoup(resp.data, "html.parser")


def _jsonld(soup: BeautifulSoup) -> dict[str, Any]:
    script = soup.find("script", type="application/ld+json")
    assert isinstance(script, Tag)
    data: dict[str, Any] = json.loads(script.get_text())
    return data


def _meta(soup: BeautifulSoup, prop: str) -> str | None:
    tag = soup.find("meta", property=prop)
    return str(tag["content"]) if isinstance(tag, Tag) else None


def test_post_dates_state_their_timezone(client: FlaskClient) -> None:
    soup = _soup(client, "/posts/one/")
    data = _jsonld(soup)
    assert data["datePublished"] == "2026-05-14T12:00:00+00:00"
    assert data["dateModified"] == "2026-05-17T12:00:00+00:00"
    assert _meta(soup, "article:published_time") == data["datePublished"]
    assert _meta(soup, "article:modified_time") == data["dateModified"]


@pytest.mark.parametrize(
    ("path", "count"),
    [("/posts/one/", 2), ("/posts/", 2), ("/posts/tag/py/", 1), ("/posts/archive/2026/05/", 2)],
)
def test_time_elements_state_their_timezone(client: FlaskClient, path: str, count: int) -> None:
    stamps = [str(t["datetime"]) for t in _soup(client, path).find_all("time")]
    assert len(stamps) >= count
    assert [s for s in stamps if datetime.fromisoformat(s).utcoffset() != timedelta(0)] == []


def test_page_date_states_its_timezone(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    _page(db_session, site, "about", PageKind.STATIC, updated_at=PUBLISHED)
    assert _jsonld(_soup(client, "/about/"))["dateModified"] == "2026-05-14T12:00:00+00:00"


def test_post_image_is_the_social_image(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    assert _jsonld(_soup(client, "/posts/one/"))["image"] is None
    image = Attachment(
        site_id=site.id,
        filename="a.png",
        storage_key="ab/a.png",
        content_type="image/png",
        size_bytes=1,
    )
    db_session.add(image)
    db_session.flush()
    db_session.query(Post).filter_by(slug="one").one().featured_image_id = image.id
    db_session.commit()
    soup = _soup(client, "/posts/one/")
    assert _jsonld(soup)["image"] == _meta(soup, "og:image") == f"{BASE}/attachments/ab/a.png"


@pytest.mark.parametrize("case", ["plain", "home", "override"])
def test_author_url_is_the_profile_pages_canonical(
    client: FlaskClient, db_session: Session, site: Site, case: str
) -> None:
    assert "url" not in _jsonld(_soup(client, "/posts/one/"))["author"]
    override = "https://ada.example/" if case == "override" else None
    page = _page(db_session, site, "ada", PageKind.PROFILE, canonical_url=override)
    if case == "home":
        site.home_page_id = page.id
        db_session.commit()
    soup = _soup(client, "/posts/one/")
    byline = soup.find("a", rel="author")
    assert isinstance(byline, Tag)
    assert byline["href"] == ("/" if case == "home" else "/ada/")
    canonical = _soup(client, str(byline["href"])).find("link", rel="canonical")
    assert isinstance(canonical, Tag)
    expected = {"plain": f"{BASE}/ada/", "home": f"{BASE}/", "override": override}[case]
    assert _jsonld(soup)["author"]["url"] == canonical["href"] == expected


def _item(el: Tag) -> dict[str, Any]:
    """The microdata properties that belong directly to `el`."""
    props: dict[str, Any] = {"@type": str(el["itemtype"]).rsplit("/", 1)[1]}
    for child in el.find_all(attrs={"itemprop": True}):
        if child.find_parent(attrs={"itemscope": True}) is el:
            value: Any = child.get("datetime") or child.get("content") or child.get_text()
            props[str(child["itemprop"])] = _item(child) if child.has_attr("itemscope") else value
    return props


@pytest.mark.parametrize("lead_with_role", [False, True])
def test_resume_jobs_are_dated_roles(
    client: FlaskClient, db_session: Session, site: Site, lead_with_role: bool
) -> None:
    """Every job, past ones included, sits under `worksFor`; only the dated
    role around the employer tells a former one apart."""
    job = {"company": "Acme", "role": "SRE", "start_date": "2020-01", "location": "Delft"}
    resume = {
        "lead_with_role": lead_with_role,
        "experience": [
            {**job, "end_date": "2024-03"},
            {"company": "Logius", "role": "Engineer", "start_date": "2024-04"},
        ],
        "education": [{"institution": "HU", "degree": "Informatica"}],
    }
    _page(db_session, site, "cv", PageKind.RESUME, resume_data=resume)
    soup = _soup(client, "/cv/")
    expected = [
        {
            "@type": "EmployeeRole",
            "roleName": "SRE",
            "startDate": "2020-01",
            "endDate": "2024-03",
            "worksFor": {"@type": "Organization", "name": "Acme", "location": "Delft"},
        },
        {
            "@type": "EmployeeRole",
            "roleName": "Engineer",
            "startDate": "2024-04",
            "worksFor": {"@type": "Organization", "name": "Logius"},
        },
    ]
    data = _jsonld(soup)
    assert data["worksFor"] == expected
    assert data["alumniOf"] == [{"@type": "EducationalOrganization", "name": "HU"}]
    assert [_item(el) for el in soup.select("article.position")] == expected
    assert {el["itemprop"] for el in soup.select("article.position")} == {"worksFor"}


@pytest.mark.parametrize("path", ["/cv/", "/"])
def test_page_etag_changed_with_its_structured_data(
    client: FlaskClient, db_session: Session, site: Site, path: str
) -> None:
    """Copies cached before the fix must not be confirmed with a 304."""
    from bragi.core.cache import etag_for, fold_site_mtime

    page = _page(db_session, site, "cv", PageKind.RESUME, resume_data={})
    if path == "/":
        site.home_page_id = page.id
        db_session.commit()
    with client.application.test_request_context(path, headers=HOST):
        client.application.preprocess_request()
        old = etag_for("page", page.id, fold_site_mtime(page.updated_at))
    resp = client.get(path, headers={**HOST, "If-None-Match": old})
    assert resp.status_code == 200


def test_utc_iso_converts_aware_values() -> None:
    from bragi.core.time import utc_iso

    assert utc_iso(None) is None
    assert utc_iso(PUBLISHED.replace(tzinfo=UTC)) == "2026-05-14T12:00:00+00:00"


def test_unpublished_parent_not_linked(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    """Author url must be an address that serves."""
    parent = _page(db_session, site, "team", PageKind.STATIC)
    _page(db_session, site, "ada", PageKind.PROFILE, parent_id=parent.id)
    assert client.get("/team/ada/", headers=HOST).status_code == 200
    parent.status = PageStatus.DRAFT
    db_session.commit()
    assert client.get("/team/ada/", headers=HOST).status_code == 404
    soup = _soup(client, "/posts/one/")
    assert (soup.find("a", rel="author"), _jsonld(soup)["author"].get("url")) == (None, None)


def test_post_etag_sees_profile_page(client: FlaskClient, db_session: Session, site: Site) -> None:
    first = client.get("/posts/one/", headers=HOST)
    _page(db_session, site, "ada", PageKind.PROFILE)
    assert _jsonld(_soup(client, "/posts/one/"))["author"]["url"]
    r = client.get("/posts/one/", headers={**HOST, "If-None-Match": first.headers["ETag"]})
    assert r.status_code == 200


def test_post_etag_sees_author_edit(client: FlaskClient, db_session: Session, site: Site) -> None:
    first = client.get("/posts/one/", headers=HOST)
    db_session.query(User).one().display_name = "Zed"
    db_session.commit()
    r = client.get("/posts/one/", headers={**HOST, "If-None-Match": first.headers["ETag"]})
    assert r.status_code == 200


def test_home_profile_page_is_linked_under_a_draft_parent(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    """`/` serves the home page whatever its parent's status."""
    parent = _page(db_session, site, "team", PageKind.STATIC)
    page = _page(db_session, site, "ada", PageKind.PROFILE, parent_id=parent.id)
    parent.status = PageStatus.DRAFT
    site.home_page_id = page.id
    db_session.commit()
    assert client.get("/", headers=HOST).status_code == 200
    assert _jsonld(_soup(client, "/posts/one/"))["author"]["url"] == f"{BASE}/"


@pytest.mark.parametrize("change", ["parent_slug", "canonical"])
def test_post_etag_sees_profile_page_address_change(
    client: FlaskClient, db_session: Session, site: Site, change: str
) -> None:
    parent = _page(db_session, site, "team", PageKind.STATIC)
    page = _page(db_session, site, "ada", PageKind.PROFILE, parent_id=parent.id)
    first = client.get("/posts/one/", headers=HOST)
    if change == "canonical":
        page.canonical_url = "https://ada.example/"
    else:
        parent.slug = "people"
    db_session.commit()
    resp = client.get("/posts/one/", headers={**HOST, "If-None-Match": first.headers["ETag"]})
    assert resp.status_code == 200


def test_second_profile_page_served(client: FlaskClient, db_session: Session, site: Site) -> None:
    """Lowest id offline (draft parent), a later profile page is served."""
    parent = _page(db_session, site, "team", PageKind.STATIC)
    _page(db_session, site, "ada", PageKind.PROFILE, parent_id=parent.id)
    _page(db_session, site, "ada-two", PageKind.PROFILE)
    parent.status = PageStatus.DRAFT
    db_session.commit()
    assert client.get("/ada-two/", headers=HOST).status_code == 200
    assert client.get("/team/ada/", headers=HOST).status_code == 404
    a = _soup(client, "/posts/one/").find("a", rel="author")
    assert isinstance(a, Tag) and a["href"] == "/ada-two/"


def test_profile_page_shadowed_by_an_older_page_is_not_linked(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    """Root pages can share a slug; the oldest one is served."""
    _page(db_session, site, "ada", PageKind.STATIC)
    _page(db_session, site, "ada", PageKind.PROFILE)
    assert _jsonld(_soup(client, "/ada/"))["@type"] == "WebPage"
    assert _soup(client, "/posts/one/").find("a", rel="author") is None


def test_younger_page_with_the_profile_slug_changes_nothing(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    _page(db_session, site, "ada", PageKind.PROFILE)
    _page(db_session, site, "ada", PageKind.STATIC)
    assert _jsonld(_soup(client, "/ada/"))["@type"] == "ProfilePage"
    assert _jsonld(_soup(client, "/posts/one/"))["author"]["url"] == f"{BASE}/ada/"


def _websites(soup: BeautifulSoup) -> list[dict[str, Any]]:
    docs = [json.loads(s.get_text()) for s in soup.find_all("script", type="application/ld+json")]
    return [doc for doc in docs if doc["@type"] == "WebSite"]


@pytest.mark.parametrize(
    "kind", [PageKind.STATIC, PageKind.PROFILE, PageKind.RESUME, PageKind.POST_INDEX]
)
def test_only_the_home_page_describes_the_website(
    client: FlaskClient, db_session: Session, site: Site, kind: str
) -> None:
    index = db_session.query(Page).filter_by(kind=PageKind.POST_INDEX).one()
    home = index if kind == PageKind.POST_INDEX else _page(db_session, site, "start", kind)
    path = f"/{home.slug}/"
    site.home_page_id = None
    db_session.commit()
    assert _websites(_soup(client, path)) == []

    site.home_page_id = home.id
    db_session.commit()
    assert _websites(_soup(client, "/")) == [
        {"@context": "https://schema.org", "@type": "WebSite", "name": "Blog", "url": f"{BASE}/"}
    ]


@pytest.mark.parametrize("override", [None, "https://elsewhere.example/"])
def test_home_page_without_its_own_address_describes_no_website(
    client: FlaskClient, db_session: Session, site: Site, override: str | None
) -> None:
    home = _page(db_session, site, "start", PageKind.STATIC, canonical_url=override)
    site.home_page_id = home.id
    if override is None:
        site.canonical_url = ""
    db_session.commit()
    assert _websites(_soup(client, "/")) == []


def test_later_index_pages_have_their_own_title(
    client: FlaskClient, db_session: Session, site: Site
) -> None:
    index = db_session.query(Page).filter_by(kind=PageKind.POST_INDEX).one()
    index.title = "Writing"
    site.extra_settings = {"posts_per_page": 1}
    site.home_page_id = index.id
    db_session.commit()
    first, second = _soup(client, "/"), _soup(client, "/page/2/")
    assert first.title is not None and first.title.text == "Writing · Blog"
    assert _meta(first, "og:title") == "Writing"
    assert second.title is not None and second.title.text == "Writing, page 2 · Blog"
    assert _meta(second, "og:title") == "Writing, page 2"
    assert _websites(first) and not _websites(second)


@pytest.mark.parametrize("kind", [PageKind.STATIC, PageKind.PROFILE, PageKind.RESUME])
def test_inner_page_with_root_override_is_not_the_website(
    client: FlaskClient, db_session: Session, site: Site, kind: str
) -> None:
    """A page elsewhere that names the home page canonical is not the site root."""
    _page(db_session, site, "about", kind, canonical_url=f"{BASE}/")
    soup = _soup(client, "/about/")
    link = soup.find("link", rel="canonical")
    assert isinstance(link, Tag) and link["href"] == f"{BASE}/"
    assert _websites(soup) == []


@pytest.mark.parametrize("path", ["/ada/", "/"])
def test_profile_etag_changed_with_its_structured_data(
    client: FlaskClient, db_session: Session, site: Site, path: str
) -> None:
    from bragi.core.cache import etag_for, fold_site_mtime

    page = _page(db_session, site, "ada", PageKind.PROFILE)
    if path == "/":
        site.home_page_id = page.id
        db_session.commit()
    author = db_session.get(User, page.author_id)
    assert author is not None
    with client.application.test_request_context(path, headers=HOST):
        client.application.preprocess_request()
        old = etag_for("profile", page.id, fold_site_mtime(max(page.updated_at, author.updated_at)))
    resp = client.get(path, headers={**HOST, "If-None-Match": old})
    assert resp.status_code == 200


@pytest.mark.parametrize("canonical", [None, f"{BASE}/", f"{BASE}/x/"])
def test_website_partial_renders_without_a_page(
    client: FlaskClient, site: Site, canonical: str | None
) -> None:
    """A theme's own home or base template can include it with no `page` in context."""
    app = client.application
    template = app.jinja_env.from_string('{% include "delivery/_website_jsonld.html" %}')
    with app.test_request_context("/", headers=HOST):
        app.preprocess_request()
        html = template.render(site=site, **({"canonical_url": canonical} if canonical else {}))
    assert html.strip() == ""
