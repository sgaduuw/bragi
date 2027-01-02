"""Every address content once had leads to where it lives now.

Each edit leaves its own redirect, so changing something back leaves rules in
both directions. The resolver has to stop at the address that serves content.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import patch
from urllib.parse import unquote

import pytest
from flask.testing import FlaskClient
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.contrib.redirects import plugin as redirects
from bragi.contrib.sites.admin import _sync_home_page_redirect
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.page_revision import PageRevision
from bragi.core.models.post import Post
from bragi.core.models.redirect import Redirect
from bragi.core.models.site import Site
from bragi.core.models.tag import Tag
from tests.conftest import csrf_token, form_values, save_page
from tests.integration import test_restore_promote_guards as guards
from tests.integration.test_slug_clashes import _page

admin_app = guards.admin_app
client = guards.client
HOST = "https://blog.example.com"


class Blog:
    """A site with the pages /about/child/, /docs/, /x/ and the post /blog/hello/."""

    def __init__(self, client: FlaskClient, factory: sessionmaker[Session]) -> None:
        self.client = client
        self.delivery = create_delivery_app().test_client()
        with factory() as db:
            about = db.scalars(select(Page.id)).one()
            self.ids = {
                "post": db.scalars(select(Post.id)).one(),
                "about": about,
                "blog": _page(db, "blog"),
                "docs": _page(db, "docs"),
                "x": _page(db, "x"),
                "child": _page(db, "child", about),
            }
            index = db.get(Page, self.ids["blog"])
            assert index is not None
            index.kind = PageKind.POST_INDEX
            db.commit()

    def slug(self, name: str, slug: str) -> None:
        if name != "post":
            self._save(name, slug=slug)
            return
        path = f"/admin/sites/blog/posts/{self.ids[name]}/edit"
        data = {"title": "Post", "slug": slug, "body_markdown": "", "status": "published"}
        resp = self.client.post(path, data={**guards._tokens(self.client, path), **data})
        assert resp.status_code == 302

    def move(self, name: str, parent: str | None) -> None:
        parent_id = str(self.ids[parent]) if parent else ""
        self._save(name, parent_id=parent_id)

    def _save(self, name: str, **data: str) -> None:
        assert save_page(self.client, self.ids[name], **data).status_code == 302

    def make_index(self, name: str) -> None:
        path = f"/admin/sites/blog/pages/{self.ids[name]}/edit"
        resp = self.client.post(
            path,
            data={
                **guards._tokens(self.client, path),
                "title": name,
                "slug": name,
                "kind": "post_index",
                "status": "published",
                "body_markdown": "",
                "parent_id": "",
                "menu_order": "0",
                "acknowledge_swap": "1",
            },
        )
        assert resp.status_code == 302

    def lands_on(self, path: str) -> str:
        """The address one redirect leads to, which must serve content."""
        first = self.delivery.get(path, base_url=HOST)
        assert first.status_code == 301, (path, first.status_code)
        target = first.location.removeprefix(HOST)
        assert self.delivery.get(target, base_url=HOST).status_code == 200, (path, target)
        return target


@pytest.fixture
def blog(client: FlaskClient, db_session_factory: sessionmaker[Session]) -> Blog:
    return Blog(client, db_session_factory)


@pytest.mark.parametrize(
    ("name", "slugs", "left", "live"),
    [
        ("post", ["new", "hello"], ["/blog/new/"], "/blog/hello/"),
        ("docs", ["new", "docs"], ["/new/"], "/docs/"),
        ("docs", ["b", "c", "docs"], ["/b/", "/c/"], "/docs/"),
        ("docs", ["caf\u00e9", "docs"], ["/caf%C3%A9/"], "/docs/"),
        ("docs", ["caf\u00e9", "new", "caf\u00e9"], ["/new/"], "/caf%C3%A9/"),
    ],
)
def test_slug_changed_and_changed_back(
    blog: Blog, name: str, slugs: list[str], left: list[str], live: str
) -> None:
    for slug in slugs:
        blog.slug(name, slug)
    assert [blog.lands_on(path) for path in left] == [live] * len(left)


def test_index_renamed_and_back_around_a_post_rename(blog: Blog) -> None:
    blog.slug("blog", "journal")
    blog.slug("post", "new")
    blog.slug("blog", "blog")
    for path in ("/blog/hello/", "/journal/hello/", "/journal/new/"):
        assert blog.lands_on(path) == "/blog/new/"


def test_post_and_index_renamed_and_back_interleaved(blog: Blog) -> None:
    blog.slug("post", "new")
    blog.slug("blog", "journal")
    blog.slug("post", "hello")
    blog.slug("blog", "blog")
    for path in ("/blog/new/", "/journal/new/", "/journal/hello/"):
        assert blog.lands_on(path) == "/blog/hello/"


def test_page_moved_and_back_around_its_child_moving_out(blog: Blog) -> None:
    blog.move("about", "docs")
    blog.move("child", None)
    blog.move("about", None)
    assert blog.lands_on("/about/child/") == "/child/"
    assert blog.lands_on("/docs/about/") == "/about/"


def test_page_moved_back_after_its_parent_moved(blog: Blog) -> None:
    blog.move("about", "docs")
    blog.move("docs", "x")
    blog.move("about", None)
    assert blog.lands_on("/x/docs/about/") == "/about/"


def test_page_moved_back_after_its_parent_was_renamed(blog: Blog) -> None:
    blog.move("about", "docs")
    blog.slug("docs", "d")
    blog.move("about", None)
    assert blog.lands_on("/d/about/") == "/about/"


def test_pages_below_a_renamed_page_keep_their_old_address(blog: Blog) -> None:
    blog.slug("about", "new")
    assert blog.lands_on("/about/") == "/new/"
    assert blog.lands_on("/about/child/") == "/new/child/"
    blog.slug("child", "kid")
    assert blog.lands_on("/about/child/") == "/new/kid/"
    blog.slug("about", "about")
    assert blog.lands_on("/new/kid/") == "/about/kid/"
    assert blog.lands_on("/new/child/") == "/about/kid/"


@pytest.mark.parametrize("change", ["rename", "move"])
def test_a_rule_from_before_the_pages_below_were_covered(
    blog: Blog, db_session_factory: sessionmaker[Session], change: str
) -> None:
    """Renaming used to leave a rule for the page alone, which wins from newer ones."""
    blog.slug("about", "new")
    blog.slug("about", "about")
    with db_session_factory() as db:
        db.execute(delete(Redirect).where(Redirect.source_path.like("%/child/")))
        db.commit()
    if change == "rename":
        blog.slug("about", "other")
        now = "/other/"
    else:
        blog.move("about", "docs")
        now = "/docs/about/"
    assert blog.lands_on("/about/") == now
    assert blog.lands_on("/new/") == now
    assert blog.lands_on("/about/child/") == f"{now}child/"


@pytest.mark.parametrize("path", ["/about/gone/", "/docs/about/gone/", "/blog/gone/", "/new/gone/"])
def test_nothing_below_an_address_that_was_changed_back(blog: Blog, path: str) -> None:
    """The rules lead in a circle there, which is no reason for a 500."""
    blog.move("about", "docs")
    blog.move("about", None)
    blog.slug("blog", "new")
    blog.slug("blog", "blog")
    assert blog.delivery.get(path, base_url=HOST).status_code == 404


def test_revalidating_a_cached_page_still_finds_the_live_address(blog: Blog) -> None:
    blog.slug("docs", "new")
    blog.slug("docs", "docs")
    validators = {
        "If-None-Match": "*",
        "If-Modified-Since": "Fri, 01 Jan 2100 00:00:00 GMT",
    }
    assert blog.delivery.get("/docs/", base_url=HOST, headers=validators).status_code == 304
    resp = blog.delivery.get("/new/", base_url=HOST, headers=validators)
    assert (resp.status_code, resp.location) == (301, "/docs/")


def _make_home(factory: sessionmaker[Session], page_id: int | None) -> None:
    with factory() as db:
        site = db.scalars(select(Site)).one()
        before, site.home_page_id = site.home_page_id, page_id
        _sync_home_page_redirect(db, site.id, before, page_id)
        db.commit()


def _add_rules(factory: sessionmaker[Session], *rules: tuple[str, str, str]) -> None:
    with factory() as db:
        site_id = db.scalars(select(Site.id)).one()
        for source, target, match_type in rules:
            db.add(
                Redirect(site_id=site_id, source_path=source, target=target, match_type=match_type)
            )
        db.commit()


def test_renamed_home_page_takes_one_redirect(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.slug("docs", "new")
    _make_home(db_session_factory, blog.ids["docs"])
    assert blog.lands_on("/docs/") == "/"


@pytest.mark.parametrize("name", ["docs", "blog"])
def test_home_page_renamed_and_back(
    blog: Blog, db_session_factory: sessionmaker[Session], name: str
) -> None:
    """The home page's own address answers with a redirect to /."""
    _make_home(db_session_factory, blog.ids[name])
    blog.slug(name, "new")
    blog.slug(name, name)
    assert blog.lands_on("/new/") == "/"


