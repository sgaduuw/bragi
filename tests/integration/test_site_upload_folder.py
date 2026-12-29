"""A site's files stay where they are when its slug changes."""

from __future__ import annotations

import io
import re
import subprocess
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from flask.testing import FlaskClient
from PIL import Image
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.test import TestResponse

from bragi.apps.admin import create_admin_app
from bragi.apps.delivery import create_delivery_app
from bragi.contrib.attachments.admin import _delete_one_attachment
from bragi.contrib.attachments.cli import media_group
from bragi.contrib.attachments.service import create_attachment_from_bytes
from bragi.contrib.auth_local.passwords import hash_password
from bragi.contrib.sites.admin import _sync_renditions_for_theme
from bragi.contrib.sites.cli import site_group
from bragi.core import storage
from bragi.core.bulk_action import Ok
from bragi.core.export import export_site
from bragi.core.models.attachment import Attachment
from bragi.core.models.attachment_rendition import AttachmentRendition
from bragi.core.models.local_credential import LocalCredential
from bragi.core.models.site import Site
from bragi.core.models.user import User
from bragi.core.render.markdown import render_markdown
from bragi.core.storage_refs import remove_unused_files, storage_keys_in_use
from tests.conftest import csrf_token, make_test_site

EMAIL = "ada@example.com"
PASSWORD = "folder-test-password"


@pytest.fixture
def uploads(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr("bragi.settings.settings.attachments_root", str(tmp_path))
    return tmp_path


@pytest.fixture
def site_id(
    db_session: Session, patched_session_locals: sessionmaker[Session], uploads: Path
) -> int:
    user = User(email=EMAIL, display_name="Ada", is_active=True, is_superuser=True)
    db_session.add(user)
    db_session.flush()
    db_session.add(LocalCredential(user_id=user.id, password_hash=hash_password(PASSWORD)))
    site = make_test_site(db_session, slug="new", hostname="blog.test", title="Blog")
    db_session.commit()
    return site.id


@pytest.fixture
def photo(db_session: Session, site_id: int) -> str:
    """The public address of an uploaded photo."""
    out = io.BytesIO()
    Image.new("RGB", (1000, 600), "red").save(out, "JPEG")
    with create_delivery_app().app_context():
        row = create_attachment_from_bytes(
            db_session,
            site_id=site_id,
            site_theme_slug=None,
            filename="photo.jpg",
            content_type="image/jpeg",
            data=out.getvalue(),
        ).attachment
        db_session.commit()
    return f"/attachments/{row.storage_key}"


@pytest.fixture
def admin(site_id: int) -> FlaskClient:
    client = create_admin_app().test_client()
    client.post(
        "/auth/login",
        data={"email": EMAIL, "password": PASSWORD, "_csrf_token": csrf_token(client)},
    )
    return client


def _save(client: FlaskClient, site_id: int, slug: str) -> TestResponse:
    return client.post(
        f"/admin/sites/{site_id}/edit",
        data={
            "_csrf_token": csrf_token(client),
            "slug": slug,
            "hostname": "blog.test",
            "title": "Blog",
            "locale": "en",
            "timezone": "UTC",
        },
    )


def _served(address: str) -> int:
    client = create_delivery_app().test_client()
    return client.get(address, base_url="http://blog.test").status_code


def _slug(db: Session, site_id: int) -> str:
    db.expire_all()
    return db.get_one(Site, site_id).slug


def test_files_stay_online_when_the_slug_changes(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path
) -> None:
    assert _served(photo) == 200
    assert _save(admin, site_id, "eelco").status_code == 302
    assert _slug(db_session, site_id) == "eelco"
    assert _served(photo) == 200

    def upload(kind: str, **data: object) -> TestResponse:
        return admin.post(
            f"/admin/sites/eelco/{kind}/new", data={"_csrf_token": csrf_token(admin), **data}
        )

    csv = b"a,b\n1,2\n"
    assert upload("attachments", file=(io.BytesIO(csv), "a.txt", "text/plain")).status_code == 302
    dataset = {"name": "d", "slug": "d", "source_type": "csv"}
    assert upload("datasets", file=(io.BytesIO(csv), "d.csv"), **dataset).status_code == 302
    page = admin.get("/admin/sites/eelco/datasets/d/explore").get_data(as_text=True)
    assert "BIGINT" in page
    for data in (b"a\nfirst\n", b"a\nsecond\n"):
        newer = {"_csrf_token": csrf_token(admin), "file": (io.BytesIO(data), "d.csv")}
        assert admin.post("/admin/sites/eelco/datasets/d/reupload", data=newer).status_code == 302
    preview = admin.post(
        "/admin/sites/eelco/datasets/d/explore/run",
        data={"_csrf_token": csrf_token(admin), "sql": "SELECT a FROM data"},
        headers={"HX-Request": "true"},
    )
    assert "second" in preview.get_data(as_text=True)
    directive = '::: dataset slug=d sql="SELECT a FROM data" format=table\n:::\n'
    with admin.application.app_context():
        html = render_markdown(directive, {"bragi_site_id": site_id})
    assert "second" in html
    for key in db_session.scalars(select(Attachment.storage_key)):
        assert _served(f"/attachments/{key}") == 200
        assert admin.get(f"/admin/sites/eelco/attachments/file/{key}").status_code == 200
    assert [p.name for p in uploads.iterdir()] == ["new"]

    # Deleting everything, in either order, leaves no files behind.
    assert (
        admin.post("/admin/sites/eelco/datasets/d/delete", data={"_csrf_token": csrf_token(admin)})
    ).status_code == 302
    for row in db_session.scalars(select(Attachment)).all():
        url = f"/admin/sites/eelco/attachments/{row.id}/delete"
        page = admin.post(url, data={"_csrf_token": csrf_token(admin)}).get_data(as_text=True)
        fields = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page))
        assert admin.post(url, data=fields).status_code == 302
    assert not [p for p in uploads.rglob("*") if p.is_file()]


