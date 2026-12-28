"""Run: uv run --with playwright pytest -q tests/browser/test_schedule_toggle.py."""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import Thread
from typing import Any

import pytest
from tests.integration import test_editor_conflicts
from tests.integration.conftest import file_db_engine, migrated_db_url  # noqa: F401
from werkzeug.serving import make_server

sync_playwright = pytest.importorskip("playwright.sync_api").sync_playwright

admin_app = test_editor_conflicts.admin_app
db_engine = test_editor_conflicts.db_engine
editor = test_editor_conflicts.editor


@contextmanager
def open_page(client, path: str) -> Iterator[Any]:
    """A browser on `path`, signed in as the test client and accepting dialogs."""
    cookie = client.get_cookie("bragi_sid")
    server = make_server("127.0.0.1", 0, client.application)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = f"http://127.0.0.1:{server.server_port}"
    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch().new_context()
            context.route("https://**", lambda route: route.abort())
            context.add_cookies([{"name": "bragi_sid", "value": cookie.value, "url": origin}])
            tab = context.new_page()
            tab.on("dialog", lambda dialog: dialog.accept())
            tab.goto(origin + path)
            yield tab
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@contextmanager
def open_editor(editor, kind: str) -> Iterator[Any]:
    """A browser on the live editor; `kind` is "/posts/" or "/pages/"."""
    client, root, *_ = editor
    if kind not in root:
        pytest.skip(f"Only for {kind}.")
    with open_page(client, root + "/edit") as tab:
        tab.locator('[name="_recovery_id"]').wait_for(state="attached")
        yield tab


@pytest.fixture
def page(editor) -> Iterator[Any]:
    with open_editor(editor, "/posts/") as tab:
        yield tab


def test_half_typed_time_does_not_block_saving(page) -> None:
    """A hidden, invalid control stops the browser from submitting without a word."""
    time = page.locator("#scheduled_for")
    assert not time.is_visible()
    page.select_option("#status", "scheduled")
    assert time.is_visible()
    time.press("1")
    assert time.evaluate("el => el.validity.badInput")
    page.select_option("#status", "draft")
    assert not time.is_visible()
    with page.expect_navigation(timeout=5000):
        page.locator(".editor-head button[type=submit]").first.click()


def test_recovery_restores_the_schedule_with_its_timezone(page) -> None:
    """The recovered time belongs to the timezone it was typed in; the server
    refuses it when the site has another one by now."""
    page.select_option("#status", "scheduled")
    page.fill("#scheduled_for", "2999-01-02T03:04:05")
    page.evaluate(
        """() => {
        document.querySelector('[name=schedule_timezone]').value = 'Asia/Tokyo';
        window.dispatchEvent(new Event('pagehide'));
    }"""
    )
    page.reload()
    page.locator('[name="_recovery_id"]').wait_for(state="attached")
    assert not page.locator("#scheduled_for").is_visible()
    page.get_by_role("button", name="Restore", exact=True).click()
    assert page.locator("#scheduled_for").is_visible()
    assert page.input_value("#scheduled_for").startswith("2999-01-02T03:04")
    assert page.input_value("[name=schedule_timezone]") == "Asia/Tokyo"
