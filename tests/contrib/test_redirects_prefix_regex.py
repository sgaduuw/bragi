"""Tests for prefix and regex match types in resolve_redirect (#13).

Covers:
- Resolution priority: exact beats prefix beats regex.
- Longest-prefix tie-breaker.
- Regex capture-group substitution into target.
- Bad regex patterns are logged + skipped, not 500.
- hit_count still bumps on the matched row, regardless of match type.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from flask import Flask
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.models.redirect import MatchType, Redirect, RedirectSource
from bragi.core.models.site import Site
from tests.conftest import make_test_user


@pytest.fixture
def delivery_app(
    db_session: Session,
    db_session_factory: sessionmaker[Session],
    patched_session_locals: sessionmaker[Session],
) -> Iterator[Flask]:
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

    yield create_delivery_app()


def _site_id(db_session_factory: sessionmaker[Session]) -> int:
    with db_session_factory() as db:
        return db.execute(select(Site).where(Site.slug == "blog")).scalar_one().id


def _add(
    db_session_factory: sessionmaker[Session],
    site_id: int,
    *,
    source_path: str,
    target: str,
    match_type: str,
    status_code: int = 301,
) -> int:
    with db_session_factory() as db:
        row = Redirect(
            site_id=site_id,
            source_path=source_path,
            target=target,
            match_type=match_type,
            status_code=status_code,
            source=RedirectSource.MANUAL,
            active=True,
        )
        db.add(row)
        db.commit()
        return row.id


# --------------------------- prefix ---------------------------


def test_prefix_appends_unmatched_tail(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path="/old/",
        target="/new/",
        match_type=MatchType.PREFIX,
    )

    resp = delivery_app.test_client().get("/old/foo/bar", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/new/foo/bar")


def test_prefix_longest_wins(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """Two PREFIX rules cover the same path; the longer source_path wins."""
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path="/old/",
        target="/A/",
        match_type=MatchType.PREFIX,
    )
    _add(
        db_session_factory,
        site_id,
        source_path="/old/sub/",
        target="/B/",
        match_type=MatchType.PREFIX,
    )

    resp = delivery_app.test_client().get("/old/sub/x", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/B/x")


# --------------------------- regex ---------------------------


def test_regex_capture_groups_expand_into_target(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path=r"^/blog/(\d+)/$",
        target=r"/posts/\1/",
        match_type=MatchType.REGEX,
    )

    resp = delivery_app.test_client().get("/blog/42/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/posts/42/")


def test_regex_requires_full_match(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """Regex uses fullmatch; partial matches don't fire."""
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path=r"^/blog/\d+$",
        target=r"/wrong/",
        match_type=MatchType.REGEX,
    )
    # Partial: trailing slash means the pattern doesn't fullmatch.
    resp = delivery_app.test_client().get("/blog/42/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 404


def test_bad_regex_is_skipped_not_500(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """A malformed pattern logs + skips; a good rule still fires."""
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path=r"(unbalanced",  # bad
        target=r"/never/",
        match_type=MatchType.REGEX,
    )
    _add(
        db_session_factory,
        site_id,
        source_path=r"^/legacy/(\w+)$",
        target=r"/new/\1",
        match_type=MatchType.REGEX,
    )

    resp = delivery_app.test_client().get("/legacy/article", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/new/article")


# --------------------------- priority ---------------------------


def test_exact_beats_prefix_and_regex(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path="/foo/",
        target="/exact-target/",
        match_type=MatchType.EXACT,
    )
    _add(
        db_session_factory,
        site_id,
        source_path="/foo/",
        target="/prefix-target/",
        match_type=MatchType.PREFIX,
    )
    _add(
        db_session_factory,
        site_id,
        source_path=r"^/foo/$",
        target="/regex-target/",
        match_type=MatchType.REGEX,
    )

    resp = delivery_app.test_client().get("/foo/", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/exact-target/")


def test_prefix_beats_regex(delivery_app: Flask, db_session_factory: sessionmaker[Session]) -> None:
    site_id = _site_id(db_session_factory)
    _add(
        db_session_factory,
        site_id,
        source_path="/section/",
        target="/prefix/",
        match_type=MatchType.PREFIX,
    )
    _add(
        db_session_factory,
        site_id,
        source_path=r"^/section/.*$",
        target="/regex/",
        match_type=MatchType.REGEX,
    )

    resp = delivery_app.test_client().get("/section/page", headers={"Host": "blog.example.com"})
    assert resp.status_code == 301
    assert resp.headers["Location"].endswith("/prefix/page")


# --------------------------- hit count ---------------------------


def test_prefix_match_bumps_hit_count(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _site_id(db_session_factory)
    rid = _add(
        db_session_factory,
        site_id,
        source_path="/legacy/",
        target="/new/",
        match_type=MatchType.PREFIX,
    )
    delivery_app.test_client().get("/legacy/article", headers={"Host": "blog.example.com"})
    with db_session_factory() as db:
        row = db.get(Redirect, rid)
    assert row is not None
    assert row.hit_count == 1
    assert row.last_hit_at is not None


def test_regex_match_bumps_hit_count(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _site_id(db_session_factory)
    rid = _add(
        db_session_factory,
        site_id,
        source_path=r"^/old/(\w+)$",
        target=r"/new/\1",
        match_type=MatchType.REGEX,
    )
    delivery_app.test_client().get("/old/x", headers={"Host": "blog.example.com"})
    with db_session_factory() as db:
        row = db.get(Redirect, rid)
    assert row is not None
    assert row.hit_count == 1


# --------------------------- inactive ---------------------------


def test_inactive_prefix_rule_ignored(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    site_id = _site_id(db_session_factory)
    with db_session_factory() as db:
        db.add(
            Redirect(
                site_id=site_id,
                source_path="/dead/",
                target="/elsewhere/",
                match_type=MatchType.PREFIX,
                status_code=301,
                source=RedirectSource.MANUAL,
                active=False,
            )
        )
        db.commit()
    resp = delivery_app.test_client().get("/dead/page", headers={"Host": "blog.example.com"})
    assert resp.status_code == 404


@pytest.mark.parametrize(
    ("source_path", "target", "match_type"),
    [
        # What making the post index the home page writes.
        ("/blog/", "/", MatchType.PREFIX),
        (r"/blog/(.*)", r"/\1", MatchType.REGEX),
        (r"/blog(.*)", r"\1", MatchType.REGEX),
        (r"/blog/(.*)", r"/\1?from=https://old.example/", MatchType.REGEX),
    ],
)
@pytest.mark.parametrize(
    "tail",
    [
        "/evil.example/",
        "%2Fevil.example/",
        "%5Cevil.example/",
        "%09/evil.example/",
        "%2F[x",
        "a%0d%0aSet-Cookie:x",
    ],
)
def test_visitor_cannot_steer_a_redirect_off_site(
    delivery_app: Flask,
    db_session_factory: sessionmaker[Session],
    source_path: str,
    target: str,
    match_type: str,
    tail: str,
) -> None:
    row_id = _add(
        db_session_factory,
        _site_id(db_session_factory),
        source_path=source_path,
        target=target,
        match_type=match_type,
    )
    client = delivery_app.test_client()
    host = {"Host": "blog.example.com"}
    resp = client.get(f"/blog/{tail}", headers=host)
    assert (resp.status_code, resp.location) == (404, None)
    with db_session_factory() as db:
        row = db.get(Redirect, row_id)
        assert row is not None and row.hit_count == 0
    assert client.get("/blog/hello/", headers=host).location.startswith("/hello/")


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("match_type", [MatchType.PREFIX, MatchType.REGEX])
def test_rule_to_another_host_keeps_working(
    delivery_app: Flask,
    db_session_factory: sessionmaker[Session],
    scheme: str,
    match_type: str,
) -> None:
    regex = match_type == MatchType.REGEX
    _add(
        db_session_factory,
        _site_id(db_session_factory),
        source_path="/old/(.*)" if regex else "/old/",
        target=f"{scheme}://new.example/" + (r"\1" if regex else ""),
        match_type=match_type,
    )
    resp = delivery_app.test_client().get("/old/x/", headers={"Host": "blog.example.com"})
    assert resp.location == f"{scheme}://new.example/x/"


@pytest.mark.parametrize("tail", [".evil.example/", "@evil.example/", ":99/", "[x", "/a%0ab"])
def test_visitor_cannot_change_the_host_of_a_rule(
    delivery_app: Flask, db_session_factory: sessionmaker[Session], tail: str
) -> None:
    _add(
        db_session_factory,
        _site_id(db_session_factory),
        source_path="/old",
        target="https://new.example",
        match_type=MatchType.PREFIX,
    )
    client = delivery_app.test_client()
    host = {"Host": "blog.example.com"}
    resp = client.get(f"/old{tail}", headers=host)
    assert (resp.status_code, resp.location) == (404, None)
    assert client.get("/old/x/", headers=host).location == "https://new.example/x/"


def test_visitor_cannot_supply_the_whole_target(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    _add(
        db_session_factory,
        _site_id(db_session_factory),
        source_path="/blog/(.*)",
        target=r"\1",
        match_type=MatchType.REGEX,
    )
    resp = delivery_app.test_client().get(
        "/blog/https://evil.example/", headers={"Host": "blog.example.com"}
    )
    assert (resp.status_code, resp.location) == (404, None)


def test_exact_rule_with_an_off_site_path_is_ignored(
    delivery_app: Flask, db_session_factory: sessionmaker[Session]
) -> None:
    """A slug of `/evil.example` under a post index at `/` builds this target."""
    _add(
        db_session_factory,
        _site_id(db_session_factory),
        source_path="/old/",
        target="//evil.example/",
        match_type=MatchType.EXACT,
    )
    resp = delivery_app.test_client().get("/old/", headers={"Host": "blog.example.com"})
    assert (resp.status_code, resp.location) == (404, None)


@pytest.mark.parametrize("target", ["", "/"])
def test_gone_rule_does_not_need_a_usable_target(
    delivery_app: Flask, db_session_factory: sessionmaker[Session], target: str
) -> None:
    _add(
        db_session_factory,
        _site_id(db_session_factory),
        source_path="/old/",
        target=target,
        match_type=MatchType.PREFIX,
        status_code=410,
    )
    client = delivery_app.test_client()
    for path in ("/old/post/", "/old//x/"):
        assert client.get(path, headers={"Host": "blog.example.com"}).status_code == 410
