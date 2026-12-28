"""The Media, Datasets and Webmentions lists: filters, search, paging, actions."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy.orm import Session, sessionmaker

from bragi.contrib.webmentions.plugin import _approved_webmentions_for_post
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.models.dataset import Dataset
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.webmention import Webmention, WebmentionStatus
from tests.conftest import csrf_token
from tests.integration import test_admin_lists as lists

admin_app = lists.admin_app
ids = lists.ids
client = lists.client
ROOT = lists.ROOT
KINDS = ("attachments", "datasets", "webmentions")


@pytest.fixture
def add(ids: dict[str, int], db_session_factory: sessionmaker[Session]) -> Callable[..., int]:
    """Add one row of a list to a site and return its id."""
    serial = iter(range(1, 1000))

    def _add(kind: str, name: str | None, *, site: str = "site", **fields: Any) -> int:
        n = next(serial)
        row: Any
        if kind == "attachments":
            defaults = {
                "content_type": "text/plain",
                "size_bytes": 2048,
                "storage_key": f"{n:064d}",
            }
            row = Attachment(site_id=ids[site], filename=name, **defaults | fields)
        elif kind == "datasets":
            defaults = {
                "slug": f"set-{n}",
                "source_type": "csv",
                "size_bytes": 2048,
                "storage_key": f"{n:064d}",
                "content_sha": f"{n:064d}",
            }
            row = Dataset(site_id=ids[site], name=name, **defaults | fields)
        else:
            defaults = {
                "source_url": f"https://source.example/{n}",
                "target_url": "https://blog.example.com/posts/hello/",
                "status": WebmentionStatus.VERIFIED,
                "verified_at": datetime(2026, 1, 1),
            }
            row = Webmention(site_id=ids[site], author_name=name, **defaults | fields)
        with db_session_factory() as db:
            db.add(row)
            db.commit()
            return int(row.id)

    return _add


def _mention(factory: sessionmaker[Session], row_id: int) -> tuple[str, bool]:
    with factory() as db:
        row = db.get(Webmention, row_id)
        assert row is not None
        return row.status, row.approved


def _post(client: FlaskClient, path: str, **data: Any) -> Any:
    token = csrf_token(client, path=f"{ROOT}/attachments/")
    return client.post(f"{ROOT}/{path}", data=data | {"_csrf_token": token})


# --------------------------- all three ---------------------------


@pytest.mark.parametrize("kind", KINDS)
def test_search_finds_literal_text_on_this_site_only(client, add, kind) -> None:
    for name in ("a_b", "axb"):
        add(kind, name)
    add(kind, "a_b elsewhere", site="other")
    assert sorted(lists._names(lists._page(client, kind))) == ["a_b", "axb"]
    # `_` is a wildcard in LIKE; here it is just a character.
    assert lists._names(lists._page(client, kind, "?q=a_b")) == ["a_b"]
    missing = lists._page(client, kind, "?q=nothing")
    assert lists._names(missing) == []
    assert missing.select_one(f'main p a[href^="{ROOT}/{kind}/"]') is not None


@pytest.mark.parametrize("kind", ["attachments", "webmentions"])
def test_pages_are_clamped_and_keep_filter_and_search(client, add, kind) -> None:
    for n in range(51):
        add(kind, f"row {n:02}", **({"content_type": "image/png"} if kind == "attachments" else {}))
    status = "images" if kind == "attachments" else "all"
    first = lists._page(client, kind, f"?status={status}&q=row")
    assert len(lists._names(first)) == 50
    links = first.select(".pager a")
    assert [parse_qs(urlsplit(a["href"]).query) for a in links] == [
        {"status": [status], "q": ["row"], "page": ["2"]}
    ]
    past = lists._page(client, kind, "?page=99" + ("&status=all" if kind == "webmentions" else ""))
    assert len(lists._names(past)) == 1
    assert "Page 2 of 2" in past.select_one(".pager").get_text()


@pytest.mark.parametrize("kind", KINDS)
def test_authors_get_no_controls_that_refuse_them(admin_app, ids, client, add, kind) -> None:
    add(kind, "row")
    refused = "form[method=post][action*='/attachments/'], form[method=post][action*='/datasets/'],"
    refused += "form[method=post][action*='/webmentions/'], main input[type=checkbox]"
    assert lists._page(client, kind).select(refused)
    page = lists._page(lists._as(admin_app, ids["author"]), kind)
    assert lists._names(page) == ["row"]
    assert page.select(refused) == []


# --------------------------- media ---------------------------


def test_media_filters(client, add) -> None:
    add("attachments", "notes.txt")
    add("attachments", "bare.png", content_type="image/png", width=8, height=6)
    add(
        "attachments",
        "described.png",
        content_type="image/png",
        width=8,
        height=6,
        alt_text="A lake",
    )
    page = lists._page(client, "attachments")
    assert lists._tabs(page) == ["All 3", "Images 2", "Without alt text 1", "Other files 1"]
    names = {
        status: sorted(lists._names(lists._page(client, "attachments", f"?status={status}")))
        for status in ("images", "missing-alt", "files", "unknown")
    }
    assert names == {
        "images": ["bare.png", "described.png"],
        "missing-alt": ["bare.png"],
        "files": ["notes.txt"],
        "unknown": ["bare.png", "described.png", "notes.txt"],
    }
    assert lists._names(lists._page(client, "attachments", "?q=lake")) == ["described.png"]


def test_an_image_counts_as_one_also_without_a_known_size_or_with_blank_alt_text(
    client, add
) -> None:
    """The Ghost import stores no size, and Unsplash can send an empty description."""
    add("attachments", "hero.jpg", content_type="Image/JPEG", alt_text="")
    page = lists._page(client, "attachments")
    assert lists._tabs(page) == ["All 1", "Images 1", "Without alt text 1"]
    assert "No alt text" in page.select_one("tbody").get_text()


def test_the_thumbnail_is_the_smallest_finished_webp(client, add, db_session_factory) -> None:
    image = add("attachments", "a.png", content_type="image/png", width=2000, height=1000)
    with db_session_factory() as db:
        for width, fmt, status in (
            (100, "webp", "failed"),
            (200, "jpeg", "done"),
            (320, "webp", "done"),
            (800, "webp", "done"),
        ):
            db.add(
                AttachmentRendition(
                    attachment_id=image,
                    size_label=f"{width}w",
                    format=fmt,
                    content_type=f"image/{fmt}",
                    status=status,
                    width=width,
                    storage_key=f"key/{width}/{fmt}",
                )
            )
        db.commit()
    img = lists._page(client, "attachments").select_one("tbody img")
    assert img["src"].endswith("/key/320/webp")


def test_deleting_media_returns_to_the_view_it_was_used_from(client, add) -> None:
    """Through the review page, for one file and for a selection."""
    one, two = add("attachments", "one.txt"), add("attachments", "two.txt")
    view = "status=files&q=txt&page=1"
    page = lists._page(client, "attachments", "?" + view)
    row_action = page.select_one(f'tbody form[action*="/{one}/delete"]')["action"]
    bulk_action = page.select_one("#media-delete-selection")["action"]
    for action, data in ((row_action, {}), (bulk_action, {"ids": [two]})):
        path = action.removeprefix(ROOT + "/")
        review = BeautifulSoup(_post(client, path, **data).data, "html.parser")
        form = review.select_one("main form:has([name=_delete_token])")
        cancel = next(a for a in review.select("main a") if a.get_text() == "Cancel")
        assert urlsplit(cancel["href"]).query == view
        done = _post(
            client,
            form["action"].removeprefix(ROOT + "/"),
            _delete_token=form.select_one("[name=_delete_token]")["value"],
            **data,
        )
        assert done.status_code == 302
        assert urlsplit(done.location).query == view
    assert lists._names(lists._page(client, "attachments")) == []


def test_image_sizes_are_reported_only_when_there_is_something_to_report(
    client, add, db_session_factory
) -> None:
    image = add("attachments", "a.png", content_type="image/png", width=8, height=6)
    foreign = add("attachments", "b.png", site="other", content_type="image/png", width=8, height=6)
    assert lists._page(client, "attachments").select_one("#rendition-status") is None
    with db_session_factory() as db:
        for label, status, owner in (
            ("1", "pending", image),
            ("2", "processing", image),
            ("3", "failed", image),
            ("4", "done", image),
            ("1", "failed", foreign),
        ):
            db.add(
                AttachmentRendition(
                    attachment_id=owner,
                    size_label=label,
                    format="webp",
                    content_type="image/webp",
                    status=status,
                )
            )
        db.commit()
    text = lists._page(client, "attachments").select_one("#rendition-status").get_text(" ")
    assert "2 waiting" in text and "1 failed" in text


# --------------------------- datasets ---------------------------


def test_dataset_row(client, add) -> None:
    add("datasets", "Sales", slug="sales", description="Per region")
    row = lists._page(client, "datasets", "?q=region").select_one("tbody tr")
    text = row.get_text(" ")
    assert "Per region" in text and "2.0 kB" in text
    links = {a.get_text(strip=True): a["href"] for a in row.select(".row-actions a")}
    assert links == {
        "Open": f"{ROOT}/datasets/sales/",
        "Explore": f"{ROOT}/datasets/sales/explore",
    }
    form = row.select_one(".row-actions form")
    assert form["action"] == f"{ROOT}/datasets/sales/delete?q=region"
    assert form["onsubmit"].startswith("return confirm(")


def test_only_editors_see_the_delete_button_of_a_dataset(admin_app, ids, client, add) -> None:
    add("datasets", "Sales", slug="sales")
    button = 'form[action$="/datasets/sales/delete"]'
    assert lists._page(client, "datasets", "sales/").select(button)
    author = lists._as(admin_app, ids["author"])
    assert lists._page(author, "datasets", "sales/").select(button) == []


# --------------------------- webmentions ---------------------------


def test_webmention_filters_start_with_what_needs_a_decision(client, add) -> None:
    add("webmentions", "New")
    add("webmentions", "Old", status=WebmentionStatus.PENDING)
    add("webmentions", "Shown", approved=True)
    # Approving a rejected mention used to leave this state behind; it is not shown.
    add("webmentions", "Refused", status=WebmentionStatus.REJECTED, approved=True)
    add(
        "webmentions",
        "Broken",
        status=WebmentionStatus.FAILED,
        verified_at=None,
        last_error="no link",
    )
    page = lists._page(client, "webmentions")
    assert lists._tabs(page) == ["To review 2", "Approved 1", "Rejected 1", "Failed 1", "All 5"]
    names = {
        status: sorted(lists._names(lists._page(client, "webmentions", f"?status={status}")))
        for status in ("", "approved", "rejected", "failed")
    }
    assert names == {
        "": ["New", "Old"],
        "approved": ["Shown"],
        "rejected": ["Refused"],
        "failed": ["Broken"],
    }
    broken = lists._page(client, "webmentions", "?status=failed").select_one("tbody tr")
    assert "no link" in broken.get_text()
    assert broken.select('form[action*="/approve"]') == []
    refused = lists._page(client, "webmentions", "?status=rejected").select_one("tbody tr")
    assert refused.select('form[action*="/approve"]')
    assert refused.select('form[action*="/reject"]') == []


def test_filter_counts_follow_the_search_and_keep_an_empty_filter_in_use(client, add) -> None:
    add("webmentions", "Ann", content_text="lake", approved=True)
    add("webmentions", "Bo", approved=True)
    page = lists._page(client, "webmentions", "?status=rejected&q=lake")
    assert lists._tabs(page) == ["To review 0", "Approved 1", "Rejected 0", "All 1"]
    assert lists._names(page) == []
    for query in ("source.example/1", "posts/hello"):
        assert "Ann" in lists._names(lists._page(client, "webmentions", f"?status=all&q={query}"))


def test_nothing_to_review_still_leads_to_the_other_mentions(client, add) -> None:
    add("webmentions", "Shown", approved=True)
    page = lists._page(client, "webmentions")
    assert lists._tabs(page) == ["To review 0", "Approved 1", "All 1"]
    assert "Nothing to review" in page.select_one("main").get_text()
    # The way back to the queue stays, also when it is empty.
    approved = lists._page(client, "webmentions", "?status=approved")
    assert lists._tabs(approved) == ["To review 0", "Approved 1", "All 1"]


def test_webmention_row_shows_what_was_written_as_text(client, add) -> None:
    add(
        "webmentions",
        "<b>Eve</b>",
        content_text="<script>alert(1)</script> nice",
        mention_type="in-reply-to",
        source_url="https://аpple.com/x",  # Cyrillic
    )
    row = lists._page(client, "webmentions").select_one("tbody tr")
    assert row.select("script, b") == []
    text = row.get_text(" ")
    assert "<script>alert(1)</script> nice" in text and "Reply" in text
    assert "Non-Latin" in text
    # A mention that belongs to no post is never shown; say so before approving.
    assert "not shown" in text


def test_an_unnamed_mention_shows_its_address_once(client, add) -> None:
    add("webmentions", None, source_url="https://аpple.com/x")  # Cyrillic
    row = lists._page(client, "webmentions").select_one("tbody tr")
    assert [a["href"] for a in row.select("a")] == ["https://аpple.com/x"]
    assert row.get_text(" ").count("Non-Latin") == 1


@pytest.mark.parametrize("bulk", [False, True])
def test_a_rejected_mention_can_be_approved_after_all(
    client, add, ids, db_session_factory, bulk
) -> None:
    with db_session_factory() as db:
        post = Post(
            site_id=ids["site"],
            slug="hello",
            title="Hello",
            body_markdown="",
            body_html="",
            body_excerpt="",
            author_id=ids["author"],
            status=PostStatus.PUBLISHED,
        )
        db.add(post)
        db.commit()
        db.refresh(post)
        db.expunge(post)
    row = add("webmentions", "Ann", post_id=post.id)

    def act(action: str) -> None:
        if bulk:
            _post(client, f"webmentions/bulk/{action}", ids=[row])
        else:
            _post(client, f"webmentions/{row}/{action}")

    act("reject")
    assert _mention(db_session_factory, row) == ("rejected", False)
    assert _approved_webmentions_for_post(post) == []
    act("approve")
    assert _mention(db_session_factory, row) == ("verified", True)
    assert [m.id for m in _approved_webmentions_for_post(post)] == [row]


def test_bulk_moderation_touches_only_the_selected_rows_of_this_site(
    client, add, db_session_factory
) -> None:
    chosen, left = add("webmentions", "A"), add("webmentions", "B")
    foreign = add("webmentions", "C", site="other")
    failed = add("webmentions", "D", status=WebmentionStatus.FAILED, verified_at=None)
    response = _post(
        client, "webmentions/bulk/approve?status=all&q=x&page=2", ids=[chosen, foreign, failed]
    )
    assert urlsplit(response.location).query == "status=all&q=x&page=2"
    assert _mention(db_session_factory, chosen) == ("verified", True)
    for row in (left, foreign):
        assert _mention(db_session_factory, row) == ("verified", False)
    # Its source was never checked, so it cannot be published.
    assert _mention(db_session_factory, failed) == ("failed", False)


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize(
    "status", [WebmentionStatus.FAILED, WebmentionStatus.REJECTED, WebmentionStatus.PENDING]
)
def test_a_mention_that_was_never_verified_cannot_be_published(
    client, add, db_session_factory, status, bulk
) -> None:
    """Not by rejecting it first either: receivers before 1.12 stored a missing link as rejected."""
    row = add("webmentions", "A", status=status, verified_at=None)
    page = lists._page(client, "webmentions", "?status=all")
    assert page.select('tbody form[action*="/approve"]') == []
    for action in ("approve", "reject", "approve"):
        if bulk:
            _post(client, f"webmentions/bulk/{action}", ids=[row])
        else:
            _post(client, f"webmentions/{row}/{action}")
        assert _mention(db_session_factory, row)[1] is False


def test_a_failed_mention_that_was_verified_later_can_be_approved(
    client, add, db_session_factory
) -> None:
    row = add("webmentions", "A", status=WebmentionStatus.FAILED)
    page = lists._page(client, "webmentions", "?status=failed")
    assert page.select('tbody form[action*="/approve"]')
    _post(client, f"webmentions/{row}/approve")
    assert _mention(db_session_factory, row) == ("verified", True)


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_authors_cannot_moderate_in_bulk(
    admin_app: Flask, ids, add, db_session_factory, action
) -> None:
    row = add("webmentions", "A")
    author = lists._as(admin_app, ids["author"])
    assert _post(author, f"webmentions/bulk/{action}", ids=[row]).status_code == 403
    assert _mention(db_session_factory, row) == ("verified", False)


def test_a_mention_of_another_site_is_not_found(client, add, db_session_factory) -> None:
    foreign = add("webmentions", "C", site="other")
    assert _post(client, f"webmentions/{foreign}/approve").status_code == 404
    assert _mention(db_session_factory, foreign) == ("verified", False)