def test_the_commands_work_on_a_renamed_site(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path, tmp_path: Path
) -> None:
    row = db_session.scalars(select(Attachment)).one()
    original = uploads / "new" / row.storage_key[:2] / row.storage_key / "original.jpg"
    size = row.size_bytes
    row.size_bytes = 1
    rendition = AttachmentRendition(
        attachment_id=row.id,
        size_label="20w",
        format="webp",
        content_type="image/webp",
        status="pending",
    )
    db_session.add(rendition)
    db_session.get_one(Site, site_id).slug = "eelco"
    db_session.commit()

    runner = admin.application.test_cli_runner()
    assert runner.invoke(media_group, ["process-renditions"]).exit_code == 0
    assert runner.invoke(media_group, ["strip-metadata", "--site", "eelco"]).exit_code == 0
    db_session.expire_all()
    assert _served(f"/attachments/{rendition.storage_key}") == 200
    assert row.size_bytes == size
    db_session.get_one(Site, site_id).default_featured_image_id = row.id
    db_session.commit()
    check = runner.invoke(media_group, ["check", "--site", "eelco"])
    assert check.exit_code == 0, check.output
    assert "Checked 0" not in check.output
    row.width, row.height = 1000, 600
    db_session.delete(rendition)
    db_session.commit()
    assert runner.invoke(media_group, ["reindex", "--site", "eelco"]).exit_code == 0
    resized = db_session.scalars(select(AttachmentRendition)).all()
    assert resized
    assert {_served(f"/attachments/{r.storage_key}") for r in resized} == {200}
    listing = runner.invoke(site_group, ["list"]).output
    assert re.search(r"eelco .*uploads: new$", listing, re.MULTILINE)

    out = tmp_path / "export"
    export_site(db_session, db_session.get_one(Site, site_id), out)
    exported = out / "eelco" / "static" / "attachments" / row.storage_key
    assert exported.read_bytes() == original.read_bytes()


def test_a_new_site_with_a_slug_used_before_gets_its_own_folder(
    admin: FlaskClient, db_session: Session, site_id: int
) -> None:
    assert _save(admin, site_id, "eelco").status_code == 302
    second = make_test_site(db_session, slug="new", hostname="two.test", title="Two")
    assert second.upload_folder.startswith("new-")
    assert make_test_site(db_session, slug="x", hostname="x.test", title="X").upload_folder == "x"


