"""Run: uv run --with playwright pytest -q tests/browser/test_unsplash_picker.py."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from tests.browser import test_schedule_toggle as browser
from tests.contrib.test_unsplash_admin import _photo
from tests.integration.conftest import file_db_engine, migrated_db_url  # noqa: F401

from bragi.contrib.unsplash import admin as unsplash_admin
from bragi.contrib.unsplash.client import SearchResults
from bragi.core.models.attachment import Attachment

admin_app = browser.admin_app
db_engine = browser.db_engine
editor = browser.editor


def test_a_photo_can_be_picked_for_the_text_and_then_as_featured_image(
    editor, db_session_factory, monkeypatch, tmp_path
) -> None:
    monkeypatch.setattr("bragi.settings.settings.unsplash_access_key", "test-key")
    monkeypatch.setattr("bragi.settings.settings.attachments_root", str(tmp_path))
    fake = MagicMock()
    fake.search_photos.return_value = SearchResults(total=1, total_pages=1, results=[_photo("abc")])
    fake.get_photo.return_value = _photo("abc")
    fake.get_photo_full_bytes.return_value = b"\x89PNG fake"
    monkeypatch.setattr(unsplash_admin, "_build_client", lambda settings: fake)

    with browser.open_editor(editor, "/posts/") as page:
        asked = []
        page.on("dialog", lambda dialog: asked.append(dialog.message))

        def pick(dialog: str) -> None:
            tab = page.locator(dialog)
            # The scripts load after the markup; until then a click does nothing.
            for script in ("tabs", "unsplash"):
                tab.locator(f"[data-{script}-wired]").wait_for(state="attached", timeout=5000)
            tab.get_by_role("tab", name="Unsplash").click(timeout=5000)
            tab.get_by_placeholder("Search Unsplash").fill("mountain", timeout=5000)
            tab.get_by_placeholder("Search Unsplash").press("Enter")
            tab.locator(".unsplash-card").click(timeout=5000)

        page.locator('[data-action="image"]').click()
        pick("#image-picker-dialog")
        page.wait_for_function(
            "document.querySelector('[name=body_markdown]').value.includes('/attachments/')",
            timeout=5000,
        )
        # Both dialogs load the same markup, with the same ids.
        page.get_by_role("button", name="Pick image").click()
        pick("#image-picker-dialog--featured_image_id")
        page.locator(".image-picker-filename", has_text="abc.jpg").wait_for(timeout=5000)
        assert asked == []
        chosen = page.locator("#featured_image_id").input_value()
    with db_session_factory() as db:
        assert chosen == str(db.scalars(select(Attachment)).one().id)


@pytest.mark.parametrize("late", ["before", "after"])
def test_a_picker_closed_while_loading_stays_empty(editor, monkeypatch, late) -> None:
    monkeypatch.setattr("bragi.settings.settings.unsplash_access_key", "test-key")
    with browser.open_editor(editor, "/posts/") as page:
        held: list = []
        page.route(
            "**/attachments/picker*",
            lambda route: route.continue_() if held else held.append(route),
        )
        with page.expect_request("**/attachments/picker*"):
            page.locator('[data-action="image"]').click()
        page.keyboard.press("Escape")

        def arrive() -> None:
            with page.expect_response("**/attachments/picker*") as response:
                held[0].continue_()
            response.value.finished()
            page.wait_for_timeout(300)

        if late == "before":
            arrive()
        page.get_by_role("button", name="Pick image").click()
        if late == "after":
            arrive()
        page.locator("#image-picker-dialog--featured_image_id [data-tabs-wired]").wait_for(
            state="attached", timeout=5000
        )
        assert page.locator("[id=attachment-picker]").count() == 1
