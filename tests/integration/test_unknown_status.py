"""The editors refuse a status that does not exist."""

from __future__ import annotations

import pytest
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.core.models.page import Page
from bragi.core.models.post import Post
from tests.integration import test_restore_promote_guards as guards

admin_app = guards.admin_app
client = guards.client


@pytest.mark.parametrize("action", ["new", "edit"])
@pytest.mark.parametrize("model", [Post, Page])
def test_an_unknown_status_is_not_saved(
    client: FlaskClient,
    db_session_factory: sessionmaker[Session],
    model: type[Post] | type[Page],
    action: str,
) -> None:
    def stored() -> list[tuple[str, str]]:
        with db_session_factory() as db:
            return [(i.slug, i.status) for i in db.scalars(select(model).order_by(model.id))]

    with db_session_factory() as db:
        item_id = db.scalars(select(model.id)).first()
    before = stored()
    path = f"/admin/sites/blog/{model.__tablename__}/" + (
        "new" if action == "new" else f"{item_id}/edit"
    )
    tokens = guards._tokens(client, f"/admin/sites/blog/{model.__tablename__}/{item_id}/edit")
    form = {
        **tokens,
        "title": "Kept title",
        "slug": "kept-slug",
        "body_markdown": "",
        "kind": "static",
        "menu_order": "0",
    }
    refused = client.post(path, data={**form, "status": "bogus"})
    assert refused.status_code == 200
    assert "Unknown status" in refused.text
    assert "Kept title" in refused.text
    assert stored() == before
    # The same form with a real status goes through.
    assert client.post(path, data={**form, "status": "archived"}).status_code == 302
    assert ("kept-slug", "archived") in stored()
