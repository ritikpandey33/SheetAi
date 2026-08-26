"""Add sheets.format_rules — presentation, stored as rules rather than cells.

Formatting is not in the data, so it needs somewhere of its own. It is kept as
a list of RULES ("rows where Amount > 1000 are yellow", "A1:D1 is bold"), never
as per-cell styling.

That is forced by the renderer: the grid paints ~50 rows at a time and repaints
as you scroll, so a per-cell format would have to be stored for every one of a
100k-row sheet and re-sent with every band. A rule is a few bytes and is simply
re-evaluated against whatever rows are on screen — the same reason a delta
stores the SQL statement instead of the 100k values it produces.

Revision ID: e7b2c9d15f30
Revises: d3f9c1b7a204
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "e7b2c9d15f30"
down_revision: Union[str, Sequence[str], None] = "d3f9c1b7a204"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "sheets",
        sa.Column(
            "format_rules",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )


def downgrade() -> None:
    op.drop_column("sheets", "format_rules")
