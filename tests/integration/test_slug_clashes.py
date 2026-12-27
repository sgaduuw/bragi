"""Slug checks that need a second site, several parents or a real lock."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest
from bs4 import BeautifulSoup
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import Engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from bragi.core.models.page import Page
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post
from bragi.core.models.site import Site
from tests.conftest import csrf_token
from tests.contrib import test_revisions

admin_app = test_revisions.admin_app


@pytest.fixture
def db_engine(file_db_engine: Engine) -> Engine:
    """A file database: `:memory:` has one connection, so no lock to test."""
    return file_db_engine


@pytest.fixture
def client(admin_app: Flask) -> FlaskClient:
    client = admin_app.test_client()
    test_revisions._login(client)
    return client


def _page(db: Session, slug: str, parent_id: int | None = None) -> int:
    about = db.scalars(select(Page).where(Page.slug == "about")).one()
    page = Page(
        site_id=about.site_id,
        author_id=about.author_id,
        slug=slug,
        title=slug,
        parent_id=parent_id,
        status="published",
    )
    db.add(page)
    db.flush()
    return page.id


def _patch_slug(client: FlaskClient, page_id: int, slug: str) -> Any:
    return client.patch(
        f"/admin/sites/blog/pages/{page_id}/patch/slug",
        data={"_csrf_token": csrf_token(client), "slug": slug},
    )


def test_inline_slug_only_clashes_under_the_same_parent(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        a, b = _page(db, "a"), _page(db, "b")
        _page(db, "team", a)
        _page(db, "team", b)
        nested, root = _page(db, "x", a), _page(db, "x")
        db.commit()
    refused = _patch_slug(client, nested, "team")
    assert refused.status_code == 200
    assert "try team-2" in refused.get_data(as_text=True)
    unchanged = _patch_slug(client, nested, "x")
    assert "inline-edit-error" not in unchanged.get_data(as_text=True)
    allowed = _patch_slug(client, root, "team")
    assert allowed.status_code == 200
    with db_session_factory() as db:
        nested_page, root_page = db.get(Page, nested), db.get(Page, root)
        assert nested_page is not None and nested_page.slug == "x"
        assert root_page is not None and root_page.slug == "team"


@pytest.mark.parametrize("action", ["restore", "parent", "slug"])
def test_page_slug_check_holds_the_writer_lock(
    client: FlaskClient,
    db_engine: Engine,
    db_session_factory: sessionmaker[Session],
    action: str,
) -> None:
    """Root pages have no constraint behind the check, so a write between
    check and commit would leave two pages on one address. The restore
    keeps its own slug, which must not count as a clash."""
    with db_session_factory() as db:
        page = db.scalars(select(Page)).one()
        page_id = page.id
        docs_id = _page(db, "docs")
        revision = PageRevision(
            page_id=page_id, title="Earlier", slug=page.slug, status="published"
        )
        db.add(revision)
        db.commit()
        revision_id = revision.id
    token = csrf_token(client)
    locked: list[bool] = []

    def probe(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        if statement.startswith("SELECT") and "FROM pages" in statement:
            other = sqlite3.connect(str(db_engine.url.database), timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                locked.append(False)
            except sqlite3.OperationalError:
                locked.append(True)
            finally:
                other.close()

    base = f"/admin/sites/blog/pages/{page_id}"
    event.listen(db_engine, "before_cursor_execute", probe)
    try:
        if action == "restore":
            client.post(f"{base}/revisions/{revision_id}/restore", data={"_csrf_token": token})
        else:
            fields = {"parent_id": str(docs_id)} if action == "parent" else {"slug": "new"}
            client.patch(f"{base}/patch/{action}", data={"_csrf_token": token, **fields})
    finally:
        event.remove(db_engine, "before_cursor_execute", probe)

    assert locked and locked[0]
    with db_session_factory() as db:
        saved = db.get(Page, page_id)
        assert saved is not None
        assert (saved.title, saved.parent_id, saved.slug) == {
            "restore": ("Earlier", None, "about"),
            "parent": ("About", docs_id, "about"),
            "slug": ("About", None, "new"),
        }[action]


def test_new_post_may_reuse_a_slug_from_another_site(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        hello = db.scalars(select(Post)).one()
        db.add(
            Site(
                slug="two",
                hostname="two.example.com",
                title="Two",
                canonical_url="https://two.example.com",
                owner_user_id=hello.author_id,
            )
        )
        db.commit()
    url = "/admin/sites/two/posts/new"
    resp = client.post(
        url,
        data={
            "_csrf_token": csrf_token(client, path=url),
            "title": "T",
            "slug": "hello",
            "body_markdown": "",
            "status": "draft",
        },
    )
    assert resp.status_code == 302


def test_promote_checks_the_staged_parent(
    client: FlaskClient, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        parent_id = _page(db, "docs")
        _page(db, "x", parent_id)
        page_id = _page(db, "x")
        db.commit()
    root = f"/admin/sites/blog/pages/{page_id}"

    def tokens(path: str) -> dict[str, str]:
        soup = BeautifulSoup(client.get(root + path).data, "html.parser")
        return {
            name: str(soup.select_one(f"[name={name}]")["value"])  # type: ignore[index]
            for name in ("_csrf_token", "_edit_token")
        }

    staged = client.post(
        f"{root}/working-copy/stage",
        data={
            **tokens("/edit"),
            "title": "x",
            "slug": "x",
            "body_markdown": "",
            "kind": "static",
            "status": "published",
            "parent_id": str(parent_id),
            "menu_order": "0",
        },
    )
    assert staged.status_code == 302
    resp = client.post(f"{root}/working-copy/promote", data=tokens("/working-copy"))
    assert resp.status_code == 302 and resp.location.endswith("/working-copy")
    with db_session_factory() as db:
        page = db.get(Page, page_id)
        assert page is not None and page.parent_id is None
        assert db.scalars(select(PageWorkingCopy)).one().parent_id == parent_id


def test_rejected_inline_slug_does_not_wait_for_the_writer_lock(
    client: FlaskClient, db_engine: Engine, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        page_id = db.scalars(select(Page.id)).one()
    token = csrf_token(client)
    other = sqlite3.connect(str(db_engine.url.database))
    other.execute("BEGIN IMMEDIATE")
    try:
        resp = client.patch(
            f"/admin/sites/blog/pages/{page_id}/patch/slug",
            data={"_csrf_token": token, "slug": ""},
        )
    finally:
        other.close()
    assert resp.status_code == 200
    assert "Slug cannot be empty" in resp.get_data(as_text=True)
