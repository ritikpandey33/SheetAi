"""Drop blob storage: sheets.sheet_data, sheets.storage_mode, sheet_versions.

Every sheet is now a Parquet base file plus a delta log (decisions.md D22). The
legacy whole-document JSONB blob had a second read path, a second write path,
and could not be queried with SQL — so once writes became generated SQL the AI
could not edit those sheets at all.

This migration also DELETES existing sheet rows. Every sheet predating it was
either a blob sheet (whose data lived in the column being dropped, so it would
survive only as an unreadable stub) or a base-file sheet from development. The
user confirmed all of it was test data.

`sheet_versions` goes with it: it snapshotted `sheet_data`, so it is meaningless
without it. Undo on a base-file sheet is `delta_log.revert_last_batch` — drop
the last batch and replay — which needs no snapshot at all.

Revision ID: d3f9c1b7a204
Revises: c2a5e8b41f37
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "d3f9c1b7a204"
down_revision: Union[str, Sequence[str], None] = "c2a5e8b41f37"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ── Data, children first: no FK carries ON DELETE CASCADE ──
    # chat_messages -> chat_sessions -> sheets, and sheet_deltas -> sheets.
    op.execute("DELETE FROM sheet_versions")
    op.execute("DELETE FROM exports")
    # ALL chat history goes: sheet sessions referenced sheets that are being
    # deleted, and `type='analytics'` sessions referenced a page that no longer
    # exists. Leaving either behind would be conversations about nothing.
    op.execute("DELETE FROM chat_messages")
    op.execute("DELETE FROM chat_sessions")
    op.execute("DELETE FROM sheet_deltas")
    op.execute("DELETE FROM sheets")
    op.execute("DELETE FROM files")
    # users and projects are KEPT — the login still works and there is
    # somewhere to upload into.

    # ── Schema ──
    op.drop_table("sheet_versions")
    op.drop_column("sheets", "sheet_data")
    op.drop_column("sheets", "storage_mode")


def downgrade() -> None:
    """Restores the COLUMNS, not the data. The blob content is gone for good —
    it was deleted above, and nothing else ever held a copy."""
    op.add_column(
        "sheets",
        sa.Column(
            "storage_mode",
            sa.String(),
            nullable=False,
            server_default="base_file",
        ),
    )
    op.add_column(
        "sheets", sa.Column("sheet_data", postgresql.JSONB(), nullable=True)
    )
    op.create_table(
        "sheet_versions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "sheet_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("sheets.id"),
            index=True,
        ),
        sa.Column(
            "message_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("chat_messages.id"),
            nullable=True,
        ),
        sa.Column("sheet_data", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
    )
