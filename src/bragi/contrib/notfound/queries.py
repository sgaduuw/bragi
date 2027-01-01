"""Shared eligibility for 404 triage and cleanup."""

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.sql.selectable import Exists

from bragi.core.models.not_found import NotFound, NotFoundStatus
from bragi.core.models.redirect import MatchType, Redirect


def covered_by_redirect() -> Exists:
    """Whether an active redirect handles the record's address.

    A prefix rule only counts if it was made after the last visit. Ones that
    renames left behind lead nowhere for an address that never existed, and
    would hide every new dead link below the blog.
    """
    return (
        select(Redirect.id)
        .where(
            Redirect.site_id == NotFound.site_id,
            or_(
                and_(
                    Redirect.match_type == MatchType.EXACT,
                    Redirect.source_path == NotFound.path,
                ),
                and_(
                    Redirect.match_type == MatchType.PREFIX,
                    func.substr(NotFound.path, 1, func.length(Redirect.source_path))
                    == Redirect.source_path,
                    Redirect.created_at > NotFound.last_seen,
                ),
            ),
            Redirect.active.is_(True),
        )
        .correlate(NotFound)
        .exists()
    )


def needs_triage(site_id: int) -> ColumnElement[bool]:
    """Open records of a site, except those an active redirect now covers.

    That exception is how a record leaves the list once you add its
    redirect. Regex redirects are not consulted: SQLite can't match them.
    """
    return and_(
        NotFound.site_id == site_id,
        NotFound.status == NotFoundStatus.OPEN,
        ~covered_by_redirect(),
    )
