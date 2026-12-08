"""Terminal theme shell: the owner's profile links sit in a sidebar (#562)."""

from __future__ import annotations

from typing import Any

import pytest
from flask import Flask, render_template
from sqlalchemy.orm import Session, sessionmaker

from bragi.apps.delivery import create_delivery_app
from bragi.core.models.page import Page, PageKind, PageStatus
from bragi.core.models.user import User
from tests.conftest import make_test_site


def _shell(db_session: Session, **owner_fields: Any) -> str:
    """Render the terminal theme's base.html for a site owned by a user with `owner_fields`."""
    owner = User(email="o@example.com", display_name="Owner", is_active=True, **owner_fields)
    db_session.add(owner)
    db_session.flush()
    make_test_site(
        db_session,
        slug="t",
        hostname="t.example",
        title="T",
        canonical_url="https://t.example",
        theme="terminal",
        owner_user_id=owner.id,
    )
    app: Flask = create_delivery_app()

    @app.route("/__shell")
    def _shell_route() -> str:
        from flask import g

        return render_template(
            "delivery/base.html",
            site=g.site,
            meta_description=None,
            canonical_url=None,
            noindex=False,
        )

    resp = app.test_client().get("/__shell", headers={"Host": "t.example"})
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


@pytest.fixture(autouse=True)
def _patched(patched_session_locals: sessionmaker[Session]) -> None:
    return None


def test_sidebar_lists_owner_profile_links(db_session: Session) -> None:
    html = _shell(
        db_session,
        profile_links=[{"label": "GitHub", "url": "https://github.com/you"}],
    )
    assert '<aside class="sidebar"' in html
    assert ">Links</h2>" in html
    assert "https://github.com/you" in html
    # The sidebar follows <main>, so a narrow screen stacks it under the content.
    assert html.index('<div class="layout">') < html.index("<main>")
    assert html.index("</main>") < html.index('<aside class="sidebar"')


def test_no_sidebar_markup_without_profile_links(db_session: Session) -> None:
    html = _shell(db_session)
    assert "<aside" not in html
    assert "<main>" in html


def _page_html(
    db_session: Session, kind: PageKind, resume_data: dict[str, Any] | None = None
) -> str:
    """Render a published `kind` page on a terminal-theme site whose owner has profile links."""
    owner = User(
        email="o@example.com",
        display_name="Owner",
        is_active=True,
        profile_links=[{"label": "GitHub", "url": "https://github.com/you"}],
    )
    db_session.add(owner)
    db_session.flush()
    site = make_test_site(
        db_session,
        slug="t",
        hostname="t.example",
        title="T",
        canonical_url="https://t.example",
        theme="terminal",
        owner_user_id=owner.id,
    )
    db_session.add(
        Page(
            site_id=site.id,
            slug="about",
            title="About",
            body_markdown="",
            body_html="",
            body_excerpt="",
            author_id=owner.id,
            status=PageStatus.PUBLISHED,
            kind=kind,
            resume_data=resume_data,
        )
    )
    db_session.commit()
    resp = create_delivery_app().test_client().get("/about/", headers={"Host": "t.example"})
    assert resp.status_code == 200
    return resp.get_data(as_text=True)


def test_profile_page_has_no_sidebar(db_session: Session) -> None:
    """The profile page's h-card already lists the links, so no sidebar repeats them."""
    assert "<aside" not in _page_html(db_session, PageKind.PROFILE)


def test_resume_with_header_links_has_no_sidebar(db_session: Session) -> None:
    """The résumé's own header already lists links, so no sidebar repeats them."""
    html = _page_html(
        db_session,
        PageKind.RESUME,
        {"header": {"profile_links": [{"id": "l1", "label": "Me", "url": "https://x.test/me"}]}},
    )
    assert "https://x.test/me" in html
    assert "<aside" not in html


def test_resume_without_header_links_keeps_sidebar(db_session: Session) -> None:
    html = _page_html(db_session, PageKind.RESUME, {"header": {"profile_links": []}})
    assert '<aside class="sidebar"' in html
    assert "https://github.com/you" in html
