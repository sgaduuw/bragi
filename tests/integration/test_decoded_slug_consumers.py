"""Things that depend on a slug the WordPress importer or migration decoded."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from flask import g
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.contrib.import_wordpress.importer import apply
from bragi.core.export import export_site
from bragi.core.models.page import Page
from bragi.core.models.post import Post
from bragi.core.models.redirect import Redirect
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.core.render.markdown import render_markdown
from tests.conftest import make_test_site, seed_blog_index
from tests.contrib.test_import_wordpress import _item, _make_export

HOST = "https://t.example"
ENCODED, DECODED = "caf%c3%a9", "caf\u00e9"
Add = Callable[..., None]


@pytest.fixture
def site(
    file_db_session_factory: sessionmaker[Session],
    patched_file_session_locals: sessionmaker[Session],
) -> Site:
    with file_db_session_factory(expire_on_commit=False) as db:
        user = User(email="ada@example.com", display_name="Ada", is_active=True)
        db.add(user)
        db.flush()
        site = make_test_site(
            db, slug="t", hostname="t.example", title="T", owner_user_id=user.id, canonical_url=HOST
        )
        seed_blog_index(db, site, commit=False)
        db.commit()
        db.refresh(site)
        db.expunge(site)
        return site


@pytest.fixture
def add(site: Site, file_db_session_factory: sessionmaker[Session]) -> Add:
    def _add(model: Any, **values: Any) -> None:
        if model is not Redirect:
            common = {"title": "T", "body_markdown": "", "body_html": "", "status": "published"}
            values = {**common, "author_id": site.owner_user_id, **values}
        if model is Post:
            values.setdefault("published_at", datetime(2024, 1, 1, tzinfo=UTC))
        with file_db_session_factory() as db:
            db.add(model(site_id=site.id, **values))
            db.commit()

    return _add


@pytest.fixture
def migrate(migrated_db_url: str) -> Callable[[], None]:
    def _migrate() -> None:
        config = Config()
        config.set_main_option("script_location", "bragi:alembic")
        config.set_main_option("sqlalchemy.url", migrated_db_url)
        command.downgrade(config, "3c7a91e4d2b8")
        command.upgrade(config, "head")

    return _migrate


@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize(("model", "kind"), [(Post, "post"), (Page, "page")])
def test_import_survives_a_taken_slug(
    site: Site,
    add: Add,
    migrate: Callable[[], None],
    file_db_session_factory: sessionmaker[Session],
    tmp_path: Path,
    model: Any,
    kind: str,
    known: bool,
) -> None:
    """The imported item gets a free slug, and keeps it when imported again."""
    if known:  # The migration leaves this one encoded.
        add(model, slug=ENCODED, source_id="1")
    add(model, slug=DECODED)
    migrate()
    export = _make_export(
        tmp_path,
        [
            _item(post_id="1", slug=ENCODED, post_type=kind, link=f"{HOST}/old/"),
            _item(post_id="2", slug="other", post_type=kind),
        ],
    )
    for _ in range(2):
        result = apply(export, site, {})
        assert result.counts[f"{kind}s"] == 2
        assert [w for w in result.warnings if "caf\u00e9-2" in w]
        with file_db_session_factory() as db:
            slugs = db.scalars(select(model.slug).where(model.source_id == "1")).all()
        assert slugs == ["caf\u00e9-2"]
    client = create_delivery_app().test_client()
    assert client.get("/old/", base_url=HOST, follow_redirects=True).status_code == 200


def test_reimport_keeps_the_address_of_a_page_sharing_its_slug(
    site: Site, add: Add, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    """The database lets root pages share a slug; delivery serves the oldest."""
    add(Page, slug="about", source_id="1")
    add(Page, slug="about")
    apply(_make_export(tmp_path, [_item(post_id="1", slug="about", post_type="page")]), site, {})
    with file_db_session_factory() as db:
        assert db.scalars(select(Page.slug).where(Page.source_id == "1")).all() == ["about"]


@pytest.mark.parametrize("key", [ENCODED, DECODED])
@pytest.mark.parametrize(("model", "prefix"), [(Post, "post"), (Page, "page")])
def test_slug_links_find_a_migrated_item(
    site: Site, add: Add, migrate: Callable[[], None], model: Any, prefix: str, key: str
) -> None:
    add(model, slug=ENCODED)
    migrate()
    with create_delivery_app().test_request_context("/", base_url=HOST):
        g.site = site
        html = render_markdown(f"[x]({prefix}:{key})")
    assert "bragi-link--broken" not in html


def test_slug_links_still_find_an_item_that_stayed_encoded(site: Site, add: Add) -> None:
    add(Post, slug=ENCODED)
    with create_delivery_app().test_request_context("/", base_url=HOST):
        g.site = site
        assert "bragi-link--broken" not in render_markdown(f"[x](post:{ENCODED})")


@pytest.mark.parametrize("migrated", [True, False])
def test_export_keeps_the_aliases_of_a_post(
    site: Site,
    add: Add,
    migrate: Callable[[], None],
    file_db_session_factory: sessionmaker[Session],
    tmp_path: Path,
    migrated: bool,
) -> None:
    add(Post, slug=ENCODED)
    add(Redirect, source_path="/2020/caf%C3%A9/", target=f"/posts/{ENCODED}/")
    if migrated:
        migrate()
    with file_db_session_factory() as db:
        export_site(db, db.get_one(Site, site.id), tmp_path)
    post = tmp_path / "t/content/posts" / f"{DECODED if migrated else ENCODED}.md"
    assert "aliases:" in post.read_text(encoding="utf-8")


def test_a_self_canonical_override_survives_the_migration(
    site: Site, add: Add, migrate: Callable[[], None]
) -> None:
    add(Post, slug=ENCODED, canonical_url=f"{HOST}/posts/{ENCODED}/")
    migrate()
    sitemap = create_delivery_app().test_client().get("/sitemap.xml", base_url=HOST).text
    assert "/posts/caf" in sitemap


def test_migration_makes_no_redirect_loops(
    site: Site, add: Add, migrate: Callable[[], None]
) -> None:
    # Renamed away from the encoded slug, then to the decoded one; now a draft.
    add(Post, slug=DECODED, status="draft")
    add(Redirect, source_path=f"/posts/{ENCODED}/", target="/posts/cafe/")
    add(Redirect, source_path="/posts/cafe/", target=f"/posts/{DECODED}/")
    # The same address with its host.
    add(Redirect, source_path="/old%c3%a9/", target=f"{HOST}/old%c3%a9/")
    # The same path on another host, and a chain that ends, are no loops.
    add(Redirect, source_path="/new%c3%a9/", target="https://new.example/new%c3%a9/")
    add(Redirect, source_path="/a%c3%a9/", target="/b/")
    add(Redirect, source_path="/b/", target="https://new.example/c/")
    migrate()
    client = create_delivery_app().test_client()
    got = {
        path: client.get(path, base_url=HOST).status_code
        for path in ("/posts/caf%C3%A9/", "/old%C3%A9/", "/new%C3%A9/", "/a%C3%A9/")
    }
    assert list(got.values()) == [404, 404, 301, 301], got


def test_import_keeps_escapes_it_cannot_decode(
    site: Site, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    """Cut off by WordPress's length limit, or ASCII with another meaning."""
    slugs = ["a%e3%81", "a%e3%82", "a%2fb"]
    export = _make_export(
        tmp_path, [_item(post_id=str(n), slug=slug) for n, slug in enumerate(slugs, 1)]
    )
    assert apply(export, site, {}).counts["posts"] == 3
    with file_db_session_factory() as db:
        assert db.scalars(select(Post.slug).order_by(Post.id)).all() == slugs


