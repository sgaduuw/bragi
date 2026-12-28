"""Run: uv run --with playwright pytest -q tests/browser/test_admin_lists.py."""

import pytest
from sqlalchemy import select
from tests.browser import test_schedule_toggle as browser
from tests.integration import test_admin_lists as lists
from tests.integration.conftest import file_db_engine, migrated_db_url  # noqa: F401

from bragi.core.models.not_found import NotFound

admin_app = lists.admin_app
db_engine = browser.db_engine
ids = lists.ids
add = lists.add


@pytest.fixture
def client(admin_app, ids):
    client = lists._as(admin_app, ids["editor"])
    client.get(lists.ROOT + "/tags/")
    return client


def _statuses(factory) -> dict[str, str]:
    with factory() as db:
        return {row.path: row.status for row in db.scalars(select(NotFound))}


def test_bulk_buttons_act_on_the_selected_rows(client, add, db_session_factory) -> None:
    for path in ("/a/", "/b/", "/c/"):
        add("not-found", path)
    with browser.open_page(client, lists.ROOT + "/not-found/") as page:
        count, everything = page.locator("#notfound-selected"), page.locator("#notfound-select-all")
        everything.check()
        assert count.inner_text() == "3"
        page.get_by_label("Select /b/").uncheck()
        assert count.inner_text() == "2"
        assert everything.evaluate("el => el.indeterminate && !el.checked")
        with page.expect_navigation():
            page.locator("#notfound-bulk").get_by_role("button", name="Ignore for good").click()
    assert _statuses(db_session_factory) == {"/a/": "ignored", "/b/": "open", "/c/": "ignored"}


def test_a_tag_name_is_shown_not_run(client, add) -> None:
    label = "'); window.ran = true; ('"
    add("tags", label, slug="odd")
    with browser.open_page(client, lists.ROOT + "/tags/") as page:
        asked = []
        page.on("dialog", lambda dialog: asked.append(dialog.message))
        page.locator(".row-actions > summary").click()
        page.evaluate(
            "document.querySelector('.row-actions > .dropdown-panel > form')"
            ".addEventListener('submit', e => e.preventDefault())"
        )
        page.get_by_role("button", name="Delete").click()
        assert page.evaluate("window.ran") is None
        assert len(asked) == 1 and label in asked[0]


def test_enter_on_a_checkbox_does_nothing(client, add, db_session_factory) -> None:
    """Enter would otherwise press the form's first button, Dismiss."""
    add("not-found", "/a/", count=2)
    add("not-found", "/b/")
    with browser.open_page(client, lists.ROOT + "/not-found/") as page:
        page.get_by_label("Select /a/").check()
        for box in ("Select /b/", "Select all on this page"):
            page.get_by_label(box).press("Enter")
        page.wait_for_timeout(500)
    assert _statuses(db_session_factory) == {"/a/": "open", "/b/": "open"}


def test_back_does_not_tick_another_row(client, add) -> None:
    """The browser restores ticks by position, and the list has changed."""
    add("not-found", "/a/", count=2)
    add("not-found", "/b/")
    with browser.open_page(client, lists.ROOT + "/not-found/") as page:
        page.locator("#notfound-select-all").check()
        with page.expect_navigation():
            page.locator("#notfound-bulk").get_by_role("button", name="Dismiss").click()
        add("not-found", "/new/")
        page.go_back()
        page.wait_for_timeout(500)
        assert page.locator("[name=ids]").count() == 1
        assert not page.get_by_label("Select /new/").is_checked()
        assert not page.locator("#notfound-select-all").is_checked()
        assert page.locator("#notfound-selected").inner_text() == "0"
