"""The Tags, Redirects and 404s lists: filters, search, paging and row actions."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.orm import Session, sessionmaker

from bragi.core.models.not_found import NotFound
from bragi.core.models.personal_access_token import PersonalAccessToken
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.redirect import MatchType, Redirect
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from bragi.core.models.user import User
from bragi.core.models.user_site_role import UserSiteRole
from tests.conftest import csrf_token
from tests.integration import test_admin_link_permissions as permissions

admin_app = permissions.admin_app

ROOT = "/admin/sites/blog"
NOW = datetime(2026, 5, 1, tzinfo=UTC)
LISTS = {"tags": "#tag-list", "redirects": "#redirect-list", "not-found": "#notfound-list"}


@pytest.fixture
def ids(admin_app: Flask, db_session: Session) -> dict[str, int]:
    """Users by name, and a second site whose rows must never show."""
    users = {user.display_name: user.id for user in db_session.query(User)}
    site = db_session.query(Site).one()
    other = Site(
        slug="other",
        hostname="other.example.com",
        title="Other",
        canonical_url="https://other.example.com",
        owner_user_id=users["owner"],
    )
    db_session.add(other)
    db_session.flush()
    found = users | {"site": site.id, "other": other.id}
    db_session.commit()
    return found


@pytest.fixture
def add(ids: dict[str, int], db_session_factory: sessionmaker[Session]) -> Callable[..., int]:
    """Add one row of a list to a site and return its id."""

    def _add(kind: str, name: str, *, site: str = "site", **fields: Any) -> int:
        row: Any
        if kind == "tags":
            used = fields.pop("used", False)
            fields = {"slug": re.sub("[^a-z0-9]+", "-", name.lower()), "label": name} | fields
            row = Tag(site_id=ids[site], **fields)
        elif kind == "redirects":
            row = Redirect(site_id=ids[site], source_path=name, **{"target": "/x/"} | fields)
        else:
            row = NotFound(site_id=ids[site], path=name, first_seen=NOW, last_seen=NOW, **fields)
        with db_session_factory() as db:
            db.add(row)
            if kind == "tags" and used:
                db.add(
                    Post(
                        site_id=ids[site],
                        slug=f"on-{row.slug}",
                        title="Post",
                        body_markdown="",
                        body_html="",
                        body_excerpt="",
                        author_id=ids["author"],
                        status=PostStatus.DRAFT,
                        tags=[row],
                    )
                )
            db.commit()
            return int(row.id)

    return _add


@pytest.fixture
def client(admin_app: Flask, ids: dict[str, int]) -> Iterator[FlaskClient]:
    yield _as(admin_app, ids["editor"])


def _as(app: Flask, user_id: int) -> FlaskClient:
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["user_id"] = user_id
    return client


def _page(client: FlaskClient, kind: str, query: str = "") -> BeautifulSoup:
    response = client.get(f"{ROOT}/{kind}/{query}")
    assert response.status_code == 200
    return BeautifulSoup(response.data, "html.parser")


def _names(soup: BeautifulSoup) -> list[str]:
    return [el.get_text(strip=True) for el in soup.select("tbody .bulk-row-title")]


def _tabs(soup: BeautifulSoup) -> list[str]:
    return [" ".join(a.get_text(" ").split()) for a in soup.select(".list-tabs a")]


@pytest.mark.parametrize("kind", LISTS)
def test_search_finds_literal_text_on_this_site_only(client, add, kind) -> None:
    for name in ("/a_b/", "/axb/"):
        add(kind, name)
    add(kind, "/a_b/ elsewhere", site="other")
    assert sorted(_names(_page(client, kind))) == ["/a_b/", "/axb/"]
    # `_` is a wildcard in LIKE; here it is just a character.
    assert _names(_page(client, kind, "?q=a_b")) == ["/a_b/"]
    missing = _page(client, kind, "?q=nothing")
    assert _names(missing) == []
    assert missing.select_one(f'main p a[href="{ROOT}/{kind}/"]') is not None
    assert missing.select_one('input[type="search"]')["value"] == "nothing"


def test_search_covers_the_other_shown_fields(client, add) -> None:
    add("tags", "Shown name", slug="address")
    add("redirects", "/from/", target="/destination/", note="Old campaign")
    add("not-found", "/dead/", last_referrer="https://links.example/")
    assert _names(_page(client, "tags", "?q=addr")) == ["Shown name"]
    assert _names(_page(client, "redirects", "?q=destin")) == ["/from/"]
    assert _names(_page(client, "redirects", "?q=campaign")) == ["/from/"]
    assert _names(_page(client, "not-found", "?q=links.example")) == ["/dead/"]


def test_tag_filter_shows_unused_tags(client, add) -> None:
    add("tags", "Used", used=True)
    add("tags", "Spare")
    soup = _page(client, "tags")
    assert _names(soup) == ["Used", "Spare"]
    assert _tabs(soup) == ["All 2", "Unused 1"]
    assert _names(_page(client, "tags", "?status=unused")) == ["Spare"]
    assert _tabs(_page(client, "tags", "?status=unused&q=used")) == ["All 1", "Unused 0"]


def test_redirect_filters_tell_origins_apart(client, add) -> None:
    add("redirects", "/hand/")
    add("redirects", "/slug/", source="slug-change", hit_count=1)
    add("redirects", "/ghost/", source="import:ghost", hit_count=2)
    add("redirects", "/off/", active=False, hit_count=3)
    soup = _page(client, "redirects")
    assert _names(soup) == ["/off/", "/ghost/", "/slug/", "/hand/"]
    assert _tabs(soup) == ["All 4", "Added by hand 2", "Automatic 1", "Imported 1", "Off 1"]
    shown = {
        key: _names(_page(client, "redirects", f"?status={key}"))
        for key in ("manual", "automatic", "imported", "off", "nonsense")
    }
    assert shown == {
        "manual": ["/off/", "/hand/"],
        "automatic": ["/slug/"],
        "imported": ["/ghost/"],
        "off": ["/off/"],
        "nonsense": ["/off/", "/ghost/", "/slug/", "/hand/"],
    }


def test_gone_redirect_shows_no_destination(client, add) -> None:
    add("redirects", "/gone/", target="/filler/", status_code=410, match_type=MatchType.PREFIX)
    row = _page(client, "redirects").select_one("tbody tr").get_text(" ", strip=True)
    assert "Gone" in row and "Prefix" in row and "/filler/" not in row


@pytest.mark.parametrize("kind", LISTS)
def test_pages_keep_the_search_and_never_run_out(client, add, kind) -> None:
    for number in range(51):
        add(kind, f"/find-{number}/")
    first = _page(client, kind, "?q=find")
    assert len(_names(first)) == 50
    link = first.select_one(".pager a")
    assert link.get_text(strip=True) == "Next"
    assert parse_qs(urlsplit(link["href"]).query) == {"q": ["find"], "page": ["2"]}
    last = _page(client, kind, "?q=find&page=99")
    assert len(_names(last)) == 1
    assert not set(_names(first)) & set(_names(last))
    assert "Page 2 of 2" in last.select_one(".pager").get_text(" ", strip=True)


@pytest.mark.parametrize("kind", LISTS)
def test_actions_return_to_the_view_they_were_used_from(client, add, kind) -> None:
    """Post every form in a row, and the 404s' bulk buttons, one by one."""
    view = "?q=find&page=1" if kind == "not-found" else "?status={}&q=find&page=1"
    view = view.format("unused" if kind == "tags" else "manual")
    add(kind, "/find-keep/")
    add(kind, "/find-0/")
    count = len(_actions(_page(client, kind, view)))
    assert count == {"tags": 3, "redirects": 1, "not-found": 5}[kind]
    for number in range(count):
        soup = _page(client, kind, view)
        action = _actions(soup)[number]
        row_id = soup.select_one("[name=ids]")["value"] if kind == "not-found" else None
        response = client.post(
            action, data={"_csrf_token": csrf_token(client)} | ({"ids": row_id} if row_id else {})
        )
        assert response.status_code == 302, action
        target = urlsplit(response.location)
        assert target.path == f"{ROOT}/{kind}/", action
        assert parse_qs(target.query) == parse_qs(view[1:]), action
        add(kind, f"/find-{number + 1}/")


