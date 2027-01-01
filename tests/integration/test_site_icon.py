"""The site icon: chosen under Site settings, served at the addresses browsers ask for."""

from __future__ import annotations

import io
import re
from datetime import datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from flask import Flask
from PIL import Image
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.models.attachment import Attachment
from bragi.core.models.redirect import Redirect
from bragi.core.models.site import Site
from bragi.core.storage import resolve as resolve_storage
from bragi.settings import settings
from tests.conftest import make_test_site

ADDRESSES = ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png")
RED = (255, 0, 0, 255)


@pytest.fixture
def app(
    patched_session_locals: sessionmaker[Session], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Flask:
    monkeypatch.setattr(settings, "attachments_root", str(tmp_path / "uploads"))
    return create_delivery_app()


@pytest.fixture
def site(db_session: Session) -> Site:
    return make_test_site(db_session, slug="blog", hostname="blog.test", title="Blog")


def _choose(app: Flask, db: Session, site: Site, image: Image.Image | bytes, fmt: str) -> None:
    if isinstance(image, Image.Image):
        out = io.BytesIO()
        image.save(out, format=fmt)
        image = out.getvalue()
    with app.app_context():
        key, _ = resolve_storage(app).store(site.upload_folder, image)
    row = Attachment(
        site_id=site.id,
        filename=f"icon.{fmt.lower()}",
        content_type=f"image/{fmt.lower()}",
        size_bytes=len(image),
        storage_key=key,
    )
    db.add(row)
    db.flush()
    site.icon_image_id = row.id
    db.commit()


def _get(app: Flask, path: str, host: str = "blog.test"):  # type: ignore[no-untyped-def]
    return app.test_client().get(path, headers={"Host": host})


@pytest.mark.parametrize("path", ADDRESSES)
def test_a_large_image_is_served_small_and_square(
    app: Flask, db_session: Session, site: Site, path: str
) -> None:
    _choose(app, db_session, site, Image.new("RGB", (800, 400), "red"), "JPEG")
    resp = _get(app, path)
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    assert resp.headers["Cache-Control"] == "public, max-age=86400"
    icon = Image.open(io.BytesIO(resp.data))
    assert (icon.format, icon.size) == ("PNG", (180, 180))
    assert icon.getpixel((90, 10))[3] == 0  # transparent above the wide image
    assert icon.getpixel((90, 90))[3] == 255


def test_small_pixel_art_keeps_its_size_and_transparency(
    app: Flask, db_session: Session, site: Site
) -> None:
    sprite = Image.new("RGBA", (8, 16), RED)
    sprite.putpixel((0, 0), (0, 0, 0, 0))
    _choose(app, db_session, site, sprite, "PNG")
    icon = Image.open(io.BytesIO(_get(app, "/favicon.ico").data))
    assert icon.size == (16, 16)
    assert icon.getpixel((4, 0))[3] == 0
    assert icon.getpixel((5, 0)) == RED


@pytest.mark.parametrize("mode", ["P", "L", "LA", "CMYK", "1", "RGB"])
def test_thin_lines_survive_in_every_colour_mode(
    app: Flask, db_session: Session, site: Site, mode: str
) -> None:
    drawing = Image.new("L", (900, 900), 255)
    for x in range(2, 900, 10):  # Without smoothing, scaling drops these or keeps them black.
        drawing.paste(0, (x, 0, x + 1, 900))
    _choose(app, db_session, site, drawing.convert(mode), "TIFF")
    icon = Image.open(io.BytesIO(_get(app, "/favicon.ico").data)).convert("L")
    low, high = icon.getextrema()
    assert low > 150 and high > 200


def test_a_photo_is_turned_upright(app: Flask, db_session: Session, site: Site) -> None:
    photo = Image.new("RGB", (400, 200), "red")
    photo.paste("blue", (0, 0, 200, 200))
    exif = Image.Exif()
    exif[0x0112] = 6  # Turn clockwise to show it.
    out = io.BytesIO()
    photo.save(out, format="JPEG", exif=exif)
    _choose(app, db_session, site, out.getvalue(), "JPEG")
    icon = Image.open(io.BytesIO(_get(app, "/favicon.ico").data))
    assert icon.getpixel((90, 40))[2] > 200  # blue on top
    assert icon.getpixel((90, 140))[0] > 200
    assert icon.getpixel((10, 90))[3] == 0


def test_a_passing_failure_is_not_remembered(
    app: Flask, db_session: Session, site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    _choose(app, db_session, site, Image.new("RGB", (21, 21), "red"), "PNG")
    with monkeypatch.context() as m:
        m.setattr("bragi.contrib.attachments.site_icon.square_png", lambda *_: None)
        assert _get(app, "/favicon.ico").status_code == 404
    assert _get(app, "/favicon.ico").status_code == 200


def test_another_choice_is_served_right_away(app: Flask, db_session: Session, site: Site) -> None:
    for colour in ("red", "blue"):
        _choose(app, db_session, site, Image.new("RGB", (20, 20), colour), "PNG")
        icon = Image.open(io.BytesIO(_get(app, "/favicon.ico").data)).convert("RGB")
        assert icon.getpixel((1, 1)) == Image.new("RGB", (1, 1), colour).getpixel((0, 0))


def test_each_site_has_its_own_icon(app: Flask, db_session: Session, site: Site) -> None:
    make_test_site(db_session, slug="other", hostname="other.test", title="Other")
    _choose(app, db_session, site, Image.new("RGB", (20, 20), "red"), "PNG")
    assert _get(app, "/favicon.ico", "other.test").status_code == 404
    assert _get(app, "/favicon.ico", "nobody.test").status_code == 404


def test_without_an_icon_a_redirect_for_the_address_still_works(
    app: Flask, db_session: Session, site: Site
) -> None:
    assert _get(app, "/favicon.ico").status_code == 404
    db_session.add(Redirect(site_id=site.id, source_path="/favicon.ico", target="/x.png"))
    db_session.commit()
    resp = _get(app, "/favicon.ico")
    assert (resp.status_code, resp.location) == (301, "/x.png")


def test_a_file_that_is_no_image_or_is_gone_gives_404(
    app: Flask, db_session: Session, site: Site
) -> None:
    _choose(app, db_session, site, b"%PDF-1.4", "PDF")
    assert _get(app, "/favicon.ico").status_code == 404
    _choose(app, db_session, site, Image.new("RGB", (20, 20)), "PNG")
    row = db_session.get_one(Attachment, site.icon_image_id)
    row.storage_key = "f" * 64
    db_session.commit()
    assert _get(app, "/favicon.ico").status_code == 404


@pytest.mark.parametrize("theme", [None, "minimal", "serif", "terminal"])
def test_pages_name_the_icon(
    app: Flask, db_session: Session, site: Site, theme: str | None
) -> None:
    site.theme = theme
    db_session.commit()
    for path in ("/", "/nothing-here/"):
        assert 'rel="icon"' not in _get(app, path).text
    _choose(app, db_session, site, Image.new("RGB", (20, 20)), "PNG")
    version = int(site.updated_at.timestamp())
    for path in ("/", "/nothing-here/"):
        html = _get(app, path).text
        assert f'<link rel="icon" href="/favicon.ico?v={version}">' in html
        assert f'<link rel="apple-touch-icon" href="/apple-touch-icon.png?v={version}">' in html


def test_an_icon_that_gets_the_id_of_a_deleted_one_has_another_address(
    app: Flask, db_session: Session, site: Site
) -> None:
    ids, pages = [], []
    for moment in (datetime(2027, 1, 1), datetime(2027, 1, 2)):
        if site.icon_image_id:
            db_session.delete(db_session.get_one(Attachment, site.icon_image_id))
            db_session.commit()
        _choose(app, db_session, site, Image.new("RGB", (20, moment.day)), "PNG")
        site.updated_at = moment
        db_session.commit()
        ids.append(site.icon_image_id)
        pages.append(re.findall(r"favicon\.ico\S*", _get(app, "/").text))
    assert ids[0] == ids[1]
    assert pages[0] != pages[1]


def test_migration_keeps_rows_and_goes_down_and_up(migrated_db_url: str) -> None:
    config = Config()  # alembic.ini would switch off logging for later tests
    config.set_main_option("script_location", "bragi:alembic")
    config.set_main_option("sqlalchemy.url", migrated_db_url)
    engine = create_engine(migrated_db_url)
    with engine.begin() as db:
        db.execute(
            text(
                "INSERT INTO users (id, email, display_name, is_active, is_superuser,"
                " created_at, updated_at)"
                " VALUES (1, 'a@b.c', 'A', 1, 0, '2027-01-01', '2027-01-01')"
            )
        )
        db.execute(
            text(
                "INSERT INTO sites (id, slug, hostname, title, locale, timezone, canonical_url,"
                " active, extra_settings, owner_user_id, upload_folder, created_at, updated_at)"
                " VALUES (1, 's', 's.test', 'S', 'en', 'UTC', '', 1, '{}', 1, 's',"
                " '2027-01-01', '2027-01-01')"
            )
        )
        db.execute(
            text(
                "INSERT INTO attachments (id, site_id, filename, content_type, size_bytes,"
                " storage_key, created_at, updated_at)"
                " VALUES (7, 1, 'a', 'image/png', 1, 'k', '2027-01-01', '2027-01-01')"
            )
        )
        db.execute(text("UPDATE sites SET icon_image_id = 7"))
    command.downgrade(config, "5b2e8c14d7a9")
    engine.dispose()  # An open connection remembers the old columns.
    with engine.begin() as db:  # An earlier attempt was interrupted after this step.
        db.execute(
            text(
                "ALTER TABLE sites ADD COLUMN icon_image_id INTEGER"
                " REFERENCES attachments (id) ON DELETE SET NULL"
            )
        )
    command.upgrade(config, "head")
    with engine.begin() as db:
        assert db.scalar(text("SELECT count(*) FROM attachments")) == 1
        db.execute(text("UPDATE sites SET icon_image_id = 7"))
        db.execute(text("DELETE FROM attachments"))
        assert db.execute(text("SELECT icon_image_id FROM sites")).one() == (None,)
    engine.dispose()
