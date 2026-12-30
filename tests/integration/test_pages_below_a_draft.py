"""A published page below a draft page has no address that works.

Nothing may announce or suggest it until its parent is published.
"""

from __future__ import annotations

import pytest
from flask import Flask
from flask.testing import FlaskClient
from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.contrib.auth_local.passwords import hash_password
from bragi.contrib.indexnow import plugin as indexnow
from bragi.contrib.search import backend
from bragi.core.models.indexnow_ping import IndexNowPing
from bragi.core.models.local_credential import LocalCredential
from bragi.core.models.not_found import NotFound
from bragi.core.models.page import Page
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.core.time import naive_utcnow
from tests.conftest import make_test_site, save_page

HOST = "https://t.example"
EMAIL, PASSWORD = "ada@example.com", "correct-horse-battery-staple"

pytestmark = pytest.mark.usefixtures("editor_client")


@pytest.fixture
def ids(patched_file_session_locals: sessionmaker[Session]) -> dict[str, int]:
    """open/ is published; hidden/ is a draft with child/ and child/grandchild/ below it."""
    backend.invalidate_search_total_cache()
    with patched_file_session_locals() as db:
        user = User(email=EMAIL, display_name="Ada", is_active=True, is_superuser=True)
        db.add(user)
        db.flush()
        db.add(LocalCredential(user_id=user.id, password_hash=hash_password(PASSWORD)))
        site = make_test_site(
            db,
            slug="blog",
            hostname="t.example",
            title="T",
            owner_user_id=user.id,
            canonical_url=HOST,
            extra_settings={"indexnow_key": "abcdef0123456789"},
        )
        pages: dict[str, Page] = {}
        for slug, status, parent in (
            ("open", "published", None),
            ("hidden", "draft", None),
            ("child", "published", "hidden"),
            ("grandchild", "published", "child"),
        ):
            pages[slug] = Page(
                site_id=site.id,
                slug=slug,
                title=f"Findme {slug}",
                body_markdown="Findme.",
                body_html="<p>Findme.</p>",
                status=status,
                author_id=user.id,
                parent_id=pages[parent].id if parent else None,
            )
            db.add(pages[slug])
            db.flush()
        db.commit()
        found = {slug: page.id for slug, page in pages.items()}
    backend._reindex_all(None)
    return found


@pytest.fixture
def admin(admin_app_file_db: Flask, ids: dict[str, int]) -> FlaskClient:
    client = admin_app_file_db.test_client()
    client.get("/auth/login")
    with client.session_transaction() as sess:
        token = sess["_csrf_token"]
    client.post("/auth/login", data={"email": EMAIL, "password": PASSWORD, "_csrf_token": token})
    return client


def _update(factory: sessionmaker[Session], page_id: int, **values: object) -> None:
    with factory() as db:
        page = db.get_one(Page, page_id)
        for key, value in values.items():
            setattr(page, key, value)
        db.commit()


def _pings(factory: sessionmaker[Session]) -> set[str]:
    with factory() as db:
        return {url.removeprefix(HOST) for url in db.scalars(select(IndexNowPing.url))}


def _found_by_search() -> tuple[set[str], int]:
    backend.invalidate_search_total_cache()
    result = backend._search(1, "findme", 1, 20)
    return {hit.slug for hit in result.hits}, result.total


