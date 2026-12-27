"""The Posts list: filters, search, paging and what each role is offered."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from bs4 import BeautifulSoup, Tag
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from bragi.core.models.post import Post
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.settings import settings
from tests.conftest import seed_blog_index
from tests.integration import test_admin_link_permissions as links

admin_app = links.admin_app
URL = "/admin/sites/blog/posts/"
STATUSES = ("published", "draft", "scheduled", "unlisted", "archived")


def _user(db: Session, name: str) -> int:
    return db.execute(select(User.id).where(User.display_name == name)).scalar_one()


def _add(db: Session, slug: str, status: str = "published", **extra: object) -> Post:
    site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    values: dict[str, object] = {
        "site_id": site.id,
        "slug": slug,
        "title": slug.title(),
        "status": status,
        "author_id": site.owner_user_id,
        "published_at": None if status in ("draft", "scheduled") else datetime(2026, 5, 1),
        "body_markdown": "",
        "body_html": "",
        "body_excerpt": "",
    }
    post = Post(**(values | extra))
    db.add(post)
    db.commit()
    return post


@pytest.fixture
def posts(admin_app: Flask, db_session: Session) -> dict[str, Post]:
    """One post per status plus a published one with staged edits, and one
    on another site that must never show up."""
    site = db_session.execute(select(Site)).scalar_one()
    seed_blog_index(db_session, site)
    out = {s: _add(db_session, f"{s}-post", s) for s in STATUSES}
    out["staged"] = _add(
        db_session, "staged-post", author_id=_user(db_session, "author"), is_pinned=True
    )
    db_session.add(
        PostWorkingCopy(
            post_id=out["staged"].id, site_id=site.id, title="Staged", slug="staged-post"
        )
    )
    other = Site(
        slug="other",
        hostname="other.example.com",
        title="Other",
        canonical_url="https://other.example.com",
        owner_user_id=site.owner_user_id,
    )
    db_session.add(other)
    db_session.flush()
    _add(db_session, "foreign-post", site_id=other.id)
    return out


def _soup(client: FlaskClient, query: str = "") -> BeautifulSoup:
    resp = client.get(URL + query)
    assert resp.status_code == 200
    return BeautifulSoup(resp.data, "html.parser")


def _titles(soup: BeautifulSoup) -> list[str]:
    return [t.get_text(strip=True) for t in soup.select(".bulk-row-title")]


def _row(soup: BeautifulSoup, post: Post) -> Tag:
    row = soup.select_one(f"#post-{post.id}")
    assert row is not None
    return row


def _tabs(soup: BeautifulSoup) -> dict[str, tuple[str, str]]:
    """Label -> (count, link)."""
    out = {}
    for a in soup.select(".list-tabs a"):
        label, count = a.get_text(" ", strip=True).rsplit(" ", 1)
        out[label] = (count, str(a["href"]))
    return out


def test_tabs_count_and_filter(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    client = links._client(admin_app, db_session, "editor")
    soup = _soup(client)
    assert len(_titles(soup)) == 6
    tabs = _tabs(soup)
    assert {label: count for label, (count, _) in tabs.items()} == {
        "All": "6",
        "Published": "2",
        "Drafts": "1",
        "Scheduled": "1",
        "Unlisted": "1",
        "Archived": "1",
        "Staged edits": "1",
    }
    for count, href in tabs.values():
        page = BeautifulSoup(client.get(href).data, "html.parser")
        assert len(_titles(page)) == int(count)
        current = page.select_one('.list-tabs a[aria-current="page"]')
        assert current is not None and current["href"] == href
    assert _titles(_soup(client, "?status=staged")) == ["Staged-Post"]
    assert _titles(_soup(client, "?status=draft")) == ["Draft-Post"]
    # Empty filters are left out, except the one in use.
    assert set(_tabs(_soup(client, "?q=draft&status=archived"))) == {"All", "Drafts", "Archived"}
    # An unknown filter shows everything instead of failing.
    assert len(_titles(_soup(client, "?status=bogus"))) == 6


@pytest.mark.parametrize(
    ("query", "found"),
    [
        ("DRAFT", ["Draft-Post"]),
        ("heading", ["Draft-Post"]),  # Title only; the slug is draft-post.
        ("draft-p", ["Draft-Post"]),  # Slug only.
        ("%", []),
        ("draft_post", []),
        ("foreign", []),
        ("' OR 1=1 --", []),
    ],
)
def test_search_matches_title_or_slug_literally(
    admin_app: Flask, db_session: Session, posts: dict[str, Post], query: str, found: list[str]
) -> None:
    posts["draft"].title = "A heading"
    db_session.commit()
    client = links._client(admin_app, db_session, "editor")
    resp = client.get(URL, query_string={"q": query})
    soup = BeautifulSoup(resp.data, "html.parser")
    assert _titles(soup) == ["A heading" for _ in found]
    box = soup.select_one('input[name="q"]')
    assert box is not None and box["value"] == query
    # The tabs count search results and keep the search.
    assert _tabs(soup)["All"][0] == str(len(found))
    if not found:
        assert "No posts match" in soup.get_text()


def test_search_and_filter_combine_and_survive_each_other(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    client = links._client(admin_app, db_session, "editor")
    soup = _soup(client, "?q=st&status=published")
    # "st" is in every "-post" slug; the filter keeps the published ones.
    assert sorted(_titles(soup)) == ["Published-Post", "Staged-Post"]
    kept = soup.select_one('.list-search input[name="status"]')
    assert kept is not None and kept["value"] == "published"
    assert "q=st" in _tabs(soup)["Drafts"][1]


def test_long_search_does_not_fail(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    client = links._client(admin_app, db_session, "editor")
    assert client.get(URL, query_string={"q": "%" * 60000}).status_code == 200


def test_paging_covers_every_post_once(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    start = datetime(2026, 1, 1)
    for i in range(99):
        _add(db_session, f"n{i}", published_at=start - timedelta(days=i))
    client = links._client(admin_app, db_session, "editor")
    pages = [_titles(_soup(client, f"?page={n}")) for n in (1, 2, 3)]
    assert [len(p) for p in pages] == [50, 50, 5]
    assert len({t for p in pages for t in p}) == 105
    nav = {
        a.get_text(strip=True): str(a["href"]) for a in _soup(client, "?page=2").select(".pager a")
    }
    assert nav == {"Newer": URL + "?page=1", "Older": URL + "?page=3"}
    # The links keep the filter and the search.
    soup = _soup(client, "?status=published&q=n&page=2")
    assert [a["href"] for a in soup.select(".pager a")] == [URL + "?status=published&q=n&page=1"]
    soup = _soup(client, "?status=published&q=n")
    assert [a["href"] for a in soup.select(".pager a")] == [URL + "?status=published&q=n&page=2"]
    # Past the end (the last post on it was just deleted) is the last page.
    for past in ("4", "9" * 30):
        assert _titles(_soup(client, f"?page={past}")) == pages[2]
    assert _titles(_soup(client, "?page=0")) == _titles(_soup(client, "?page=x")) == pages[0]


def test_row_shows_status_date_and_pin(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    posts["draft"].updated_at = datetime(2026, 6, 3)
    db_session.commit()
    soup = _soup(links._client(admin_app, db_session, "editor"))
    badges = {
        name: [b.get_text(strip=True) for b in _row(soup, post).select(".badge")]
        for name, post in posts.items()
    }
    assert badges == {s: [s.capitalize()] for s in STATUSES} | {
        "staged": ["Published", "Staged edits"]
    }
    assert "1 May 2026" in _row(soup, posts["published"]).get_text()
    assert "Edited 3 Jun 2026" in _row(soup, posts["draft"]).get_text()
    assert "Pinned" in _row(soup, posts["staged"]).get_text()
    assert "Pinned" not in _row(soup, posts["published"]).get_text()


def test_view_on_site_only_for_posts_with_an_address(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    soup = _soup(links._client(admin_app, db_session, "editor"))
    shown = {
        name: a["href"]
        for name, post in posts.items()
        for a in _row(soup, post).select("a[target=_blank]")
    }
    assert set(shown) == {"published", "unlisted", "staged"}
    assert str(shown["unlisted"]).endswith("/unlisted-post/")
    assert str(shown["unlisted"]).startswith("http")


@pytest.mark.parametrize("change", [{"canonical_url": ""}, {"active": False}])
def test_no_view_link_when_the_site_cannot_serve_it(
    admin_app: Flask,
    db_session: Session,
    posts: dict[str, Post],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, object],
) -> None:
    """Without an origin the path would resolve against the admin host, and
    delivery answers only for active sites."""
    monkeypatch.setattr(settings, "delivery_base_url", "")
    client = links._client(admin_app, db_session, "superuser")
    assert _soup(client).select("main a[target=_blank]")
    site = db_session.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    for name, value in change.items():
        setattr(site, name, value)
    db_session.commit()
    soup = _soup(client)
    assert len(_titles(soup)) == 6
    assert soup.select("main a[target=_blank]") == []


def test_view_link_prefers_the_delivery_base_url(
    admin_app: Flask,
    db_session: Session,
    posts: dict[str, Post],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = links._client(admin_app, db_session, "editor")
    monkeypatch.setattr(settings, "delivery_base_url", "http://localhost:8002")
    site = db_session.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    for canonical in (site.canonical_url, ""):
        site.canonical_url = canonical
        db_session.commit()
        hrefs = [str(a["href"]) for a in _soup(client).select("main a[target=_blank]")]
        assert len(hrefs) == 3
        assert {h.split("/posts/")[0].split("/blog/")[0] for h in hrefs} == {
            "http://localhost:8002"
        }


@pytest.mark.parametrize("role", ["author", "editor", "admin", "owner", "superuser"])
def test_every_offered_link_opens(
    admin_app: Flask, db_session: Session, posts: dict[str, Post], role: str
) -> None:
    client = links._client(admin_app, db_session, role)
    soup = _soup(client)
    hrefs = {str(a["href"]) for a in soup.select('main a[href^="/admin/"]')}
    assert len(hrefs) >= 5
    assert {h: client.get(h).status_code for h in hrefs} == dict.fromkeys(hrefs, 200)


def test_author_is_offered_only_their_own_posts(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    client = links._client(admin_app, db_session, "author")
    soup = _soup(client)
    # Every post is listed, but only the author's own opens.
    assert len(_titles(soup)) == 6
    assert [a.get_text(strip=True) for a in soup.select("a.bulk-row-title")] == ["Staged-Post"]
    own = _row(soup, posts["staged"])
    assert [i.get_text(strip=True) for i in own.select(".row-actions .dropdown-panel > *")] == [
        "View on site",
        "Unpin",
        "Revisions",
    ]
    # Editor tools: staged edits, selecting and deleting.
    assert "Staged edits" not in soup.select_one("main").get_text()  # type: ignore[union-attr]
    assert soup.select(".bulk-select, .bulk-actions-bar, form[action*=delete]") == []
    # The filter an editor has falls back to everything.
    assert len(_titles(_soup(client, "?status=staged"))) == 6


def test_an_author_cannot_change_someone_elses_post(
    admin_app: Flask, db_session: Session, posts: dict[str, Post]
) -> None:
    client = links._client(admin_app, db_session, "author")
    with client.session_transaction() as s:
        s["_csrf_token"] = "t"

    def post(url: str, **data: str) -> int:
        return client.post(url, data={"_csrf_token": "t", **data}).status_code

    theirs, own = posts["published"].id, posts["staged"].id
    assert post(f"{URL}{theirs}/pin-toggle") == 403
    assert post(f"{URL}{own}/delete") == 403
    assert post(f"{URL}bulk-delete", ids=str(own)) == 403
    assert post(f"{URL}{own}/pin-toggle") == 302
    db_session.expire_all()
    assert (posts["published"].is_pinned, posts["staged"].is_pinned) == (False, False)


@pytest.mark.parametrize("action", ["pin", "delete", "bulk"])
def test_actions_return_to_the_same_view(
    admin_app: Flask, db_session: Session, posts: dict[str, Post], action: str
) -> None:
    client = links._client(admin_app, db_session, "editor")
    soup = _soup(client, "?status=published&q=post&page=1")
    row = _row(soup, posts["staged"])
    selector = {"pin": "form[action*=pin]", "delete": "form[action*=delete]"}
    form = (
        soup.select_one(".bulk-submit-form")
        if action == "bulk"
        else row.select_one(selector[action])
    )
    assert form is not None
    token = form.select_one('[name="_csrf_token"]')
    assert token is not None
    resp = client.post(
        str(form["action"]), data={"_csrf_token": token["value"], "ids": str(posts["staged"].id)}
    )
    assert resp.status_code == 302
    assert resp.location == URL + "?status=published&q=post&page=1"
    db_session.expire_all()
    if action == "pin":
        assert posts["staged"].is_pinned is False
    else:
        assert db_session.scalars(select(Post).where(Post.slug == "staged-post")).all() == []
    assert len(_titles(_soup(client, "?status=published&q=post&page=1"))) == (
        2 if action == "pin" else 1
    )


def test_an_empty_site_invites_a_first_post(admin_app: Flask, db_session: Session) -> None:
    soup = _soup(links._client(admin_app, db_session, "author"))
    assert "No posts yet" in soup.get_text()
    assert soup.select(".list-tabs, .pager, table") == []
