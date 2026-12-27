"""The migration that turns stored first-level headings into second-level ones."""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.core.editor_state import fingerprint
from bragi.core.models.page import Page
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post
from bragi.core.models.post_revision import PostRevision
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.user import User
from tests.conftest import make_test_site

OLD = '<h1 id="a">A</h1><pre><code>&lt;h1&gt;</code></pre><h3>C</h3><h1>B</h1>'
NEW = '<h2 id="a">A</h2><pre><code>&lt;h1&gt;</code></pre><h3>C</h3><h2>B</h2>'


def test_stored_headings_are_demoted(
    migrated_db_url: str, file_db_session_factory: sessionmaker[Session]
) -> None:
    text = {"title": "T", "body_markdown": "# A", "body_html": OLD}
    with file_db_session_factory() as db:
        user = User(email="ada@example.com", display_name="Ada", is_active=True)
        db.add(user)
        db.flush()
        site = make_test_site(db, slug="t", hostname="t.example", title="T", owner_user_id=user.id)
        for model, copy_model, revision_model, key in (
            (Post, PostWorkingCopy, PostRevision, "post_id"),
            (Page, PageWorkingCopy, PageRevision, "page_id"),
        ):
            plain = model(site_id=site.id, author_id=user.id, slug="plain", **text)
            staged = model(site_id=site.id, author_id=user.id, slug="staged", **text)
            db.add_all([plain, staged])
            db.flush()
            copy = copy_model(site_id=site.id, slug="staged", **{key: staged.id}, **text)
            if copy_model is PageWorkingCopy:
                copy.kind = "static"
            db.add(copy)
            db.add(revision_model(slug="plain", status="draft", **{key: plain.id}, **text))
        db.commit()
        # Read back: the fingerprint must match what the editor will load.
        db.expire_all()
        for model, copy_model in ((Post, PostWorkingCopy), (Page, PageWorkingCopy)):
            staged = db.scalars(select(model).where(model.slug == "staged")).one()
            db.scalars(select(copy_model)).one().base_fingerprint = fingerprint(staged)
        db.commit()
        stamps = [db.scalars(select(m.updated_at)).all() for m in (Post, Page)]

    config = Config()
    config.set_main_option("script_location", "bragi:alembic")
    config.set_main_option("sqlalchemy.url", migrated_db_url)
    command.downgrade(config, "f515c0ffee01")
    command.upgrade(config, "head")

    with file_db_session_factory() as db:
        for model, copy_model, revision_model in (
            (Post, PostWorkingCopy, PostRevision),
            (Page, PageWorkingCopy, PageRevision),
        ):
            assert db.scalars(select(model.body_html).where(model.slug == "plain")).all() == [NEW]
            assert db.scalars(select(copy_model.body_html)).all() == [NEW]
            assert db.scalars(select(revision_model.body_html)).all() == [NEW]
            # A staged copy can only be promoted while its live item is unchanged.
            staged = db.scalars(select(model).where(model.slug == "staged")).one()
            copy = db.scalars(select(copy_model)).one()
            assert copy.base_fingerprint == fingerprint(staged)
        assert [db.scalars(select(m.updated_at)).all() for m in (Post, Page)] == stamps
