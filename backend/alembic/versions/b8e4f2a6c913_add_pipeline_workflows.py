"""pipeline workflows - a file arrives, is staged, checked, and landed

Revision ID: b8e4f2a6c913
Revises: a7d3e51c86f4
Create Date: 2026-10-01
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b8e4f2a6c913"
down_revision = "a7d3e51c86f4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every existing workflow is a saved list of steps, which is what 'replay'
    # means, so the server defaults are also the correct backfill.
    op.add_column("workflows", sa.Column(
        "kind", sa.String(), nullable=False, server_default="replay"))
    op.add_column("workflows", sa.Column(
        "rules", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))
    op.add_column("workflows", sa.Column(
        "targets", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")))
    op.add_column("workflows", sa.Column(
        "auto_land", sa.Boolean(), nullable=False, server_default=sa.text("false")))

    op.add_column("sheets", sa.Column(
        "hidden", sa.Boolean(), nullable=False, server_default=sa.text("false")))

    op.create_table(
        "workflow_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("workflow_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("workflows.id"), nullable=False, index=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id"), index=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("source_filename", sa.String(), nullable=True),
        # Provenance only, deliberately NOT a foreign key: the staging sheet is
        # purged with its project, and that must neither be blocked by a run's
        # history nor delete it.
        sa.Column("staging_sheet_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("report", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'{}'::jsonb")),
        sa.Column("landed", postgresql.JSONB(), nullable=False,
                  server_default=sa.text("'[]'::jsonb")),
        sa.Column("error", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("workflow_runs")
    op.drop_column("sheets", "hidden")
    op.drop_column("workflows", "auto_land")
    op.drop_column("workflows", "targets")
    op.drop_column("workflows", "rules")
    op.drop_column("workflows", "kind")
