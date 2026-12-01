"""Create immutable first revision of the tenant-scoped retrieval schema."""
from alembic import op
import sqlalchemy as sa
from pgvector.sqlalchemy import Vector

revision = "0001_rag_catalog"
down_revision = None
branch_labels = None
depends_on = None


def upgrade():
    postgres = op.get_bind().dialect.name == "postgresql"
    if postgres:
        op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.create_table(
        "rag_documents", sa.Column("tenant", sa.String(120), primary_key=True),
        sa.Column("document_id", sa.String(350), primary_key=True), sa.Column("source_id", sa.String(24), nullable=False),
        sa.Column("origin", sa.String(24), nullable=False), sa.Column("title", sa.Text, nullable=False),
        sa.Column("relative_path", sa.Text, nullable=False), sa.Column("body", sa.Text, nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False), sa.Column("input_fields", sa.JSON, nullable=False),
        sa.Column("provider", sa.Text, nullable=False), sa.UniqueConstraint("tenant", "source_id", name="uq_rag_source"),
    )
    op.create_table(
        "rag_chunks", sa.Column("tenant", sa.String(120), primary_key=True),
        sa.Column("document_id", sa.String(350), primary_key=True), sa.Column("ordinal", sa.Integer, primary_key=True),
        sa.Column("chunk_id", sa.String(64), nullable=False), sa.Column("body", sa.Text, nullable=False),
        sa.Column("embedding", Vector(384) if postgres else sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["tenant", "document_id"], ["rag_documents.tenant", "rag_documents.document_id"],
                                ondelete="CASCADE"),
    )
    if postgres:
        op.create_index("ix_rag_embedding_hnsw", "rag_chunks", ["embedding"],
                        postgresql_using="hnsw", postgresql_ops={"embedding": "vector_cosine_ops"})


def downgrade():
    op.drop_table("rag_chunks")
    op.drop_table("rag_documents")
