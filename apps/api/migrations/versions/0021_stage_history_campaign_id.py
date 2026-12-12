"""Add campaign_id FK on application_stage_history (ERD §3, FR-A0)

Revision ID: 0021
Revises: 0020
"""

from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE application_stage_history ADD COLUMN campaign_id uuid")
    op.execute(
        "ALTER TABLE application_stage_history"
        " ADD CONSTRAINT application_stage_history_tenant_campaign_fkey"
        " FOREIGN KEY (tenant_id, campaign_id) REFERENCES campaigns (tenant_id, id)"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE application_stage_history"
        " DROP CONSTRAINT application_stage_history_tenant_campaign_fkey"
    )
    op.execute("ALTER TABLE application_stage_history DROP COLUMN campaign_id")
