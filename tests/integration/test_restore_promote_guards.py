"""Restoring and promoting content whose surroundings changed meanwhile."""

from __future__ import annotations

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.models.attachment import Attachment
from bragi.core.models.page import Page, PageKind
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post
from bragi.core.models.post_revision import PostRevision
from bragi.core.models.site import Site
from tests.conftest import csrf_token
from tests.contrib import test_revisions
from tests.integration.test_slug_clashes import _page

admin_app = test_revisions.admin_app
PAGES = "/admin/sites/blog/pages"


@pytest.fixture
def client(admin_app: Flask) -> FlaskClient:
    client = admin_app.test_client()
    test_revisions._login(client)
    return client


def _attachment(db: Session, site_id: int, user_id: int) -> int:
    row = Attachment(
        site_id=site_id,
        uploaded_by=user_id,
        storage_key="0" * 64,
        filename="a.png",
        content_type="image/png",
        size_bytes=1,
    )
    db.add(row)
    db.flush()
    return row.id


@pytest.mark.parametrize("image", ["present", "deleted", "other-site"])
@pytest.mark.parametrize("kind", ["post", "page"])
def test_restore_keeps_the_featured_image_only_while_the_site_has_it(
    client: FlaskClient, db_session_factory: sessionmaker[Session], kind: str, image: str
) -> None:
    model = Post if kind == "post" else Page
    with db_session_factory() as db:
        item = db.scalars(select(model)).one()
        site_id = item.site_id
        if image == "other-site":
            other = Site(
                slug="two",
                hostname="two.example.com",
                title="Two",
                canonical_url="https://two.example.com",
                owner_user_id=item.author_id,
            )
            db.add(other)
            db.flush()
            site_id = other.id
        image_id = _attachment(db, site_id, item.author_id)
        if image == "deleted":
            db.delete(db.get(Attachment, image_id))
        fields = {
            "title": "Earlier",
            "slug": item.slug,
            "status": item.status,
            "featured_image_id": image_id,
        }
        revision: PostRevision | PageRevision = (
            PostRevision(post_id=item.id, **fields)
            if kind == "post"
            else PageRevision(page_id=item.id, **fields)
        )
        db.add(revision)
        db.commit()
        item_id, base = item.id, f"/admin/sites/blog/{kind}s/{item.id}/revisions/{revision.id}"
    resp = client.post(
        f"{base}/restore",
        data={"_csrf_token": csrf_token(client, path=base)},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    told = "featured image no longer exists" in resp.get_data(as_text=True)
    assert told == (image != "present")
    with db_session_factory() as db:
        restored = db.get(model, item_id)
        assert restored is not None and restored.title == "Earlier"
        assert restored.featured_image_id == (image_id if image == "present" else None)


def test_restoring_an_earlier_parent_redirects_the_address_it_leaves(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        page_id = db.scalars(select(Page.id)).one()
        docs_id = _page(db, "docs")
        _page(db, "child", page_id)
        db.commit()
    moved = client.patch(
        f"{PAGES}/{page_id}/patch/parent",
        data={"_csrf_token": csrf_token(client), "parent_id": str(docs_id)},
    )
    assert moved.status_code == 200
    delivery = create_delivery_app().test_client()
    host = "https://blog.example.com"
    assert delivery.get("/docs/about/", base_url=host).status_code == 200

    with db_session_factory() as db:
        revision_id = db.scalars(select(PageRevision.id)).one()
    base = f"{PAGES}/{page_id}/revisions/{revision_id}"
    client.post(f"{base}/restore", data={"_csrf_token": csrf_token(client, path=base)})

    for path in ("/about/", "/about/child/"):
        assert delivery.get(path, base_url=host).status_code == 200
        old = delivery.get(f"/docs{path}", base_url=host)
        assert old.status_code == 301
        assert old.location.endswith(path) and "/docs/" not in old.location


def _stage(client: FlaskClient, page_id: int, **changes: str) -> None:
    resp = client.post(
        f"{PAGES}/{page_id}/working-copy/stage",
        data={
            **_tokens(client, f"{PAGES}/{page_id}/edit"),
            "title": "Staged title",
            "slug": "staged",
            "body_markdown": "",
            "kind": "static",
            "status": "published",
            "parent_id": "",
            "menu_order": "0",
            **changes,
        },
    )
    assert resp.status_code == 302


def _tokens(client: FlaskClient, path: str) -> dict[str, str]:
    soup = BeautifulSoup(client.get(path).data, "html.parser")
    return {
        name: str(soup.select_one(f"[name={name}]")["value"])  # type: ignore[index]
        for name in ("_csrf_token", "_edit_token")
    }


def _promote_is_refused(client: FlaskClient, page_id: int, message: str) -> None:
    editor = f"{PAGES}/{page_id}/working-copy"
    resp = client.post(f"{editor}/promote", data=_tokens(client, editor))
    assert resp.status_code == 302 and resp.location.endswith(editor)
    body = client.get(editor).get_data(as_text=True)
    assert "Cannot promote" in body and message in body
    assert "Staged title" in body


def test_promote_refuses_a_second_post_index(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        page_id, index_id = _page(db, "x"), _page(db, "journal")
        index = db.get(Page, index_id)
        assert index is not None
        index.kind = PageKind.POST_INDEX
        db.commit()
    _stage(client, page_id, kind="post_index")
    _promote_is_refused(client, page_id, "journal")
    with db_session_factory() as db:
        assert [p.id for p in db.scalars(select(Page).where(Page.kind == "post_index"))] == [
            index_id
        ]
        assert db.scalars(select(PageRevision)).all() == []


def test_promote_the_post_index_itself(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    """The site's own index must not count as a second one."""
    with db_session_factory() as db:
        index_id = _page(db, "journal")
        index = db.get(Page, index_id)
        assert index is not None
        index.kind = PageKind.POST_INDEX
        db.commit()
    _stage(client, index_id, kind="post_index")
    editor = f"{PAGES}/{index_id}/working-copy"
    client.post(f"{editor}/promote", data=_tokens(client, editor))
    with db_session_factory() as db:
        index = db.get(Page, index_id)
        assert index is not None
        assert (index.slug, index.kind) == ("staged", PageKind.POST_INDEX)


def test_promote_refuses_a_parent_that_moved_below_the_page(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        page_id, parent_id = _page(db, "a"), _page(db, "b")
        db.commit()
    _stage(client, page_id, parent_id=str(parent_id))
    moved = client.patch(
        f"{PAGES}/{parent_id}/patch/parent",
        data={"_csrf_token": csrf_token(client), "parent_id": str(page_id)},
    )
    assert "inline-edit-error" not in moved.get_data(as_text=True)
    _promote_is_refused(client, page_id, "below this one")
    with db_session_factory() as db:
        page, parent = db.get(Page, page_id), db.get(Page, parent_id)
        assert page is not None and page.parent_id is None
        assert parent is not None and parent.parent_id == page_id
        assert db.scalars(select(PageWorkingCopy)).one().parent_id == parent_id