@pytest.mark.parametrize("queued", [False, True], ids=["done", "queued"])
@pytest.mark.parametrize("how", ["theme switch", "delete"])
def test_renditions_of_a_renamed_site_are_removed(
    admin: FlaskClient,
    db_session: Session,
    site_id: int,
    photo: str,
    uploads: Path,
    how: str,
    queued: bool,
) -> None:
    """`queued`: being made again, while the old file is still there."""
    key = photo.rsplit("/", 1)[1]
    row = db_session.scalars(select(Attachment)).one()
    row.width, row.height = 1000, 600
    storage.store_rendition("new", key, width=21, format_slug="webp", data=b"small")
    db_session.add(
        AttachmentRendition(
            attachment_id=row.id,
            size_label="21w",
            format="webp",
            content_type="image/webp",
            status="pending" if queued else "done",
            storage_key=None if queued else f"{key}/21/webp",
        )
    )
    site = db_session.get_one(Site, site_id)
    site.slug = "eelco"
    db_session.commit()
    if how == "delete":
        outcome = _delete_one_attachment(db_session, site, row)
        assert isinstance(outcome, Ok)
        dropped = outcome.item.extras["files"]
    else:
        dropped = _sync_renditions_for_theme(
            db_session, site_id=site_id, new_theme_slug=None, app=admin.application
        )
    db_session.commit()
    remove_unused_files(db_session, site_id, "new", dropped)
    assert not list(uploads.rglob("21/webp"))


def test_the_documented_repair_brings_files_back(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path
) -> None:
    """docs/recovery.md: the slug changed in an earlier version, then a new upload."""
    row = db_session.scalars(select(Attachment)).one()
    row.width, row.height = 1000, 600
    site = db_session.get_one(Site, site_id)
    site.slug = site.upload_folder = "eelco"
    db_session.add(
        AttachmentRendition(
            attachment_id=row.id,
            size_label="20w",
            format="webp",
            content_type="image/webp",
            status="pending",
        )
    )
    db_session.commit()
    storage.store_bytes("eelco", b"uploaded later")
    media = admin.application.test_cli_runner()

    def run(*args: str) -> str:
        return media.invoke(media_group, list(args)).output

    for _ in range(3):
        run("process-renditions")
    db_session.expire_all()
    assert {r.status for r in db_session.scalars(select(AttachmentRendition))} == {"failed"}
    assert _served(photo) == 404

    # `cp -n` may report files it skipped as a failure.
    subprocess.run(["cp", "-Rn", f"{uploads}/new/.", f"{uploads}/eelco/"], check=False)
    run("regenerate-all", "--site", "eelco", "--yes")
    run("process-renditions")

    assert _served(photo) == 200
    db_session.expire_all()
    rows = db_session.scalars(select(AttachmentRendition)).all()
    assert rows and {r.status for r in rows} == {"done"}
    assert {_served(f"/attachments/{r.storage_key}") for r in rows} == {200}


