"""The post and page editors: one save bar, grouped settings, no hidden surprises."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup, Tag
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from bragi.core.models.page import Page
from bragi.core.models.post import Post
from tests.conftest import csrf_token, save_page
from tests.integration import test_admin_link_permissions as links
from tests.integration import test_pages_list as pages_list

admin_app = links.admin_app
ids = links.ids
ROOT = "/admin/sites/blog"


@pytest.fixture
def client(admin_app: Flask, db_session: Session) -> FlaskClient:
    return links._client(admin_app, db_session, "editor")


def _soup(client: FlaskClient, path: str) -> BeautifulSoup:
    resp = client.get(ROOT + path)
    assert resp.status_code == 200
    return BeautifulSoup(resp.data, "html.parser")


def _form(soup: BeautifulSoup) -> Tag:
    form = soup.select_one("form[data-editor-recovery]")
    assert form is not None
    return form


def _submits(form: Tag) -> list[Tag]:
    """The form's own submit buttons; `form=` hands a button to another form."""
    return [
        b
        for b in form.select("button")
        if b.get("type", "submit") == "submit" and not b.has_attr("form")
    ]


@pytest.mark.parametrize("kind", ["post", "page"])
@pytest.mark.parametrize(
    ("view", "labels"),
    [
        ("new", ["Create"]),
        ("draft", ["Save"]),
        ("live", ["Save live", "Stage edits"]),
        ("copy", ["Save working copy"]),
    ],
)
def test_save_comes_first_and_sits_in_the_bar(
    client: FlaskClient,
    db_session: Session,
    ids: dict[str, int],
    kind: str,
    view: str,
    labels: list[str],
) -> None:
    """Enter in a text field uses the first submit button of the form, so that
    must be Save and never "Update previews"."""
    row = db_session.get(Post if kind == "post" else Page, ids[kind])
    assert row is not None
    if view == "draft":
        row.status = "draft"
        db_session.commit()
    path = f"/{kind}s/{ids[kind]}/edit"
    if view == "new":
        path = f"/{kind}s/new"
    if view == "copy":
        links._stage(client, f"{ROOT}/{kind}s/{ids[kind]}", kind="static")
        path = f"/{kind}s/{ids[kind]}/working-copy"
    form = _form(_soup(client, path))
    submits = _submits(form)
    assert [b.get_text(strip=True) for b in submits] == [*labels, "Update previews"]
    assert submits[0] in form.select(".editor-head button")
    assert not submits[0].has_attr("formaction")


@pytest.mark.parametrize("kind", ["post", "page"])
def test_promote_and_discard_belong_to_their_own_forms(
    client: FlaskClient, ids: dict[str, int], kind: str
) -> None:
    links._stage(client, f"{ROOT}/{kind}s/{ids[kind]}", kind="static")
    soup = _soup(client, f"/{kind}s/{ids[kind]}/working-copy")
    assert soup.select("form form") == []
    for action in ("promote", "discard"):
        form = soup.select_one(f'form[action$="/working-copy/{action}"]')
        assert form is not None
        for name in ("_csrf_token", "_edit_token"):
            assert form.select_one(f"input[name={name}]") is not None
        button = soup.select_one(f'button[form="{form["id"]}"]')
        assert button is not None and action in button.get_text().lower()
    skip = soup.select("input[type=checkbox][name=skip_redirect]")
    assert [str(box.get("form")) for box in skip] == ["promote-working-copy"]


@pytest.mark.parametrize("kind", ["post", "page"])
def test_search_settings_are_folded_unless_they_matter(
    client: FlaskClient, db_session: Session, ids: dict[str, int], kind: str
) -> None:
    path = f"/{kind}s/{ids[kind]}/edit"

    def folded(soup: BeautifulSoup) -> bool:
        details = soup.select_one("details#search-sharing")
        assert details is not None
        assert details.select_one("#meta_title") and details.select_one("#metadata-preview")
        return not details.has_attr("open")

    soup = _soup(client, path)
    assert folded(soup)
    token = _form(soup).select_one("input[name=_edit_token]")
    assert token is not None
    preview = client.post(
        ROOT + path,
        data={
            "_csrf_token": csrf_token(client),
            "_edit_token": str(token["value"]),
            "_metadata_preview": "1",
            "title": "Title",
            "slug": "slug",
        },
    )
    previewed = BeautifulSoup(preview.data, "html.parser")
    assert not folded(previewed)
    # The page reloads at the preview, not at its top.
    focused = previewed.select_one("button[autofocus]")
    assert focused is not None and focused["name"] == "_metadata_preview"
    row = db_session.get(Post if kind == "post" else Page, ids[kind])
    assert row is not None
    row.noindex = True
    db_session.commit()
    assert not folded(_soup(client, path))


