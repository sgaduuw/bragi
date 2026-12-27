"""Site settings saves on a real database file, with separate connections."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

import pytest
from flask import Flask
from sqlalchemy import delete, update
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from bragi.contrib.sites import admin
from bragi.core.models.user import User
from bragi.core.models.user_site_role import UserSiteRole
from tests.integration import test_site_settings_access as access

admin_app = access.admin_app
ids = access.ids


@pytest.fixture
def db_engine(file_db_engine: Engine) -> Engine:
    return file_db_engine


def _writer_available(engine: Engine) -> bool:
    other = sqlite3.connect(str(engine.url.database), timeout=0)
    try:
        other.execute("BEGIN IMMEDIATE")
        return True
    except sqlite3.OperationalError as exc:
        assert "locked" in str(exc)
        return False
    finally:
        other.rollback()
        other.close()


@pytest.mark.parametrize("title", ["New title", ""])
def test_the_lock_covers_the_save_but_not_the_error_page(
    admin_app: Flask,
    db_engine: Engine,
    ids: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    title: str,
) -> None:
    """All plugin settings share one column, so without the lock a site
    admin's save could undo a superuser's change to a locked one."""
    seen: dict[str, bool] = {}
    validate, render = admin._validate, admin.render_template

    def observe_validate(form: dict[str, str]) -> list[str]:
        seen["validate"] = _writer_available(db_engine)
        return validate(form)

    def observe_render(*args: str, **kwargs: object) -> str:
        seen["render"] = _writer_available(db_engine)
        return render(*args, **kwargs)

    monkeypatch.setattr(admin, "_validate", observe_validate)
    monkeypatch.setattr(admin, "render_template", observe_render)
    client = access._client(admin_app, ids, "admin")
    resp = client.post(access.URL, data=access._valid(ids) | {"title": title})
    if title:
        assert (resp.status_code, seen) == (302, {"validate": False})
    else:
        assert (resp.status_code, seen) == (200, {"validate": False, "render": True})
        assert "Title is required." in resp.text


def _no_role(db: Session, ids: dict[str, int]) -> None:
    db.execute(delete(UserSiteRole).where(UserSiteRole.user_id == ids["admin"]))


def _demoted(db: Session, ids: dict[str, int]) -> None:
    db.execute(update(User).where(User.id == ids["superuser"]).values(is_superuser=False))


def _deactivated(db: Session, ids: dict[str, int]) -> None:
    db.execute(update(User).where(User.id == ids["superuser"]).values(is_active=False))


@pytest.mark.parametrize(
    ("name", "by_id", "revoke"),
    [
        ("admin", False, _no_role),
        ("superuser", False, _demoted),
        ("superuser", True, _demoted),
        ("superuser", False, _deactivated),
        ("superuser", True, _deactivated),
    ],
)
def test_access_revoked_while_waiting_for_the_lock_stops_the_save(
    admin_app: Flask,
    db_session_factory: sessionmaker[Session],
    ids: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    by_id: bool,
    revoke: Callable[[Session, dict[str, int]], None],
) -> None:
    before = access._row(db_session_factory)
    lock = admin.lock_editor_write
    raced = []

    def revoke_then_lock(db: Session) -> None:
        with db_session_factory() as other:
            revoke(other, ids)
            other.commit()
        raced.append(True)
        lock(db)

    monkeypatch.setattr(admin, "lock_editor_write", revoke_then_lock)
    url = f"/admin/sites/{ids['site']}/edit" if by_id else access.URL
    data = access._valid(ids) | {"slug": "blog", "hostname": "blog.example.com"}
    resp = access._client(admin_app, ids, name).post(url, data=data)
    assert raced
    assert resp.status_code == 403
    assert access._row(db_session_factory) == before
