"""Optional external installer address per signed client release."""
from alembic import op
import sqlalchemy as sa

revision = "0107_client_release_download_url"
down_revision = "0108_merge_history_reviews"
branch_labels = None
depends_on = None


def _release_columns(connection):
    """Columns of client_release, or None when the table is absent."""
    insp = sa.inspect(connection)
    if not insp.has_table("client_release"):
        return None  # The table may be absent in an incomplete legacy schema.
    return {item["name"] for item in insp.get_columns("client_release")}


def upgrade():
    columns = _release_columns(op.get_bind())
    if columns is None or "download_url" in columns:
        return  # Legacy adoption adds the column through app/db.py instead.
    op.add_column("client_release",
        sa.Column("download_url", sa.String(length=2048), nullable=False,
                  server_default=""))


def downgrade():
    columns = _release_columns(op.get_bind())
    if columns is None or "download_url" not in columns:
        return
    op.drop_column("client_release", "download_url")
