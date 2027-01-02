"""A site's ActivityPub key is made on the first visit to `/actor`."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from time import monotonic

import pytest
from flask.testing import FlaskClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.contrib.activitypub import keys
from bragi.contrib.activitypub.keys import GeneratedKeypair, get_or_create_keypair
from bragi.core.models.activitypub import SiteKeypair
from bragi.core.models.site import Site
from tests.integration.test_redirect_hits import (  # noqa: F401
    HOST,
    client,
    db_file,
    factory,
)


def test_first_visit_while_the_database_is_locked(
    client: FlaskClient,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    db_file: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Making a real key takes a varying time, which is not the wait measured here.
    monkeypatch.setattr(keys, "generate_keypair", lambda: GeneratedKeypair("private", "public"))
    with closing(sqlite3.connect(db_file, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        start = monotonic()
        response = client.get("/actor", base_url=HOST)
        assert (response.status_code, response.headers.get("Retry-After")) == (503, "5")
        assert monotonic() - start < 1.5
    assert client.get("/actor", base_url=HOST).status_code == 200
    with closing(sqlite3.connect(db_file, isolation_level=None)) as other:
        other.execute("BEGIN IMMEDIATE")
        assert client.get("/actor", base_url=HOST).status_code == 200


def test_two_first_visits_at_once_use_one_key(
    client: FlaskClient,  # noqa: F811
    factory: sessionmaker[Session],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def other_visit_first() -> GeneratedKeypair:
        monkeypatch.setattr(keys, "generate_keypair", lambda: GeneratedKeypair("p1", "first"))
        with factory() as db:
            get_or_create_keypair(db, db.scalars(select(Site)).one())
            db.commit()
        return GeneratedKeypair("p2", "second")

    monkeypatch.setattr(keys, "generate_keypair", other_visit_first)
    resp = client.get("/actor", base_url=HOST)
    assert resp.status_code == 200
    assert resp.get_json()["publicKey"]["publicKeyPem"] == "first"
    with factory() as db:
        assert db.scalars(select(SiteKeypair.public_key_pem)).all() == ["first"]
