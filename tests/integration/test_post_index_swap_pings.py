"""Creating a new blog index demotes the old one, whose address stays live."""

from __future__ import annotations

import pytest
from flask import Flask
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from bragi.core.models.indexnow_ping import IndexNowPing
from bragi.core.models.page import Page, PageKind
from bragi.core.models.redirect import Redirect
from tests.conftest import csrf_token
from tests.integration.test_indexnow_indexability import BASE, ELSEWHERE, PASSWORD, _save

pytestmark = pytest.mark.usefixtures("editor_client")


def test_creating_a_new_blog_index_redirects_and_recrawls_the_old_one(
    admin_app_file_db: Flask, file_db_session_factory: sessionmaker[Session]
) -> None:
    app, factory = admin_app_file_db, file_db_session_factory
    _save(app, factory, "pages", stored={}, form={})  # Seeds user, site and blog index.
    with factory() as db:
        old = db.execute(select(Page).where(Page.slug == "writing")).scalar_one()
        assert old.kind == PageKind.POST_INDEX
        # Ignored while it is the blog index, declared once it is demoted.
        old.canonical_url = ELSEWHERE
        db.execute(delete(IndexNowPing))
        db.commit()
    client = app.test_client()
    client.post(
        "/auth/login",
        data={
            "email": "ada@example.com",
            "password": PASSWORD,
            "_csrf_token": csrf_token(client),
        },
    )
    path = "/admin/sites/blog/pages/new"
    client.post(
        path,
        data={
            "title": "New",
            "slug": "news",
            "kind": "post_index",
            "status": "published",
            "body_markdown": "",
            "acknowledge_swap": "1",
            "_metadata_fields": "1",
            "_csrf_token": csrf_token(client, path=path),
        },
    )
    with factory() as db:
        old = db.execute(select(Page).where(Page.slug == "writing")).scalar_one()
        assert old.kind == PageKind.STATIC
        redirects = [(r.source_path, r.target) for r in db.scalars(select(Redirect))]
        assert redirects == [("/writing/", "/news/")]
        assert set(db.scalars(select(IndexNowPing.url))) == {f"{BASE}/writing/", f"{BASE}/news/"}
