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
from bragi.contrib.internal_links.delivery import internal_link_rewrite
from bragi.core.export import export_site
from bragi.core.models.page import Page
from bragi.core.models.post import Post
from bragi.core.models.redirect import Redirect
from bragi.core.models.site import Site
from bragi.core.models.site_alias import SiteAlias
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


def test_migration_accepts_a_malformed_redirect_target(
    site: Site, add: Add, migrate: Callable[[], None]
) -> None:
    add(Redirect, source_path="/x%c3%a9/", target="https://[broken/")
    migrate()


def _slugs(factory: sessionmaker[Session], model: Any) -> dict[str, str]:
    with factory() as db:
        rows = db.scalars(select(model).where(model.source_id.is_not(None))).all()
        return {row.source_id: row.slug for row in rows}


def _status(path: str) -> int:
    return create_delivery_app().test_client().get(path, base_url=HOST).status_code


KINDS = pytest.mark.parametrize(("model", "kind"), [(Post, "post"), (Page, "page")])


@pytest.mark.parametrize(
    "rules",
    [
        # Two rules decode to one source.
        [("/x%C3%A9/", "/x%c3%a9/", {}), ("/x%c3%a9/", "/cafe/", {})],
        # A prefix rule beside the exact one that closes the loop.
        [
            ("/x%c3%a9/", "/b/", {}),
            ("/b/", "/x\u00e9/", {}),
            ("/x%c3%a9/", "/elsewhere/", {"match_type": "prefix"}),
        ],
        # An inactive rule beside the exact one that closes the loop.
        [
            ("/x%c3%a9/", "/b/", {}),
            ("/b/", "/x\u00e9/", {}),
            ("/b/", "/z/", {"active": False, "match_type": "prefix"}),
        ],
        # A prefix rule that leads below its own source.
        [("/x%c3%a9/", "/x%c3%a9/new/", {"match_type": "prefix"})],
        # Its own address, with a query or another scheme.
        [("/x%c3%a9/", "/x%c3%a9/?a=1", {})],
        [("/x%c3%a9/", "http://t.example/x%c3%a9/", {})],
        [("/x%c3%a9/", "https://T.example:443/x%c3%a9/", {})],
        [("/x%c3%a9/", "https://www.t.example/x%c3%a9/", {})],
        [("/x%c3%a9/", "/b/", {}), ("/b/", "/x%c3%a9/", {"match_type": "regex"})],
    ],
)
def test_migration_closes_no_loop(
    site: Site,
    add: Add,
    migrate: Callable[[], None],
    file_db_session_factory: sessionmaker[Session],
    rules: list[tuple[str, str, dict[str, Any]]],
) -> None:
    with file_db_session_factory() as db:
        db.add(SiteAlias(site_id=site.id, hostname="www.t.example"))
        db.commit()
    for source, target, extra in rules:
        add(Redirect, source_path=source, target=target, **extra)
    migrate()
    assert _status("/x%C3%A9/") == 404


@pytest.mark.parametrize(
    ("rules", "path", "expected"),
    [
        ([("/a%c3%a9/", "/b/", {}), ("/b/", "/a\u00e9/", {"active": False})], "/a%C3%A9/", 301),
        ([("/a%c3%a9/", "/a%c3%a9/", {"status_code": 410})], "/a%C3%A9/", 410),
        ([("/a%c3%a9/", "/b/", {"match_type": "prefix"})], "/a%C3%A9/c/", 301),
    ],
)
def test_migration_decodes_rules_that_close_no_loop(
    site: Site,
    add: Add,
    migrate: Callable[[], None],
    rules: list[tuple[str, str, dict[str, Any]]],
    path: str,
    expected: int,
) -> None:
    for source, target, extra in rules:
        add(Redirect, source_path=source, target=target, **extra)
    migrate()
    assert _status(path) == expected


def test_migration_ignores_what_another_site_leads_to(
    site: Site,
    add: Add,
    migrate: Callable[[], None],
    file_db_session_factory: sessionmaker[Session],
) -> None:
    add(Redirect, source_path="/a%c3%a9/", target="/b/")
    with file_db_session_factory() as db:
        other = make_test_site(
            db, slug="o", hostname="o.example", title="O", owner_user_id=site.owner_user_id
        )
        db.add(Redirect(site_id=other.id, source_path="/c/", target="/a\u00e9/"))
        db.commit()
    migrate()
    assert _status("/a%C3%A9/") == 301


