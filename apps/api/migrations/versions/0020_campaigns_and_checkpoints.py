"""campaigns, campaign_events, campaign_proposals, campaign_id FKs, and LangGraph checkpoints
(ERD §4, §5, §7, FR-A0, ADR-0004)

Revision ID: 0020
Revises: 0019
"""

from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def _force_rls(table: str) -> None:
    # The one policy every tenant table gets (ERD §1), as in 0001.
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(f"""
        CREATE POLICY tenant_isolation ON {table}
          USING (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
          WITH CHECK (tenant_id = NULLIF(current_setting('app.current_tenant_id', true), '')::uuid)
    """)


def upgrade() -> None:
    op.execute("""
        CREATE TABLE campaigns (
          id uuid PRIMARY KEY DEFAULT uuidv7(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          job_id uuid NOT NULL,
          brief text NOT NULL,
          target_count int NOT NULL CHECK (target_count BETWEEN 1 AND 50),
          status text NOT NULL CHECK (status IN (
            'PLANNING', 'EXECUTING', 'REFLECTING', 'AWAITING_DECISION',
            'APPROVED', 'REJECTED', 'FAILED', 'CANCELLED'
          )),
          escalation_reason text,
          error_code text,
          reflection_count int NOT NULL DEFAULT 0 CHECK (reflection_count >= 0),
          revision_count int NOT NULL DEFAULT 0 CHECK (revision_count >= 0),
          cost_cap_usd numeric(8, 2) NOT NULL DEFAULT 2.00 CHECK (cost_cap_usd > 0),
          attempts int NOT NULL DEFAULT 0,
          enqueued_at timestamptz,
          created_by uuid NOT NULL,
          decided_by uuid,
          created_at timestamptz NOT NULL DEFAULT now(),
          checkpoint_at timestamptz,
          finished_at timestamptz,
          updated_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant_id, id),
          FOREIGN KEY (tenant_id, job_id) REFERENCES jobs (tenant_id, id),
          FOREIGN KEY (tenant_id, created_by) REFERENCES users (tenant_id, id),
          FOREIGN KEY (tenant_id, decided_by) REFERENCES users (tenant_id, id)
        )
    """)
    op.execute("""
        CREATE UNIQUE INDEX campaigns_one_active_per_job_idx
          ON campaigns (tenant_id, job_id)
          WHERE status IN ('PLANNING', 'EXECUTING', 'REFLECTING', 'AWAITING_DECISION')
    """)
    op.execute(
        "CREATE INDEX campaigns_tenant_job_created_idx"
        " ON campaigns (tenant_id, job_id, created_at DESC, id DESC)"
    )
    _force_rls("campaigns")

    op.execute("""
        CREATE TABLE campaign_events (
          id uuid PRIMARY KEY DEFAULT uuidv7(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          campaign_id uuid NOT NULL,
          seq int NOT NULL CHECK (seq > 0),
          type text NOT NULL CHECK (type IN (
            'PLAN', 'TOOL_CALL', 'TOOL_RESULT', 'REFLECTION',
            'CHECKPOINT', 'DECISION', 'ERROR'
          )),
          payload jsonb NOT NULL,
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant_id, id),
          UNIQUE (campaign_id, seq),
          FOREIGN KEY (tenant_id, campaign_id) REFERENCES campaigns (tenant_id, id)
        )
    """)
    _force_rls("campaign_events")
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON campaign_events FROM ats_app")

    op.execute("""
        CREATE TABLE campaign_proposals (
          id uuid PRIMARY KEY DEFAULT uuidv7(),
          tenant_id uuid NOT NULL REFERENCES tenants (id),
          campaign_id uuid NOT NULL,
          kind text NOT NULL CHECK (kind IN ('SHORTLIST', 'REDISCOVERY', 'WHAT_IF')),
          application_id uuid,
          candidate_id uuid,
          payload jsonb NOT NULL,
          accepted boolean,
          created_at timestamptz NOT NULL DEFAULT now(),
          UNIQUE (tenant_id, id),
          CHECK (
            (kind = 'SHORTLIST' AND application_id IS NOT NULL AND candidate_id IS NULL)
            OR (kind = 'REDISCOVERY' AND candidate_id IS NOT NULL AND application_id IS NULL)
            OR (kind = 'WHAT_IF' AND application_id IS NULL AND candidate_id IS NULL)
          ),
          FOREIGN KEY (tenant_id, campaign_id) REFERENCES campaigns (tenant_id, id),
          FOREIGN KEY (tenant_id, application_id) REFERENCES applications (tenant_id, id),
          FOREIGN KEY (tenant_id, candidate_id) REFERENCES candidates (tenant_id, id)
        )
    """)
    op.execute(
        "CREATE INDEX campaign_proposals_tenant_campaign_idx"
        " ON campaign_proposals (tenant_id, campaign_id, id)"
    )
    _force_rls("campaign_proposals")

    # Optional composite campaign_id FKs on scoring_runs (ERD §4) and audit_logs (ERD §7).
    op.execute("ALTER TABLE scoring_runs ADD COLUMN campaign_id uuid")
    op.execute(
        "ALTER TABLE scoring_runs ADD CONSTRAINT scoring_runs_tenant_campaign_fkey"
        " FOREIGN KEY (tenant_id, campaign_id) REFERENCES campaigns (tenant_id, id)"
    )
    op.execute("ALTER TABLE audit_logs ADD COLUMN campaign_id uuid")
    op.execute(
        "ALTER TABLE audit_logs ADD CONSTRAINT audit_logs_tenant_campaign_fkey"
        " FOREIGN KEY (tenant_id, campaign_id) REFERENCES campaigns (tenant_id, id)"
    )

    # Pre-create langgraph-checkpoint-postgres tables (schema v0..v9) owned by ats_owner, so
    # runtime workers running as ats_app never call .setup() DDL and ats_app owns 0 tables.
    op.execute("""
        CREATE TABLE checkpoint_migrations (
          v integer PRIMARY KEY
        )
    """)
    op.execute("""
        CREATE TABLE checkpoints (
          thread_id text NOT NULL,
          checkpoint_ns text NOT NULL DEFAULT '',
          checkpoint_id text NOT NULL,
          parent_checkpoint_id text,
          type text,
          checkpoint jsonb NOT NULL,
          metadata jsonb NOT NULL DEFAULT '{}',
          PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
        )
    """)
    op.execute("""
        CREATE TABLE checkpoint_blobs (
          thread_id text NOT NULL,
          checkpoint_ns text NOT NULL DEFAULT '',
          channel text NOT NULL,
          version text NOT NULL,
          type text NOT NULL,
          blob bytea,
          PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
        )
    """)
    op.execute("""
        CREATE TABLE checkpoint_writes (
          thread_id text NOT NULL,
          checkpoint_ns text NOT NULL DEFAULT '',
          checkpoint_id text NOT NULL,
          task_id text NOT NULL,
          idx integer NOT NULL,
          channel text NOT NULL,
          type text,
          blob bytea NOT NULL,
          task_path text NOT NULL DEFAULT '',
          PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
        )
    """)
    op.execute("CREATE INDEX checkpoints_thread_id_idx ON checkpoints (thread_id)")
    op.execute("CREATE INDEX checkpoint_blobs_thread_id_idx ON checkpoint_blobs (thread_id)")
    op.execute("CREATE INDEX checkpoint_writes_thread_id_idx ON checkpoint_writes (thread_id)")
    op.execute(
        "INSERT INTO checkpoint_migrations (v)"
        " VALUES (0), (1), (2), (3), (4), (5), (6), (7), (8), (9)"
    )
    op.execute(
        "GRANT SELECT, INSERT, UPDATE, DELETE ON"
        " checkpoint_migrations, checkpoints, checkpoint_blobs, checkpoint_writes TO ats_app"
    )


def downgrade() -> None:
    op.execute("DROP TABLE checkpoint_writes")
    op.execute("DROP TABLE checkpoint_blobs")
    op.execute("DROP TABLE checkpoints")
    op.execute("DROP TABLE checkpoint_migrations")
    op.execute("ALTER TABLE audit_logs DROP CONSTRAINT audit_logs_tenant_campaign_fkey")
    op.execute("ALTER TABLE audit_logs DROP COLUMN campaign_id")
    op.execute("ALTER TABLE scoring_runs DROP CONSTRAINT scoring_runs_tenant_campaign_fkey")
    op.execute("ALTER TABLE scoring_runs DROP COLUMN campaign_id")
    op.execute("DROP TABLE campaign_proposals")
    op.execute("DROP TABLE campaign_events")
    op.execute("DROP TABLE campaigns")
