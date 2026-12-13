"""Keep the latest trusted vault manifest and synchronization state per tenant."""
from alembic import op
import sqlalchemy as sa

revision = "0003_document_management"
down_revision = "0002_rag_cache_invalidations"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "rag_sync_state",
        sa.Column("tenant", sa.String(120), primary_key=True),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("started_at", sa.BigInteger, nullable=False),
        sa.Column("finished_at", sa.BigInteger),
        sa.Column("last_success_at", sa.BigInteger),
        sa.Column("stats", sa.JSON, nullable=False),
        sa.Column("manifest", sa.JSON),
    )


def downgrade():
    op.drop_table("rag_sync_state")
