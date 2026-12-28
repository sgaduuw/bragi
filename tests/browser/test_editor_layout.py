"""Run: uv run --with playwright pytest -q tests/browser/test_editor_layout.py."""

import pytest
from tests.browser import test_schedule_toggle as toggle
from tests.integration.conftest import file_db_engine, migrated_db_url  # noqa: F401

admin_app = toggle.admin_app
db_engine = toggle.db_engine
editor = toggle.editor
page = toggle.page  # Posts only; skips for pages.
SAVE = ".editor-head button[type=submit]"


def _reopen(page) -> None:
    page.reload()
    page.locator('[name="_recovery_id"]').wait_for(state="attached")


@pytest.mark.parametrize("rerender", ["preview", "rejected"])
def test_post_can_be_scheduled_after_a_rerender(page, editor, db_session_factory, rerender) -> None:
    model, item_id = editor[3], editor[4]
    with db_session_factory() as db:
        db.get(model, item_id).status = "draft"
        db.commit()
    _reopen(page)
    if rerender == "preview":
        page.locator("#search-sharing > summary").click()
    else:
        page.fill("#title", "   ")
    with page.expect_navigation():
        if rerender == "preview":
            page.get_by_role("button", name="Update previews").click()
        else:
            page.locator(SAVE).first.click()
    page.fill("#title", "Title")
    page.select_option("#status", "scheduled")
    page.fill("#scheduled_for", "2999-01-02T03:04:05")
    with page.expect_navigation():
        page.locator(SAVE).first.click()
    assert page.locator(".flash.error").all_text_contents() == []
    with db_session_factory() as db:
        assert db.get(model, item_id).status == "scheduled"


@pytest.mark.parametrize("width", [390, 800, 1025, 1280])
def test_body_toolbar_is_not_covered_by_the_bar(page, width) -> None:
    page.set_viewport_size({"width": width, "height": 800})
    _reopen(page)
    page.evaluate(
        """() => {
        document.querySelector('#tiptap-editor-toolbar').hidden = false;
        document.querySelector('#tiptap-editor').hidden = false;
        document.querySelector('#tiptap-editor').style.height = '3000px';
        window.scrollTo(0, 1500);
    }"""
    )
    bar = page.locator(".editor-head").bounding_box()
    toolbar = page.locator("#tiptap-editor-toolbar").bounding_box()
    assert bar["y"] == 0  # The bar is stuck, so this is the case under test.
    below = toolbar["y"] >= bar["y"] + bar["height"] - 1
    scrolled_away = toolbar["y"] + toolbar["height"] <= 0
    assert below or scrolled_away


def test_phone_menu_button_does_not_cover_messages(page) -> None:
    page.set_viewport_size({"width": 390, "height": 800})
    with page.expect_navigation():
        page.get_by_role("button", name="Stage edits").click()
    with page.expect_navigation():
        page.locator(SAVE).first.click()
    flash = page.locator(".flash").first.bounding_box()
    menu = page.locator(".nav-hamburger").bounding_box()
    assert flash["y"] >= menu["y"] + menu["height"] or flash["x"] >= menu["x"] + menu["width"]


def test_restored_timezone_is_the_one_shown(page) -> None:
    page.select_option("#status", "scheduled")
    page.fill("#scheduled_for", "2999-01-02T03:04:05")
    page.evaluate(
        """() => {
        document.querySelector('[name=schedule_timezone]').value = 'Asia/Tokyo';
        window.dispatchEvent(new Event('pagehide'));
    }"""
    )
    _reopen(page)
    page.get_by_role("button", name="Restore", exact=True).click()
    assert page.input_value("[name=schedule_timezone]") == "Asia/Tokyo"
    assert "Asia/Tokyo" in page.locator("#post-schedule-fieldset").inner_text()


def test_restored_search_fields_are_visible(page) -> None:
    page.locator("#search-sharing > summary").click()
    page.fill("#meta_title", "Recovered title")
    page.evaluate("window.dispatchEvent(new Event('pagehide'))")
    _reopen(page)
    page.get_by_role("button", name="Restore", exact=True).click()
    assert page.input_value("#meta_title") == "Recovered title"
    assert page.locator("#meta_title").is_visible()


def test_back_keeps_status_and_time_field_in_step(page) -> None:
    page.select_option("#status", "scheduled")
    page.fill("#scheduled_for", "2999-01-02T03:04:05")
    url = page.url
    page.goto(url.split("/posts/")[0] + "/tags/")
    page.go_back()
    page.locator('[name="_recovery_id"]').wait_for(state="attached")
    page.wait_for_timeout(500)
    assert (page.input_value("#status") == "scheduled") == page.locator(
        "#scheduled_for"
    ).is_visible()


def test_back_keeps_page_kind_and_its_fields_in_step(editor) -> None:
    """Only the fields of the chosen kind are submitted."""
    with toggle.open_editor(editor, "/pages/") as page:
        page.select_option("#kind", "resume")
        page.goto(page.url.split("/pages/")[0] + "/tags/")
        page.go_back()
        page.locator('[name="_recovery_id"]').wait_for(state="attached")
        page.wait_for_timeout(500)
        assert page.input_value("#kind") == "resume"
        assert not page.locator("#resume-fieldset").evaluate("el => el.disabled")
        assert page.locator("#page-resume-fieldset").is_visible()


def test_hidden_publication_time_survives_a_rerender(page) -> None:
    page.select_option("#status", "scheduled")
    page.fill("#scheduled_for", "2999-01-02T03:04:05")
    page.select_option("#status", "draft")
    page.locator("#search-sharing > summary").click()
    with page.expect_navigation():
        page.get_by_role("button", name="Update previews").click()
    assert page.input_value("#scheduled_for") == "2999-01-02T03:04:05"
