"""Tests for the `cms backup` CLI (#143).

Exercises the backup command end-to-end: runs it against a
populated test DB + a populated attachments root, asserts the
tarball contents are restorable (DB readable, attachments file
present), and verifies the auto-named filename pattern.
"""

from __future__ import annotations

import hashlib
import sqlite3
import tarfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from sqlalchemy import event
from sqlalchemy.orm import Session

from bragi.cli import bragi as cms
from bragi.core import storage
from bragi.core.models.site import Site
from tests.conftest import make_test_user


@pytest.fixture
def populated_db(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> Session:
    """A session with at least one Site so the backup contains real rows."""
    owner = make_test_user(db_session)
    db_session.add(
        Site(
            slug="blog",
            hostname="blog.example.com",
            title="Blog",
            canonical_url="https://blog.example.com",
            owner_user_id=owner.id,
        )
    )
    db_session.commit()
    return db_session


def test_backup_writes_tarball_with_db_and_attachments(
    populated_db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The tarball contains `bragi.db` plus an `attachments/` dir."""
    # Patch the engine so VACUUM INTO writes from the test DB,
    # and the attachments_root so it points at a tmp directory.
    test_engine = populated_db.bind
    monkeypatch.setattr("bragi.cli.engine", test_engine)

    attachments_root = tmp_path / "uploads"
    attachments_root.mkdir()
    (attachments_root / "marker.txt").write_text("hi")
    monkeypatch.setattr("bragi.cli.settings.attachments_root", str(attachments_root))

    output = tmp_path / "out.tar.gz"
    runner = CliRunner()
    result = runner.invoke(cms, ["backup", "--output", str(output)])
    assert result.exit_code == 0, result.output
    assert output.exists()

    with tarfile.open(output, "r:gz") as tar:
        names = set(tar.getnames())
    assert "bragi.db" in names
    assert "attachments/marker.txt" in names


def test_backup_snapshot_db_is_readable(
    populated_db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Extract the snapshot DB and confirm it carries the seeded site."""
    test_engine = populated_db.bind
    monkeypatch.setattr("bragi.cli.engine", test_engine)

    attachments_root = tmp_path / "uploads"
    attachments_root.mkdir()
    monkeypatch.setattr("bragi.cli.settings.attachments_root", str(attachments_root))

    output = tmp_path / "out.tar.gz"
    runner = CliRunner()
    result = runner.invoke(cms, ["backup", "--output", str(output)])
    assert result.exit_code == 0, result.output

    restored_dir = tmp_path / "restored"
    restored_dir.mkdir()
    with tarfile.open(output, "r:gz") as tar:
        tar.extractall(restored_dir, filter="data")
    db_path = restored_dir / "bragi.db"
    assert db_path.exists()

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute("SELECT slug, hostname FROM sites").fetchall()
    assert ("blog", "blog.example.com") in rows


def test_backup_default_filename_follows_pattern(
    populated_db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No `--output` means a `bragi-backup-YYYYMMDD-HHMMSS.tar.gz` in CWD."""
    test_engine = populated_db.bind
    monkeypatch.setattr("bragi.cli.engine", test_engine)

    attachments_root = tmp_path / "uploads"
    attachments_root.mkdir()
    monkeypatch.setattr("bragi.cli.settings.attachments_root", str(attachments_root))

    monkeypatch.chdir(tmp_path)
    runner = CliRunner()
    result = runner.invoke(cms, ["backup"])
    assert result.exit_code == 0, result.output

    matches = list(tmp_path.glob("bragi-backup-*.tar.gz"))
    assert len(matches) == 1
    # Filename pattern: bragi-backup-YYYYMMDD-HHMMSS.tar.gz
    assert matches[0].name.startswith("bragi-backup-")
    assert matches[0].name.endswith(".tar.gz")


def test_backup_skips_missing_attachments_root(
    populated_db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-existent attachments root is silently skipped; backup still works."""
    test_engine = populated_db.bind
    monkeypatch.setattr("bragi.cli.engine", test_engine)
    monkeypatch.setattr("bragi.cli.settings.attachments_root", str(tmp_path / "does-not-exist"))

    output = tmp_path / "out.tar.gz"
    runner = CliRunner()
    result = runner.invoke(cms, ["backup", "--output", str(output)])
    assert result.exit_code == 0, result.output

    with tarfile.open(output, "r:gz") as tar:
        names = set(tar.getnames())
    assert "bragi.db" in names
    # No attachments/ tree because the root didn't exist.
    assert not any(n.startswith("attachments") for n in names)


def test_backup_refuses_non_sqlite_engine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`cms backup` exits 2 with a usable message under a Postgres engine.

    `VACUUM INTO` is SQLite-specific; without the gate an operator
    on `BRAGI_DATABASE_URL=postgresql://...` would hit an opaque
    SQL error. The gate's user-facing exit-2 path needs explicit
    coverage so a future "just-in-case" refactor doesn't silently
    drop the message.
    """

    class _Dialect:
        name = "postgresql"

    class _FakeEngine:
        dialect = _Dialect()

    monkeypatch.setattr("bragi.cli.engine", _FakeEngine())
    runner = CliRunner()
    result = runner.invoke(cms, ["backup", "--output", str(tmp_path / "out.tar.gz")])
    assert result.exit_code == 2
    assert "requires SQLite" in (result.stderr or result.output)
    assert "pg_dump" in (result.stderr or result.output)


def _backup_while(
    during_snapshot: Callable[[], object],
    db: Session,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    root: Path | None = None,
) -> set[str]:
    """Back up, run `during_snapshot` around the database copy, list the files."""
    test_engine = db.get_bind()
    monkeypatch.setattr("bragi.cli.engine", test_engine)
    root = root or tmp_path / "uploads"
    monkeypatch.setattr("bragi.cli.settings.attachments_root", str(root))
    copied = []

    def hook(_conn: object, _cur: object, statement: str, *_: object) -> None:
        if statement.startswith("VACUUM INTO"):
            during_snapshot()
            copied.append(statement)

    event.listen(test_engine, "before_cursor_execute", hook)
    output = tmp_path / "out.tar.gz"
    try:
        result = CliRunner().invoke(cms, ["backup", "--output", str(output)])
    finally:
        event.remove(test_engine, "before_cursor_execute", hook)
    assert result.exit_code == 0, repr(result.exception)
    assert len(copied) == 1
    with tarfile.open(output, "r:gz") as tar:
        names = tar.getnames()
        for member in tar.getmembers():
            if member.isfile():
                assert tar.extractfile(member).read()  # type: ignore[union-attr]
    assert "bragi.db" in names
    assert len(names) == len(set(names))
    return set(names)


def test_backup_keeps_files_added_or_removed_around_the_database_copy(
    populated_db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy may hold a row for either file, so both must be in the backup."""
    uploads = tmp_path / "uploads"
    (uploads / "blog" / "aa").mkdir(parents=True)
    old, new = uploads / "blog" / "aa" / "old", uploads / "blog" / "bb" / "new"
    old.write_text("old")

    def change() -> None:
        old.unlink()
        new.parent.mkdir()
        new.write_text("new")

    names = _backup_while(change, populated_db, tmp_path, monkeypatch)

    assert {"attachments/blog/aa/old", "attachments/blog/bb/new"} <= names


def test_a_failed_backup_leaves_no_archive_that_looks_complete(
    populated_db: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "uploads").mkdir()
    output = tmp_path / "out.tar.gz"
    output.write_bytes(b"an earlier backup")

    def fail() -> None:
        raise OSError("disk full")

    with pytest.raises(AssertionError, match="disk full"):
        _backup_while(fail, populated_db, tmp_path, monkeypatch)

    assert output.read_bytes() == b"an earlier backup"


def _at_first_entry(monkeypatch: pytest.MonkeyPatch, change: Callable[[], object]) -> None:
    """Run `change` when the copying starts, so after the files were listed."""
    real = tarfile.TarFile.gettarinfo
    calls = []

    def hook(self: tarfile.TarFile, *args: Any, **kw: Any) -> tarfile.TarInfo:
        if not calls:
            calls.append(1)
            change()
        return real(self, *args, **kw)

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", hook)


@pytest.fixture
def uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "uploads"
    root.mkdir()
    monkeypatch.setattr("bragi.settings.settings.attachments_root", str(root))
    return root


def test_backup_continues_when_a_file_is_deleted_while_copying(
    populated_db: Session, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("a", "b", "c"):
        (uploads / name).write_text(name)
    _at_first_entry(monkeypatch, (uploads / "b").unlink)

    names = _backup_while(lambda: None, populated_db, tmp_path, monkeypatch)

    assert names == {"bragi.db", "attachments", "attachments/a", "attachments/c"}


def test_backup_has_a_file_deleted_before_its_copy_and_uploaded_again(
    populated_db: Session, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = uploads / "photo"
    photo.write_text("same")
    _at_first_entry(monkeypatch, photo.unlink)

    names = _backup_while(lambda: photo.write_text("same"), populated_db, tmp_path, monkeypatch)

    assert "attachments/photo" in names


def test_backup_of_an_old_file_uploaded_again_can_be_restored(
    populated_db: Session, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The new upload is a folder with the name of the old file."""
    data = b"same bytes"
    key = hashlib.sha256(data).hexdigest()
    flat = storage.storage_path_for("blog", key)
    flat.parent.mkdir(parents=True)
    flat.write_bytes(data)

    def upload_again() -> None:
        storage.remove("blog", key)
        storage.store_original("blog", content_type="image/png", data=data)
        assert flat.is_dir()

    _backup_while(upload_again, populated_db, tmp_path, monkeypatch)

    with tarfile.open(tmp_path / "out.tar.gz") as tar:
        tar.extractall(tmp_path / "restored", filter="data")
    restored = tmp_path / "restored" / "attachments"
    monkeypatch.setattr("bragi.settings.settings.attachments_root", str(restored))
    assert storage.read_bytes("blog", key) == data


@pytest.mark.parametrize("new", [b"short", b"longer" * 9])
def test_backup_copies_a_whole_file_when_it_is_replaced_meanwhile(
    populated_db: Session,
    uploads: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new: bytes,
) -> None:
    old = b"0123456789"
    (uploads / "photo").write_bytes(old)
    real = tarfile.TarFile.gettarinfo

    def replace_after(self: tarfile.TarFile, *args: Any, **kw: Any) -> tarfile.TarInfo:
        info = real(self, *args, **kw)
        if info.name.endswith("photo"):
            storage.write_atomic(uploads / "photo", new)
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", replace_after)
    _backup_while(lambda: None, populated_db, tmp_path, monkeypatch)

    with tarfile.open(tmp_path / "out.tar.gz") as tar:
        assert tar.extractfile("attachments/photo").read() in (old, new)  # type: ignore[union-attr]


def test_backup_stops_at_a_folder_it_cannot_read(
    populated_db: Session, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (uploads / "blog").mkdir(mode=0)
    try:
        with pytest.raises(AssertionError, match="PermissionError"):
            _backup_while(lambda: None, populated_db, tmp_path, monkeypatch)
    finally:
        (uploads / "blog").chmod(0o755)
    assert not (tmp_path / "out.tar.gz").exists()


def test_backup_of_a_linked_uploads_folder_can_be_restored(
    populated_db: Session, uploads: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    disk = uploads.rename(tmp_path / "disk")
    (disk / "a").write_text("a")
    uploads.symlink_to(disk)

    _backup_while(lambda: None, populated_db, tmp_path, monkeypatch)

    with tarfile.open(tmp_path / "out.tar.gz") as tar:
        tar.extractall(tmp_path / "restored", filter="data")
    assert (tmp_path / "restored" / "attachments" / "a").read_text() == "a"


def test_backup_written_into_the_uploads_folder_leaves_itself_out(
    populated_db: Session, uploads: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (uploads / "a").write_text("a")
    names = _backup_while(lambda: None, populated_db, uploads, monkeypatch, root=uploads)
    assert names == {"bragi.db", "attachments", "attachments/a"}
