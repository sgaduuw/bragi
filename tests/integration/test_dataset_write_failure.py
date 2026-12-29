"""A dataset change that fails must not lose the file (needs a real database file)."""

from __future__ import annotations

import io
import sqlite3
from pathlib import Path

import pytest
from flask.testing import FlaskClient
from sqlalchemy import select, text
from sqlalchemy.orm import Session, sessionmaker

from bragi.contrib.datasets import admin as datasets_admin
from bragi.core.models import Dataset
from tests.conftest import csrf_token
from tests.integration.test_site_upload_folder import admin, site_id, uploads  # noqa: F401


@pytest.fixture
def db_session(file_db_session: Session) -> Session:
    return file_db_session


@pytest.fixture
def patched_session_locals(
    patched_file_session_locals: sessionmaker[Session],
) -> sessionmaker[Session]:
    return patched_file_session_locals


@pytest.mark.parametrize("action", ["delete", "reupload"])
def test_busy_database_keeps_the_file(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    def post(path: str, **data: object) -> int:
        data = {"_csrf_token": csrf_token(admin), **data}
        return admin.post(f"/admin/sites/new/datasets/{path}", data=data).status_code

    first = (io.BytesIO(b"a\n1\n"), "d.csv")
    assert post("new", name="d", slug="d", source_type="csv", file=first) == 302
    [stored] = [p for p in uploads.rglob("original.*") if p.is_file()]

    database = db_session.get_bind().url.database  # type: ignore[union-attr]
    other_writer = sqlite3.connect(database, isolation_level=None)
    resolve = datasets_admin.resolve_site_or_abort

    def resolve_then_lock(db: Session, slug: str) -> object:
        site = resolve(db, slug)
        db.execute(text("PRAGMA busy_timeout = 0"))  # fail at once instead of waiting
        other_writer.execute("BEGIN IMMEDIATE")
        return site

    monkeypatch.setattr(datasets_admin, "resolve_site_or_abort", resolve_then_lock)
    admin.application.config["PROPAGATE_EXCEPTIONS"] = False
    second = {"file": (io.BytesIO(b"a\n2\n"), "d.csv")} if action == "reupload" else {}
    status = post(f"d/{action}", **second)
    assert other_writer.in_transaction
    other_writer.close()

    assert status == 500
    assert db_session.scalars(select(Dataset.slug)).all() == ["d"]
    assert stored.exists()
