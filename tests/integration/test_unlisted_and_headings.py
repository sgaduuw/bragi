"""Unlisted posts and demoted headings across restore, preview and IndexNow."""

import pytest
from alembic import command
from alembic.config import Config
from bs4 import BeautifulSoup
from sqlalchemy import select

from bragi.core.models.indexnow_ping import IndexNowPing
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.post import Post
from bragi.core.models.post_revision import PostRevision
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.site import Site
from bragi.core.preview_token import KIND_POST, mint_preview_token
from tests.conftest import csrf_token
from tests.contrib import test_metadata_editor

admin_app = test_metadata_editor.admin_app
editor = test_metadata_editor.editor
HOST = {"Host": "blog.example.com"}


@pytest.fixture
def db_engine(file_db_engine):
    return file_db_engine


def _delivery():
    from bragi.apps.delivery import create_delivery_app

    return create_delivery_app()


def _migrate(url):
    config = Config()
    config.set_main_option("script_location", "bragi:alembic")
    config.set_main_option("sqlalchemy.url", url)
    command.downgrade(config, "f515c0ffee01")
    command.upgrade(config, "head")


@pytest.mark.parametrize("via", ["promote", "live-save"])
def test_restoring_a_revision_does_not_bring_h1_back(
    editor, db_session_factory, migrated_db_url, via
):
    client, root, form, model, item_id = editor
    revision_model = PostRevision if model is Post else PageRevision
    old = '<h1 id="a">A</h1>'
    with db_session_factory() as db:
        item = db.get(model, item_id)
        item.body_markdown, item.body_html = "# A", old
        db.commit()
    assert client.post(root + "/working-copy/stage", data=form()).status_code == 302
    _migrate(migrated_db_url)
    with db_session_factory() as db:
        assert db.get(model, item_id).body_html == old  # skipped, as documented
    # The documented way to convert it.
    if via == "promote":
        data, path = form("/working-copy"), "/working-copy/promote"
    else:
        data, path = form(), "/edit"
    assert client.post(root + path, data=data).status_code == 302
    with db_session_factory() as db:
        assert "<h1" not in db.get(model, item_id).body_html
        rev = db.scalars(select(revision_model).order_by(revision_model.id.desc())).first()
        assert rev.body_markdown == "# A"
        rev_id = rev.id
    data = {"_csrf_token": csrf_token(client, path=root + "/edit")}
    assert client.post(f"{root}/revisions/{rev_id}/restore", data=data).status_code == 302
    with db_session_factory() as db:
        item = db.get(model, item_id)
        assert item.body_markdown == "# A"
        assert "<h1" not in item.body_html


@pytest.mark.parametrize("editor", ["posts"], indirect=True)
def test_working_copy_preview_head_matches_the_editor_card(editor, db_session_factory):
    client, root, form, model, item_id = editor
    with db_session_factory() as db:
        post = db.get(Post, item_id)
        post.noindex, post.status = False, "unlisted"
        db.commit()
    data = dict(form(), status="unlisted")
    assert client.post(root + "/working-copy/stage", data=data).status_code == 302
    card = client.get(root + "/working-copy").data.decode()
    assert "Search engines are asked not to list this page." in card
    app = _delivery()
    with app.app_context(), db_session_factory() as db:
        copy = db.scalars(select(PostWorkingCopy)).one()
        token = mint_preview_token(kind=KIND_POST, wc_id=copy.id, site_id=copy.site_id)
    response = app.test_client().get(f"/_preview/{token}", headers=HOST)
    assert response.status_code == 200
    soup = BeautifulSoup(response.data, "html.parser")
    assert soup.select_one('meta[name="robots"][content="noindex"]') is not None


@pytest.mark.parametrize("editor", ["posts"], indirect=True)
def test_unlisting_with_a_new_slug_pings_the_address_engines_know(editor, db_session_factory):
    client, root, form, model, item_id = editor
    with db_session_factory() as db:
        post = db.get(Post, item_id)
        post.noindex, post.canonical_url = False, None
        old_slug = post.slug
        site = db.get(Site, post.site_id)
        site.extra_settings = {**(site.extra_settings or {}), "indexnow_key": "a" * 32}
        db.commit()
    data = dict(form(), slug="secret-address", status="unlisted")
    assert client.post(root + "/edit", data=data).status_code == 302
    with db_session_factory() as db:
        urls = list(db.scalars(select(IndexNowPing.url)))
    assert not [u for u in urls if "secret-address" in u], urls
    assert [u for u in urls if f"/{old_slug}/" in u], urls
