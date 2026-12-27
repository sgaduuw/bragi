"""Unlisted posts and demoted headings across restore, preview and IndexNow."""

import pytest
from alembic import command
from alembic.config import Config
from bs4 import BeautifulSoup
from sqlalchemy import select

from bragi.contrib.page import admin as page_admin
from bragi.contrib.post import admin as post_admin
from bragi.core.models.indexnow_ping import IndexNowPing
from bragi.core.models.page import Page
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


@pytest.mark.parametrize("editor", ["posts"], indirect=True)
def test_unlisting_with_a_new_slug_keeps_the_dated_permalink(editor, db_session_factory):
    client, root, form, model, item_id = editor
    with db_session_factory() as db:
        post = db.get(Post, item_id)
        post.noindex, post.canonical_url = False, None
        old_slug = post.slug
        site = db.get(Site, post.site_id)
        site.extra_settings = {**(site.extra_settings or {}), "indexnow_key": "a" * 32}
        index = db.scalars(select(Page).where(Page.kind == "post_index")).one()
        index.extra_settings = {**(index.extra_settings or {}), "permalink_style": "year_month"}
        db.commit()
    data = dict(form(), slug="secret-address", status="unlisted")
    assert client.post(root + "/edit", data=data).status_code == 302
    with db_session_factory() as db:
        urls = list(db.scalars(select(IndexNowPing.url)))
    assert urls == [f"https://blog.example.com/posts/2024/06/{old_slug}/"]


@pytest.mark.parametrize("editor", ["pages"], indirect=True)
@pytest.mark.parametrize("change", ["slug", "parent", "both", "home"])
def test_unpublishing_a_page_pings_the_address_it_leaves(editor, db_session_factory, change):
    client, root, form, model, item_id = editor
    with db_session_factory() as db:
        page = db.get(Page, item_id)
        page.noindex, page.canonical_url = False, None
        site = db.get(Site, page.site_id)
        site.extra_settings = {**(site.extra_settings or {}), "indexnow_key": "a" * 32}
        parents = [
            Page(site_id=site.id, author_id=page.author_id, slug=s, title=s, status="published")
            for s in ("old-parent", "new-parent")
        ]
        db.add_all(parents)
        db.flush()
        page.parent_id, new_parent_id = parents[0].id, parents[1].id
        if change == "home":
            site.home_page_id = item_id
        db.commit()
        old_parent_id = page.parent_id
    slug = "original" if change == "parent" else "never-public"
    parent_id = new_parent_id if change in ("parent", "both") else old_parent_id
    data = dict(form(), slug=slug, parent_id=str(parent_id), status="draft")
    assert client.post(root + "/edit", data=data).status_code == 302
    with db_session_factory() as db:
        page = db.get(Page, item_id)
        assert (page.status, page.slug, page.parent_id) == ("draft", slug, parent_id)
        urls = list(db.scalars(select(IndexNowPing.url)))
    path = "/" if change == "home" else "/old-parent/original/"
    assert urls == [f"https://blog.example.com{path}"]


@pytest.mark.parametrize("editor", ["pages"], indirect=True)
def test_unpublishing_a_nested_page_from_the_list_pings_its_address(editor, db_session_factory):
    """The list's snapshot has no parent, which must not read as a root page."""
    client, root, form, model, item_id = editor
    with db_session_factory() as db:
        page = db.get(Page, item_id)
        page.noindex, page.canonical_url = False, None
        site = db.get(Site, page.site_id)
        site.extra_settings = {**(site.extra_settings or {}), "indexnow_key": "a" * 32}
        parent = Page(
            site_id=site.id, author_id=page.author_id, slug="up", title="Up", status="published"
        )
        db.add(parent)
        db.flush()
        page.parent_id = parent.id
        db.commit()
    data = {"_csrf_token": csrf_token(client, path=root + "/edit"), "status": "draft"}
    assert client.patch(root + "/patch/status", data=data).status_code == 200
    with db_session_factory() as db:
        assert list(db.scalars(select(IndexNowPing.url))) == [
            "https://blog.example.com/up/original/"
        ]


def test_foreign_revision_is_not_rendered(editor, db_session_factory, monkeypatch):
    client, root, form, model, item_id = editor
    rev_model, key = (PostRevision, "post_id") if model is Post else (PageRevision, "page_id")
    module = post_admin if model is Post else page_admin
    with db_session_factory() as db:
        it = db.get(model, item_id)
        other = model(site_id=it.site_id, author_id=it.author_id, slug="o", title="o")
        db.add(other)
        db.flush()
        rev = rev_model(**{key: other.id}, slug="o", title="o", status="draft", body_markdown="F")
        db.add(rev)
        db.commit()
        rid = rev.id
    seen = []
    monkeypatch.setattr(module, "render_markdown", lambda t, *a, **k: seen.append(t) or "")
    tok = {"_csrf_token": csrf_token(client, path=root + "/edit")}
    refused = client.post(f"{root}/revisions/{rid}/restore", data=tok)
    assert refused.location.endswith("/revisions")
    assert seen == []
