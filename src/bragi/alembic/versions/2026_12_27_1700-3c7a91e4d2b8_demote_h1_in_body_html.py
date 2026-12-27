"""Turn first-level headings in stored `body_html` into second-level ones.

`body_html` caches the rendered Markdown, and the renderer no longer emits
h1. `updated_at` stays as it is: no content was edited.

Live items with a working copy are left alone. The copy's `base_fingerprint`
covers the live `body_html`, so changing that would block promoting the copy.
Promoting the copy or saving the item in the editor renders its Markdown
again. Revisions are skipped too: restoring one renders its Markdown.
"""

from alembic import op

revision = "3c7a91e4d2b8"
down_revision = "f515c0ffee01"
branch_labels = None
depends_on = None


def upgrade() -> None:
    demote = (
        "UPDATE {} SET body_html = "
        "replace(replace(body_html, '<h1', '<h2'), '</h1>', '</h2>') "
        "WHERE body_html LIKE '%</h1>%'"
    )
    op.execute(demote.format("post_working_copies"))
    op.execute(demote.format("page_working_copies"))
    op.execute(demote.format("posts") + " AND id NOT IN (SELECT post_id FROM post_working_copies)")
    op.execute(demote.format("pages") + " AND id NOT IN (SELECT page_id FROM page_working_copies)")


def downgrade() -> None:
    """Nothing to undo: saving the item renders its Markdown again."""
