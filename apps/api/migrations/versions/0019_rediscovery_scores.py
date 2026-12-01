"""rediscovery_scores with forced RLS and outbox status columns (ERD §4, FR-A1.6)

Revision ID: 0019
Revises: 0018
"""

from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE rediscovery_scores (
          id uuid PRIMARY KEY DEFAULT uuidv7(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          job_id uuid NOT NULL,
          candidate_id uuid NOT NULL,
          cv_document_id uuid NOT NULL,
          status text NOT NULL CHECK (status IN ('PENDING', 'SCORED', 'FAILED')),
          weights jsonb NOT NULL,
          criteria_snapshot jsonb NOT NULL,
          model text NOT NULL,
          embedding_model text NOT NULL,
          prompt_version text NOT NULL,
          rubric_version text NOT NULL,
          technical_score numeric(5, 2),
          soft_skills_score numeric(5, 2),
          experience_score numeric(5, 2),
          must_have_coverage numeric(4, 3),
          must_have_detail jsonb,
          experience_detail jsonb,
          total_score numeric(5, 2),
          rubric_grades jsonb,
          fit_gap_report jsonb,
          grounding_rate numeric(4, 3),
          error_code text,
          attempts int NOT NULL DEFAULT 0,
          enqueued_at timestamptz,
          created_by uuid NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (job_id, candidate_id),
          UNIQUE (tenant_id, id),
          FOREIGN KEY (tenant_id, job_id) REFERENCES jobs (tenant_id, id),
          FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates (tenant_id, id),
          FOREIGN KEY (tenant_id, cv_document_id) REFERENCES cv_documents (tenant_id, id),
          FOREIGN KEY (tenant_id, created_by) REFERENCES users (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX rediscovery_scores_tenant_job_idx ON rediscovery_scores (tenant_id, job_id)"
    )
    op.execute("ALTER TABLE rediscovery_scores ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE rediscovery_scores FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON rediscovery_scores
          USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
          WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE rediscovery_scores")
