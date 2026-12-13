"""Record pending Redis invalidations in the document transaction."""
from alembic import op
import sqlalchemy as sa

revision = "0002_rag_cache_invalidations"
down_revision = "0001_rag_catalog"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "rag_cache_invalidations",
        sa.Column("tenant", sa.String(120), primary_key=True),
        sa.Column("generation", sa.String(32), nullable=False),
        sa.Column("queued_at", sa.BigInteger, nullable=False),
    )


def downgrade():
    op.drop_table("rag_cache_invalidations")