@KINDS
def test_plain_reimport_warns_about_nothing(
    site: Site, tmp_path: Path, model: Any, kind: str
) -> None:
    export = _make_export(tmp_path, [_item(post_id="1", slug=ENCODED, post_type=kind)])
    apply(export, site, {})
    assert apply(export, site, {}).warnings == []


@pytest.mark.parametrize(("model", "prefix"), [(Post, "post"), (Page, "page")])
def test_non_ascii_digits_are_a_slug_not_an_id(
    site: Site, add: Add, model: Any, prefix: str
) -> None:
    for n in range(4):
        add(model, slug=f"p{n}")
    with create_delivery_app().test_request_context("/", base_url=HOST):
        g.site = site
        assert "bragi-link--broken" not in render_markdown(f"[x]({prefix}:3)")
        assert "bragi-link--broken" in render_markdown(f"[x]({prefix}:\u0663)")


@pytest.mark.parametrize("slug", ["later", DECODED])
def test_link_saved_before_its_target_heals(site: Site, add: Add, slug: str) -> None:
    app = create_delivery_app()
    with app.test_request_context("/", base_url=HOST):
        g.site = site
        html = render_markdown(f"[x](post:{slug})")
    assert "bragi-link--broken" in html
    add(Post, slug=slug)
    with app.test_request_context("/", base_url=HOST):
        g.site = site
        assert "bragi-link--broken" not in str(internal_link_rewrite(html))


