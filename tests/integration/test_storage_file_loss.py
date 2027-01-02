"""Overlapping and failing changes never leave a row without its file."""

from __future__ import annotations

import io
import threading
from dataclasses import replace
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from flask.testing import FlaskClient
from PIL import Image
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from bragi.contrib.attachments import cli, service
from bragi.contrib.datasets import admin as dataset_admin
from bragi.core import storage
from bragi.core.models import Dataset
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.storage_refs import remove_unused_files
from tests.conftest import csrf_token, make_test_site
from tests.integration.test_dataset_write_failure import (  # noqa: F401
    db_session,
    patched_session_locals,
)
from tests.integration.test_site_upload_folder import (  # noqa: F401
    EMAIL,
    PASSWORD,
    admin,
    site_id,
    uploads,
)

DATA = b"a\n1\n"


def _post(client: FlaskClient, path: str, **data: object) -> int:
    data = {"_csrf_token": csrf_token(client), **data}
    return client.post(f"/admin/sites/new/{path}", data=data).status_code


def _new_dataset(client: FlaskClient, slug: str, data: bytes) -> int:
    file = (io.BytesIO(data), "d.csv")
    return _post(client, "datasets/new", name=slug, slug=slug, source_type="csv", file=file)


def _add_media(db: Session, site_id: int, *contents: bytes) -> list[Attachment]:  # noqa: F811
    rows = []
    for data in contents:
        key, size = storage.store_original("new", content_type="text/plain", data=data)
        rows.append(
            Attachment(
                site_id=site_id,
                filename="f.txt",
                content_type="text/plain",
                size_bytes=size,
                storage_key=key,
            )
        )
    db.add_all(rows)
    db.commit()
    return rows


def _refuse(db: Session, change: str) -> None:
    """Make the database fail on `change`."""
    db.execute(text(f"CREATE TRIGGER refuse BEFORE {change} BEGIN SELECT RAISE(ABORT, 'no'); END"))
    db.commit()


@pytest.mark.parametrize("upload", ["new dataset", "dataset reupload", "media"])
def test_upload_during_the_delete_of_the_same_file(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    upload: str,
) -> None:
    assert _new_dataset(admin, "old", DATA) == 302
    assert _new_dataset(admin, "other", b"a\n2\n") == 302

    second = admin.application.test_client()
    login = {"email": EMAIL, "password": PASSWORD, "_csrf_token": csrf_token(second)}
    second.post("/auth/login", data=login)
    statuses: list[int] = []
    delete = threading.Thread(
        target=lambda: statuses.append(_post(second, "datasets/old/delete")), daemon=True
    )
    store = storage.store_original

    def store_then_delete(*args: object, **kwargs: object) -> tuple[str, int]:
        stored = store(*args, **kwargs)  # type: ignore[arg-type]
        delete.start()
        delete.join(1)  # Finishes here, unless it has to wait for the upload.
        return stored

    monkeypatch.setattr(storage, "store_original", store_then_delete)
    monkeypatch.setattr(service, "store_original", store_then_delete)
    if upload == "new dataset":
        assert _new_dataset(admin, "same", DATA) == 302
    elif upload == "dataset reupload":
        file = (io.BytesIO(DATA), "d.csv")
        assert _post(admin, "datasets/other/reupload", file=file) == 302
    else:
        file = (io.BytesIO(DATA), "f.txt", "text/plain")
        assert _post(admin, "attachments/new", file=file) == 302
    delete.join(10)
    assert statuses == [302]

    keys = [*db_session.scalars(select(Dataset.storage_key))]
    keys += db_session.scalars(select(Attachment.storage_key))
    assert len(keys) == {"new dataset": 2, "dataset reupload": 1, "media": 2}[upload]
    assert DATA in [storage.read_bytes("new", key) for key in keys]


def _bulk_delete(client: FlaskClient, ids: list[int]) -> int:
    path = "/admin/sites/new/attachments/bulk-delete"
    data = {"_csrf_token": csrf_token(client), "ids": ids}
    page = BeautifulSoup(client.post(path, data=data).data, "html.parser")
    field = page.select_one('input[name="_delete_token"]')
    assert field is not None
    data = {**data, "_delete_token": field["value"], "acknowledge": "yes"}
    return client.post(path, data=data).status_code


def test_failed_bulk_delete_keeps_every_file(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
) -> None:
    rows = _add_media(db_session, site_id, b"first", b"second")
    _refuse(db_session, f"DELETE ON attachments WHEN OLD.id = {rows[1].id}")
    admin.application.config["PROPAGATE_EXCEPTIONS"] = False

    assert _bulk_delete(admin, [row.id for row in rows]) == 500

    keys = db_session.scalars(select(Attachment.storage_key).order_by(Attachment.id)).all()
    assert [storage.read_bytes("new", key) for key in keys] == [b"first", b"second"]