def test_parents_are_offered_as_a_tree(client: FlaskClient, db_session: Session) -> None:
    about = pages_list._add(db_session, "about", menu_order=2)
    team = pages_list._add(db_session, "team", about)
    pages_list._add(db_session, "lead", team)
    pages_list._add(db_session, "zoo", menu_order=1)
    soup = _soup(client, f"/pages/{team.id}/edit")
    options = [o.get_text().strip("\n ") for o in soup.select("#parent_id option")]
    # Not the page itself, nor what is below it.
    assert "Team" not in "".join(options) and "Lead" not in "".join(options)
    assert options.index("Zoo") < options.index("About")
    options = _soup(client, "/pages/new").select("#parent_id option")
    options = _soup(client, "/pages/new").select("#parent_id option")
    new = [o.get_text().strip("\n ") for o in options]
    start = new.index("About")
    assert new[start + 1 : start + 3] == ["\u00a0" * 3 + "Team", "\u00a0" * 6 + "Lead"]


def test_saving_keeps_a_page_below_its_archived_parent(
    client: FlaskClient, db_session: Session
) -> None:
    old = pages_list._add(db_session, "old", status="archived")
    child = pages_list._add(db_session, "child", old)
    assert save_page(client, child.id, title="Renamed").status_code == 302
    db_session.expire_all()
    saved = db_session.scalars(select(Page).where(Page.id == child.id)).one()
    assert (saved.title, saved.parent_id) == ("Renamed", old.id)
    # Still no choice for other pages.
    assert "Old" not in _soup(client, "/pages/new").select("#parent_id")[0].get_text()


@pytest.mark.parametrize("kind", ["post", "page"])
def test_head_shows_status_and_links(client: FlaskClient, ids: dict[str, int], kind: str) -> None:
    soup = _soup(client, f"/{kind}s/{ids[kind]}/edit")
    head = _form(soup).select_one(".editor-head")
    assert head is not None
    badge = head.select_one(".badge")
    assert badge is not None and badge.get_text(strip=True) == "Published"
    hrefs = [str(a["href"]) for a in head.select("a")]
    assert any(h.endswith("/revisions") for h in hrefs)
    assert all(client.get(h).status_code == 200 for h in hrefs)


@pytest.mark.parametrize("kind", ["post", "page"])
def test_no_link_or_action_is_broken(client: FlaskClient, ids: dict[str, int], kind: str) -> None:
    """The partials look addresses up by name; a wrong name renders as an
    empty string or as a Python object, not as an error."""
    links._stage(client, f"{ROOT}/{kind}s/{ids[kind]}", kind="static")
    for path in (
        f"/{kind}s/new",
        f"/{kind}s/{ids[kind]}/edit",
        f"/{kind}s/{ids[kind]}/working-copy",
    ):
        main = _soup(client, path).select_one("main")
        assert main is not None
        found = [
            str(tag[attribute])
            for attribute in ("href", "action", "formaction")
            for tag in main.select(f"[{attribute}]")
        ]
        assert found and [a for a in found if not a.startswith(("/", "https://"))] == []


def test_rerender_without_schedule_fields_keeps_the_site_timezone(client: FlaskClient) -> None:
    """An empty timezone would be posted back, and refused, at every later save."""
    response = client.post(
        ROOT + "/posts/new",
        data={
            "_csrf_token": csrf_token(client),
            "_metadata_preview": "1",
            "title": "Title",
            "slug": "slug",
            "status": "draft",
        },
    )
    assert response.status_code == 200
    field = BeautifulSoup(response.data, "html.parser").select_one("[name=schedule_timezone]")
    assert field is not None and field["value"] == "UTC"
