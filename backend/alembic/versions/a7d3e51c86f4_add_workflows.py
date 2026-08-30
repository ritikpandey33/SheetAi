"""add workflows - saved, replayable cleaning sequences

Revision ID: a7d3e51c86f4
Revises: f4a1c8e93b62
Create Date: 2026-08-30
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "a7d3e51c86f4"
down_revision = "f4a1c8e93b62"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "workflows",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"),
                  index=True),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("description", sa.String(), nullable=True),
        sa.Column("steps", postgresql.JSONB(), nullable=False),
        # Provenance only, deliberately NOT a foreign key: deleting the sheet a
        # workflow was built from must not delete the workflow.
        sa.Column("source_sheet_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("source_sheet_name", sa.String(), nullable=True),
        sa.Column("run_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    op.drop_table("workflows")
