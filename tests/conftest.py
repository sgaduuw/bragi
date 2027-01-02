"""Shared pytest fixtures for bragi.

Tier-specific fixtures (app factories, mocked OAuth, importer
fixtures) land here as the corresponding plugins ship.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from flask.testing import FlaskClient
from sqlalchemy import create_engine, select
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

# Importing `bragi.core.db` registers the `connect` event
# listener that enables `PRAGMA foreign_keys = ON` on every
# SQLite connection. Without this, ON DELETE CASCADE on FKs
# silently doesn't fire and cascade-behaviour tests pass
# vacuously. The import has no other side effects we care about.
import bragi.core.db  # noqa: F401
from bragi.core.models import Base
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.site import Site
from bragi.core.models.user import User


def make_test_user(
    db_session: Session,
    *,
    email: str = "_owner@example.com",
    is_superuser: bool = False,
) -> User:
    """Get-or-create a User by email. Idempotent.

    Convenience for tests that need an owner for a Site row but
    don't care about the User's identity. Defaults to a sentinel
    email so repeated calls in one test return the same row.
    """
    existing = db_session.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if existing is not None:
        return existing
    user = User(
        email=email,
        display_name=email.split("@", 1)[0],
        is_active=True,
        is_superuser=is_superuser,
    )
    db_session.add(user)
    db_session.flush()
    return user


def make_test_site(db_session: Session, **kwargs: Any) -> Site:
    """Build and persist a Site row, auto-creating an owner if missing.

    Mirrors P1 / #77: every Site has a NOT NULL `owner_user_id`,
    so tests need an owner. Pass `owner_user_id=` explicitly when
    the test cares; otherwise the helper creates a default User.
    Pass `commit=False` to skip the commit (for tests that batch).
    """
    commit = kwargs.pop("commit", True)
    if "owner_user_id" not in kwargs:
        kwargs["owner_user_id"] = make_test_user(db_session).id
    site = Site(**kwargs)
    db_session.add(site)
    if commit:
        db_session.commit()
    else:
        db_session.flush()
    return site


def seed_blog_index(
    db_session: Session,
    site: Site,
    *,
    slug: str = "posts",
    title: str = "Blog",
    author_id: int | None = None,
    commit: bool = True,
) -> Page:
    """Add a POST_INDEX page to `site` so posts have public URLs.

    Mirrors the alembic migration's per-site scaffold: a fresh
    test that uses ORM `Site(...)` skips migrations, so post URLs
    are unreachable until this helper runs. Defaults to `slug="posts"`
    so `/posts/<post-slug>/` URLs continue to resolve, matching what
    the migration auto-creates on upgrade.
    """
    page = Page(
        site_id=site.id,
        slug=slug,
        title=title,
        body_markdown="",
        body_html="",
        body_excerpt="",
        author_id=author_id or site.owner_user_id,
        status=PageStatus.PUBLISHED,
        kind=PageKind.POST_INDEX,
    )
    db_session.add(page)
    if commit:
        db_session.commit()
    else:
        db_session.flush()
    return page


def csrf_token(client: FlaskClient, *, path: str = "/auth/login") -> str:
    """Fetch the session's CSRF token via the test client.

    The CSRF guard fires as a before_request hook on every request,
    including GETs; hitting any path is enough to populate the
    session. The default `/auth/login` is a public endpoint on the
    admin app, so the call works pre-auth. Tests against the
    delivery app should pass `path="/"`.
    """
    client.get(path)
    with client.session_transaction() as sess:
        token = sess.get("_csrf_token")
    assert isinstance(token, str) and token, "CSRF token was not populated on the session"
    return token


def form_values(client: FlaskClient, path: str, selector: str) -> dict[str, str]:
    """What a browser would send for the form at `path`."""
    from bs4 import BeautifulSoup

    form = BeautifulSoup(client.get(path).data, "html.parser").select_one(selector)
    assert form is not None
    data = {
        str(i["name"]): str(i.get("value", ""))
        for i in form.select("input[name]")
        if i.get("type") != "checkbox" or i.has_attr("checked")
    }
    for select_ in form.select("select[name]"):
        chosen = select_.select_one("option[selected]") or select_.select_one("option")
        data[str(select_["name"])] = str(chosen.get("value", "")) if chosen else ""
    for area in form.select("textarea[name]"):
        data[str(area["name"])] = area.get_text()
    return data


def save_page(client: FlaskClient, page_id: int, *, site_slug: str = "blog", **changes: str) -> Any:
    """Save a page in its editor with `changes`, the rest as the form has it."""
    path = f"/admin/sites/{site_slug}/pages/{page_id}/edit"
    return client.post(path, data=form_values(client, path, "form[data-editor-recovery]") | changes)


@pytest.fixture
def editor_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opt-in browser form loading for pre-existing editor behaviour tests.

    Conflict tests use the unmodified client and carry their original tokens.
    Explicit tokens (including empty ones) are never changed here.
    """
    import re

    from bs4 import BeautifulSoup

    original = FlaskClient.post

    def post(client: FlaskClient, *args: Any, **kwargs: Any) -> Any:
        path = args[0] if args else kwargs.get("path", "")
        match = re.fullmatch(
            r"(/admin/sites/[^/]+/(?:posts|pages)/\d+)/(edit|working-copy/(?:stage|save|promote|discard))",
            path,
        )
        data = kwargs.get("data")
        if match and isinstance(data, dict) and "_edit_token" not in data:
            suffix = "/edit" if match[2] in ("edit", "working-copy/stage") else "/working-copy"
            response = client.get(match[1] + suffix, headers=kwargs.get("headers"))
            field = BeautifulSoup(response.data, "html.parser").select_one(
                'input[name="_edit_token"]'
            )
            if field is not None:
                kwargs["data"] = dict(data, _edit_token=field["value"])
        return original(client, *args, **kwargs)

    monkeypatch.setattr(FlaskClient, "post", post)


