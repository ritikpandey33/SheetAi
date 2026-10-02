"""workflows.source - what a pipeline is told about the files it receives

Revision ID: c5d7a1e3f820
Revises: b8e4f2a6c913
Create Date: 2026-10-02
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "c5d7a1e3f820"
down_revision = "b8e4f2a6c913"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # {instructions: "..."} today. Kept as JSONB because intake settings (an
    # email address, allowed senders) belong in the same place later.
    op.add_column("workflows", sa.Column(
        "source", postgresql.JSONB(), nullable=False, server_default=sa.text("'{}'::jsonb")))


def downgrade() -> None:
    op.drop_column("workflows", "source")
