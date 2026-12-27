"""Turn first-level headings in stored `body_html` into second-level ones.

`body_html` caches the rendered Markdown, and the renderer no longer emits
h1. Raw HTML in Markdown is escaped, so an h1 tag here is always a heading.
`updated_at` stays as it is: no content was edited.

Live items with a working copy are left alone. The copy's `base_fingerprint`
covers the live `body_html`, so changing that would block promoting the copy.
Promoting renders the Markdown again, and so does any other save.
"""

from alembic import op

revision = "3c7a91e4d2b8"
down_revision = "f515c0ffee01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table, unless in (
        ("posts", "id IN (SELECT post_id FROM post_working_copies)"),
        ("pages", "id IN (SELECT page_id FROM page_working_copies)"),
        ("post_working_copies", "0"),
        ("page_working_copies", "0"),
        ("post_revisions", "0"),
        ("page_revisions", "0"),
    ):
        op.execute(
            f"UPDATE {table} SET body_html = "
            "replace(replace(replace(body_html, "
            "'<h1>', '<h2>'), '<h1 ', '<h2 '), '</h1>', '</h2>') "
            f"WHERE body_html LIKE '%</h1>%' AND NOT ({unless})"
        )


def downgrade() -> None:
    """Nothing to undo: saving the item renders its Markdown again."""