def test_import_lets_pages_under_other_parents_share_a_slug(
    site: Site, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    export = _make_export(
        tmp_path,
        [
            _item(post_id="1", slug="about", post_type="page"),
            _item(post_id="2", slug="team", post_type="page"),
            _item(post_id="3", slug="team", post_type="page", parent="1"),
        ],
    )
    apply(export, site, {})
    with file_db_session_factory() as db:
        assert db.scalars(select(Page.slug).where(Page.source_id == "3")).all() == ["team"]


def test_reimport_checks_the_slug_under_a_new_parent(site: Site, tmp_path: Path) -> None:
    def pages(parent_of_first: str) -> list[str]:
        return [
            _item(post_id="1", slug="team", post_type="page", parent=parent_of_first),
            _item(post_id="2", slug="team", post_type="page", parent="3"),
            _item(post_id="3", slug="about", post_type="page"),
        ]

    apply(_make_export(tmp_path, pages("0")), site, {})
    result = apply(_make_export(tmp_path, pages("3")), site, {})
    assert result.counts["pages"] == 3
    assert [w for w in result.warnings if "team-2" in w]


def test_migration_accepts_a_malformed_redirect_target(
    site: Site, add: Add, migrate: Callable[[], None]
) -> None:
    add(Redirect, source_path="/x%c3%a9/", target="https://[broken/")
    migrate()
