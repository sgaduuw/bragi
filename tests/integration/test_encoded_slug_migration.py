"""The migration that decodes the slugs WordPress exports percent-encoded."""

from __future__ import annotations

from alembic import command
from alembic.config import Config
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.editor_state import fingerprint
from bragi.core.models.page import Page
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.page_working_copy import PageWorkingCopy
from bragi.core.models.post import Post
from bragi.core.models.post_revision import PostRevision
from bragi.core.models.post_working_copy import PostWorkingCopy
from bragi.core.models.redirect import Redirect, RedirectSource
from bragi.core.models.user import User
from tests.conftest import make_test_site, seed_blog_index

# Stored slug -> slug after the migration.
SLUGS = {
    "caf%c3%a9": "caf\u00e9",
    "%e6%97%a5%E6%9C%AC-1": "\u65e5\u672c-1",
    "plain": "plain",
    "100%25": "100%25",  # Encoded ASCII would change what the address means.
    "a%2fb": "a%2fb",
    "bad%c3": "bad%c3",  # Not UTF-8.
    "na%c3%afve": "na%c3%afve",  # Its decoded form is taken.
    "na\u00efve": "na\u00efve",
    "st%c3%a5ged": "st%c3%a5ged",  # Has a working copy.
}


def test_encoded_slugs_are_decoded(
    migrated_db_url: str,
    file_db_session_factory: sessionmaker[Session],
    patched_file_session_locals: sessionmaker[Session],
) -> None:
    kinds = (
        (Post, PostWorkingCopy, PostRevision, "post_id"),
        (Page, PageWorkingCopy, PageRevision, "page_id"),
    )
    text = {"title": "T", "body_markdown": "", "body_html": ""}
    with file_db_session_factory() as db:
        user = User(email="ada@example.com", display_name="Ada", is_active=True)
        db.add(user)
        db.flush()
        site = make_test_site(db, slug="t", hostname="t.example", title="T", owner_user_id=user.id)
        seed_blog_index(db, site, commit=False)
        # The same address on another site is no clash.
        other = make_test_site(db, slug="o", hostname="o.example", title="O", owner_user_id=user.id)
        ids = {}
        for model, copy_model, revision_model, key in kinds:
            common = {"author_id": user.id, "status": "published", **text}
            for slug in SLUGS:
                item = model(site_id=site.id, slug=slug, **common)
                db.add(item)
                db.flush()
                ids[model, slug] = item.id
            db.add(model(site_id=other.id, slug="caf\u00e9", **common))
            db.add(
                revision_model(
                    **{key: ids[model, "plain"]}, slug="caf%c3%a9", title="T", status="draft"
                )
            )
            # Still the item's own slug, so restoring it must stay possible.
            db.add(
                revision_model(
                    **{key: ids[model, "na%c3%afve"]}, slug="na%c3%afve", title="T", status="draft"
                )
            )
            copy = copy_model(
                site_id=site.id, slug="st%c3%a5ged", **{key: ids[model, "st%c3%a5ged"]}, **text
            )
            if copy_model is PageWorkingCopy:
                copy.kind = "static"
            db.add(copy)
        # Under one parent the decoded form is taken, elsewhere it is not.
        db.add(Page(site_id=site.id, slug="na%c3%afve", parent_id=ids[Page, "plain"], **common))
        for source_path, target, source in (
            ("/2020/caf%c3%a9/", "/posts/caf%c3%a9/", RedirectSource.IMPORT_WORDPRESS),
            ("/posts/caf%C3%A9/", "/posts/caf%c3%a9/", RedirectSource.IMPORT_WORDPRESS),
            ("/posts/d%c3%a9j%c3%a0/", "/posts/plain/", RedirectSource.SLUG_CHANGE),
            ("/typed%20path/", "/x/", RedirectSource.MANUAL),
        ):
            db.add(
                Redirect(
                    site_id=site.id,
                    source_path=source_path,
                    target=target,
                    status_code=301,
                    source=source,
                )
            )
        db.commit()
        db.expire_all()
        for model, copy_model, _, _ in kinds:
            staged = db.get(model, ids[model, "st%c3%a5ged"])
            db.scalars(select(copy_model)).one().base_fingerprint = fingerprint(staged)
        db.commit()
        stamps = [db.scalars(select(m.updated_at).order_by(m.id)).all() for m in (Post, Page)]

    config = Config()
    config.set_main_option("script_location", "bragi:alembic")
    config.set_main_option("sqlalchemy.url", migrated_db_url)
    command.downgrade(config, "3c7a91e4d2b8")
    command.upgrade(config, "head")

    with file_db_session_factory() as db:
        for model, copy_model, revision_model, _ in kinds:
            assert {s: db.get_one(model, ids[model, s]).slug for s in SLUGS} == SLUGS
            assert db.scalars(select(revision_model.slug).order_by(revision_model.id)).all() == [
                "caf\u00e9",
                "na%c3%afve",
            ]
            # A staged copy can only be promoted while its live item is unchanged.
            staged = db.get(model, ids[model, "st%c3%a5ged"])
            assert db.scalars(select(copy_model)).one().base_fingerprint == fingerprint(staged)
        child = db.scalars(select(Page).where(Page.parent_id == ids[Page, "plain"])).one()
        assert child.slug == "na\u00efve"
        assert set(db.scalars(select(Redirect.source_path))) == {
            "/2020/caf\u00e9/",
            "/posts/caf%C3%A9/",  # Decoded, it would lead to itself.
            "/posts/d\u00e9j\u00e0/",
            "/typed%20path/",
        }
        assert [
            db.scalars(select(m.updated_at).order_by(m.id)).all() for m in (Post, Page)
        ] == stamps

    delivery = create_delivery_app().test_client()
    old = delivery.get("/2020/caf%c3%a9/", base_url="https://t.example")
    assert old.status_code == 301
    # The address bragi published before the migration.
    for path in (old.location, "/posts/caf%c3%a9/", "/caf%c3%a9/"):
        assert delivery.get(path, base_url="https://t.example").status_code == 200