@pytest.mark.parametrize("fails", [True, False])
def test_theme_switch_removes_files_only_when_it_is_saved(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
    fails: bool,
) -> None:
    [row] = _add_media(db_session, site_id, b"photo")
    row.width, row.height = 30, 30
    key = f"{row.storage_key}/21/webp"
    storage.store_rendition("new", row.storage_key, width=21, format_slug="webp", data=b"small")
    reindexed, _ = storage.store_bytes("new", b"made by reindex")
    db_session.add(
        AttachmentRendition(
            attachment_id=row.id,
            size_label="22w",
            format="original",
            content_type="image/webp",
            status="done",
            storage_key=reindexed,
        )
    )
    db_session.add(
        AttachmentRendition(
            attachment_id=row.id,
            size_label="21w",
            format="webp",
            content_type="image/webp",
            status="done",
            storage_key=key,
        )
    )
    db_session.commit()
    if fails:
        _refuse(db_session, "DELETE ON attachment_renditions")
    admin.application.config["PROPAGATE_EXCEPTIONS"] = False

    data = {
        "_csrf_token": csrf_token(admin),
        "slug": "new",
        "hostname": "blog.test",
        "title": "Blog",
        "theme": "serif",
    }
    status = admin.post(f"/admin/sites/{site_id}/edit", data=data).status_code

    assert status == (500 if fails else 302)
    left = set(db_session.scalars(select(AttachmentRendition.storage_key)))
    assert left == ({key, reindexed} if fails else set())
    assert {k for k, _ in storage.site_files("new")} == {row.storage_key} | left


