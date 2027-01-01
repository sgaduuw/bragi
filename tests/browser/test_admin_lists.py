"""Run: uv run --with playwright pytest -q tests/browser/test_admin_lists.py."""

import pytest
from sqlalchemy import select
from tests.browser import test_schedule_toggle as browser
from tests.integration import test_admin_lists as lists
from tests.integration import test_admin_media_lists as media_lists
from tests.integration.conftest import file_db_engine, migrated_db_url  # noqa: F401

from bragi.core.models.attachment import Attachment
from bragi.core.models.not_found import NotFound
from bragi.core.models.site import Site

admin_app = lists.admin_app
db_engine = browser.db_engine
ids = lists.ids
add = lists.add
media = pytest.fixture(name="media")(media_lists.add.__wrapped__)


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
        count, everything = page.locator("[data-selected]"), page.locator("[data-select-all]")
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
        page.locator("[data-select-all]").check()
        with page.expect_navigation():
            page.locator("#notfound-bulk").get_by_role("button", name="Dismiss").click()
        add("not-found", "/new/")
        page.go_back()
        page.wait_for_timeout(500)
        assert page.locator("[name=ids]").count() == 1
        assert not page.get_by_label("Select /new/").is_checked()
        assert not page.locator("[data-select-all]").is_checked()
        assert page.locator("[data-selected]").inner_text() == "0"


def test_a_picked_file_name_is_shown_not_run(client, media) -> None:
    name = "<img src=x onerror=window.ran=true>.png"
    media("attachments", name, content_type="image/png", width=8, height=6, alt_text='"><i>alt</i>')
    with browser.open_page(client, lists.ROOT + "/posts/new") as page:
        field = page.locator(".image-picker-field").first
        field.locator(".image-picker-pick").evaluate("el => el.click()")
        page.locator("dialog[open] .picker-card").click()
        page.wait_for_timeout(300)
        assert page.evaluate("window.ran") is None
        assert field.locator(".image-picker-filename").text_content() == name
        assert field.locator(".image-picker-preview img").count() == 1
        assert field.locator("img").get_attribute("alt") == '"><i>alt</i>'


def test_alt_text_is_saved_in_the_list(client, media, db_session_factory) -> None:
    row = media("attachments", "a.png", content_type="image/png", width=8, height=6)
    with browser.open_page(client, lists.ROOT + "/attachments/?status=missing-alt") as page:
        page.get_by_label("Alt text for a.png").fill("A lake")
        page.get_by_label("Alt text for a.png").press("Enter")
        page.locator("tbody [role=status]", has_text="Saved").wait_for()
        assert page.get_by_label("Alt text for a.png").input_value() == "A lake"
    with db_session_factory() as db:
        assert db.get(Attachment, row).alt_text == "A lake"


def test_back_does_not_put_alt_text_on_another_image(client, media) -> None:
    """The browser restores fields by position, and the saved image left the list."""
    media("attachments", "second.png", content_type="image/png")
    media("attachments", "first.png", content_type="image/png")
    with browser.open_page(client, lists.ROOT + "/attachments/?status=missing-alt") as page:
        field = page.get_by_label("Alt text for first.png")
        field.fill("A lake")
        field.press("Enter")
        page.locator("tbody [role=status]", has_text="Saved").wait_for()
        with page.expect_navigation():
            page.locator("tbody a.bulk-row-title").first.click()
        page.go_back()
        page.wait_for_timeout(500)
        assert page.locator("tbody a.bulk-row-title").all_inner_texts() == ["second.png"]
        assert page.get_by_label("Alt text for second.png").input_value() == ""


def test_a_long_word_in_a_mention_does_not_widen_the_page(client, media) -> None:
    media("webmentions", "Ann", content_text="y" * 280)
    with browser.open_page(client, f"{lists.ROOT}/webmentions/") as page:
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


def test_a_file_address_does_not_widen_the_page_on_a_phone(client, media) -> None:
    file_id = media("attachments", "a.tar.gz", content_type="application/gzip")
    with browser.open_page(client, f"{lists.ROOT}/attachments/{file_id}/edit") as page:
        page.set_viewport_size({"width": 375, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("kind", ["attachments", "webmentions"])
def test_selecting_rows_works_the_same_in_the_other_lists(client, media, kind) -> None:
    media(kind, "a")
    media(kind, "b")
    with browser.open_page(client, f"{lists.ROOT}/{kind}/") as page:
        page.get_by_label("Select all on this page").check()
        page.get_by_label("Select b").uncheck()
        assert page.locator(".bulk-form [role=status]").inner_text() == "1 selected"
        page.get_by_label("Select a", exact=True).press("Enter")
        page.wait_for_timeout(300)
        assert page.locator("tbody tr").count() == 2
        with page.expect_navigation():
            page.locator(".bulk-form button").last.click()
        text = page.locator("main").inner_text()
        assert (
            ("Review media deletion" in text) if kind == "attachments" else ("Rejected 1" in text)
        )


def test_the_site_menu_appears_when_sites_leads_into_the_only_site(client) -> None:
    with browser.open_page(client, "/admin/account/profile") as page:
        assert page.locator(".rail-body a").count() == 0
        with page.expect_response(lambda r: r.url.endswith(lists.ROOT + "/")):
            page.locator(".rail-foot").get_by_role("link", name="Sites", exact=True).click()
        page.get_by_role("heading", name="Continue writing").wait_for()
        assert page.locator(".rail-body").get_by_role("link", name="Pages").is_visible()


def test_the_two_images_of_site_settings_are_chosen_apart(
    admin_app, ids, media, db_session_factory
) -> None:
    for name in ("cover.png", "icon.png"):
        media("attachments", name, content_type="image/png", width=8, height=8)
    client = lists._as(admin_app, ids["owner"])
    client.get(lists.ROOT + "/tags/")
    with browser.open_page(client, lists.ROOT + "/current/edit") as page:
        icon = page.locator("#image-picker-field--icon_image_id")
        icon.locator(".image-picker-pick").click()
        page.locator("dialog[open] .picker-card", has_text="icon.png").click()
        assert icon.locator(".image-picker-filename").text_content() == "icon.png"
        assert page.locator("#default_featured_image_id").input_value() == ""
        icon.locator("xpath=ancestor::form").evaluate("form => form.requestSubmit()")
        page.wait_for_load_state("networkidle")
    with db_session_factory() as db:
        site = db.scalars(select(Site).where(Site.slug == "blog")).one()
        assert db.get(Attachment, site.icon_image_id).filename == "icon.png"
        assert site.default_featured_image_id is None