def test_the_sitemap_and_search_list_only_pages_that_open(
    ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    client = create_delivery_app().test_client()

    def in_sitemap() -> set[str]:
        text = client.get("/sitemap.xml", base_url=HOST).text
        return {part.split("</loc>")[0].removeprefix(HOST) for part in text.split("<loc>")[1:]} - {
            "/"
        }

    assert client.get("/hidden/child/", base_url=HOST).status_code == 404
    assert in_sitemap() == {"/open/"}
    assert _found_by_search() == ({"open"}, 1)

    _update(file_db_session_factory, ids["hidden"], status="published")
    assert client.get("/hidden/child/grandchild/", base_url=HOST).status_code == 200
    assert in_sitemap() == {"/open/", "/hidden/", "/hidden/child/", "/hidden/child/grandchild/"}
    backend._reindex_all(None)
    assert _found_by_search() == ({"open", "hidden", "child", "grandchild"}, 4)


def test_a_home_page_below_a_draft_is_still_listed(
    ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    """The home page is served at "/" whatever its parents are."""
    with file_db_session_factory() as db:
        db.scalars(select(Site)).one().home_page_id = ids["child"]
        db.commit()
    client = create_delivery_app().test_client()
    assert client.get("/", base_url=HOST).status_code == 200
    assert f"<loc>{HOST}/</loc>" in client.get("/sitemap.xml", base_url=HOST).text
    assert _found_by_search() == ({"open", "child"}, 2)


def test_a_404_does_not_suggest_it(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    with file_db_session_factory() as db:
        site_id = db.scalars(select(Site.id)).one()
        now = naive_utcnow()
        db.add_all(
            NotFound(site_id=site_id, path=path, count=1, first_seen=now, last_seen=now)
            for path in ("/old/child/", "/x/open/")
        )
        db.commit()
    html = admin.get("/admin/sites/blog/not-found/").text
    assert "/open/" in html.replace("/x/open/", "")
    assert "/hidden/child/" not in html


def test_editing_it_does_not_ping_search_engines(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    save_page(admin, ids["child"], title="New")
    assert _pings(file_db_session_factory) == set()
    save_page(admin, ids["open"], title="New")
    assert _pings(file_db_session_factory) == {"/open/"}


def test_publishing_it_does_not_ping_search_engines(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    _update(file_db_session_factory, ids["child"], status="draft")
    save_page(admin, ids["child"], status="published")
    with file_db_session_factory() as db:
        assert db.get_one(Page, ids["child"]).status == "published"
    assert _pings(file_db_session_factory) == set()


def test_publishing_the_parent_pings_for_everything_that_opens_with_it(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    save_page(admin, ids["hidden"], status="published")
    assert _pings(file_db_session_factory) == {
        "/hidden/",
        "/hidden/child/",
        "/hidden/child/grandchild/",
    }


def test_taking_it_down_still_pings(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    """An engine may know it from when the parent was published."""
    save_page(admin, ids["grandchild"], status="draft")
    assert _pings(file_db_session_factory) == {"/hidden/child/grandchild/"}


def test_a_huge_search_page_number_is_an_empty_page(ids: dict[str, int]) -> None:
    client = create_delivery_app().test_client()
    assert client.get(f"/search?q=findme&page={'9' * 25}", base_url=HOST).status_code == 200


def test_huge_numbers_in_the_audit_log_address(admin: FlaskClient) -> None:
    assert admin.get(f"/admin/audit/?page={'9' * 25}").status_code == 200
    assert admin.get(f"/admin/audit/?actor={'9' * 25}").status_code == 200


def test_publishing_and_renaming_the_parent_pings_the_new_addresses(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    save_page(admin, ids["hidden"], status="published", slug="shown")
    assert _pings(file_db_session_factory) == {
        "/shown/",
        "/shown/child/",
        "/shown/child/grandchild/",
    }


def test_renaming_the_parent_pings_the_new_addresses_below_it(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    _update(file_db_session_factory, ids["hidden"], status="published")
    save_page(admin, ids["hidden"], title="Only the title")
    assert _pings(file_db_session_factory) == {"/hidden/"}
    save_page(admin, ids["hidden"], slug="shown")
    assert _pings(file_db_session_factory) == {
        "/hidden/",
        "/shown/",
        "/shown/child/",
        "/shown/child/grandchild/",
    }


def test_moving_it_out_pings_for_the_pages_below_it_too(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    save_page(admin, ids["child"], parent_id="")
    assert _pings(file_db_session_factory) == {"/child/", "/child/grandchild/"}


def test_moving_a_page_below_a_draft_pings_its_old_address(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    save_page(admin, ids["open"], parent_id=str(ids["hidden"]))
    assert _pings(file_db_session_factory) == {"/open/"}


def test_restoring_a_published_revision_pings_for_the_pages_below_it(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    _update(file_db_session_factory, ids["hidden"], status="published")
    save_page(admin, ids["hidden"], status="draft")
    with file_db_session_factory() as db:
        revision = db.scalars(
            select(PageRevision.id).where(PageRevision.page_id == ids["hidden"])
        ).one()
        db.execute(delete(IndexNowPing))
        db.commit()
    with admin.session_transaction() as sess:
        token = sess["_csrf_token"]
    admin.post(
        f"/admin/sites/blog/pages/{ids['hidden']}/revisions/{revision}/restore",
        data={"_csrf_token": token},
    )
    assert _pings(file_db_session_factory) == {
        "/hidden/",
        "/hidden/child/",
        "/hidden/child/grandchild/",
    }


def test_a_home_page_that_is_its_own_parent_does_not_hang_the_ping(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    """Admin refuses such a parent, so this needs a damaged database."""
    with file_db_session_factory() as db:
        site = db.scalars(select(Site)).one()
        page = db.get_one(Page, ids["open"])
        page.parent_id = site.home_page_id = page.id
        db.commit()
        with admin.application.app_context():
            # Without the guard this fails fast instead of filling memory.
            calls = iter(range(20))
            db.scalars = lambda *a, _real=db.scalars, **k: (next(calls), _real(*a, **k))[1]  # type: ignore[method-assign]
            indexnow.on_post_published(item=page, session=db)
        db.commit()
    assert _pings(file_db_session_factory) == {"/"}


def test_moving_it_from_one_draft_to_another_pings_nothing(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    _update(file_db_session_factory, ids["open"], status="draft")
    save_page(admin, ids["child"], parent_id=str(ids["open"]))
    with file_db_session_factory() as db:
        assert db.get_one(Page, ids["child"]).parent_id == ids["open"]
    assert _pings(file_db_session_factory) == set()


def test_publishing_a_page_while_moving_it_below_a_draft_pings_nothing(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    _update(file_db_session_factory, ids["open"], status="draft")
    save_page(admin, ids["open"], status="published", parent_id=str(ids["hidden"]))
    with file_db_session_factory() as db:
        assert db.get_one(Page, ids["open"]).status == "published"
    assert _pings(file_db_session_factory) == set()


def test_moving_a_noindex_page_below_a_draft_pings_its_old_address(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    _update(file_db_session_factory, ids["open"], noindex=True)
    save_page(admin, ids["open"], parent_id=str(ids["hidden"]), noindex="1")
    with file_db_session_factory() as db:
        assert db.get_one(Page, ids["open"]).noindex
    assert _pings(file_db_session_factory) == {"/open/"}


def test_the_publish_hook_sees_changes_that_are_not_flushed_yet(
    admin: FlaskClient, ids: dict[str, int], file_db_session_factory: sessionmaker[Session]
) -> None:
    with file_db_session_factory() as db, admin.application.app_context():
        page = db.get_one(Page, ids["hidden"])
        page.status = "published"
        indexnow.on_post_published(item=page, session=db)
        db.commit()
    assert "/hidden/child/" in _pings(file_db_session_factory)
