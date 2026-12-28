"""Run: uv run --with playwright pytest -q tests/browser/test_unsplash_picker.py."""

from unittest.mock import MagicMock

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


def test_a_photo_can_be_searched_and_picked(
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
        page.get_by_role("button", name="Pick image").click()
        page.get_by_role("tab", name="Unsplash").click()
        page.get_by_placeholder("Search Unsplash").fill("mountain")
        page.get_by_placeholder("Search Unsplash").press("Enter")
        page.locator(".unsplash-card").first.click()
        page.locator(".image-picker-filename", has_text="abc.jpg").wait_for(timeout=5000)
        assert asked == []
        chosen = page.locator("#featured_image_id").input_value()
    with db_session_factory() as db:
        assert chosen == str(db.scalars(select(Attachment)).one().id)
