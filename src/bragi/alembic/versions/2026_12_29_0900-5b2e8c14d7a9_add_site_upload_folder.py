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
    # SQLite keeps the column when a later step fails; don't add it twice.
    if "upload_folder" not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns("sites")}:
        op.add_column(
            "sites", sa.Column("upload_folder", sa.String(80), nullable=False, server_default="")
        )
    op.execute("UPDATE sites SET upload_folder = slug")
    op.create_index("ix_sites_upload_folder", "sites", ["upload_folder"], unique=True)
    # The previous version can still create a site while containers restart.
    op.execute(
        "CREATE TRIGGER sites_upload_folder AFTER INSERT ON sites WHEN new.upload_folder = '' "
        "BEGIN UPDATE sites SET upload_folder = new.slug WHERE id = new.id; END"
    )


def downgrade() -> None:
    """Sites whose slug changed since need their folder renamed to the slug."""
    op.execute("DROP TRIGGER sites_upload_folder")
    op.drop_index("ix_sites_upload_folder", "sites")
    op.drop_column("sites", "upload_folder")
