"""A photo's location never reaches the public site.

`tests/unit/test_image_metadata.py` covers the formats; this covers the
ways an image gets in, and the clean-up of images already stored.
"""

from __future__ import annotations

import hashlib
import io
import stat
from pathlib import Path

import pytest
from click.testing import Result
from flask import Flask
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.contrib.attachments import cli as attachments_cli
from bragi.contrib.attachments.cli import media_group
from bragi.contrib.attachments.service import create_attachment_from_bytes
from bragi.contrib.datasets.engine import local_path_for
from bragi.contrib.import_ghost import importer as ghost_importer
from bragi.core import storage
from bragi.core.image_metadata import strip_metadata
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.models.site import Site
from bragi.core.storage_refs import lock_site_files, remove_unused_files
from tests.conftest import make_test_site

SECRET = b"secret-place"
HOST = "http://blog.test"


def _photo(fmt: str = "JPEG", colour: str = "red") -> bytes:
    exif = Image.Exif()
    exif[0x0112] = 6
    exif[0x010F] = SECRET.decode()
    exif.get_ifd(0x8825)[1] = "N"
    out = io.BytesIO()
    Image.new("RGB", (60, 40), colour).save(out, fmt, exif=exif.tobytes())
    assert SECRET in out.getvalue()
    return out.getvalue()


@pytest.fixture
def uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("bragi.settings.settings.attachments_root", str(tmp_path))
    return tmp_path


@pytest.fixture
def site(db_session: Session, patched_session_locals: sessionmaker[Session], uploads: Path) -> Site:
    site = make_test_site(db_session, slug="blog", hostname="blog.test", title="Blog")
    db_session.commit()
    return site


def test_a_new_image_is_served_without_its_location(db_session: Session, site: Site) -> None:
    app = create_delivery_app()
    with app.app_context():
        row = create_attachment_from_bytes(
            db_session,
            site_id=site.id,
            site_theme_slug=None,
            filename="photo.jpg",
            content_type="image/jpeg",
            data=_photo(),
        ).attachment
        db_session.commit()

    served = app.test_client().get(f"/attachments/{row.storage_key}", base_url=HOST)

    assert served.status_code == 200
    assert SECRET not in served.data
    with Image.open(io.BytesIO(served.data)) as img:
        assert dict(img.getexif()) == {0x0112: 6}
    # The recovery guide relies on this: these exact bytes give this address.
    assert hashlib.sha256(served.data).hexdigest() == row.storage_key
    assert row.size_bytes == len(served.data)


