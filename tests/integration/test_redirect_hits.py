"""Counting how often a redirect is used, on a database file as in production."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from time import monotonic

import pytest
from flask.testing import FlaskClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.db import SessionLocal
from bragi.core.models._base import Base
from bragi.core.models.redirect import Redirect, RedirectSource
from bragi.core.models.site import Site
from bragi.settings import settings
from tests.conftest import make_test_user

HOST = "https://blog.example.com"


@pytest.fixture
def db_file(tmp_path: Path) -> Path:
    return tmp_path / "bragi.db"


@pytest.fixture
def factory(db_file: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    monkeypatch.setattr(settings, "sqlite_busy_timeout_ms", 3000)
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, autoflush=False)
    monkeypatch.setattr(SessionLocal, "_factory", factory)
    with factory() as db:
        db.add(
            Site(
                slug="blog",
                hostname="blog.example.com",
                title="Blog",
                canonical_url=HOST,
                owner_user_id=make_test_user(db).id,
            )
        )
        db.commit()
    yield factory
    engine.dispose()


@pytest.fixture
def client(factory: sessionmaker[Session]) -> FlaskClient:
    return create_delivery_app().test_client()


def _add_rules(factory: sessionmaker[Session], *rules: tuple[str, str]) -> None:
    with factory() as db:
        site_id = db.scalars(select(Site.id)).one()
        for source_path, target in rules:
            db.add(
                Redirect(
                    site_id=site_id,
                    source_path=source_path,
                    target=target,
                    source=RedirectSource.MANUAL,
                )
            )
        db.commit()


def _hits(factory: sessionmaker[Session]) -> dict[str, int]:
    with factory() as db:
        return {r.source_path: r.hit_count for r in db.scalars(select(Redirect))}


def test_redirects_while_the_database_is_locked(
    client: FlaskClient,
    factory: sessionmaker[Session],
    db_file: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    _add_rules(factory, ("/a", "/b"), ("/b", "/c"), ("/c", "/d"))
    with closing(sqlite3.connect(db_file, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        start = monotonic()
        # The page view, which a bot doesn't get, waits by itself.
        resp = client.get("/a", base_url=HOST, headers={"User-Agent": "Googlebot/2.1"})
        waited = monotonic() - start
        other.execute("ROLLBACK")
    assert (resp.status_code, resp.location) == (301, "/d")
    assert waited < 2
    assert [r.name for r in caplog.records if r.exc_info] == ["bragi.contrib.redirects.plugin"]
    assert _hits(factory) == {"/a": 0, "/b": 0, "/c": 0}

    assert client.get("/a", base_url=HOST).status_code == 301
    assert _hits(factory) == {"/a": 1, "/b": 1, "/c": 1}


def test_rule_counts_once_per_request(client: FlaskClient, factory: sessionmaker[Session]) -> None:
    """A prefix rule can apply again to its own result."""
    _add_rules(factory, ("/a/", "/a/a/"), ("/other/", "/x/"))
    with factory() as db:
        for row in db.scalars(select(Redirect)):
            row.match_type = "prefix"
        db.commit()
    assert client.get("/a/gone", base_url=HOST).status_code == 500
    assert _hits(factory) == {"/a/": 1, "/other/": 0}


def test_gone_rule_counts(client: FlaskClient, factory: sessionmaker[Session]) -> None:
    _add_rules(factory, ("/a", ""))
    with factory() as db:
        db.scalars(select(Redirect)).one().status_code = 410
        db.commit()
    assert client.get("/a", base_url=HOST).status_code == 410
    assert _hits(factory) == {"/a": 1}


def test_circle_left_by_edits_counts(client: FlaskClient, factory: sessionmaker[Session]) -> None:
    _add_rules(factory, ("/a", "/b"), ("/b", "/a"))
    with factory() as db:
        for row in db.scalars(select(Redirect)):
            row.source = RedirectSource.SLUG_CHANGE
        db.commit()
    assert client.get("/a", base_url=HOST).status_code == 404
    assert _hits(factory) == {"/a": 1, "/b": 1}
