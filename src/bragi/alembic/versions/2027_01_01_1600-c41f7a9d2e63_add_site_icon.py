"""Add the site icon."""

import sqlalchemy as sa
from alembic import op

revision = "c41f7a9d2e63"
down_revision = "5b2e8c14d7a9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Plain SQL: Alembic would rebuild the table for the foreign key, and
    # dropping the old `sites` deletes everything that refers to it.
    # SQLAlchemy doesn't read ON DELETE back from a column added this way: a
    # later batch rebuild of `sites` must name this foreign key itself.
    if "icon_image_id" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sites")}:
        op.execute(
            "ALTER TABLE sites ADD COLUMN icon_image_id INTEGER "
            "REFERENCES attachments (id) ON DELETE SET NULL"
        )


def downgrade() -> None:
    op.drop_column("sites", "icon_image_id")
