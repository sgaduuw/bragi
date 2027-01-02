"""The site icon, at the addresses browsers ask for by themselves.

That makes it work in every theme, also one without the `<link>` tags of
`delivery/_site_icon.html`.
"""

from __future__ import annotations

from functools import lru_cache

from flask import Blueprint, Response, abort, current_app, g
from flask.typing import ResponseReturnValue

from bragi.core.cache import apply_cache_policy
from bragi.core.db import SessionLocal
from bragi.core.image_processor import square_png
from bragi.core.models.attachment import Attachment
from bragi.core.storage import resolve as resolve_storage

ICON_SIZE = 180  # What iOS wants; browsers scale it down for a tab.

bp = Blueprint("site_icon", __name__, template_folder="templates")


@lru_cache(maxsize=32)
def _icon(folder: str, storage_key: str) -> bytes:
    """The icon's bytes, kept because a storage key's content never changes.

    Failures raise, so they are not kept: some pass.
    """
    icon = square_png(resolve_storage(current_app).read(folder, storage_key), ICON_SIZE)
    if icon is None:
        raise FileNotFoundError(storage_key)
    return icon


@bp.route("/favicon.ico", methods=["GET"])
@bp.route("/apple-touch-icon.png", methods=["GET"])
@bp.route("/apple-touch-icon-precomposed.png", methods=["GET"])
def site_icon() -> ResponseReturnValue:
    site = g.get("site")
    if site is None or site.icon_image_id is None:
        abort(404)  # A redirect for this address still gets its turn.
    with SessionLocal() as db:
        image = db.get(Attachment, site.icon_image_id)
    if image is None:
        abort(404)
    try:
        data = _icon(site.upload_folder, image.storage_key)
    except FileNotFoundError:
        abort(404)
    return apply_cache_policy(Response(data, mimetype="image/png"), "site-icon")
