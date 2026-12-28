"""Files live in a folder named after the site's slug, so they move with it."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from flask.testing import FlaskClient
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from werkzeug.test import TestResponse

from bragi.api import StorageBackendSpec
from bragi.apps.admin import create_admin_app
from bragi.apps.delivery import create_delivery_app
from bragi.contrib.attachments.service import create_attachment_from_bytes
from bragi.contrib.auth_local.passwords import hash_password
from bragi.contrib.sites import admin as sites_admin
from bragi.core import storage
from bragi.core.models.local_credential import LocalCredential
from bragi.core.models.site import Site
from bragi.core.models.user import User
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
    Image.new("RGB", (60, 40), "red").save(out, "JPEG")
    with create_delivery_app().app_context():
        row = create_attachment_from_bytes(
            db_session,
            site_id=site_id,
            site_slug="new",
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


def test_photos_stay_online(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path
) -> None:
    assert _served(photo) == 200
    assert _save(admin, site_id, "eelco").status_code == 302
    assert _slug(db_session, site_id) == "eelco"
    assert _served(photo) == 200
    assert not (uploads / "new").exists()


def test_a_folder_with_other_files_is_left_alone(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path
) -> None:
    (uploads / "roms").mkdir()
    (uploads / "roms" / "game").write_bytes(b"x")
    page = _save(admin, site_id, "roms")
    assert page.status_code == 200
    assert "could not be moved" in page.get_data(as_text=True)
    assert _slug(db_session, site_id) == "new"
    assert _served(photo) == 200
    assert [p.name for p in (uploads / "roms").iterdir()] == ["game"]


@pytest.mark.parametrize("slug", ["../outside", "roms/deeper"])
def test_a_slug_can_not_point_to_another_folder(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path, slug: str
) -> None:
    (uploads / "roms").mkdir()
    assert _save(admin, site_id, slug).status_code == 200
    assert _slug(db_session, site_id) == "new"
    assert _served(photo) == 200


def test_files_from_before_the_fix_come_back_with_the_old_slug(
    admin: FlaskClient, db_session: Session, site_id: int, photo: str, uploads: Path
) -> None:
    """The slug changed earlier without its folder: changing it back repairs that."""
    db_session.get_one(Site, site_id).slug = "eelco"
    db_session.commit()
    assert _served(photo) == 404
    assert _save(admin, site_id, "new").status_code == 302
    assert _served(photo) == 200


def test_a_failed_save_moves_the_folder_back(
    admin: FlaskClient,
    db_session: Session,
    site_id: int,
    photo: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object) -> None:
        raise RuntimeError("save failed")

    monkeypatch.setattr(sites_admin, "_sync_home_page_redirect", fail)
    admin.application.config["PROPAGATE_EXCEPTIONS"] = False
    assert _save(admin, site_id, "eelco").status_code == 500
    assert _slug(db_session, site_id) == "new"
    assert _served(photo) == 200


def test_another_storage_backend_keeps_the_slug(
    admin: FlaskClient, db_session: Session, site_id: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Backends have no way to move files, so the change would lose them."""
    remote = StorageBackendSpec(
        name="remote", store=storage.store_bytes, read=storage.read_bytes, remove=storage.remove
    )
    monkeypatch.setattr(sites_admin, "resolve_storage", lambda app: remote, raising=False)
    assert _save(admin, site_id, "eelco").status_code == 200
    assert _slug(db_session, site_id) == "new"
    assert _save(admin, site_id, "new").status_code == 302


def test_a_site_without_files_can_change_its_slug(
    admin: FlaskClient, db_session: Session, site_id: int
) -> None:
    assert _save(admin, site_id, "eelco").status_code == 302
    assert _slug(db_session, site_id) == "eelco"