def test_export_does_not_share_aliases(
    site: Site, add: Add, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    for slug, source in ((ENCODED, "/one/"), (DECODED, "/two/")):
        add(Post, slug=slug)
        add(Redirect, source_path=source, target=f"/posts/{slug}/")
    with file_db_session_factory() as db:
        export_site(db, db.get_one(Site, site.id), tmp_path)
    posts = tmp_path / "t/content/posts"
    texts = [(posts / f"{s}.md").read_text(encoding="utf-8") for s in (ENCODED, DECODED)]
    assert [("/one/" in t, "/two/" in t) for t in texts] == [(True, False), (False, True)]


def test_page_link_with_a_shared_slug_does_not_crash(site: Site, add: Add) -> None:
    add(Page, slug="a")
    add(Page, slug=DECODED)
    add(Page, slug=DECODED, parent_id=2)
    with create_delivery_app().test_request_context("/", base_url=HOST):
        g.site = site
        assert "bragi-link--broken" not in render_markdown(f"[x](page:{DECODED})")


@KINDS
@pytest.mark.parametrize("known", [True, False])
def test_import_keeps_a_slug_encoded_when_its_decoded_form_is_taken(
    site: Site,
    add: Add,
    file_db_session_factory: sessionmaker[Session],
    tmp_path: Path,
    model: Any,
    kind: str,
    known: bool,
) -> None:
    add(model, slug=DECODED, status="draft")
    if known:
        add(model, slug=ENCODED, source_id="1")
    prefix = "/posts" if model is Post else ""
    link = f"{HOST}{prefix}/{ENCODED}/"
    items = [_item(post_id="1", slug=ENCODED, post_type=kind, link=link)]
    items.append(_item(post_id="2", slug="other", post_type=kind))
    for _ in range(2):
        result = apply(_make_export(tmp_path, items), site, {})
        assert [w for w in result.warnings if DECODED in w]
        assert _slugs(file_db_session_factory, model) == {"1": ENCODED, "2": "other"}
    # The old permalink is the same address, not a reason to redirect.
    assert _status(f"{prefix}/{ENCODED}/") == 404


def test_reimport_keeps_a_decoded_page_that_shares_its_address(
    site: Site, add: Add, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    add(Page, slug=DECODED, source_id="1")
    add(Page, slug=DECODED)
    export = _make_export(tmp_path, [_item(post_id="1", slug=ENCODED, post_type="page")])
    apply(export, site, {})
    assert _slugs(file_db_session_factory, Page) == {"1": DECODED}


def test_a_decoded_slug_is_only_taken_on_its_own_site_and_under_its_own_parent(
    site: Site, add: Add, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    with file_db_session_factory() as db:
        other = make_test_site(
            db, slug="o", hostname="o.example", title="O", owner_user_id=site.owner_user_id
        )
        common = {"slug": DECODED, "title": "T", "body_markdown": ""}
        for model in (Post, Page):
            db.add(model(site_id=other.id, author_id=site.owner_user_id, **common))
        db.commit()
    items = [
        _item(post_id="1", slug=ENCODED, post_type="page"),
        _item(post_id="2", slug=ENCODED, post_type="page", parent="1"),
    ]
    apply(_make_export(tmp_path, [*items, _item(post_id="1", slug=ENCODED)]), site, {})
    assert _slugs(file_db_session_factory, Post) == {"1": DECODED}
    assert _slugs(file_db_session_factory, Page) == {"1": DECODED, "2": DECODED}


def test_import_of_a_cut_off_slug_makes_no_loop(site: Site, tmp_path: Path) -> None:
    items = [_item(post_id="1", slug="a%e3%81", post_type="page", link=f"{HOST}/a%e3%81/")]
    apply(_make_export(tmp_path, items), site, {})
    assert _status("/a%e3%81/") == 404


@pytest.mark.parametrize("deep", [False, True])
def test_reimport_makes_no_parent_cycle(site: Site, tmp_path: Path, deep: bool) -> None:
    """A page renamed and moved below a new page that takes its old address."""

    def page(n: str, slug: str, parent: str = "0") -> str:
        return _item(post_id=n, slug=slug, post_type="page", parent=parent)

    first, second = [page("1", "about")], [page("3", "about")]
    if deep:
        first.append(page("2", "team", "1"))
        second.append(page("2", "team", "3"))
    second.append(page("1", "history", "2" if deep else "3"))
    apply(_make_export(tmp_path, first), site, {})
    apply(_make_export(tmp_path, second), site, {})
    history = "/about/team/history/" if deep else "/about/history/"
    assert (_status("/about/"), _status(history)) == (200, 200)


def test_reimport_keeps_a_slug_encoded_when_its_new_parent_has_the_decoded_one(
    site: Site, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    def pages(parent: str) -> list[str]:
        return [
            _item(post_id="1", slug="about", post_type="page"),
            _item(post_id="2", slug=ENCODED, post_type="page", parent=parent),
        ]

    apply(_make_export(tmp_path, pages("0")), site, {})
    with file_db_session_factory() as db:
        about = db.scalars(select(Page).where(Page.source_id == "1")).one()
        db.add(
            Page(
                site_id=site.id,
                parent_id=about.id,
                slug=DECODED,
                title="T",
                author_id=site.owner_user_id,
                body_markdown="",
            )
        )
        db.commit()
    apply(_make_export(tmp_path, pages("1")), site, {})
    assert _slugs(file_db_session_factory, Page) == {"1": "about", "2": ENCODED}


def test_import_decodes_uppercase_escapes(
    site: Site, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    apply(_make_export(tmp_path, [_item(post_id="1", slug="caf%C3%A9")]), site, {})
    assert _slugs(file_db_session_factory, Post) == {"1": DECODED}


def test_migration_leaves_regex_rules_alone(
    site: Site,
    add: Add,
    migrate: Callable[[], None],
    file_db_session_factory: sessionmaker[Session],
) -> None:
    add(Redirect, source_path="^/a%c3%a9/", target="/b/", match_type="regex")
    migrate()
    with file_db_session_factory() as db:
        assert db.scalars(select(Redirect.source_path)).all() == ["^/a%c3%a9/"]


def test_import_accepts_an_exact_and_a_prefix_rule_at_the_old_link(
    site: Site, add: Add, file_db_session_factory: sessionmaker[Session], tmp_path: Path
) -> None:
    for match_type in ("prefix", "exact"):
        add(Redirect, source_path=f"/2020/{DECODED}/", target="/x/", match_type=match_type)
    link = f"{HOST}/2020/{ENCODED}/"
    apply(_make_export(tmp_path, [_item(post_id="1", slug="a", link=link)]), site, {})
    with file_db_session_factory() as db:
        rules = db.scalars(select(Redirect).order_by(Redirect.id)).all()
        assert [r.target for r in rules] == ["/x/", "/posts/a/"]
