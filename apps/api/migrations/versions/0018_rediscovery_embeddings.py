"""jobs.criteria_embedding_model and HNSW index on cv_documents.embedding (ERD §3, §9, ADR-0005)

Revision ID: 0018
Revises: 0017
"""

from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE jobs ADD COLUMN criteria_embedding_model text")
    # ERD §9, ADR-0005, NFR-PERF-07: HNSW cosine index on 1536-dim CV embeddings.
    op.execute(
        "CREATE INDEX cv_documents_embedding_hnsw_idx"
        " ON cv_documents USING hnsw (embedding vector_cosine_ops)"
    )
    # Latest PARSED CV lookup per Candidate for Rediscovery (ERD §9: tenant_id first).
    op.execute(
        "CREATE INDEX cv_documents_candidate_latest_idx"
        " ON cv_documents (tenant_id, candidate_id, created_at DESC, id DESC)"
    )


def downgrade() -> None:
    op.execute("DROP INDEX cv_documents_candidate_latest_idx")
    op.execute("DROP INDEX cv_documents_embedding_hnsw_idx")
    op.execute("ALTER TABLE jobs DROP COLUMN criteria_embedding_model")
