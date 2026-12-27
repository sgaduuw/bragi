"""IndexNow asks for a crawl only when the page wants to be indexed.

File-backed on purpose: a content type's `url_for` opens its own read
session, and closing that rolls back the save on a shared `:memory:`
connection, so the before/after state under test would be fiction there.
"""

from __future__ import annotations

from typing import Any

import pytest
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.contrib.auth_local.passwords import hash_password
from bragi.core.models.indexnow_ping import IndexNowPing
from bragi.core.models.local_credential import LocalCredential
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.post import Post, PostStatus
from bragi.core.models.site import Site
from bragi.core.models.user import User
from tests.conftest import csrf_token

BASE = "https://blog.example.com"
ELSEWHERE = "https://elsewhere.example/x/"
PASSWORD = "correct-horse-battery-staple"
PATHS = {"posts": "/writing/item/", "pages": "/item/"}

pytestmark = pytest.mark.usefixtures("editor_client")


@pytest.fixture(params=["posts", "pages"])
def kind(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def _save(
    app: Flask,
    factory: sessionmaker[Session],
    kind: str,
    *,
    stored: dict[str, Any],
    form: dict[str, str],
    home: bool = False,
) -> list[str]:
    """Store an item, save it through the admin form, return the queued pings."""
    model: Any = Post if kind == "posts" else Page
    with factory() as db:
        user = User(email="ada@example.com", display_name="Ada", is_active=True, is_superuser=True)
        db.add(user)
        db.flush()
        db.add(LocalCredential(user_id=user.id, password_hash=hash_password(PASSWORD)))
        site = Site(
            slug="blog",
            hostname="blog.example.com",
            title="Blog",
            canonical_url=BASE,
            extra_settings={"indexnow_key": "a" * 32},
            owner_user_id=user.id,
        )
        db.add(site)
        db.flush()
        common = {
            "site_id": site.id,
            "author_id": user.id,
            "body_markdown": "",
            "body_html": "",
            "body_excerpt": "",
        }
        db.add(
            Page(
                slug="writing",
                title="Writing",
                kind=PageKind.POST_INDEX,
                status=PageStatus.PUBLISHED,
                **common,
            )
        )
        item = model(
            **{
                "slug": "item",
                "title": "Before",
                "status": PostStatus.PUBLISHED,
                **common,
                **stored,
            }
        )
        db.add(item)
        db.flush()
        if home:
            site.home_page_id = item.id
        db.commit()
        item_id = item.id

    client = app.test_client()
    client.post(
        "/auth/login",
        data={
            "email": "ada@example.com",
            "password": PASSWORD,
            "_csrf_token": csrf_token(client),
        },
    )
    path = f"/admin/sites/blog/{kind}/{item_id}/edit"
    token = csrf_token(client, path=path)
    client.post(
        path,
        data={
            "title": "After",
            "slug": "item",
            "kind": "static",
            "body_markdown": "x",
            "status": "published",
            "_metadata_fields": "1",
            "_csrf_token": token,
            **form,
        },
    )
    with factory() as db:
        saved = db.get_one(model, item_id)
        # Without these, "no ping" could just mean the save was rejected.
        assert saved.title == "After"
        assert saved.noindex is (form.get("noindex") == "1")
        assert (saved.canonical_url or "") == form.get("canonical_url", "")
        return list(db.execute(select(IndexNowPing.url)).scalars())


@pytest.mark.parametrize(
    ("stored", "form"),
    [
        pytest.param({"noindex": True}, {"noindex": "1"}, id="stays-noindex"),
        pytest.param(
            {"canonical_url": ELSEWHERE}, {"canonical_url": ELSEWHERE}, id="stays-elsewhere"
        ),
        pytest.param({"status": "draft"}, {"noindex": "1"}, id="published-as-noindex"),
    ],
)
def test_non_indexable_item_is_not_pinged(
    admin_app_file_db: Flask,
    file_db_session_factory: sessionmaker[Session],
    kind: str,
    stored: dict[str, Any],
    form: dict[str, str],
) -> None:
    assert _save(admin_app_file_db, file_db_session_factory, kind, stored=stored, form=form) == []


@pytest.mark.parametrize(
    ("stored", "form"),
    [
        pytest.param({}, {}, id="plain-edit"),
        pytest.param({"status": "draft"}, {}, id="publish"),
        # The engine must re-crawl to see that the page left the index,
        # or that another page took over.
        pytest.param({}, {"noindex": "1"}, id="becomes-noindex"),
        pytest.param({}, {"canonical_url": ELSEWHERE}, id="becomes-elsewhere"),
        pytest.param({"noindex": True}, {}, id="becomes-indexable"),
        pytest.param({}, {"status": "draft"}, id="unpublish"),
    ],
)
def test_indexable_or_newly_changed_item_is_pinged_once(
    admin_app_file_db: Flask,
    file_db_session_factory: sessionmaker[Session],
    kind: str,
    stored: dict[str, Any],
    form: dict[str, str],
) -> None:
    pings = _save(admin_app_file_db, file_db_session_factory, kind, stored=stored, form=form)
    assert pings == [BASE + PATHS[kind]]


def test_home_page_is_pinged_at_its_canonical_root(
    admin_app_file_db: Flask, file_db_session_factory: sessionmaker[Session]
) -> None:
    """`/item/` only redirects once the page is home; `/` is what the head declares."""
    pings = _save(
        admin_app_file_db, file_db_session_factory, "pages", stored={}, form={}, home=True
    )
    assert pings == [f"{BASE}/"]
