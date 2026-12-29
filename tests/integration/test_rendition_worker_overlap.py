"""The rendition worker while images are deleted, replaced or claimed again."""

from __future__ import annotations

import io
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest
from flask.testing import FlaskClient
from PIL import Image
from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from bragi.contrib.attachments import cli
from bragi.core import storage
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from tests.integration.test_dataset_write_failure import (  # noqa: F401
    db_session,
    patched_session_locals,
)
from tests.integration.test_site_upload_folder import (  # noqa: F401
    admin,
    site_id,
    uploads,
)
from tests.integration.test_storage_file_loss import _bulk_delete, _image, _post


def _upload(client: FlaskClient, color: str) -> None:
    assert _post(client, "attachments/new", file=_image(color)) == 302


def _work(client: FlaskClient) -> str:
    result = client.application.test_cli_runner().invoke(args=["media", "process-renditions"])
    assert result.exit_code == 0, repr(result.exception)
    return result.output


def _during_first(
    monkeypatch: pytest.MonkeyPatch, step: str, change: Callable[[], object]
) -> list[int]:
    """Run `change` once, right after the worker's first `step`."""
    original = getattr(cli, step)
    calls: list[int] = []

    def then_change(*args: object, **kwargs: object) -> object:
        result = original(*args, **kwargs)
        calls.append(1)
        if len(calls) == 1:
            change()
        return result

    monkeypatch.setattr(cli, step, then_change)
    return calls


def _versions(db: Session) -> list[AttachmentRendition]:
    db.expire_all()
    return list(db.scalars(select(AttachmentRendition).order_by(AttachmentRendition.id)))


@pytest.mark.parametrize("step", ["storage_read_bytes", "resize_and_encode"])
def test_other_images_are_finished_when_one_is_deleted(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    _upload(admin, "red")
    _upload(admin, "blue")
    red, blue = db_session.scalars(select(Attachment).order_by(Attachment.id)).all()
    red_id, blue_id, blue_key = red.id, blue.id, blue.storage_key
    db_session.rollback()
    calls = _during_first(monkeypatch, step, lambda: _bulk_delete(admin, [red_id]))

    assert "processed 3 rendition(s); 0 failed" in _work(admin)

    assert calls
    rows = _versions(db_session)
    assert len(rows) == 3
    assert {(r.attachment_id, r.status, r.attempts) for r in rows} == {(blue_id, "done", 0)}
    # Nothing of the deleted image is left behind.
    assert {k for k, _ in storage.site_files("new")} == {blue_key, *(r.storage_key for r in rows)}


def test_a_new_image_never_gets_the_versions_of_a_deleted_one(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _upload(admin, "red")
    before = [r.id for r in _versions(db_session)]
    image_id = db_session.scalar(select(Attachment.id))
    assert image_id is not None
    db_session.rollback()

    def replace_image() -> None:
        assert _bulk_delete(admin, [image_id]) == 302
        _upload(admin, "blue")

    _during_first(monkeypatch, "resize_and_encode", replace_image)
    _work(admin)

    rows = _versions(db_session)
    assert [r.id for r in rows] == before  # SQLite gave the new rows the same ids.
    assert {(r.status, r.storage_key) for r in rows} == {("pending", None)}

    _work(admin)
    rows = _versions(db_session)
    assert {r.status for r in rows} == {"done"}
    for row in rows:
        assert row.storage_key is not None
        with Image.open(io.BytesIO(storage.read_bytes("new", row.storage_key))) as img:
            pixel = img.convert("RGB").getpixel((1, 1))
        assert isinstance(pixel, tuple)
        assert pixel[2] > pixel[0], (row.format, pixel)


@pytest.mark.parametrize("fails", [False, True])
def test_a_version_claimed_again_is_left_to_the_other_worker(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    fails: bool,
) -> None:
    """Also when this worker's own attempt fails: that must not re-queue it."""
    _upload(admin, "red")
    if fails:
        monkeypatch.setattr(cli, "resize_and_encode", lambda *args, **kwargs: None)

    def claim_again() -> None:
        rows = db_session.scalars(select(AttachmentRendition)).all()
        assert {r.status for r in rows} == {"processing"}
        claimed = rows[0].claimed_at
        assert claimed is not None
        db_session.execute(
            update(AttachmentRendition).values(claimed_at=claimed + timedelta(seconds=1))
        )
        db_session.commit()

    calls = _during_first(monkeypatch, "resize_and_encode", claim_again)
    assert "processed 0 rendition(s); 0 failed" in _work(admin)

    assert calls == [1]  # The rest of the batch is not even started.
    rows = _versions(db_session)
    assert {(r.status, r.attempts, r.storage_key) for r in rows} == {("processing", 0, None)}


def test_a_crash_keeps_the_versions_that_were_finished(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _upload(admin, "red")
    encode = cli.resize_and_encode
    calls: list[int] = []

    def crash_on_second(*args: object, **kwargs: object) -> bytes | None:
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return encode(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "resize_and_encode", crash_on_second)
    admin.application.test_cli_runner().invoke(args=["media", "process-renditions"])

    assert [r.status for r in _versions(db_session)] == ["done", "processing", "processing"]


def test_one_failed_version_does_not_stop_the_others(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Storing fails after the row was changed: that change is undone."""
    _upload(admin, "red")
    store = cli.store_rendition
    calls: list[int] = []

    def fail_first(*args: object, **kwargs: object) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("disk full")
        store(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cli, "store_rendition", fail_first)
    assert "processed 2 rendition(s); 1 failed" in _work(admin)

    first, *others = _versions(db_session)
    assert (first.status, first.attempts, first.last_error) == ("pending", 1, "disk full")
    assert (first.storage_key, first.claimed_at) == (None, None)
    assert {r.status for r in others} == {"done"}


def test_the_file_is_written_under_the_lock(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Otherwise a delete can clean up just before the file is written."""
    _upload(admin, "red")
    db_session.execute(text("PRAGMA busy_timeout = 0"))
    errors: list[str] = []

    def write_elsewhere() -> None:
        try:
            db_session.execute(text("UPDATE sites SET id = id"))
        except Exception as exc:  # noqa: BLE001
            errors.append(str(exc))
        db_session.rollback()

    _during_first(monkeypatch, "store_rendition", write_elsewhere)
    _work(admin)
    assert len(errors) == 1
    assert "locked" in errors[0]


def test_a_busy_database_is_not_a_failed_attempt(
    admin: FlaskClient,  # noqa: F811
    db_session: Session,  # noqa: F811
    uploads: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other versions still get done, and a later run takes this one."""
    _upload(admin, "red")
    lock = cli.lock_site_files
    calls: list[int] = []

    def lock_while_busy(db: Session, site_id: int) -> None:  # noqa: F811
        calls.append(1)
        if len(calls) == 1:
            db.execute(text("PRAGMA busy_timeout = 0"))
            db_session.execute(text("UPDATE sites SET id = id"))
        try:
            lock(db, site_id)
        finally:
            db_session.rollback()

    monkeypatch.setattr(cli, "lock_site_files", lock_while_busy)
    output = _work(admin)

    assert "processed 2 rendition(s); 0 failed" in output
    assert "database is locked" in output
    assert [(r.status, r.attempts) for r in _versions(db_session)] == [
        ("processing", 0),
        ("done", 0),
        ("done", 0),
    ]

    monkeypatch.setattr("bragi.settings.settings.attachment_rendition_reclaim_after_seconds", -1)
    _work(admin)
    assert {(r.status, r.attempts) for r in _versions(db_session)} == {("done", 0)}