def _actions(soup: BeautifulSoup) -> list[str]:
    """Where the first row's forms and the bulk buttons post to."""
    row = soup.select_one("tbody tr")
    bulk = soup.select_one("#notfound-bulk")
    actions = [form["action"] for form in row.select("form")]
    if bulk is not None:
        actions += [button.get("formaction", bulk["action"]) for button in bulk.select("button")]
    return actions


def test_bulk_form_owns_the_row_checkboxes(client, add) -> None:
    row_id = add("not-found", "/dead/")
    soup = _page(client, "not-found")
    box = soup.select_one("#notfound-list input[type=checkbox]")
    assert (box["name"], box["value"], box["form"]) == ("ids", str(row_id), "notfound-bulk")
    form = soup.select_one("form#notfound-bulk")
    assert form.select_one('[name="_csrf_token"]') is not None
    assert form.select("form") == [] and form.find_parent("form") is None


def test_authors_only_look_at_redirects(admin_app, ids, client, add) -> None:
    add("redirects", "/old/")
    editing = f'a[href*="{ROOT}/redirects/new"], a[href$="/edit"], tbody form'
    assert len(_page(client, "redirects").select(editing)) == 4
    author = _page(_as(admin_app, ids["author"]), "redirects")
    assert _names(author) == ["/old/"]
    assert author.select(editing) == []


