"""The site dashboard, the list of sites and the way in to them."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup
from flask import Flask, render_template
from flask.testing import FlaskClient
from sqlalchemy import update
from sqlalchemy.orm import Session, sessionmaker

from bragi import __version__
from bragi.api import AdminNotice, AdminTask, hookimpl
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.redirect import MatchType, Redirect
from bragi.core.models.site import Site
from bragi.core.models.webmention import WebmentionStatus
from bragi.settings import settings
from tests.integration import test_admin_link_permissions as permissions
from tests.integration import test_admin_lists as lists
from tests.integration import test_admin_media_lists as media_lists

admin_app = lists.admin_app
ids = lists.ids
client = lists.client
add = lists.add
media = pytest.fixture(name="media")(media_lists.add.__wrapped__)  # type: ignore[attr-defined]
ROOT = lists.ROOT
BODY = {"body_markdown": "", "body_html": "", "body_excerpt": ""}


def _soup(client: FlaskClient, path: str = f"{ROOT}/") -> BeautifulSoup:
    response = client.get(path)
    assert response.status_code == 200
    return BeautifulSoup(response.data, "html.parser")


def _section(soup: BeautifulSoup, heading: str) -> Any:
    return next(s for s in soup.select(".dashboard section") if s.h2.text == heading)


def _writing(soup: BeautifulSoup) -> list[tuple[str, str, str]]:
    return [
        (li.a.text, li.small.text.split()[0], li.select_one(".badge").text)
        for li in _section(soup, "Continue writing").select("li")
    ]


def _tasks(soup: BeautifulSoup) -> dict[str, int]:
    return {
        li.a.text: int(li.select_one(".badge").text)
        for li in _section(soup, "Needs attention").select("li")
    }


@pytest.fixture
def write(ids: dict[str, int], db_session_factory: sessionmaker[Session]) -> Any:
    """Add a post or page, last edited on `day`, with staged edits made on `staged`."""

    def _write(
        kind: str,
        title: str,
        day: int,
        *,
        staged: int | None = None,
        by: str = "owner",
        site: str = "site",
        status: str = "draft",
    ) -> int:
        common = {"site_id": ids[site], "title": title, "slug": title.lower(), **BODY}
        with db_session_factory() as db:
            row: Any
            if kind == "post":
                row = Post(author_id=ids[by], status=status, **common)
            else:
                row = Page(author_id=ids[by], status=status, kind=PageKind.STATIC, **common)
            row.updated_at = datetime(2026, 3, day)
            db.add(row)
            db.flush()
            if staged is not None:
                copy: Any
                if kind == "post":
                    copy = PostWorkingCopy(post_id=row.id, **common)
                else:
                    copy = PageWorkingCopy(page_id=row.id, kind=PageKind.STATIC, **common)
                copy.updated_at = datetime(2026, 3, staged)
                db.add(copy)
            db.commit()
            return int(row.id)

    return _write


def test_continue_writing_lists_unfinished_work_last_edited_first(client, write) -> None:
    write("post", "Old draft", 2)
    write("page", "Page draft", 4)
    # Placed by when the edits were staged, not by the live post's own date.
    write("post", "Live post", 1, staged=5, status=PostStatus.PUBLISHED)
    write("page", "Live page", 9, staged=3, status=PageStatus.PUBLISHED)
    # Taken offline while edits were staged: one row.
    write("post", "Both", 8, staged=1)
    write("page", "Both pages", 8, staged=1)
    write("post", "Done", 9, status=PostStatus.PUBLISHED)
    write("page", "Done page", 9, status=PageStatus.PUBLISHED)
    write("post", "Elsewhere", 9, site="other")
    write("post", "Staged elsewhere", 9, staged=9, site="other")
    write("page", "Elsewhere page", 9, staged=9, site="other")
    assert _writing(_soup(client)) == [
        ("Live post", "Post", "Staged edits"),
        ("Page draft", "Page", "Draft"),
        ("Live page", "Page", "Staged edits"),
        ("Old draft", "Post", "Draft"),
        ("Both", "Post", "Staged edits"),
        ("Both pages", "Page", "Staged edits"),
    ]


@pytest.mark.parametrize("role", ["author", "editor", "admin", "owner", "superuser"])
def test_every_listed_item_opens(admin_app: Flask, ids, write, add, media, role) -> None:
    write("post", "Mine", 1, by="author")
    write("post", "Not mine", 2)
    write("post", "Staged post", 3, staged=3, by="author", status=PostStatus.PUBLISHED)
    write("page", "Page", 4, by="author")
    write("page", "Staged page", 5, staged=5, status=PageStatus.PUBLISHED)
    add("not-found", "/gone/")
    media("attachments", "a.png", content_type="image/png")
    media("webmentions", "Ann")
    client = lists._as(admin_app, ids[role])
    soup = _soup(client)
    titles = [title for title, _, _ in _writing(soup)]
    if role == "author":
        # What the editors would refuse an author is not offered.
        assert titles == ["Mine"]
        assert _tasks(soup) == {"Images without alt text": 1}
    else:
        assert titles == ["Staged page", "Page", "Staged post", "Not mine", "Mine"]
        assert len(_tasks(soup)) == 3
    links = [a["href"] for a in soup.select(".dashboard a, .page-head a[href^='/']")]
    assert len(links) == len(titles) + len(_tasks(soup)) + 1
    assert {client.get(href).status_code for href in links} == {200}


def test_a_long_list_says_what_it_leaves_out(client, write) -> None:
    for day in range(1, 9):
        write("post", f"Draft {day}", day)
    section = _section(_soup(client), "Continue writing")
    assert len(section.select("li")) == 8
    assert section.p is None
    write("post", "Draft 9", 9)
    section = _section(_soup(client), "Continue writing")
    assert [li.a.text for li in section.select("li")] == [f"Draft {n}" for n in range(9, 1, -1)]
    assert "The 8 most recent of 9." in " ".join(section.p.text.split())


def test_counts_match_the_lists_they_link_to(
    client, ids, add, media, db_session_factory: sessionmaker[Session]
) -> None:
    for n in range(3):
        add("not-found", f"/open-{n}/")
    add("not-found", "/ignored/", status="ignored")
    add("not-found", "/covered/")
    add("not-found", "/elsewhere/", site="other")
    with db_session_factory() as db:
        db.add(
            Redirect(
                site_id=ids["site"],
                source_path="/covered/",
                target="/x/",
                match_type=MatchType.EXACT,
            )
        )
        db.commit()
    media("attachments", "none.png", content_type="image/png")
    media("attachments", "blank.png", content_type="image/png", alt_text="")
    media("attachments", "good.png", content_type="image/png", alt_text="A cat")
    media("attachments", "file.txt")
    media("attachments", "elsewhere.png", content_type="image/png", site="other")
    media("webmentions", "New")
    media("webmentions", "Shown", approved=True)
    media("webmentions", "No", status=WebmentionStatus.REJECTED)
    media("webmentions", "Elsewhere", site="other")

    soup = _soup(client)
    assert list(_tasks(soup).items()) == [
        ("Images without alt text", 2),
        ("Open 404s", 3),
        ("Webmentions to review", 1),
    ]
    for li in _section(soup, "Needs attention").select("li"):
        rows = _soup(client, li.a["href"]).select("tbody tr")
        assert len(rows) == int(li.select_one(".badge").text), li.a.text


def test_an_idle_site_says_so(client) -> None:
    soup = _soup(client)
    assert "No drafts or staged edits." in _section(soup, "Continue writing").text
    assert "Nothing is waiting for you." in _section(soup, "Needs attention").text


def test_plugins_add_tasks_through_the_hook(admin_app: Flask, client) -> None:
    class Plugin:
        @hookimpl
        def admin_tasks(self, site: Any, session: Any) -> list[AdminTask]:
            assert session.get(Site, site.id) is not None
            endpoint = "post_admin.list_posts"
            return [
                AdminTask(label="Things", count=4, endpoint=endpoint, permission="editor"),
                AdminTask(label="Not yours", count=4, endpoint=endpoint, permission="admin"),
                AdminTask(label="None left", count=0, endpoint=endpoint),
            ]

    admin_app.extensions["plugin_manager"].register(Plugin())
    assert _tasks(_soup(client)) == {"Things": 4}


def test_view_site_only_when_visitors_can_reach_it(
    client, ids, db_session_factory: sessionmaker[Session]
) -> None:
    def link() -> list[str]:
        return [a["href"] for a in _soup(client).select(".page-head a") if a.text == "View site"]

    def change(**values: Any) -> None:
        with db_session_factory() as db:
            db.execute(update(Site).where(Site.id == ids["site"]).values(**values))
            db.commit()

    change(canonical_url="https://blog.example.com/")
    assert link() == ["https://blog.example.com/"]
    change(canonical_url="")
    assert link() == []
    change(canonical_url="https://blog.example.com", active=False)
    assert link() == []
    assert _soup(client).select_one(".page-head .badge").text == "Inactive"


def test_the_dashboard_shows_a_notice_once(client) -> None:
    soup = _soup(client)
    assert len(soup.select(".notice-card")) == 1
    assert soup.select(".notice-rail") == []
    assert len(_soup(client, f"{ROOT}/posts/").select(".notice-rail")) == 1


class Dismissible:
    @hookimpl
    def admin_notices(self, site: Any) -> list[AdminNotice]:
        return [AdminNotice(key="test.tip", severity="info", title="A tip")]


@pytest.mark.parametrize("role", ["author", "editor"])
def test_notice_buttons_work_for_those_who_see_them(admin_app: Flask, ids, role) -> None:
    admin_app.extensions["plugin_manager"].register(Dismissible())
    client = lists._as(admin_app, ids[role])
    card = _soup(client).select_one("#notice-test-tip")
    buttons = card.select("button")
    assert len(buttons) == (2 if role == "editor" else 0)
    for button in buttons:
        response = client.post(
            button["hx-post"], data=json.loads(button["hx-vals"]), headers={"HX-Request": "true"}
        )
        assert response.status_code == 204
        assert _soup(client).select_one("#notice-test-tip") is None


# --------------------------- the list of sites ---------------------------


def test_the_front_door_leads_to_the_right_page(admin_app: Flask, ids) -> None:
    def landing(who: str) -> str:
        return str(lists._as(admin_app, ids[who]).get("/", follow_redirects=True).request.path)

    assert landing("editor") == f"{ROOT}/"  # one site
    assert landing("owner") == "/admin/sites/"  # two
    assert landing("superuser") == "/admin/sites/"


def test_sites_list_shows_what_needs_attention(
    admin_app: Flask, ids, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        db.execute(update(Site).where(Site.id == ids["other"]).values(active=False))
        db.commit()
    client = lists._as(admin_app, ids["superuser"])
    active, inactive = _soup(client, "/admin/sites/").select("tbody tr")
    assert "1 action required" in " ".join(active.text.split())
    assert len(active.select(".notice-dot--action-required")) == 1
    assert inactive.select(".notice-dots") == []
    assert [b.text for b in inactive.select(".badge")] == ["Inactive"]
    assert [el.text for el in active.select(".dropdown-panel :is(a, button)")] == [
        "View site",
        "Deactivate",
    ]
    assert [el.text for el in inactive.select(".dropdown-panel :is(a, button)")] == ["Activate"]


def test_members_get_no_superuser_actions(admin_app: Flask, ids) -> None:
    soup = _soup(lists._as(admin_app, ids["owner"]), "/admin/sites/")
    assert len(soup.select("tbody tr")) == 2
    assert soup.select("main form") == []
    assert {a.text for a in soup.select(".dropdown-panel a[target]")} == {"View site"}


def test_the_account_menu_shows_the_version(admin_app: Flask, db_session: Session, ids) -> None:
    client = permissions._client(admin_app, db_session, "author")
    assert _soup(client).select_one("#user-menu small").text == f"bragi {__version__}"


def test_warnings_are_counted_in_words(admin_app: Flask) -> None:
    with admin_app.test_request_context():
        texts = [
            render_template(
                "admin/_notice_dots.html",
                summary=SimpleNamespace(
                    needs_attention=True, action_required_count=0, warn_count=n
                ),
            )
            for n in (1, 2)
        ]
    assert ["1 warning<" in t for t in texts] == [True, False]
    assert "2 warnings<" in texts[1]


def test_an_authors_own_draft_stays_listed_when_an_editor_staged_edits(
    admin_app: Flask, ids, write
) -> None:
    post_id = write("post", "Mine", 1, staged=2, by="author")
    author = lists._as(admin_app, ids["author"])
    assert author.get(f"{ROOT}/posts/{post_id}/edit").status_code == 200
    assert _writing(_soup(author)) == [("Mine", "Post", "Draft")]


def test_view_site_with_a_trailing_slash_in_the_delivery_base_url(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "delivery_base_url", "http://localhost:5001/")
    links = [a["href"] for a in _soup(client).select(".page-head a") if a.text == "View site"]
    assert links == ["http://localhost:5001/"]


@pytest.mark.parametrize("fault", ["raises", "bad link"])
def test_a_failing_plugin_does_not_take_the_dashboard_down(
    admin_app: Flask, client, add, caplog, fault
) -> None:
    class Broken:
        @hookimpl
        def admin_tasks(self) -> list[AdminTask]:
            if fault == "raises":
                raise RuntimeError("plugin table is missing")
            return [AdminTask(label="Lost", count=1, endpoint="no.such_endpoint")]

    admin_app.extensions["plugin_manager"].register(Broken(), name="broken")
    add("not-found", "/gone/")
    assert _tasks(_soup(client)) == {"Open 404s": 1}
    assert "admin_tasks in plugin 'broken' failed" in caplog.text


def test_a_plugin_that_returns_none_has_not_failed(admin_app: Flask, client, add, caplog) -> None:
    class Quiet:
        @hookimpl
        def admin_tasks(self) -> None:
            return None

    admin_app.extensions["plugin_manager"].register(Quiet(), name="quiet")
    add("not-found", "/gone/")
    assert _tasks(_soup(client)) == {"Open 404s": 1}
    assert "admin_tasks in plugin" not in caplog.text


def test_a_task_without_a_label_does_not_take_the_dashboard_down(
    admin_app: Flask, client, add
) -> None:
    label: Any = None

    class Unlabelled:
        @hookimpl
        def admin_tasks(self) -> list[AdminTask]:
            return [AdminTask(label=label, count=1, endpoint="post_admin.list_posts")]

    admin_app.extensions["plugin_manager"].register(Unlabelled(), name="unlabelled")
    add("not-found", "/gone/")
    assert _tasks(_soup(client))["Open 404s"] == 1


def test_a_failed_write_in_one_plugin_does_not_hide_the_others(
    admin_app: Flask, client, add, caplog
) -> None:
    """It leaves the shared session unusable until a rollback."""

    class Writer:
        @hookimpl(trylast=True)  # the dashboard asks this one first
        def admin_tasks(self, session: Any) -> list[AdminTask]:
            session.add(Post(site_id=99999, slug="q", title=None, author_id=1))
            session.flush()
            return []

    admin_app.extensions["plugin_manager"].register(Writer(), name="writer")
    add("not-found", "/gone/")
    assert _tasks(_soup(client)) == {"Open 404s": 1}
    assert "admin_tasks in plugin 'writer' failed" in caplog.text
