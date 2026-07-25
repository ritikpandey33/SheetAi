"""add sheet_deltas (Slice 2: append-only delta log)

The writable half of the base-file truth model. Base Parquet is immutable;
edits are deltas replayed on top of it. `batch_id` groups one operation for
undo; `seq` defines replay order per sheet.

Revision ID: c2a5e8b41f37
Revises: b1f4a7c92d10
Create Date: 2026-07-23

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'c2a5e8b41f37'
down_revision: Union[str, Sequence[str], None] = 'b1f4a7c92d10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'sheet_deltas',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('sheet_id', sa.UUID(), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('batch_id', sa.UUID(), nullable=False),
        sa.Column('op', sa.String(), nullable=False),
        sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('summary', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(['sheet_id'], ['sheets.id'], ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_sheet_deltas_sheet_id'), 'sheet_deltas', ['sheet_id'], unique=False)
    # Replay + "latest batch" queries both hit (sheet_id, seq).
    op.create_index('ix_sheet_deltas_sheet_seq', 'sheet_deltas', ['sheet_id', 'seq'], unique=False)


def downgrade() -> None:
    op.drop_index('ix_sheet_deltas_sheet_seq', table_name='sheet_deltas')
    op.drop_index(op.f('ix_sheet_deltas_sheet_id'), table_name='sheet_deltas')
    op.drop_table('sheet_deltas')
