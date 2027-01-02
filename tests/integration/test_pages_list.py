"""The Pages list: the tree, filters, search and what each role is offered."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from bs4 import BeautifulSoup, Tag
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import event, func, select
from sqlalchemy.orm import Session

import bragi
from bragi.apps.delivery import create_delivery_app
from bragi.core.models.page import Page
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post
from bragi.core.models.site import Site
from bragi.core.text import slug_pattern
from bragi.settings import settings
from tests.conftest import csrf_token, save_page
from tests.integration import test_admin_link_permissions as links

admin_app = links.admin_app
URL = "/admin/sites/blog/pages/"
HOST = "https://blog.example.com"


def _add(db: Session, slug: str, parent: Page | None = None, **extra: Any) -> Page:
    site = db.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    values: dict[str, Any] = {
        "site_id": site.id,
        "slug": slug,
        "title": slug.title(),
        "status": "published",
        "author_id": site.owner_user_id,
        "parent_id": parent.id if parent else None,
        "body_markdown": "",
    }
    page = Page(**(values | extra))
    db.add(page)
    db.commit()
    return page


@pytest.fixture
def pages(admin_app: Flask, db_session: Session) -> dict[str, Page]:
    """about > (team > lead, jobs), a draft with a published child, a blog
    index, an archived page, and one on another site that must not show up."""
    db = db_session
    out = {"zoo": _add(db, "zoo", menu_order=1)}
    out["about"] = about = _add(db, "about", menu_order=2)
    out["team"] = team = _add(db, "team", about)
    out["lead"] = _add(db, "lead", team)
    out["jobs"] = _add(db, "jobs", about, show_in_nav=False)
    out["plan"] = plan = _add(db, "plan", status="draft", menu_order=3)
    out["step"] = _add(db, "step", plan)
    out["blog"] = _add(db, "blog", kind="post_index", menu_order=4)
    out["old"] = _add(db, "old", status="archived", menu_order=5)
    db.add(
        PageWorkingCopy(
            page_id=team.id, site_id=team.site_id, title="Staged", slug="team", kind="static"
        )
    )
    other = Site(
        slug="other",
        hostname="other.example.com",
        title="Other",
        canonical_url="https://other.example.com",
        owner_user_id=about.author_id,
    )
    db.add(other)
    db.flush()
    foreign = _add(db, "foreign", site_id=other.id)
    db.add(
        PageWorkingCopy(
            page_id=foreign.id, site_id=other.id, title="F", slug="foreign", kind="static"
        )
    )
    db.commit()
    return out


@pytest.fixture
def client(admin_app: Flask, db_session: Session) -> FlaskClient:
    return links._client(admin_app, db_session, "editor")


def _soup(client: FlaskClient, query: str = "") -> BeautifulSoup:
    resp = client.get(URL + query)
    assert resp.status_code == 200
    return BeautifulSoup(resp.data, "html.parser")


def _rows(soup: BeautifulSoup) -> list[tuple[str, int]]:
    """(title, depth) of each row."""
    out = []
    for title in soup.select(".bulk-row-title"):
        nested = title.find_parent(class_="row-nested")
        depth = int(str(nested["style"]).removeprefix("--depth: ")) if nested else 0
        out.append((title.get_text(strip=True), depth))
    return out


def _titles(soup: BeautifulSoup) -> list[str]:
    return [title for title, _ in _rows(soup)]


def _row(soup: BeautifulSoup, page: Page) -> Tag:
    row = soup.select_one(f"#page-{page.id}")
    assert row is not None
    return row


def _sub(soup: BeautifulSoup, page: Page) -> str:
    sub = _row(soup, page).select_one(".row-sub")
    assert sub is not None
    return " ".join(sub.get_text().split())


def _view_links(soup: BeautifulSoup) -> dict[str, str]:
    """Title -> "View on site" address."""
    out = {}
    for row in soup.select("tr[id^=page-]"):
        for a in row.select(".dropdown-panel a"):
            if a.get_text() == "View on site":
                title = row.select_one(".bulk-row-title")
                assert title is not None
                out[title.get_text(strip=True)] = str(a["href"])
    return out


def test_pages_are_a_tree_in_menu_order(client: FlaskClient, pages: dict[str, Page]) -> None:
    assert _rows(_soup(client)) == [
        ("Zoo", 0),
        ("About", 0),
        ("Jobs", 1),
        ("Team", 1),
        ("Lead", 2),
        ("Plan", 0),
        ("Step", 1),
        ("Blog", 0),
        ("Old", 0),
    ]


def test_pages_in_a_parent_loop_are_still_listed(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    a = _add(db_session, "loop-a")
    b = _add(db_session, "loop-b", a)
    a.parent_id = b.id
    db_session.commit()
    soup = _soup(client)
    titles = _titles(soup)
    assert titles.count("Loop-A") == titles.count("Loop-B") == 1
    assert len(titles) == 11
    assert not {"Loop-A", "Loop-B"} & set(_view_links(soup))


def test_tabs_count_and_filter(client: FlaskClient, pages: dict[str, Page]) -> None:
    soup = _soup(client)
    tabs = {}
    for a in soup.select(".list-tabs a"):
        label, count = a.get_text(" ", strip=True).rsplit(" ", 1)
        tabs[label] = (count, str(a["href"]))
    assert {label: count for label, (count, _) in tabs.items()} == {
        "All": "9",
        "Published": "7",
        "Drafts": "1",
        "Archived": "1",
        "Staged edits": "1",
    }
    for count, href in tabs.values():
        page = BeautifulSoup(client.get(href).data, "html.parser")
        assert len(_titles(page)) == int(count)
        current = page.select_one('.list-tabs a[aria-current="page"]')
        assert current is not None and current["href"] == href
    # Without its parent above it, a row is not indented.
    assert _rows(_soup(client, "?status=staged")) == [("Team", 0)]
    assert len(_titles(_soup(client, "?status=bogus"))) == 9


@pytest.mark.parametrize(
    ("query", "titles"),
    [
        ("?q=TEA", ["Team"]),
        ("?q=%20lead%20", ["Lead"]),
        ("?q=CAF%C3%89", ["Bistro"]),
        ("?q=bistro", ["Bistro"]),
        ("?q=%25", []),
        ("?q=l&status=draft", ["Plan"]),
        ("?q=" + "x" * 60_000, []),
    ],
)
def test_search_matches_title_or_slug(
    client: FlaskClient,
    db_session: Session,
    pages: dict[str, Page],
    query: str,
    titles: list[str],
) -> None:
    _add(db_session, "caf\u00e9", title="Bistro")
    soup = _soup(client, query)
    assert _rows(soup) == [(title, 0) for title in titles]
    assert soup.select_one("input[name=q]") is not None
    if not titles:
        assert "No pages match" in soup.get_text()


def test_row_shows_address_kind_and_menu(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    site = db_session.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    site.home_page_id = pages["zoo"].id
    pages["zoo"].show_in_nav = False
    db_session.commit()
    soup = _soup(client)
    # The public menu never lists the home page, so there is nothing to toggle.
    assert "in menu" not in _row(soup, pages["zoo"]).get_text()
    assert _sub(soup, pages["zoo"]) == "/ \u00b7 Home page"
    assert _sub(soup, pages["lead"]) == "/about/team/lead/"
    assert _sub(soup, pages["jobs"]) == "/about/jobs/ \u00b7 Hidden from menu"
    assert _sub(soup, pages["blog"]) == "/blog/ \u00b7 Blog index"
    staged = _row(soup, pages["team"]).select_one("a.badge--staged")
    assert staged is not None and "/working-copy" in str(staged["href"])
    badge = _row(soup, pages["plan"]).select_one(".badge--draft")
    assert badge is not None and badge.get_text() == "Draft"


@pytest.mark.parametrize("home", ["zoo", "plan", "step"])
def test_view_on_site_is_offered_exactly_where_the_page_is_served(
    client: FlaskClient, db_session: Session, pages: dict[str, Page], home: str
) -> None:
    """The list decides this from the tree; ask delivery itself. "Twin" sits
    at the address of an older page, "Heir" at that of an older draft. "Step"
    has a draft parent, so it is
    reachable only as the home page."""
    pages["twin"] = _add(db_session, "zoo", title="Twin")
    pages["below"] = _add(db_session, "below", pages["twin"])
    pages["heir"] = _add(db_session, "plan", title="Heir")
    pages["note"] = _add(db_session, "note", pages["about"], status="draft")
    site = db_session.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    site.home_page_id = pages[home].id
    for page in pages.values():
        page.body_html = f"<p>marker-{page.id}-</p>"
    db_session.commit()
    links_ = _view_links(_soup(client))
    assert links_["Lead"] == f"{HOST}/about/team/lead/"
    delivery = create_delivery_app().test_client()
    served = set()
    for page in pages.values():
        path = "/" if page.id == site.home_page_id else None
        if path is None:
            slugs, cursor = [], page
            while cursor is not None:
                slugs.insert(0, cursor.slug)
                cursor = db_session.get(Page, cursor.parent_id) if cursor.parent_id else None
            path = "/" + "/".join(slugs) + "/"
        resp = delivery.get(path, base_url=HOST)
        # A blog index renders posts, not its body.
        if resp.status_code == 200 and (
            f"marker-{page.id}-" in resp.text or page.kind == "post_index"
        ):
            served.add(page.title)
            assert links_.get(page.title) == HOST + path
    assert set(links_) == served
    assert "Heir" in served
    assert not {"Twin", "Below", "Note"} & served


@pytest.mark.parametrize("change", ["inactive", "no address"])
def test_no_view_link_when_the_site_cannot_serve_it(
    client: FlaskClient, db_session: Session, pages: dict[str, Page], change: str
) -> None:
    site = db_session.execute(select(Site).where(Site.slug == "blog")).scalar_one()
    if change == "inactive":
        site.active = False
    else:
        site.canonical_url = ""
    db_session.commit()
    assert _view_links(_soup(client)) == {}


def test_view_link_prefers_the_delivery_base_url(
    client: FlaskClient, pages: dict[str, Page], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "delivery_base_url", "http://localhost:5001/")
    assert _view_links(_soup(client))["Zoo"] == "http://localhost:5001/zoo/"


def test_a_long_list_takes_no_query_per_page(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    def count() -> int:
        seen = []

        def record(*args: object) -> None:
            seen.append(args[2])

        bind = db_session.get_bind()
        event.listen(bind, "before_cursor_execute", record)
        try:
            _soup(client)
        finally:
            event.remove(bind, "before_cursor_execute", record)
        return len(seen)

    client.get(URL)
    before = count()
    for n in range(10):
        _add(db_session, f"n{n}", pages["team"])
    db_session.expunge_all()
    assert count() == before


@pytest.mark.parametrize("role", ["author", "editor"])
def test_every_offered_link_opens(
    admin_app: Flask, db_session: Session, pages: dict[str, Page], role: str
) -> None:
    client = links._client(admin_app, db_session, role)
    soup = _soup(client)
    hrefs = {str(a["href"]) for a in soup.select('.admin-content a[href^="/admin/"]')}
    assert hrefs
    assert {h for h in hrefs if client.get(h).status_code != 200} == set()


def test_an_author_can_look_but_not_change(
    admin_app: Flask, db_session: Session, pages: dict[str, Page]
) -> None:
    client = links._client(admin_app, db_session, "author")
    soup = _soup(client)
    assert len(_titles(soup)) == 9
    assert _view_links(soup)
    assert soup.select("table form, .bulk-actions-bar, .bulk-select, a.bulk-row-title") == []
    data = {"_csrf_token": csrf_token(client)}
    page = pages["zoo"]
    for action in ("nav-toggle", "delete"):
        assert client.post(f"{URL}{page.id}/{action}", data=data).status_code == 403
    db_session.expire_all()
    assert db_session.get(Page, page.id) is not None and page.show_in_nav


def test_menu_toggle_only_reaches_this_sites_pages(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    foreign = db_session.execute(select(Page).where(Page.slug == "foreign")).scalar_one()
    resp = client.post(f"{URL}{foreign.id}/nav-toggle", data={"_csrf_token": csrf_token(client)})
    assert resp.status_code == 404
    db_session.expire_all()
    assert foreign.show_in_nav


def test_actions_return_to_the_same_view(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    view = "?status=published&q=o"
    data = {"_csrf_token": csrf_token(client)}
    soup = _soup(client, view)
    forms = {
        str(b.get_text()): str(b.find_parent("form")["action"])  # type: ignore[index]
        for b in _row(soup, pages["zoo"]).select("form button")
    }
    assert set(forms) == {"Hide from menu", "Delete"}
    for expected in (False, True):
        resp = client.post(forms["Hide from menu"], data=data)
        assert resp.status_code == 302 and resp.location == URL + view
        db_session.expire_all()
        assert pages["zoo"].show_in_nav is expected
    bulk = [str(f["action"]) for f in soup.select(".bulk-actions-bar form[action]")]
    assert len(bulk) == 2
    for action in [*bulk, forms["Delete"]]:
        resp = client.post(action, data={**data, "ids": str(pages["blog"].id)})
        assert resp.status_code == 302 and resp.location == URL + view
    # A page with children is refused, and that returns here too.
    resp = client.post(f"{URL}{pages['about'].id}/delete{view}", data=data)
    assert resp.status_code == 302 and resp.location == URL + view
    remaining = select(func.count()).select_from(Page).where(Page.site_id == pages["about"].site_id)
    assert db_session.scalar(remaining) == 7


def test_empty_filters_are_hidden_unless_in_use(
    client: FlaskClient, pages: dict[str, Page]
) -> None:
    def labels(query: str) -> list[str]:
        return [a.get_text(" ", strip=True) for a in _soup(client, query).select(".list-tabs a")]

    assert labels("?q=zoo") == ["All 1", "Published 1"]
    assert labels("?q=zoo&status=draft") == ["All 1", "Published 1", "Drafts 0"]


def test_menu_toggle_tells_plugins_the_cache_and_the_audit_log(
    admin_app: Flask,
    client: FlaskClient,
    pages: dict[str, Page],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    updates: list[tuple[dict[str, Any], dict[str, Any]]] = []
    purged: list[tuple[str, str]] = []
    audited: list[dict[str, Any]] = []
    hook = admin_app.extensions["plugin_manager"].hook
    monkeypatch.setattr(
        hook,
        "on_post_updated",
        lambda item, before, after, session: updates.append((before, after)),
    )
    monkeypatch.setattr(hook, "on_cache_purge", lambda scope, key: purged.append((scope, key)))
    monkeypatch.setattr("bragi.contrib.page.admin.audit", lambda action, **kw: audited.append(kw))
    page_id = pages["zoo"].id
    client.post(f"{URL}{page_id}/nav-toggle", data={"_csrf_token": csrf_token(client)})
    [(before, after)] = updates
    assert (before["show_in_nav"], after["show_in_nav"]) == (True, False)
    assert before | {"show_in_nav": False} == after
    assert purged == [("page", str(page_id))]
    assert [(a["target_id"], a["extra"]["after"]) for a in audited] == [(page_id, False)]


def test_no_menu_toggle_beside_staged_edits(client: FlaskClient, pages: dict[str, Page]) -> None:
    """Changing the live page would stop the staged edits from being published."""
    soup = _soup(client)
    assert "Hide from menu" in _row(soup, pages["about"]).get_text()
    assert "Hide from menu" not in _row(soup, pages["team"]).get_text()


def test_the_editor_saves_the_menu_position(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    assert save_page(client, pages["zoo"].id, menu_order="7").status_code == 302
    db_session.expire_all()
    assert pages["zoo"].menu_order == 7


@pytest.mark.parametrize("slug", ["what?", "a#b", "50%25", "a/b", "caf\u00e9"])
def test_view_link_opens_a_page_with_an_unusual_slug(
    client: FlaskClient, db_session: Session, pages: dict[str, Page], slug: str
) -> None:
    _add(db_session, slug, title="Probe", body_html="<p>marker-probe-</p>")
    link = _view_links(_soup(client)).get("Probe")
    if slug == "a/b":  # No address reaches it.
        assert link is None
        return
    assert link is not None
    path = link.removeprefix(HOST).partition("#")[0]
    resp = create_delivery_app().test_client().get(path, base_url=HOST)
    assert resp.status_code == 200 and "marker-probe-" in resp.text


def test_children_stay_below_a_page_whose_parent_is_not_on_this_site(
    client: FlaskClient, db_session: Session, pages: dict[str, Page]
) -> None:
    foreign = db_session.scalars(select(Page).where(Page.slug == "foreign")).one()
    orphan = _add(db_session, "zz-orphan", foreign)
    _add(db_session, "aa-kid", orphan)
    rows = _rows(_soup(client))
    assert rows[rows.index(("Zz-Orphan", 0)) + 1] == ("Aa-Kid", 1)


def test_an_empty_site_invites_a_first_page(client: FlaskClient) -> None:
    soup = _soup(client)
    assert "No pages yet" in soup.get_text()
    assert soup.select_one("table, .list-bar, .bulk-actions-bar") is None


def _accepted(html: str, *slugs: str) -> list[bool]:
    """Which slugs the browser lets you save in this form."""
    field = BeautifulSoup(html, "html.parser").select_one("#slug")
    assert field is not None
    # Python has no \\u{...}, which a browser reads as one literal character.
    pattern = re.sub(
        r"\\u\{(\w+)\}", lambda m: re.escape(chr(int(m[1], 16))), str(field["pattern"])
    )
    return [bool(re.fullmatch(pattern, slug)) for slug in slugs]


@pytest.mark.parametrize("slug", ["/", "caf\u00e9", "what?", "a+b"])
@pytest.mark.parametrize("kind", ["pages", "posts"])
def test_the_editor_accepts_the_saved_slug(
    client: FlaskClient, db_session: Session, pages: dict[str, Page], kind: str, slug: str
) -> None:
    row: Page | Post = _add(db_session, slug)
    if kind == "posts":
        row = Post(site_id=row.site_id, slug=slug, title="T", author_id=row.author_id)
        db_session.add(row)
        db_session.commit()
    url = f"/admin/sites/blog/{kind}/{row.id}/edit"
    html = client.get(url).text
    tried = (slug, "new-slug", "New Slug", "a/b")
    assert _accepted(html, *tried) == [True, True, False, False]
    # A preview shows what you typed, which doesn't make it valid.
    form = {
        str(field["name"]): str(field.get("value", ""))
        for field in BeautifulSoup(html, "html.parser").select("form.editor input[name]")
    }
    form |= {"slug": "New Slug", "_metadata_preview": "1"}
    resp = client.post(url, data=form)
    assert resp.status_code == 200 and 'value="New Slug"' in resp.text
    assert _accepted(resp.text, *tried) == [True, True, False, False]


@pytest.mark.parametrize("kind", ["pages", "posts"])
def test_a_new_item_accepts_the_address_from_the_404_list(client: FlaskClient, kind: str) -> None:
    html = client.get(f"/admin/sites/blog/{kind}/new?slug=Old%20Name").text
    assert _accepted(html, "Old Name", "new-slug", "New Slug") == [True, True, False]
    form = BeautifulSoup(html, "html.parser").select_one("form.editor")
    assert form is not None
    data = {"slug": "Old Name", "_csrf_token": csrf_token(client)}
    html = client.post(str(form["action"]), data=data).text  # no title
    assert _accepted(html, "Old Name", "new-slug", "New Slug") == [True, True, False]
    html = client.get(f"/admin/sites/blog/{kind}/new").text
    assert _accepted(html, "new-slug", "New Slug") == [True, False]


def test_recompute_keeps_the_saved_slug_valid(client: FlaskClient, db_session: Session) -> None:
    page = _add(db_session, "caf\u00e9")
    resp = client.post(
        f"/admin/sites/blog/pages/{page.id}/recompute-slug-preview",
        data={"title": "New", "_csrf_token": csrf_token(client)},
    )
    assert resp.status_code == 200
    assert _accepted(resp.text, "caf\u00e9", "new", "New Slug") == [True, True, False]


def test_browsers_understand_the_patterns_of_the_forms() -> None:
    """One `-` at the end of a class without a backslash, and they check nothing."""
    templates = list(Path(bragi.__file__).parent.rglob("*.html"))
    patterns = [
        p for t in templates for p in re.findall(r'pattern="([^"]*)"', t.read_text("utf-8"))
    ]
    assert len(patterns) >= 7
    assert [p for p in [*patterns, slug_pattern("a")] if re.search(r"[^\\]-\]", p)] == []