def test_migration_keeps_the_folder_in_use(migrated_db_url: str) -> None:
    config = Config()  # alembic.ini would switch off logging for later tests
    config.set_main_option("script_location", "bragi:alembic")
    config.set_main_option("sqlalchemy.url", migrated_db_url)
    engine = create_engine(migrated_db_url)
    command.downgrade(config, "8d1f0b6c5e27")
    with Session(engine) as db:
        db.add(User(email=EMAIL, display_name="Ada", is_active=True))
        db.commit()
    with engine.begin() as db:
        for slug in ("one", "two"):
            db.execute(
                text(
                    "INSERT INTO sites (slug, hostname, title, locale, timezone, canonical_url,"
                    " active, owner_user_id, extra_settings, created_at, updated_at)"
                    " VALUES (:slug, :slug, 'T', 'en', 'UTC', '', 1, 1, '{}',"
                    " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
                ),
                {"slug": slug},
            )
        # An earlier attempt was interrupted after this step.
        db.execute(text("ALTER TABLE sites ADD upload_folder VARCHAR(80) DEFAULT '' NOT NULL"))
    command.upgrade(config, "head")
    with engine.begin() as db:  # The previous version doesn't know the column.
        db.execute(
            text(
                "INSERT INTO sites (slug, hostname, title, locale, timezone, canonical_url,"
                " active, owner_user_id, extra_settings, created_at, updated_at)"
                " VALUES ('three', 'three', 'T', 'en', 'UTC', '', 1, 1, '{}',"
                " '2026-01-01 00:00:00', '2026-01-01 00:00:00')"
            )
        )
    with engine.connect() as db:
        folders = db.execute(text("SELECT slug, upload_folder FROM sites ORDER BY slug")).all()
    engine.dispose()
    assert [tuple(row) for row in folders] == [
        ("one", "one"),
        ("three", "three"),
        ("two", "two"),
    ]


def test_deleting_a_file_that_another_site_also_has(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path
) -> None:
    make_test_site(db_session, slug="other", hostname="other.test", title="Other")
    csv = b"a,b\n1,2\n"

    def files(folder: str) -> int:
        return len([p for p in (uploads / folder).rglob("*") if p.is_file()])

    def post(path: str, **data: object) -> str:
        data = {"_csrf_token": csrf_token(admin), **data}
        return admin.post(f"/admin/sites/{path}", data=data).get_data(as_text=True)

    def delete_media(slug: str, name: str) -> None:
        rows = select(Attachment.id).join(Site, Site.id == Attachment.site_id)
        id_ = db_session.scalars(rows.where(Site.slug == slug, Attachment.filename == name)).one()
        path = f"{slug}/attachments/{id_}/delete"
        preview = post(path)
        post(path, **dict(re.findall(r'type="hidden" name="([^"]+)" value="([^"]*)"', preview)))
        db_session.expire_all()
        assert db_session.get(Attachment, id_) is None

    for slug in ("new", "other"):
        for name in ("one", "two"):
            file = (io.BytesIO(csv), f"{name}.csv")
            fields = {"name": name, "slug": name, "source_type": "csv"}
            post(f"{slug}/datasets/new", file=file, **fields)
        post(f"{slug}/attachments/new", file=(io.BytesIO(csv), "a.txt", "text/plain"))
    assert (files("new"), files("other")) == (2, 1)  # "new" also has the photo

    # A site keeps its copy as long as something on that site uses it.
    post("new/datasets/one/delete")
    delete_media("new", "a.txt")
    assert (files("new"), files("other")) == (2, 1)
    post("new/datasets/two/reupload", file=(io.BytesIO(b"a\n3\n"), "two.csv"))
    assert (files("new"), files("other")) == (2, 1)
    post("new/datasets/two/delete")
    delete_media("new", "photo.jpg")
    assert (files("new"), files("other")) == (0, 1)

    delete_media("other", "a.txt")
    post("other/datasets/one/delete")
    assert files("other") == 1
    post("other/datasets/two/delete")
    assert files("other") == 0


def test_smaller_versions_count_as_use_only_on_their_own_site(
    db_session: Session, site_id: int
) -> None:
    other = make_test_site(db_session, slug="other", hostname="other.test", title="Other")
    renditions = {}
    for id_ in (site_id, other.id):
        row = Attachment(
            site_id=id_, filename="a", content_type="image/png", size_bytes=1, storage_key="b" * 64
        )
        db_session.add(row)
        db_session.flush()
        renditions[id_] = AttachmentRendition(
            attachment_id=row.id,
            size_label="320w",
            format="original",
            content_type="image/png",
            storage_key="c" * 64,
        )
        db_session.add(renditions[id_])
    db_session.flush()
    assert "c" * 64 in storage_keys_in_use(db_session, site_id)
    db_session.delete(renditions[site_id])
    db_session.flush()
    assert "c" * 64 not in storage_keys_in_use(db_session, site_id)
    assert "c" * 64 in storage_keys_in_use(db_session, other.id)
