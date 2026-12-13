"""Bound tenant citation lookups and order outstanding invalidations without changing data."""
from alembic import op

revision = "0004_retrieval_indexes"
down_revision = "0003_document_management"
branch_labels = None
depends_on = None


def upgrade():
    op.create_index("ix_rag_chunk_lookup", "rag_chunks", ["tenant", "chunk_id"])
    op.create_index("ix_rag_invalidation_queue", "rag_cache_invalidations", ["queued_at"])


def downgrade():
    op.drop_index("ix_rag_invalidation_queue", table_name="rag_cache_invalidations")
    op.drop_index("ix_rag_chunk_lookup", table_name="rag_chunks")
