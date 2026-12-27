"""Cached listings must refresh when a post leaves them."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from bragi.core.models.page import Page
from bragi.core.models.post import Post
from bragi.core.models.site import Site
from bragi.core.models.user import User
from tests.conftest import seed_blog_index

HOST = {"Host": "blog.example.com"}
T0 = datetime(2026, 1, 1)


@pytest.fixture
def delivery(patched_file_session_locals):
    from bragi.apps.delivery import create_delivery_app

    with patched_file_session_locals() as db:
        owner = User(email="o@example.com", display_name="Owner", is_active=True, updated_at=T0)
        db.add(owner)
        db.flush()
        site = Site(
            slug="blog",
            hostname="blog.example.com",
            title="Blog",
            canonical_url="https://blog.example.com",
            owner_user_id=owner.id,
            updated_at=T0,
        )
        db.add(site)
        db.flush()
        seed_blog_index(db, site, commit=False)
        db.flush()
        for page in db.scalars(select(Page)):
            page.updated_at = T0
        for n, slug in enumerate(("older", "newest"), start=1):
            db.add(
                Post(
                    site_id=site.id,
                    slug=slug,
                    title=f"Title-{slug}",
                    body_markdown="b",
                    body_html="<p>b</p>",
                    body_excerpt="b",
                    author_id=owner.id,
                    status="published",
                    published_at=datetime(2026, 5, n),
                    updated_at=T0 + timedelta(days=n),
                )
            )
        db.commit()
        site.updated_at = T0
        db.commit()
    return create_delivery_app()


@pytest.mark.parametrize("how", ["draft", "delete"])
@pytest.mark.parametrize(
    "path", ["/posts/", "/posts/archive/", "/posts/archive/2026/", "/posts/archive/2026/05/"]
)
def test_removed_newest_post_leaves_cached_listing(
    delivery, patched_file_session_locals, path, how
):
    """The owner saved their profile after the last post, then takes that post down."""
    factory = patched_file_session_locals
    with factory() as db:
        db.scalars(select(User)).one().bio = "new bio"
        db.commit()
    with factory() as db:  # precondition: owner row newer than every other input
        owner = db.scalars(select(User)).one()
        rows = [*db.scalars(select(Post)), *db.scalars(select(Page)), *db.scalars(select(Site))]
        assert owner.updated_at > max(r.updated_at for r in rows)
    client = delivery.test_client()
    first = client.get(path, headers=HOST)
    assert first.status_code == 200
    with factory() as db:
        post = db.scalars(select(Post).where(Post.slug == "newest")).one()
        if how == "delete":
            db.delete(post)
        else:
            post.status = "draft"
        db.commit()
    fresh = client.get(path, headers=HOST)
    assert fresh.text != first.text  # precondition: the page really changed
    again = client.get(path, headers={**HOST, "If-None-Match": first.headers["ETag"]})
    assert again.status_code == 200


@pytest.mark.parametrize("how", ["draft", "delete"])
@pytest.mark.parametrize(
    "path", ["/posts/", "/posts/archive/", "/posts/archive/2026/", "/posts/archive/2026/05/"]
)
def test_removed_older_post_leaves_cached_listing(delivery, patched_file_session_locals, path, how):
    factory = patched_file_session_locals
    client = delivery.test_client()
    first = client.get(path, headers=HOST)
    assert first.status_code == 200
    with factory() as db:
        post = db.scalars(select(Post).where(Post.slug == "older")).one()
        if how == "delete":
            db.delete(post)
        else:
            post.status = "draft"
        db.commit()
    fresh = client.get(path, headers=HOST)
    assert fresh.text != first.text  # precondition: the page really changed
    again = client.get(path, headers={**HOST, "If-None-Match": first.headers["ETag"]})
    assert again.status_code == 200
