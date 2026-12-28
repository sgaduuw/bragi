"""Shared eligibility for 404 triage and cleanup."""

from sqlalchemy import ColumnElement, and_, select
from sqlalchemy.sql.selectable import Exists

from bragi.core.models.not_found import NotFound, NotFoundStatus
from bragi.core.models.redirect import MatchType, Redirect


def covered_by_exact_redirect(site_id: int) -> Exists:
    return (
        select(Redirect.id)
        .where(
            Redirect.site_id == site_id,
            Redirect.source_path == NotFound.path,
            Redirect.match_type == MatchType.EXACT,
            Redirect.active.is_(True),
        )
        .correlate(NotFound)
        .exists()
    )


def needs_triage(site_id: int) -> ColumnElement[bool]:
    """Open records of a site, except those an active exact redirect now covers.

    That exception is how a record leaves the list once you add its
    redirect. Prefix and regex redirects are deliberately not consulted.
    """
    return and_(
        NotFound.site_id == site_id,
        NotFound.status == NotFoundStatus.OPEN,
        ~covered_by_exact_redirect(site_id),
    )