def test_old_page_parameter_on_an_index_renamed_and_back(blog: Blog) -> None:
    blog.slug("blog", "journal")
    blog.slug("blog", "blog")
    assert blog.lands_on("/journal/?page=1") == "/blog/"


@pytest.mark.parametrize("target", ["/caf%C3%A9/", "/caf%C3%A9/?q=1"])
def test_target_written_as_a_url_is_recognised_as_live(
    blog: Blog, db_session_factory: sessionmaker[Session], target: str
) -> None:
    blog.slug("docs", "caf\u00e9")
    _add_rules(
        db_session_factory, ("/old/", target, "exact"), ("/caf\u00e9/", "/x/caf\u00e9/", "prefix")
    )
    assert blog.lands_on("/old/") == target


@pytest.mark.parametrize("stale_rule", [False, True])
def test_target_that_fails_to_render_still_gets_its_redirect(
    blog: Blog,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    stale_rule: bool,
) -> None:
    """A target is rendered only when another rule applies to it, and a
    failing one is reported at its own address."""
    rendered = []

    def fail(page: Page) -> None:
        rendered.append(page.slug)
        raise RuntimeError("render failed")

    monkeypatch.setattr("bragi.contrib.page.delivery._render_page", fail)
    _add_rules(
        db_session_factory,
        ("/old/", "/docs/", "exact"),
        *([("/docs/", "/x/", "exact")] if stale_rule else []),
    )
    resp = blog.delivery.get("/old/", base_url=HOST)
    assert (resp.status_code, resp.location) == (301, "/docs/")
    assert rendered == (["docs"] if stale_rule else [])


def test_another_page_reuses_an_address(blog: Blog) -> None:
    blog.slug("about", "team")
    blog.slug("docs", "about")
    assert blog.lands_on("/docs/") == "/about/"


def test_former_index_renamed_and_back(blog: Blog) -> None:
    blog.make_index("docs")
    blog.slug("blog", "old")
    blog.slug("blog", "blog")
    assert blog.lands_on("/old/") == "/blog/"
    assert blog.lands_on("/blog/hello/") == "/docs/hello/"
    blog.move("child", "blog")
    blog.slug("blog", "older")
    assert blog.lands_on("/blog/child/") == "/older/child/"
    assert blog.lands_on("/blog/hello/") == "/docs/hello/"


def test_index_moves_to_an_older_page(blog: Blog) -> None:
    """Rows update in id order, so the old index has to be demoted first."""
    assert blog.ids["about"] < blog.ids["blog"]
    blog.make_index("about")
    assert blog.lands_on("/blog/hello/") == "/about/hello/"


@pytest.mark.parametrize("slug", ["deep", "caf\u00e9"])
def test_page_two_levels_below_a_renamed_page(
    blog: Blog, db_session_factory: sessionmaker[Session], slug: str
) -> None:
    with db_session_factory() as db:
        _page(db, slug, blog.ids["child"])
        db.commit()
    blog.slug("about", "new")
    assert unquote(blog.lands_on(f"/about/child/{slug}/")) == f"/new/child/{slug}/"


def test_renamed_and_back_then_moved_keeps_the_pages_below(blog: Blog) -> None:
    blog.slug("about", "new")
    blog.slug("about", "about")
    blog.move("about", "docs")
    assert blog.lands_on("/about/child/") == "/docs/about/child/"


def test_child_that_is_a_former_index_keeps_its_old_posts(blog: Blog) -> None:
    blog.move("blog", "about")
    blog.make_index("docs")
    assert blog.lands_on("/about/blog/hello/") == "/docs/hello/"
    blog.slug("about", "new")
    assert blog.lands_on("/about/blog/hello/") == "/docs/hello/"


@pytest.mark.parametrize("match_type", ["exact", "prefix"])
def test_rule_by_hand_for_a_draft_child_survives(
    blog: Blog, db_session_factory: sessionmaker[Session], match_type: str
) -> None:
    blog._save("child", status="draft")
    _add_rules(db_session_factory, ("/about/child/", "/x/", match_type))
    assert blog.lands_on("/about/child/") == "/x/"
    blog.slug("about", "new")
    with db_session_factory() as db:
        rule = db.scalars(
            select(Redirect).where(Redirect.source == "manual", Redirect.target == "/x/")
        ).one_or_none()
        assert rule is not None and rule.active
    assert blog.lands_on("/about/child/") == "/x/"


