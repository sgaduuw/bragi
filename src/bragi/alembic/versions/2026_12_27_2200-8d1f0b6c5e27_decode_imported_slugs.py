"""Decode the non-ASCII slugs that WordPress exports percent-encoded.

Delivery decodes a request path once, so an item stored as `caf%c3%a9` was
never found at the address bragi published for it. Redirect sources are
matched against the decoded path too and get the same treatment.

Only escapes of non-ASCII text are decoded: `%2f` or `%25` would change what
the address means. Left alone are slugs whose decoded form is taken, and live
items with a working copy: the copy's `base_fingerprint` covers the slug, so
changing it would block promoting the copy. `updated_at` stays as it is.
"""

import re
from urllib.parse import unquote

import sqlalchemy as sa
from alembic import op

revision = "8d1f0b6c5e27"
down_revision = "3c7a91e4d2b8"
branch_labels = None
depends_on = None

_ESCAPES = re.compile(r"(?:%[89a-f][0-9a-f])+", re.IGNORECASE)


def _decode(value: str) -> str:
    try:
        return _ESCAPES.sub(lambda m: unquote(m[0], errors="strict"), value)
    except UnicodeDecodeError:
        return value


def upgrade() -> None:
    db = op.get_bind()
    for table, key, parent in (("posts", "post_id", "NULL"), ("pages", "page_id", "parent_id")):
        copies = table[:-1] + "_working_copies"
        for row in db.execute(
            sa.text(
                f"SELECT id, site_id, slug, {parent} AS parent_id FROM {table} "
                f"WHERE slug LIKE '%\\%%' ESCAPE '\\' AND id NOT IN (SELECT {key} FROM {copies})"
            )
        ).all():
            slug = _decode(row.slug)
            taken = f"SELECT 1 FROM {table} WHERE site_id = :site AND slug = :slug"
            if table == "pages":
                taken += " AND parent_id IS :parent"
            values = {"site": row.site_id, "slug": slug, "parent": row.parent_id}
            if slug == row.slug or db.execute(sa.text(taken), values).first():
                continue
            db.execute(
                sa.text(f"UPDATE {table} SET slug = :slug WHERE id = :id"),
                {"slug": slug, "id": row.id},
            )
        # Restoring a revision must not bring the encoded slug back, unless
        # that is still the item's own slug.
        revisions = table[:-1] + "_revisions"
        for row in db.execute(
            sa.text(
                f"SELECT r.id, r.slug FROM {revisions} r JOIN {table} i ON i.id = r.{key} "
                "WHERE r.slug LIKE '%\\%%' ESCAPE '\\' AND r.slug != i.slug"
            )
        ).all():
            db.execute(
                sa.text(f"UPDATE {revisions} SET slug = :slug WHERE id = :id"),
                {"slug": _decode(row.slug), "id": row.id},
            )

    for row in db.execute(
        sa.text(
            "SELECT id, site_id, source_path, target, match_type FROM redirects "
            "WHERE source_path LIKE '%\\%%' ESCAPE '\\' AND match_type != 'regex'"
        )
    ).all():
        path = _decode(row.source_path)
        # A rule that would lead to its own source is a redirect loop.
        if path == row.source_path or path == unquote(row.target):
            continue
        db.execute(
            sa.text(
                "UPDATE redirects SET source_path = :path WHERE id = :id AND NOT EXISTS "
                "(SELECT 1 FROM redirects WHERE site_id = :site AND source_path = :path "
                "AND match_type = :type)"
            ),
            {"path": path, "id": row.id, "site": row.site_id, "type": row.match_type},
        )


def downgrade() -> None:
    """Nothing to undo: the encoded slugs led nowhere."""
