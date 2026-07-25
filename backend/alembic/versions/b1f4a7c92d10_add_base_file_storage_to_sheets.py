"""add base-file storage columns to sheets (Slice 1)

Introduces the columnar base-file path alongside the legacy JSONB blob.
`storage_mode` defaults to 'blob' so every EXISTING sheet keeps its current
behavior; only new base-file imports set 'base_file'.

Also relaxes sheets.sheet_data to NULLable: base-file sheets deliberately have
no whole-document JSON (building one is exactly what killed 100k-row imports).

Revision ID: b1f4a7c92d10
Revises: 0c68f99a9ae1
Create Date: 2026-07-22

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'b1f4a7c92d10'
down_revision: Union[str, Sequence[str], None] = '0c68f99a9ae1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'sheets',
        sa.Column('storage_mode', sa.String(), nullable=False, server_default='blob'),
    )
    op.add_column('sheets', sa.Column('base_file_url', sa.String(), nullable=True))
    op.add_column('sheets', sa.Column('base_row_count', sa.Integer(), nullable=True))
    op.add_column(
        'sheets',
        sa.Column('base_col_schema', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    # Base-file sheets carry no document blob.
    op.alter_column('sheets', 'sheet_data', existing_type=postgresql.JSONB(), nullable=True)


def downgrade() -> None:
    """Downgrade schema."""
    # Blob-mode sheets always have sheet_data, but base-file sheets do not —
    # they must go before the column can be NOT NULL again.
    op.execute("DELETE FROM sheets WHERE storage_mode = 'base_file'")
    op.alter_column('sheets', 'sheet_data', existing_type=postgresql.JSONB(), nullable=False)
    op.drop_column('sheets', 'base_col_schema')
    op.drop_column('sheets', 'base_row_count')
    op.drop_column('sheets', 'base_file_url')
    op.drop_column('sheets', 'storage_mode')
