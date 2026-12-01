"""Optional external installer address per signed client release."""
from alembic import op
import sqlalchemy as sa

revision = "0099_client_release_download_url"
down_revision = "0097_model_advertised_window"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("client_release",
        sa.Column("download_url", sa.String(length=2048), nullable=False,
                  server_default=""))


def downgrade():
    op.drop_column("client_release", "download_url")
