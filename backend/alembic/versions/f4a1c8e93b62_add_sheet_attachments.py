"""add sheet_attachments — a second queryable table per sheet

Revision ID: f4a1c8e93b62
Revises: e7b2c9d15f30
Create Date: 2026-08-29
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "f4a1c8e93b62"
down_revision = "e7b2c9d15f30"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "sheet_attachments",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "sheet_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sheets.id"),
            nullable=False,
            index=True,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id")),
        sa.Column("table_name", sa.String(), nullable=False),
        sa.Column("original_filename", sa.String(), nullable=False),
        sa.Column("base_file_url", sa.String(), nullable=False),
        sa.Column("col_schema", postgresql.JSONB(), nullable=True),
        sa.Column("row_count", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
    # One name per sheet. A collision would silently shadow one table with
    # another and the model would join against the wrong data.
    op.create_unique_constraint(
        "uq_sheet_attachment_name", "sheet_attachments", ["sheet_id", "table_name"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_sheet_attachment_name", "sheet_attachments", type_="unique")
    op.drop_table("sheet_attachments")
