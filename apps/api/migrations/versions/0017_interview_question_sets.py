"""interview_question_sets with forced RLS and outbox status columns (ERD §4, FR-A1.4)

Revision ID: 0017
Revises: 0016
"""

from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE interview_question_sets (
          id uuid PRIMARY KEY DEFAULT uuidv7(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          score_result_id uuid NOT NULL,
          status text NOT NULL CHECK (status IN ('PENDING', 'SUCCEEDED', 'FAILED')),
          questions jsonb,
          model text NOT NULL,
          prompt_version text NOT NULL,
          error_code text,
          attempts int NOT NULL DEFAULT 0,
          enqueued_at timestamptz,
          created_by uuid NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          updated_at timestamptz NOT NULL DEFAULT now(),
          CHECK ((status = 'SUCCEEDED') = (questions IS NOT NULL)),
          UNIQUE (score_result_id),
          UNIQUE (tenant_id, id),
          FOREIGN KEY (tenant_id, score_result_id) REFERENCES score_results (tenant_id, id),
          FOREIGN KEY (tenant_id, created_by) REFERENCES users (tenant_id, id)
        )
    """)
    op.execute("ALTER TABLE interview_question_sets ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE interview_question_sets FORCE ROW LEVEL SECURITY")
    op.execute("""
        CREATE POLICY tenant_isolation ON interview_question_sets
          USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
          WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
    """)


def downgrade() -> None:
    op.execute("DROP TABLE interview_question_sets")
