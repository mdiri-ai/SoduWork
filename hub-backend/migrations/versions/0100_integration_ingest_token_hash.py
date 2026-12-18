"""Store integration ingest tokens hashed; plaintext becomes write-only-at-reveal."""
from alembic import op
import sqlalchemy as sa

revision = "0100_integration_ingest_token_hash"
down_revision = "0099_main_mcp_task_receipts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("integration", sa.Column("ingest_token_hash", sa.String(64), nullable=True))
    op.create_index("ix_integration_ingest_token_hash", "integration", ["ingest_token_hash"])


def downgrade():
    op.drop_index("ix_integration_ingest_token_hash", table_name="integration")
    op.drop_column("integration", "ingest_token_hash")