def test_page_that_moved_out_and_a_draft_took_its_place(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.move("child", None)
    with db_session_factory() as db:
        old = db.get(Page, blog.ids["child"])
        assert old is not None
        db.add(
            Page(
                site_id=old.site_id,
                author_id=old.author_id,
                slug="child",
                title="Draft",
                parent_id=blog.ids["about"],
                status="draft",
            )
        )
        db.commit()
    assert blog.lands_on("/about/child/") == "/child/"
    blog.slug("about", "new")
    assert blog.lands_on("/about/child/") == "/child/"


def test_home_page_below_a_draft_keeps_its_redirect(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["child"])
    blog._save("about", status="draft")
    assert blog.lands_on("/about/child/") == "/"
    blog.slug("about", "new")
    assert blog.lands_on("/about/child/") == "/"


def test_missing_page_gets_no_endless_redirects(blog: Blog) -> None:
    """Page moved below another, which then takes the first one's address."""
    blog.move("docs", "about")
    blog.slug("about", "docs")
    path = "/docs/gone/"
    for _ in range(8):
        resp = blog.delivery.get(path, base_url=HOST)
        if resp.status_code != 301:
            break
        path = resp.location.removeprefix(HOST)
    assert resp.status_code == 404, path


def test_rule_by_hand_below_a_draft_further_up_survives(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """/docs/ is a draft, so visitors never saw the pages below it there."""
    blog.move("about", "docs")
    blog._save("docs", status="draft")
    _add_rules(db_session_factory, ("/docs/about/child/", "/x/", "exact"))
    blog.slug("about", "new")
    assert blog.lands_on("/docs/about/child/") == "/x/"


def test_blog_index_below_a_renamed_page_keeps_its_posts(blog: Blog) -> None:
    blog.move("blog", "about")
    blog.slug("about", "new")
    assert blog.lands_on("/about/blog/hello/") == "/new/blog/hello/"


def test_moving_a_page_leaves_a_rule_by_hand_on(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(db_session_factory, ("/about/", "/x/", "exact"))
    blog.move("about", "docs")
    assert blog.lands_on("/about/") == "/x/"


def test_renaming_a_draft_while_publishing_it_leaves_rules_below_alone(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog._save("about", status="draft")
    _add_rules(db_session_factory, ("/about/child/", "/x/", "exact"))
    blog._save("about", slug="new", status="published")
    assert blog.lands_on("/about/child/") == "/x/"


def test_moving_a_page_out_of_a_draft_leaves_rules_below_alone(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.move("about", "docs")
    blog._save("docs", status="draft")
    _add_rules(db_session_factory, ("/docs/about/child/", "/x/", "exact"))
    blog.move("about", None)
    assert blog.lands_on("/docs/about/child/") == "/x/"


@pytest.mark.parametrize("offline", ["docs", "child", "about"])
def test_renamed_and_back_then_moved_while_a_page_is_offline(blog: Blog, offline: str) -> None:
    """The pages below get no rule then, so the older ones may not be in the way."""
    blog.slug("about", "new")
    blog.slug("about", "about")
    if offline == "about":
        blog._save("about", parent_id=str(blog.ids["docs"]), status="draft")
    else:
        blog._save(offline, status="draft")
        blog.move("about", "docs")
    blog._save(offline, status="published")
    assert blog.lands_on("/about/child/") == "/docs/about/child/"


@pytest.mark.parametrize("name", ["docs", "blog"])
def test_home_page_moved_below_a_draft_keeps_its_old_address(
    blog: Blog, db_session_factory: sessionmaker[Session], name: str
) -> None:
    _make_home(db_session_factory, blog.ids[name])
    blog._save("about", status="draft")
    blog.move(name, "about")
    assert blog.lands_on(f"/{name}/") == "/"


def test_home_page_below_a_draft_renamed(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["child"])
    blog._save("about", status="draft")
    blog.slug("child", "new")
    assert blog.lands_on("/about/child/") == "/"


def test_home_page_whose_parent_moved_and_became_a_draft(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["child"])
    blog.move("about", "docs")
    blog._save("docs", status="draft")
    assert blog.lands_on("/about/child/") == "/"


def test_former_home_page_is_found_at_its_old_address(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["docs"])
    blog._save("about", status="draft")
    blog.move("docs", "about")
    _make_home(db_session_factory, blog.ids["blog"])
    blog._save("about", status="published")
    assert blog.lands_on("/docs/") == "/about/docs/"


def test_moving_a_page_from_below_a_home_page_that_is_below_a_draft(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """The home page is online there, but nothing below it."""
    with db_session_factory() as db:
        blog.ids["deep"] = _page(db, "deep", blog.ids["child"])
        _page(db, "leaf", blog.ids["deep"])
        db.commit()
    _make_home(db_session_factory, blog.ids["child"])
    blog._save("about", status="draft")
    _add_rules(db_session_factory, ("/about/child/deep/leaf/", "/x/", "exact"))
    blog.move("deep", None)
    assert blog.lands_on("/about/child/deep/leaf/") == "/x/"


def test_posts_of_a_blog_that_is_the_home_page_and_moves_below_a_draft(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["blog"])
    blog._save("about", status="draft")
    blog.move("blog", "about")
    assert blog.lands_on("/blog/hello/") == "/hello/"


@pytest.mark.parametrize("changed", [{"active": False}, {"target": "/docs/"}])
def test_renaming_another_page_leaves_a_changed_home_page_rule_alone(
    blog: Blog, db_session_factory: sessionmaker[Session], changed: dict[str, object]
) -> None:
    _make_home(db_session_factory, blog.ids["blog"])
    with db_session_factory() as db:
        db.execute(update(Redirect).values(**changed))
        db.commit()
    blog.slug("x", "y")
    with db_session_factory() as db:
        rule = db.scalars(select(Redirect).where(Redirect.source_path == "/blog/")).one()
        assert {name: getattr(rule, name) for name in changed} == changed


def test_former_home_page_that_moved_with_its_parent(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.move("about", "x")
    _make_home(db_session_factory, blog.ids["docs"])
    blog.move("docs", "about")
    blog._save("x", status="draft")
    blog.move("about", None)
    assert blog.lands_on("/x/about/docs/") == "/"
    _make_home(db_session_factory, blog.ids["blog"])
    assert blog.lands_on("/x/about/docs/") == "/about/docs/"


def test_former_home_page_that_moved_with_its_parent_as_a_draft(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["docs"])
    blog.move("docs", "about")
    blog._save("docs", status="draft")
    blog.move("about", "x")
    blog._save("docs", status="published")
    _make_home(db_session_factory, blog.ids["blog"])
    assert blog.lands_on("/about/docs/") == "/x/about/docs/"


def test_moving_a_page_from_below_a_hidden_page_with_the_same_slug(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """The older page has the address, so nobody saw what is below this one."""
    with db_session_factory() as db:
        blog.ids["deep"] = _page(db, "deep", _page(db, "docs"))
        _page(db, "leaf", blog.ids["deep"])
        db.commit()
    _add_rules(db_session_factory, ("/docs/deep/leaf/", "/x/", "exact"))
    blog.move("deep", None)
    assert blog.lands_on("/docs/deep/leaf/") == "/x/"


@pytest.mark.parametrize("path", ["/blog/hello/", "/about/blog/hello/", "/about/new/hello/"])
def test_posts_of_a_home_page_blog_that_moved_and_came_back(
    blog: Blog, db_session_factory: sessionmaker[Session], path: str
) -> None:
    _make_home(db_session_factory, blog.ids["blog"])
    blog.move("blog", "about")
    blog.slug("blog", "new")
    blog.slug("blog", "blog")
    blog.move("blog", None)
    assert blog.lands_on(path) == "/hello/"


def test_changing_the_home_page_leaves_other_rules_alone(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["docs"])
    blog.slug("child", "new")
    _add_rules(db_session_factory, ("/start/", "/", "exact"), ("/old/", "/x/", "exact"))
    with db_session_factory() as db:  # made by the app, then changed by hand
        db.execute(
            update(Redirect).where(Redirect.source_path == "/old/").values(source="home-change")
        )
        db.commit()
    _make_home(db_session_factory, blog.ids["blog"])
    assert blog.lands_on("/start/") == "/"
    assert blog.lands_on("/old/") == "/x/"
    assert blog.lands_on("/about/child/") == "/about/new/"


def test_blog_renamed_three_times_and_back(blog: Blog) -> None:
    for slug in ("b", "c", "d", "e", "blog"):
        blog.slug("blog", slug)
    assert [blog.lands_on(f"/{slug}/hello/") for slug in "bcde"] == ["/blog/hello/"] * 4
    assert blog.delivery.get("/blog/gone/", base_url=HOST).status_code == 404


def test_page_renamed_many_times_takes_one_redirect(blog: Blog) -> None:
    for slug in ("b", "c", "d", "e", "f"):
        blog.slug("docs", slug)
    assert blog.lands_on("/docs/") == "/f/"


def test_blog_below_a_page_with_its_old_slug(blog: Blog) -> None:
    """Its rule leads from /blog/ to /blog/blog/, so it applies again and again."""
    blog.move("blog", "about")
    blog.slug("about", "blog")
    assert blog.lands_on("/blog/hello/") == "/blog/blog/hello/"
    assert blog.delivery.get("/blog/gone/", base_url=HOST).status_code == 404


def test_long_circle_made_by_hand_is_reported(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(
        db_session_factory,
        *((f"/{a}/", f"/{b}/", "exact") for a, b in zip("12345", "23451", strict=True)),
    )
    assert blog.delivery.get("/1/", base_url=HOST).status_code == 500


def test_imported_rule_into_a_circle_left_by_edits(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """Nothing to repair: the import is right, and the post is gone."""
    blog.move("blog", "about")
    blog.slug("about", "blog")
    _add_rules(db_session_factory, ("/2019/gone.html", "/blog/gone/", "exact"))
    assert blog.delivery.get("/2019/gone.html", base_url=HOST).status_code == 404


def test_imported_rule_into_a_short_circle_left_by_edits(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.slug("blog", "new")
    blog.slug("blog", "blog")
    _add_rules(db_session_factory, ("/2019/gone.html", "/blog/gone/", "exact"))
    assert blog.delivery.get("/2019/gone.html", base_url=HOST).status_code == 404


@pytest.mark.parametrize("target", ["/b?x=1", "/b#part"])
def test_circle_through_a_query_or_fragment(
    blog: Blog, db_session_factory: sessionmaker[Session], target: str
) -> None:
    _add_rules(db_session_factory, ("/a", target, "exact"), ("/b", "/a", "exact"))
    assert blog.delivery.get("/a", base_url=HOST).status_code == 500


def test_rule_that_doubles_the_address_stays_small(
    blog: Blog, db_session_factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    _add_rules(db_session_factory, ("/(.*)", r"/\1/\1", "regex"))
    with patch(
        "bragi.contrib.redirects.plugin._resolve_regex", wraps=redirects._resolve_regex
    ) as lookups:
        assert blog.delivery.get("/gone", base_url=HOST).status_code == 500
    (line,) = [r.getMessage() for r in caplog.records if "Redirect loop" in r.getMessage()]
    assert len(line) < 1000
    assert 1 < lookups.call_count < 12  # "/gone" passes the limit after nine times


def test_long_address_below_a_moved_page_is_not_a_circle(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(db_session_factory, ("/old/", "/docs/", "prefix"))
    path = "x" * 4000
    resp = blog.delivery.get(f"/old/{path}", base_url=HOST)
    assert (resp.status_code, resp.location) == (301, f"/docs/{path}")


def test_same_path_on_another_host_is_not_a_circle(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(db_session_factory, ("/a", "https://other.example/a", "exact"))
    assert blog.delivery.get("/a", base_url=HOST).location == "https://other.example/a"


@pytest.mark.parametrize(
    ("target", "match_type", "end"),
    [
        ("/faq/#x", "exact", "/docs/#x"),
        ("/faq/#x", "prefix", "/docs/#x"),
        ("/faq/?x=1#y", "prefix", "/docs/?x=1#y"),
        ("/faq/?q=/a", "exact", "/docs/?q=/a"),
    ],
)
def test_query_and_fragment_survive_a_later_rename(
    blog: Blog, db_session_factory: sessionmaker[Session], target: str, match_type: str, end: str
) -> None:
    _add_rules(db_session_factory, ("/faq-x/", target, "exact"), ("/faq/", "/new/", match_type))
    assert blog.delivery.get("/faq-x/", base_url=HOST).location == end.replace("docs", "new")
    _add_rules(db_session_factory, ("/new/", "/docs/", "exact"), ("/docs/", "/x/", "exact"))
    assert blog.lands_on("/faq-x/") == end


def test_later_target_with_its_own_query_wins(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(db_session_factory, ("/a", "/b?x=1", "exact"), ("/b", "/docs/?y=2", "exact"))
    assert blog.lands_on("/a") == "/docs/?y=2"


@pytest.mark.parametrize("target", ["//other.example/a", "//other.example/b"])
def test_plugin_target_without_a_scheme_leaves_the_site(
    blog: Blog,
    db_session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    _add_rules(db_session_factory, ("/a", "/x1", "exact"), ("/b", "/docs/", "exact"))
    monkeypatch.setattr("bragi.contrib.redirects.plugin._keeps_host", lambda *_: True)
    with db_session_factory() as db:
        db.execute(update(Redirect).where(Redirect.source_path == "/a").values(target=target))
        db.commit()
    assert blog.delivery.get("/a", base_url=HOST).location == target


def _tag(blog: Blog, factory: sessionmaker[Session], *slugs: str) -> None:
    """Add a tag to the post and rename it to each of `slugs`."""
    with factory() as db:
        post = db.get(Post, blog.ids["post"])
        assert post is not None
        tag = Tag(site_id=post.site_id, slug=slugs[0], label=slugs[0])
        post.tags.append(tag)
        db.commit()
        tag_id = tag.id
    for slug in slugs[1:]:
        path = "/admin/sites/blog/tags/"
        token = csrf_token(blog.client, path=path)
        resp = blog.client.post(
            f"{path}{tag_id}/rename", data={"_csrf_token": token, "label": slug, "slug": slug}
        )
        assert resp.status_code == 302


@pytest.mark.parametrize("change", ["rename", "move", "rename parent", "other index", "home"])
def test_blog_changes_after_a_post_and_tag_were_renamed_and_back(
    blog: Blog, db_session_factory: sessionmaker[Session], change: str
) -> None:
    old = "/blog/"
    if change == "rename parent":
        blog.move("blog", "docs")
        old = "/docs/blog/"
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    _tag(blog, db_session_factory, "red", "blue", "red")
    if change == "rename":
        blog.slug("blog", "journal")
        new = "/journal/"
    elif change == "move":
        blog.move("blog", "docs")
        new = "/docs/blog/"
    elif change == "rename parent":
        blog.slug("docs", "manual")
        new = "/manual/blog/"
    elif change == "other index":
        blog.make_index("x")
        new = "/x/"
    else:
        _make_home(db_session_factory, blog.ids["blog"])
        new = "/"
    for path in ("hello/", "new/"):
        assert blog.lands_on(old + path) == f"{new}hello/"
    for path in ("tag/red/", "tag/blue/"):
        assert blog.lands_on(old + path) == f"{new}tag/red/"


def test_blog_renamed_keeps_rules_that_still_matter(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """The post moved on from `hello`, and only a draft has that slug now."""
    blog.slug("post", "new")
    with db_session_factory() as db:
        post = db.get(Post, blog.ids["post"])
        assert post is not None
        db.add(Post(site_id=post.site_id, author_id=post.author_id, title="Draft", slug="hello"))
        db.commit()
    blog.slug("blog", "journal")
    assert blog.lands_on("/blog/hello/") == "/journal/new/"


def test_blog_renamed_keeps_a_rule_made_by_hand(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(db_session_factory, ("/blog/hello/", "/docs/", "exact"))
    blog.slug("blog", "journal")
    assert blog.lands_on("/blog/hello/") == "/docs/"


@pytest.mark.parametrize("change", [{"slug": "journal"}, {"parent_id": "docs"}])
def test_page_becomes_the_blog_and_moves_in_one_save(
    blog: Blog, db_session_factory: sessionmaker[Session], change: dict[str, str]
) -> None:
    """A page below it had the slug of a post, which was never there itself."""
    with db_session_factory() as db:
        blog.ids["below"] = _page(db, "hello", blog.ids["about"])
        db.commit()
    blog.slug("below", "other")
    if "parent_id" in change:
        change = {"parent_id": str(blog.ids["docs"])}
    blog._save("about", kind="post_index", acknowledge_swap="1", **change)
    new = "/journal/" if "slug" in change else "/docs/about/"
    first = blog.delivery.get("/about/hello/", base_url=HOST, follow_redirects=True)
    assert (first.status_code, first.request.path) == (200, f"{new}other/")


def test_blog_with_dated_addresses_renamed(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        index, post = db.get(Page, blog.ids["blog"]), db.get(Post, blog.ids["post"])
        assert index is not None and post is not None
        index.extra_settings = {"permalink_style": "year"}
        post.published_at = datetime(2020, 1, 2, tzinfo=UTC)
        db.commit()
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    blog.slug("blog", "journal")
    assert blog.lands_on("/blog/2020/new/") == "/journal/2020/hello/"


@pytest.mark.parametrize("change", ["other index", "rename and back", "rename parent and back"])
def test_page_below_a_blog_that_is_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session], change: str
) -> None:
    """Its posts live at /, so /blog/hello/ was the page, not the post."""
    base = "/blog/"
    if change == "rename parent and back":
        blog.move("blog", "docs")
        base = "/docs/blog/"
    _make_home(db_session_factory, blog.ids["blog"])
    with db_session_factory() as db:
        blog.ids["below"] = _page(db, "hello", blog.ids["blog"])
        db.commit()
    blog.slug("below", "other")
    if change == "other index":
        blog.make_index("x")
    else:
        name = "blog" if change == "rename and back" else "docs"
        blog.slug(name, "new")
        blog.slug(name, name)
    assert blog.lands_on(f"{base}hello/") == f"{base}other/"


def test_restored_draft_blog_takes_posts_along(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    for slug in ("journal", "blog"):
        blog.slug("blog", slug)
    with db_session_factory() as db:
        index = db.get(Page, blog.ids["blog"])
        assert index is not None
        index.status = PageStatus.DRAFT
        query = select(PageRevision.id).where(PageRevision.slug == "journal")
        revision_id = db.scalars(query).first()
        # As left before 1.58.0: the blog's own renames turn it off now.
        db.execute(update(Redirect).values(active=Redirect.source_path == "/blog/hello/"))
        db.commit()
    path = f"/admin/sites/blog/pages/{blog.ids['blog']}"
    token = csrf_token(blog.client, path=f"{path}/edit")
    resp = blog.client.post(f"{path}/revisions/{revision_id}/restore", data={"_csrf_token": token})
    assert resp.status_code == 302
    assert blog.lands_on("/blog/hello/") == "/journal/hello/"


def _set_post(factory: sessionmaker[Session], post_id: int, **values: object) -> None:
    with factory() as db:
        db.execute(update(Post).where(Post.id == post_id).values(**values))
        db.commit()


@pytest.mark.parametrize("status", ["draft", "scheduled"])
def test_blog_renamed_while_a_post_is_offline(
    blog: Blog, db_session_factory: sessionmaker[Session], status: str
) -> None:
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    _set_post(db_session_factory, blog.ids["post"], status=status)
    blog.slug("blog", "journal")
    _set_post(db_session_factory, blog.ids["post"], status="published")
    for path in ("/blog/hello/", "/blog/new/"):
        assert blog.lands_on(path) == "/journal/hello/"


@pytest.mark.parametrize("change", ["rename", "move", "rename parent", "move parent"])
@pytest.mark.parametrize("same_save", [False, True])
def test_page_that_is_offline_while_its_address_changes(
    blog: Blog, change: str, same_save: bool
) -> None:
    name = "about" if "parent" in change else "child"
    edit = {"slug": "new"} if "rename" in change else {"parent_id": str(blog.ids["docs"])}
    if same_save:
        blog._save(name, status="draft", **edit)
        offline = name
    else:
        blog._save("child", status="draft")
        blog._save(name, **edit)
        offline = "child"
    blog._save(offline, status="published")
    new = {
        "rename": "/about/new/",
        "move": "/docs/child/",
        "rename parent": "/new/child/",
        "move parent": "/docs/about/child/",
    }[change]
    assert blog.lands_on("/about/child/") == new


@pytest.mark.parametrize("edit", [{"slug": "new"}, {"parent_id": "docs"}])
def test_pages_below_a_draft_whose_address_changes(blog: Blog, edit: dict[str, str]) -> None:
    blog._save("about", status="draft")
    if "parent_id" in edit:
        blog.move("about", "docs")
    else:
        blog.slug("about", "new")
    blog._save("about", status="published")
    new = "/new/" if "slug" in edit else "/docs/about/"
    assert blog.lands_on("/about/") == new
    assert blog.lands_on("/about/child/") == f"{new}child/"


def test_page_renamed_and_back_then_moved_along_as_a_draft(blog: Blog) -> None:
    for slug in ("new", "about"):
        blog.slug("about", slug)
    blog._save("child", status="draft")
    blog.slug("about", "last")
    blog._save("child", status="published")
    for path in ("/about/child/", "/new/child/"):
        assert blog.lands_on(path) == "/last/child/"


def test_page_that_was_never_public_gets_no_rule_when_it_moves_along(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        about = db.get(Page, blog.ids["about"])
        assert about is not None
        db.add(
            Page(
                site_id=about.site_id,
                author_id=about.author_id,
                slug="secret",
                title="Draft",
                parent_id=about.id,
                status="draft",
            )
        )
        db.commit()
    blog.slug("about", "new")
    assert blog.delivery.get("/about/secret/", base_url=HOST).status_code == 404


@pytest.mark.parametrize("match_type", ["exact", "prefix"])
def test_renaming_a_page_hidden_by_another_leaves_rules_by_hand_alone(
    blog: Blog, db_session_factory: sessionmaker[Session], match_type: str
) -> None:
    with db_session_factory() as db:
        blog.ids["hidden"] = _page(db, "docs")
        blog.ids["below"] = _page(db, "below", blog.ids["hidden"])
        db.commit()
    _add_rules(db_session_factory, ("/docs/below/", "/x/", match_type))
    assert blog.lands_on("/docs/below/") == "/x/"
    blog.slug("hidden", "new")
    assert blog.lands_on("/docs/below/") == "/x/"


@pytest.mark.parametrize("change", ["other home page", "no home page", "other index"])
def test_posts_of_a_blog_that_stops_being_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session], change: str
) -> None:
    _make_home(db_session_factory, blog.ids["blog"])
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    _tag(blog, db_session_factory, "red", "blue", "red")
    _add_rules(db_session_factory, ("/mine/", "/x/", "exact"))
    new = "/blog/"
    if change == "other index":
        blog.make_index("x")
        new = "/x/"
    else:
        _make_home(db_session_factory, blog.ids["docs"] if change == "other home page" else None)
    for path in ("/hello/", "/new/"):
        assert blog.lands_on(path) == f"{new}hello/"
    for path in ("/tag/red/", "/tag/blue/"):
        assert blog.lands_on(path) == f"{new}tag/red/"
    assert blog.lands_on("/tag/red/feed.xml") == f"{new}tag/red/feed.xml"
    assert blog.lands_on("/mine/") == "/x/"
    assert blog.delivery.get("/nothing/", base_url=HOST).status_code == 404


def test_blog_that_is_the_home_page_again(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    for name in ("blog", "docs", "blog"):
        _make_home(db_session_factory, blog.ids[name])
    assert blog.delivery.get("/hello/", base_url=HOST).status_code == 200
    assert blog.lands_on("/blog/hello/") == "/hello/"


def test_rule_by_hand_at_the_address_of_a_post_of_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _make_home(db_session_factory, blog.ids["blog"])
    _add_rules(db_session_factory, ("/hello/", "/x/", "exact"))
    _make_home(db_session_factory, blog.ids["docs"])
    assert blog.lands_on("/hello/") == "/x/"


def test_home_page_becomes_the_blog(blog: Blog, db_session_factory: sessionmaker[Session]) -> None:
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    _make_home(db_session_factory, blog.ids["docs"])
    blog.make_index("docs")
    for path in ("/blog/hello/", "/blog/new/"):
        assert blog.lands_on(path) == "/hello/"


@pytest.mark.parametrize("edit", [{"slug": "old"}, {"parent_id": "docs"}])
@pytest.mark.parametrize(
    ("source", "target", "match_type"),
    [("/about/", "/x/", "prefix"), (r"/about/(\w+)/", "/x/", "regex")],
)
def test_wide_rule_by_hand_for_a_retired_section(
    blog: Blog,
    db_session_factory: sessionmaker[Session],
    edit: dict[str, str],
    source: str,
    target: str,
    match_type: str,
) -> None:
    for name in ("about", "child"):
        blog._save(name, status="draft")
    _add_rules(db_session_factory, (source, target, match_type))
    path = "/about/child/"
    before = blog.delivery.get(path, base_url=HOST).location
    blog._save("about", **({"parent_id": str(blog.ids["docs"])} if "parent_id" in edit else edit))
    assert blog.delivery.get(path, base_url=HOST).location == before


def test_renaming_the_older_of_two_pages_with_one_address(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """The newer one answers after that, but visitors knew the older one."""
    blog.slug("child", "c")
    with db_session_factory() as db:
        _page(db, "child", blog.ids["about"])
        _page(db, "about")
        db.commit()
    blog.slug("about", "new")
    assert blog.lands_on("/about/child/") == "/new/child/"


def _add_draft_post(factory: sessionmaker[Session], post_id: int, slug: str) -> None:
    with factory() as db:
        post = db.get(Post, post_id)
        assert post is not None
        db.add(Post(site_id=post.site_id, author_id=post.author_id, title="Draft", slug=slug))
        db.commit()


def test_draft_post_with_the_old_slug_of_a_page_below_the_blog(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.move("child", "blog")
    _add_draft_post(db_session_factory, blog.ids["post"], "child")
    blog.slug("child", "b")
    blog.slug("blog", "journal")
    assert blog.lands_on("/blog/child/") == "/journal/b/"


def test_draft_page_with_the_old_address_of_a_post(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        blog.ids["below"] = _page(db, "hello", blog.ids["blog"])
        db.commit()
    blog._save("below", status="draft")
    blog.slug("post", "new")
    blog.move("below", "docs")
    assert blog.lands_on("/blog/hello/") == "/blog/new/"


def test_page_named_like_the_tags_keeps_its_old_address(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    blog.slug("x", "tag")
    _make_home(db_session_factory, blog.ids["blog"])
    blog.move("x", "docs")
    _make_home(db_session_factory, blog.ids["docs"])
    assert blog.lands_on("/tag/") == "/docs/tag/"


def test_dated_posts_of_a_home_page_blog_when_another_page_becomes_the_blog(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        index = db.get(Page, blog.ids["blog"])
        assert index is not None
        index.extra_settings = {"permalink_style": "year"}
        db.commit()
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    _make_home(db_session_factory, blog.ids["blog"])
    assert blog.delivery.get("/2020/hello/", base_url=HOST).status_code == 200
    blog.make_index("x")
    assert blog.lands_on("/2020/hello/") == "/x/hello/"


def test_imported_tag_and_archive_when_the_blog_stops_being_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """WordPress imports have tags with a percent-encoded slug."""
    _tag(blog, db_session_factory, "caf%C3%A9")
    _make_home(db_session_factory, blog.ids["blog"])
    for path in ("/tag/caf%25C3%25A9/", "/archive/"):
        assert blog.delivery.get(path, base_url=HOST).status_code == 200
    _make_home(db_session_factory, blog.ids["docs"])
    assert blog.lands_on("/tag/caf%25C3%25A9/") == "/blog/tag/caf%25C3%25A9/"
    assert blog.lands_on("/archive/") == "/blog/archive/"


def _style(factory: sessionmaker[Session], page_id: int, style: str) -> None:
    with factory() as db:
        index = db.get(Page, page_id)
        assert index is not None
        index.extra_settings = {"permalink_style": style}
        db.commit()


@pytest.mark.parametrize("change", ["style", "other index", "rename and style"])
def test_posts_get_another_date_in_their_address(
    blog: Blog, db_session_factory: sessionmaker[Session], change: str
) -> None:
    _style(db_session_factory, blog.ids["blog"], "year_month")
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    assert blog.delivery.get("/blog/2020/01/hello/", base_url=HOST).status_code == 200
    if change == "rename and style":
        blog.slug("post", "new")
    if change == "other index":
        blog.make_index("x")
        new = "/x/hello/"
    else:
        _style(db_session_factory, blog.ids["blog"], "year")
        new = "/blog/2020/new/" if change == "rename and style" else "/blog/2020/hello/"
    assert blog.lands_on("/blog/2020/01/hello/") == new


def test_rule_by_hand_wins_from_the_date_in_an_address(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _add_rules(db_session_factory, ("/blog/2020/hello/", "/docs/", "exact"))
    assert blog.lands_on("/blog/2020/hello/") == "/docs/"


@pytest.mark.parametrize(
    "path", ["/blog/nodate/hello/", "/blog/2020/draft/", "/2020/draft/", "/blog/2020/1/2/3/hello/"]
)
def test_no_post_behind_an_address_with_a_date(
    blog: Blog, db_session_factory: sessionmaker[Session], path: str
) -> None:
    _add_draft_post(db_session_factory, blog.ids["post"], "draft")
    assert blog.delivery.get(path, base_url=HOST).status_code == 404


def _save_site(blog: Blog, **changes: str) -> None:
    path = "/admin/sites/blog/current/edit"
    resp = blog.client.post(
        path, data=form_values(blog.client, path, "form:has([name=hostname])") | changes
    )
    assert resp.status_code == 302, resp.text


@pytest.mark.parametrize("home", [False, True])
def test_folder_of_the_tags_gets_another_name(
    blog: Blog, db_session_factory: sessionmaker[Session], home: bool
) -> None:
    """The tag was renamed and back, which leaves a rule at its own address."""
    _tag(blog, db_session_factory, "red", "blue", "red")
    if home:
        _make_home(db_session_factory, blog.ids["blog"])
    old = "/tag/" if home else "/blog/tag/"
    assert blog.delivery.get(f"{old}red/", base_url=HOST).status_code == 200
    _save_site(blog, setting_tag_segment="topics", home_page_id="")
    for path in (f"{old}red/", f"{old}blue/"):
        assert blog.lands_on(path) == "/blog/topics/red/"
    _save_site(blog, setting_tag_segment="tag", home_page_id="")
    assert blog.lands_on("/blog/topics/red/") == "/blog/tag/red/"
    assert blog.delivery.get("/blog/tag/dead/", base_url=HOST).status_code == 404


def test_imported_tag_when_the_blog_is_renamed(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _tag(blog, db_session_factory, "caf%C3%A9")
    blog.slug("blog", "journal")
    assert blog.lands_on("/blog/tag/caf%25C3%25A9/") == "/journal/tag/caf%25C3%25A9/"


@pytest.mark.parametrize("edit", ["", "rename", "move parent"])
def test_draft_page_becomes_the_blog_and_goes_online_later(
    blog: Blog, db_session_factory: sessionmaker[Session], edit: str
) -> None:
    for slug in ("new", "hello"):
        blog.slug("post", slug)
    with db_session_factory() as db:
        blog.ids["next"] = _page(db, "next", blog.ids["docs"])
        db.execute(update(Page).where(Page.id == blog.ids["next"]).values(status="draft"))
        db.commit()
    blog._save("next", status="draft", kind="post_index", acknowledge_swap="1")
    assert blog.delivery.get("/blog/", base_url=HOST).status_code == 200
    new = "/docs/next/"
    if edit == "rename":
        blog._save("next", slug="later")
        new = "/docs/later/"
    elif edit == "move parent":
        blog.slug("docs", "manual")
        new = "/manual/next/"
    blog._save("next", status="published", kind="post_index")
    for path in ("/blog/hello/", "/blog/new/"):
        assert blog.lands_on(path) == f"{new}hello/"


def _folder(blog: Blog, name: str) -> None:
    _save_site(blog, setting_tag_segment=name)


@pytest.mark.parametrize("home", ["", "before", "after"])
def test_blog_moves_after_the_folder_of_the_tags_was_renamed_and_back(
    blog: Blog, db_session_factory: sessionmaker[Session], home: str
) -> None:
    _tag(blog, db_session_factory, "red")
    if home == "before":
        _make_home(db_session_factory, blog.ids["blog"])
    for name in ("topics", "tag"):
        _folder(blog, name)
    if home == "before":
        _make_home(db_session_factory, None)
        old, new = "/", "/blog/"
    elif home == "after":
        _make_home(db_session_factory, blog.ids["blog"])
        old, new = "/blog/", "/"
    else:
        blog.slug("blog", "journal")
        old, new = "/blog/", "/journal/"
    for path in ("tag/red/", "tag/red/feed.xml", "topics/red/"):
        assert blog.lands_on(old + path) == new + path.replace("topics", "tag")


def test_blog_and_folder_of_the_tags_renamed_and_back_interleaved(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _tag(blog, db_session_factory, "red")
    _folder(blog, "topics")
    blog.slug("blog", "journal")
    _folder(blog, "tag")
    blog.slug("blog", "blog")
    blog.slug("blog", "third")
    for path in ("/blog/tag/", "/blog/topics/", "/journal/topics/", "/journal/tag/"):
        assert blog.lands_on(f"{path}red/") == "/third/tag/red/"


def test_folder_of_the_tags_leaves_other_rules_alone(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _tag(blog, db_session_factory, "red")
    _add_rules(
        db_session_factory,
        ("/blog/tag/red/", "/docs/", "exact"),
        (r"/blog/tag/(b.+)/", "/x/", "regex"),
    )
    _folder(blog, "topics")
    assert blog.lands_on("/blog/tag/red/") == "/docs/"
    assert blog.lands_on("/blog/tag/blue/") == "/x/"
    blog.slug("x", "topics")
    for parent in ("blog", "docs"):
        blog.move("x", parent)
    _folder(blog, "labels")
    assert blog.lands_on("/blog/topics/") == "/docs/topics/"


def test_tag_renamed_after_its_folder(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _tag(blog, db_session_factory, "red")
    _folder(blog, "topics")
    with db_session_factory() as db:
        tag_id = db.scalars(select(Tag.id)).one()
    path = "/admin/sites/blog/tags/"
    token = csrf_token(blog.client, path=path)
    data = {"_csrf_token": token, "label": "blue", "slug": "blue"}
    assert blog.client.post(f"{path}{tag_id}/rename", data=data).status_code == 302
    assert blog.lands_on("/blog/tag/red/") == "/blog/topics/blue/"


def test_blog_taken_offline_and_back_keeps_its_rules(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """Another post has the old slug by then."""
    blog.slug("post", "new")
    blog.slug("blog", "next")
    _add_draft_post(db_session_factory, blog.ids["post"], "hello")
    with db_session_factory() as db:
        db.execute(update(Post).where(Post.slug == "hello").values(status="published"))
        db.commit()
    assert blog.lands_on("/blog/hello/") == "/next/new/"
    for status in ("draft", "published"):
        blog._save("blog", status=status)
    assert blog.lands_on("/blog/hello/") == "/next/new/"


@pytest.mark.parametrize("change", ["blog", "post", "below"])
def test_another_date_after_something_was_renamed_and_back(
    blog: Blog, db_session_factory: sessionmaker[Session], change: str
) -> None:
    _style(db_session_factory, blog.ids["blog"], "year")
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    new = "/blog/hello/"
    if change == "below":
        blog.move("x", "blog")
        blog._save("x", kind="post_index", acknowledge_swap="1")
        new = "/blog/x/hello/"
    else:
        own = "hello" if change == "post" else "blog"
        for slug in ("other", own):
            blog.slug(change, slug)
        _style(db_session_factory, blog.ids["blog"], "flat")
    assert blog.lands_on("/blog/2020/hello/") == new


def test_post_of_another_site_has_no_address_here(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    with db_session_factory() as db:
        author = db.scalars(select(Post.author_id)).one()
        other = Site(
            slug="other",
            hostname="other.example.com",
            title="Other",
            canonical_url="",
            owner_user_id=author,
        )
        db.add(other)
        db.flush()
        db.add(
            Post(site_id=other.id, author_id=author, title="T", slug="there", status="published")
        )
        db.commit()
    assert blog.delivery.get("/blog/2020/there/", base_url=HOST).status_code == 404


def test_page_moved_below_the_blog_on_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """The rules form a circle, but the page answers in the middle of it."""
    _style(db_session_factory, blog.ids["blog"], "year")
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    _make_home(db_session_factory, blog.ids["blog"])
    blog.slug("x", "hello")
    blog.move("x", "blog")
    assert blog.lands_on("/hello/") == "/blog/hello/"


def test_folder_of_the_tags_gets_a_third_name(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _tag(blog, db_session_factory, "red")
    for name in ("topics", "labels"):
        _folder(blog, name)
    for path in ("/blog/tag/red/", "/blog/topics/red/"):
        assert blog.lands_on(path) == "/blog/labels/red/"


@pytest.mark.parametrize("value", [None, 5, "tag", [None, 5, {}]])
def test_broken_list_of_former_folders(
    blog: Blog, db_session_factory: sessionmaker[Session], value: object
) -> None:
    with db_session_factory() as db:
        db.scalars(select(Site)).one().extra_settings = {"former_tag_segments": value}
        db.commit()
    assert blog.delivery.get("/blog/a/b/", base_url=HOST).status_code == 404
    _tag(blog, db_session_factory, "red")
    _folder(blog, "topics")
    assert blog.lands_on("/blog/tag/red/") == "/blog/topics/red/"


def test_rule_by_hand_wins_from_a_circle_at_the_same_address(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _style(db_session_factory, blog.ids["blog"], "year")
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    for slug in ("journal", "blog"):
        blog.slug("blog", slug)
    _style(db_session_factory, blog.ids["blog"], "flat")
    _add_rules(db_session_factory, ("/blog/2020/hello/", "/docs/", "exact"))
    assert blog.lands_on("/blog/2020/hello/") == "/docs/"


def test_dead_links_stay_cheap_after_many_renames(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    for slug in ("b", "c", "d", "e", "blog"):
        blog.slug("blog", slug)
    with patch.object(redirects, "_never_ends") as never_ends:
        assert blog.delivery.get("/blog/dead/", base_url=HOST).status_code == 404
    never_ends.assert_not_called()


def test_blog_taken_offline_and_back_with_a_draft_at_an_old_address(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """The rules go round in a circle that passes the post."""
    for key, slug in (
        ("post", "x"),
        ("blog", "next"),
        ("post", "hello"),
        ("blog", "blog"),
        ("post", "x"),
        ("blog", "next"),
    ):
        blog.slug(key, slug)
    _add_draft_post(db_session_factory, blog.ids["post"], "hello")
    for status in ("draft", "published"):
        blog._save("blog", status=status)
    for path in ("/blog/hello/", "/next/hello/"):
        assert blog.lands_on(path) == "/next/x/"


@pytest.mark.parametrize("edit", ["", "rename", "move parent"])
@pytest.mark.parametrize("style", ["flat", "year"])
def test_draft_page_replaces_the_blog_on_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session], edit: str, style: str
) -> None:
    _tag(blog, db_session_factory, "red")
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    _style(db_session_factory, blog.ids["blog"], "year")
    _make_home(db_session_factory, blog.ids["blog"])
    with db_session_factory() as db:
        blog.ids["next"] = _page(db, "next", blog.ids["docs"])
        db.execute(update(Page).where(Page.id == blog.ids["next"]).values(status="draft"))
        db.commit()
    _style(db_session_factory, blog.ids["next"], style)
    blog._save("next", status="draft", kind="post_index", acknowledge_swap="1")
    new = "/docs/next/"
    if edit == "rename":
        blog._save("next", slug="later")
        new = "/docs/later/"
    elif edit == "move parent":
        blog.slug("docs", "manual")
        new = "/manual/next/"
    blog._save("next", status="published", kind="post_index")
    post = "2020/hello/" if style == "year" else "hello/"
    assert blog.lands_on("/2020/hello/") == new + post
    for path in ("tag/red/", "tag/red/feed.xml"):
        assert blog.lands_on(f"/{path}") == new + path
    for dead in ("/tag/blue/", "/2020/gone/", "/gone/"):
        assert blog.delivery.get(dead, base_url=HOST).status_code == 404


def test_cancelled_draft_leaves_no_rules_for_the_blog_on_the_home_page(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    _tag(blog, db_session_factory, "red")
    _set_post(db_session_factory, blog.ids["post"], published_at=datetime(2020, 1, 2))
    _style(db_session_factory, blog.ids["blog"], "year")
    _make_home(db_session_factory, blog.ids["blog"])
    blog._save("x", status="draft", kind="post_index", acknowledge_swap="1")
    path = f"/admin/sites/blog/pages/{blog.ids['x']}/"
    data = {"_csrf_token": csrf_token(blog.client, path=path + "edit")}
    assert blog.client.post(path + "delete", data=data).status_code == 302
    blog._save("blog", kind="post_index")
    _style(db_session_factory, blog.ids["blog"], "flat")
    _folder(blog, "topics")
    assert blog.lands_on("/2020/hello/") == "/hello/"
    assert blog.lands_on("/tag/red/") == "/topics/red/"


def test_an_offline_page_keeps_its_address_from_a_post_with_the_same_name(
    blog: Blog, db_session_factory: sessionmaker[Session]
) -> None:
    """Browsers would remember the redirect after the page is online."""
    assert blog.lands_on("/hello/") == "/blog/hello/"
    blog._save("x", slug="hello", status="draft")
    assert blog.delivery.get("/hello/", base_url=HOST).status_code == 404