def test_ghost_import_warns_about_an_image_it_cannot_clean(
    db_session: Session, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Response:
        content = b"\xff\xd8\xff\xe1 broken"
        headers = {"Content-Type": "image/jpeg"}

        def raise_for_status(self) -> None: ...

    monkeypatch.setattr(ghost_importer, "safe_get", lambda *a, **k: Response())
    attachment, warning = ghost_importer._resolve_feature_image(
        db_session, site=site, url="https://ghost.test/a.jpg", alt_text=None
    )
    assert attachment is None
    assert warning is not None and "can't be read" in warning
    assert db_session.scalar(select(Attachment)) is None


# ---------------------- bragi media strip-metadata ----------------------


def _run(*args: str) -> Result:
    app = Flask(__name__)
    app.cli.add_command(media_group)
    return app.test_cli_runner().invoke(args=["media", "strip-metadata", *args])


def _store(uploads: Path, slug: str, relative: str, data: bytes) -> Path:
    path = uploads / slug / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _add(db: Session, site: Site, key: str, size: int) -> Attachment:
    row = Attachment(
        site_id=site.id,
        filename="p.jpg",
        content_type="image/jpeg",
        size_bytes=size,
        storage_key=key,
    )
    db.add(row)
    db.flush()
    return row


def test_stored_images_are_cleaned_in_place(db_session: Session, site: Site, uploads: Path) -> None:
    photo = _photo()
    new, old = "ab" + "1" * 62, "cd" + "2" * 62
    original = _store(uploads, "blog", f"ab/{new}/original.jpg", photo)
    flat = _store(uploads, "blog", f"cd/{old}", photo)
    small = _store(uploads, "blog", f"ab/{new}/320/avif", _photo("AVIF"))
    orphan = _store(uploads, "blog", f"ef/{'3' * 64}", photo)
    dataset = _store(uploads, "blog", f"aa/{'4' * 64}", b"PAR1" + SECRET)
    rows = [_add(db_session, site, key, len(photo)) for key in (new, old)]
    rendition = AttachmentRendition(
        attachment_id=rows[0].id,
        size_label="320w",
        format="avif",
        storage_key=f"{new}/320/avif",
        content_type="image/avif",
        status="done",
        bytes_size=1,
    )
    db_session.add(rendition)
    db_session.commit()

    dry = _run("--dry-run")
    assert dry.exit_code == 0, dry.output
    assert "4 file(s) to clean; 0 unreadable." in dry.output.splitlines()
    assert original.read_bytes() == photo
    assert "purge" not in dry.output

    result = _run()
    assert result.exit_code == 0, result.output
    assert "4 file(s) cleaned; 0 unreadable." in result.output.splitlines()
    # Only addresses that a visitor could have loaded need purging.
    urls = [
        line.rsplit(" ", 1)[1]
        for line in result.output.splitlines()
        if line.startswith("  purge from your CDN: ")
    ]
    assert sorted(urls) == sorted(
        f"{site.base_url}/attachments/{key}" for key in (new, f"{new}/320/avif", old)
    )
    for path in (original, flat, small, orphan):
        assert SECRET not in path.read_bytes()
        with Image.open(path) as img:
            img.load()
    assert dataset.read_bytes() == b"PAR1" + SECRET
    assert not list(uploads.rglob("*.tmp"))

    db_session.expire_all()
    assert [row.size_bytes for row in rows] == [original.stat().st_size, flat.stat().st_size]
    assert rendition.bytes_size == small.stat().st_size
    served = create_delivery_app().test_client().get(f"/attachments/{new}", base_url=HOST)
    assert served.data == original.read_bytes()

    again = _run()
    assert "0 file(s) cleaned; 0 unreadable." in again.output.splitlines()


def test_one_unreadable_image_does_not_stop_the_rest(
    db_session: Session, site: Site, uploads: Path
) -> None:
    _store(uploads, "blog", f"aa/{'1' * 64}", b"\xff\xd8\xff\xe1 broken")
    good = _store(uploads, "blog", f"bb/{'2' * 64}", _photo())
    result = _run()
    assert result.exit_code == 1
    assert "1 file(s) cleaned; 1 unreadable." in result.output.splitlines()
    assert SECRET not in good.read_bytes()


def test_a_file_deleted_meanwhile_does_not_stop_the_rest(
    db_session: Session, site: Site, uploads: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(uploads, "blog", f"aa/{'1' * 64}", _photo())
    gone = _store(uploads, "blog", f"bb/{'2' * 64}", _photo())
    last = _store(uploads, "blog", f"cc/{'3' * 64}", _photo())
    real = attachments_cli.write_atomic

    def write_and_delete(path: Path, data: bytes) -> None:
        real(path, data)
        gone.unlink(missing_ok=True)

    monkeypatch.setattr(attachments_cli, "write_atomic", write_and_delete)
    result = _run()
    assert result.exit_code == 0, result.output
    assert "2 file(s) cleaned; 0 unreadable." in result.output.splitlines()
    assert SECRET not in last.read_bytes()


def test_cleaning_keeps_the_file_permissions(
    db_session: Session, site: Site, uploads: Path
) -> None:
    path = _store(uploads, "blog", f"aa/{'1' * 64}", _photo())
    path.chmod(0o640)
    assert _run().exit_code == 0
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_site_option_leaves_other_sites_alone(
    db_session: Session, site: Site, uploads: Path
) -> None:
    make_test_site(db_session, slug="other", hostname="other.test", title="Other")
    db_session.commit()
    mine = _store(uploads, "blog", f"aa/{'1' * 64}", _photo())
    theirs = _store(uploads, "other", f"aa/{'1' * 64}", _photo())
    assert _run("--site", "blog").exit_code == 0
    assert SECRET not in mine.read_bytes()
    assert SECRET in theirs.read_bytes()
    assert _run("--site", "nope").exit_code == 1


def test_rerun_after_an_interruption_records_the_size(
    db_session: Session, site: Site, uploads: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "ab" + "1" * 62
    photo = _photo()
    path = _store(uploads, "blog", f"ab/{key}/original.jpg", photo)
    small = _store(uploads, "blog", f"ab/{key}/20/webp", _photo("WEBP"))
    row = _add(db_session, site, key, len(photo))
    db_session.flush()
    rendition = AttachmentRendition(
        attachment_id=row.id,
        size_label="20w",
        format="webp",
        content_type="image/webp",
        status="done",
        storage_key=f"{key}/20/webp",
        bytes_size=small.stat().st_size,
    )
    db_session.add(rendition)
    db_session.commit()
    write = attachments_cli.write_atomic

    def interrupted(target: Path, data: bytes) -> None:
        write(target, data)
        raise OSError("killed")

    monkeypatch.setattr(attachments_cli, "write_atomic", interrupted)
    _run()
    _run()
    monkeypatch.setattr(attachments_cli, "write_atomic", write)
    db_session.expire_all()
    assert row.size_bytes != path.stat().st_size

    assert _run("--dry-run").exit_code == 0
    db_session.expire_all()
    assert row.size_bytes != path.stat().st_size

    assert _run().exit_code == 0
    db_session.expire_all()
    assert row.size_bytes == path.stat().st_size
    assert rendition.bytes_size == small.stat().st_size


# ---------------------- originals in the old flat layout ----------------------


def test_uploading_the_same_photo_again_reuses_a_flat_original(
    db_session: Session, site: Site, uploads: Path
) -> None:
    data = strip_metadata(_photo())
    key = hashlib.sha256(data).hexdigest()
    path = _store(uploads, "blog", f"{key[:2]}/{key}", data)
    _add(db_session, site, key, len(data))
    db_session.commit()
    with create_delivery_app().app_context():
        result = create_attachment_from_bytes(
            db_session,
            site_id=site.id,
            site_theme_slug=None,
            filename="again.jpg",
            content_type="image/jpeg",
            data=data,
        )
    assert result.deduped
    assert path.read_bytes() == data


def test_a_flat_original_gets_renditions(uploads: Path) -> None:
    key = "ab" + "2" * 62
    original = _store(uploads, "blog", f"ab/{key}", b"photo")
    storage.remove("blog", f"{key}/20/webp")
    for width in (20, 40):
        storage.store_rendition("blog", key, width=width, format_slug="webp", data=b"small")
        assert storage.read_bytes("blog", f"{key}/{width}/webp") == b"small"
    assert original.read_bytes() == b"photo"
    keys = {key, f"{key}/20/webp", f"{key}/40/webp"}
    assert {k for k, _ in storage.site_files("blog")} == keys
    for k in sorted(keys):  # The original first: its renditions must still be found.
        storage.remove("blog", k)
    assert storage.site_files("blog") == []


def test_a_dataset_opens_when_a_media_file_has_the_same_bytes(uploads: Path) -> None:
    """Media are stored in a folder per file, datasets as a flat file."""
    key, _ = storage.store_original("blog", content_type="text/csv", data=b"a,b\n1,2\n")
    assert storage.store_bytes("blog", b"a,b\n1,2\n")[0] == key
    assert local_path_for("blog", key).read_bytes() == b"a,b\n1,2\n"


def test_a_dataset_can_be_stored_after_the_same_media_file_was_deleted(uploads: Path) -> None:
    key, _ = storage.store_original("blog", content_type="text/plain", data=b"a,b\n1,2\n")
    storage.remove("blog", key)
    storage.store_bytes("blog", b"a,b\n1,2\n")
    assert local_path_for("blog", key).read_bytes() == b"a,b\n1,2\n"


def test_strip_metadata_does_not_bring_back_a_deleted_image(
    db_session: Session,
    patched_session_locals: sessionmaker[Session],
    site: Site,
    uploads: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "ab" + "1" * 62
    path = _store(uploads, "blog", f"ab/{key}/original.jpg", _photo())
    row = _add(db_session, site, key, 1)
    db_session.commit()
    site_id = site.id

    def deleted_just_before(db: Session, locked_id: int) -> None:
        db_session.delete(row)
        db_session.commit()
        remove_unused_files(db_session, site_id, "blog", [key])
        assert not path.exists()
        lock_site_files(db, locked_id)

    monkeypatch.setattr(attachments_cli, "lock_site_files", deleted_just_before)
    result = _run()

    assert result.exit_code == 0, result.output
    assert "0 file(s) cleaned" in result.output
    assert not path.exists()
