"""Shared eligibility for 404 triage and cleanup."""

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.sql.selectable import Exists

from bragi.core.models.not_found import NotFound, NotFoundStatus
from bragi.core.models.redirect import MatchType, Redirect, RedirectSource


def covered_by_redirect() -> ColumnElement[bool]:
    """Whether an active redirect handles the record's address.

    A prefix rule only counts if someone made it after the last visit. Ones
    from edits also match addresses that never existed: renaming the blog
    would hide, and let the cleanup delete, every dead link below it.
    """

    def rule(*matches: ColumnElement[bool]) -> Exists:
        return (
            select(Redirect.id)
            .where(Redirect.site_id == NotFound.site_id, Redirect.active.is_(True), *matches)
            .correlate(NotFound)
            .exists()
        )

    # Two subqueries, so that the exact one can use the index.
    return or_(
        rule(Redirect.match_type == MatchType.EXACT, Redirect.source_path == NotFound.path),
        rule(
            Redirect.match_type == MatchType.PREFIX,
            func.substr(NotFound.path, 1, func.length(Redirect.source_path))
            == Redirect.source_path,
            Redirect.source.not_in(RedirectSource.FROM_EDITS),
            Redirect.created_at > NotFound.last_seen,
        ),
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
