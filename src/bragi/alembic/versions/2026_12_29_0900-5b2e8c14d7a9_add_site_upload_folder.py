"""Give each site a fixed upload folder.

Files were stored under the site's slug, so changing the slug lost them.
Existing sites keep the folder they use now, which is their current slug.
"""

import sqlalchemy as sa
from alembic import op

revision = "5b2e8c14d7a9"
down_revision = "8d1f0b6c5e27"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sites", sa.Column("upload_folder", sa.String(80), nullable=False, server_default="")
    )
    op.execute("UPDATE sites SET upload_folder = slug")
    op.create_index("ix_sites_upload_folder", "sites", ["upload_folder"], unique=True)


def downgrade() -> None:
    """Sites whose slug changed since need their folder renamed to the slug."""
    op.drop_index("ix_sites_upload_folder", "sites")
    op.drop_column("sites", "upload_folder")