@pytest.fixture
def db_engine() -> Iterator[Engine]:
    """Fresh in-memory SQLite with all tables created.

    `Base.metadata.create_all` is used instead of running alembic
    migrations so tests stay fast and isolated from migration
    history. The migration smoke step in CI is the canonical
    cross-check that the schema and migrations agree.
    """
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    # `create_all` can't see the FTS5 virtual tables (alembic owns
    # them, not `Base.metadata`). Create them here so the search
    # lifecycle hook's in-session FTS write succeeds exactly as in
    # production. Since issue #430 the request handler commits ONCE
    # after the whole hook chain: an FTS-absent OperationalError
    # swallowed mid-chain would otherwise doom the outer transaction
    # and roll back the content save plus every sibling hook's write
    # (redirects' 301, internal_links' edges). Mirrors the alembic
    # migration DDL (and the per-test `fts_tables_present` fixture in
    # test_search.py, whose `IF NOT EXISTS` now no-ops).
    from sqlalchemy import text

    with engine.begin() as conn:
        for ddl in (
            "CREATE VIRTUAL TABLE IF NOT EXISTS posts_fts USING fts5("
            "title, body, meta_description, excerpt,"
            " tokenize='porter unicode61')",
            "CREATE VIRTUAL TABLE IF NOT EXISTS pages_fts USING fts5("
            "title, body, meta_description, excerpt,"
            " tokenize='porter unicode61')",
        ):
            conn.execute(text(ddl))
    yield engine
    engine.dispose()


@pytest.fixture
def db_session_factory(db_engine: Engine) -> sessionmaker[Session]:
    """`SessionLocal`-shape factory bound to the test engine.

    Match the production factory's flags so monkey-patching
    `bragi.core.db.SessionLocal` in tests is a drop-in.
    """
    return sessionmaker(
        bind=db_engine,
        autoflush=False,
        autocommit=False,
        future=True,
    )


@pytest.fixture
def db_session(db_session_factory: sessionmaker[Session]) -> Iterator[Session]:
    """A live session for direct DB manipulation in tests."""
    with db_session_factory() as session:
        yield session


@pytest.fixture(autouse=True)
def _bypass_ssrf_dns_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip `bragi.core.http`'s DNS / private-IP guard in tests.

    The federation plugins now call SSRF-guarded helpers that
    resolve every host against `socket.getaddrinfo` and reject
    non-public IPs. Test fixtures use synthetic domains
    (`*.example`, `*.test`, ...) that either don't resolve or
    resolve to NXDOMAIN; either case raises `SafeHTTPError`
    before the test's `safe_get` / `safe_post` mock can run.

    For most tests we want the mock to take over; for the
    dedicated SSRF tests the bypass is undone case by case via
    `monkeypatch.undo()` or by re-patching `_assert_public_host`
    back to the real function.
    """
    monkeypatch.setattr("bragi.core.http._assert_public_host", lambda host: None)


@pytest.fixture
def patched_session_locals(
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> sessionmaker[Session]:
    """Bind the test session factory at the single proxy callsite.

    `bragi.core.db.SessionLocal` is a `_SessionFactoryProxy` shared
    by every `from bragi.core.db import SessionLocal` importer.
    Rebinding `_factory` on it propagates to every call site, so
    one patch covers what used to require a 56-entry enumeration.

    Depend on this fixture from any app-building fixture (admin or
    delivery) so in-process DB queries land on the test in-memory
    engine. Returns the factory so callers can reuse it.
    """
    from bragi.core import db

    monkeypatch.setattr(db.SessionLocal, "_factory", db_session_factory)
    return db_session_factory