@pytest.mark.parametrize("label", ["Eelco's", "'); alert(1); ('", '"><b>x</b>', "a\\"])
def test_a_tag_name_cannot_run_as_script(client, add, label) -> None:
    """Authors name tags; editors press the buttons that ask about them."""
    add("tags", label, slug="odd", used=True)
    add("tags", "Plain")
    row = _page(client, "tags").select_one("tbody tr")
    scripts = [form["onsubmit"] for form in row.select("form[onsubmit]")]
    assert len(scripts) == 2
    for script in scripts:
        # One string literal and nothing else, still naming the tag.
        literal = re.fullmatch(r"return confirm\((\".*\")\);", script)
        assert literal is not None, script
        assert label in json.loads(literal[1])


def test_a_token_name_cannot_run_as_script(client, ids, db_session_factory) -> None:
    label = "Eelco's '); alert(1); ('"
    with db_session_factory() as db:
        db.add(
            PersonalAccessToken(user_id=ids["editor"], name=label, public_id="p", secret_hash="x")
        )
        db.commit()
    soup = BeautifulSoup(client.get("/admin/account/tokens/").data, "html.parser")
    script = soup.select_one("button[onclick]")["onclick"]
    literal = re.fullmatch(r"return confirm\((\".*\")\);", script)
    assert literal is not None, script
    assert label in json.loads(literal[1])


@pytest.mark.parametrize("action", ["rename", "merge"])
def test_a_tag_change_that_succeeds_returns_to_the_same_view(client, add, action) -> None:
    source, target = add("tags", "Find me"), add("tags", "Other")
    data = {"label": "Found", "slug": "found", "target_tag_id": target}
    response = client.post(
        f"{ROOT}/tags/{source}/{action}?status=unused&q=find&page=1",
        data=data | {"_csrf_token": csrf_token(client)},
    )
    with client.session_transaction() as sess:
        assert sess["_flashes"][0][0] == "success"
    query = parse_qs(urlsplit(response.location).query)
    assert query == {"status": ["unused"], "q": ["find"], "page": ["1"]}


def test_lasting_actions_ask_first(client, add) -> None:
    add("not-found", "/dead/")
    add("redirects", "/old/")
    soup = _page(client, "not-found")
    gone, ignore = soup.select("#notfound-bulk button[formaction]")
    row = soup.select_one('#notfound-list form[action*="/ignore"]')
    delete = _page(client, "redirects").select_one("tbody form")
    for script in (gone["onclick"], ignore["onclick"], row["onsubmit"], delete["onsubmit"]):
        assert script.startswith("return confirm(")


def test_empty_redirects_list_offers_a_new_one_to_editors_only(admin_app, ids, client) -> None:
    link = f'main a[href="{ROOT}/redirects/new"]'
    assert len(_page(client, "redirects").select(link)) == 2
    assert _page(_as(admin_app, ids["author"]), "redirects").select(link) == []


def test_an_apostrophe_in_an_email_keeps_the_confirmation(
    admin_app, ids, db_session_factory
) -> None:
    with db_session_factory() as db:
        user = User(email="o'neil@example.com", display_name="O", is_active=True)
        db.add(user)
        db.flush()
        db.add(UserSiteRole(user_id=user.id, site_id=ids["site"], role="author"))
        db.commit()
    scripts = [
        form["onsubmit"]
        for form in _page(_as(admin_app, ids["owner"]), "team").select("form[onsubmit]")
    ]
    script = next(script for script in scripts if "neil" in script)
    literal = re.fullmatch(r"return confirm\((\".*\")\);", script)
    assert literal is not None, script
    assert "o'neil@example.com" in json.loads(literal[1])