def test_a_failed_clean_up_does_not_undo_or_fail_the_delete(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    [row] = _add_media(db_session, site_id, b"photo")
    key = row.storage_key

    def no_lock(*args: object) -> None:
        raise OSError("disk trouble")

    monkeypatch.setattr("bragi.core.storage_refs.lock_site_files", no_lock)
    assert _bulk_delete(admin, [row.id]) == 302

    assert db_session.scalars(select(Attachment.id)).all() == []
    assert key in caplog.text


def test_a_queued_smaller_version_keeps_its_file(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
) -> None:
    """After switching themes back, the worker writes the file before it saves the key."""
    [row] = _add_media(db_session, site_id, b"photo")
    db_session.add(
        AttachmentRendition(
            attachment_id=row.id, size_label="21w", format="webp", content_type="image/webp"
        )
    )
    db_session.commit()
    keys = [f"{row.storage_key}/{width}/webp" for width in (21, 22)]
    for width in (21, 22):
        storage.store_rendition(
            "new", row.storage_key, width=width, format_slug="webp", data=b"small"
        )
    remove_unused_files(db_session, site_id, "new", keys)

    assert storage.read_bytes("new", keys[0]) == b"small"
    with pytest.raises(FileNotFoundError):
        storage.read_bytes("new", keys[1])


@pytest.mark.parametrize("deleted", [False, True])
def test_reindex_of_an_image_deleted_meanwhile(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    deleted: bool,
) -> None:
    out = io.BytesIO()
    Image.new("RGB", (400, 300), "red").save(out, "PNG")
    file = (io.BytesIO(out.getvalue()), "photo.png", "image/png")
    assert _post(admin, "attachments/new", file=file) == 302
    db_session.execute(text("DELETE FROM attachment_renditions"))
    db_session.commit()
    before = storage.site_files("new")
    lock = cli.lock_site_files
    calls: list[int] = []

    def lock_after_a_delete(db: Session, site_id: int) -> None:  # noqa: F811
        calls.append(site_id)
        if deleted:
            db_session.execute(text("DELETE FROM attachments"))
            db_session.commit()
        lock(db, site_id)

    monkeypatch.setattr(cli, "lock_site_files", lock_after_a_delete)
    result = admin.application.test_cli_runner().invoke(args=["media", "reindex"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    versions = db_session.scalars(select(AttachmentRendition.storage_key)).all()
    assert len(versions) == (0 if deleted else 1)
    assert len(storage.site_files("new")) == len(before) + len(versions)


def _image(color: str) -> tuple[io.BytesIO, str, str]:
    out = io.BytesIO()
    Image.new("RGB", (400, 300), color).save(out, "PNG")
    return io.BytesIO(out.getvalue()), "photo.png", "image/png"


@pytest.mark.parametrize("change", ["replaced", "queued", "moved"])
def test_reindex_of_an_image_changed_meanwhile(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    assert _post(admin, "attachments/new", file=_image("red")) == 302
    db_session.execute(text("DELETE FROM attachment_renditions"))
    db_session.commit()
    old_id = db_session.scalar(select(Attachment.id))
    lock = cli.lock_site_files
    calls: list[int] = []

    def lock_after_a_change(db: Session, site_id: int) -> None:  # noqa: F811
        calls.append(site_id)
        if change == "replaced":
            db_session.execute(text("DELETE FROM attachments"))
            db_session.commit()
            assert _post(admin, "attachments/new", file=_image("blue")) == 302
            assert db_session.scalar(select(Attachment.id)) == old_id
            db_session.execute(text("DELETE FROM attachment_renditions"))
            db_session.commit()
        elif change == "moved":  # The same photo on another site, with the reused id.
            other = make_test_site(db_session, slug="other", hostname="other.test", title="Other")
            db_session.execute(text("UPDATE attachments SET site_id = :id"), {"id": other.id})
            db_session.commit()
        else:
            assert _post(admin, "attachments/regenerate-missing") == 302
        lock(db, site_id)

    monkeypatch.setattr(cli, "lock_site_files", lock_after_a_change)
    result = admin.application.test_cli_runner().invoke(args=["media", "reindex"])

    assert result.exit_code == 0, result.output
    assert len(calls) == 1
    done = select(AttachmentRendition.id).where(AttachmentRendition.status == "done")
    assert db_session.scalars(done).all() == []


def test_reupload_during_another_reupload(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last upload wins, also when it has the contents from before the other."""
    assert _new_dataset(admin, "d", DATA) == 302
    lock = dataset_admin.lock_site_files
    calls: list[int] = []

    def lock_after_another_upload(db: Session, site_id: int) -> None:  # noqa: F811
        calls.append(site_id)
        if len(calls) == 1:
            file = (io.BytesIO(b"a\n2\n"), "d.csv")
            assert _post(admin, "datasets/d/reupload", file=file) == 302
        lock(db, site_id)

    monkeypatch.setattr(dataset_admin, "lock_site_files", lock_after_another_upload)
    assert _post(admin, "datasets/d/reupload", file=(io.BytesIO(DATA), "d.csv")) == 302

    assert len(calls) == 2
    [key] = db_session.scalars(select(Dataset.storage_key))
    assert storage.read_bytes("new", key) == DATA
    assert [k for k, _ in storage.site_files("new")] == [key]


def test_clean_up_reads_the_used_files_once(
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
) -> None:
    statements: list[str] = []
    raw = db_session.connection().connection.driver_connection
    assert raw is not None
    raw.set_trace_callback(statements.append)
    remove_unused_files(db_session, site_id, "new", [str(n) for n in range(500)])
    raw.set_trace_callback(None)
    assert any("attachment_renditions" in s for s in statements)
    assert len(statements) < 10


def test_clean_up_holds_the_lock_while_it_removes_files(
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    [row] = _add_media(db_session, site_id, b"photo")
    key = row.storage_key
    db_session.delete(row)
    db_session.commit()
    locked = []

    raw = db_session.connection().connection.driver_connection
    assert raw is not None

    def remove(folder: str, key: str) -> None:
        locked.append(raw.in_transaction)
        storage.remove(folder, key)

    backend = replace(storage.LocalStorageBackend, remove=remove)
    monkeypatch.setattr(storage, "resolve", lambda: backend)
    remove_unused_files(db_session, site_id, "new", [key])
    assert locked == [True]
    assert storage.site_files("new") == []


def test_a_remade_size_never_shows_a_half_written_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("bragi.settings.settings.attachments_root", str(tmp_path))
    key = "a" * 64
    storage.store_rendition("blog", key, width=8, format_slug="webp", data=b"old")
    [path] = [p for p in tmp_path.rglob("*") if p.is_file()]
    with path.open("rb") as reader:
        storage.store_rendition("blog", key, width=8, format_slug="webp", data=b"new one")
        assert reader.read() == b"old"
    assert storage.read_bytes("blog", f"{key}/8/webp") == b"new one"


def test_a_failed_clean_up_logs_a_short_line(
    db_session: Session,  # noqa: F811
    site_id: int,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    backend = replace(storage.LocalStorageBackend, remove=lambda *_: 1 / 0)
    monkeypatch.setattr(storage, "resolve", lambda: backend)
    remove_unused_files(db_session, site_id, "new", [f"{n:064}" for n in range(5000)])
    [record] = caplog.records
    assert "5000" in record.getMessage() and len(record.getMessage()) < 1000
