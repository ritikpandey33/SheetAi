"""An email is recorded once PER WORKFLOW that receives it.

One sender can be on several workflows, in one account or in several, and each
of them gets its own copy of the message with its own decision per attachment.
`message_id` alone can therefore no longer be unique; the pair is.

Revision ID: a3e8d5b1c704
Revises: d9a2c4e6b175
"""
from alembic import op

revision = "a3e8d5b1c704"
down_revision = "d9a2c4e6b175"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_constraint("inbound_messages_message_id_key", "inbound_messages", type_="unique")
    op.create_index("ix_inbound_messages_message_id", "inbound_messages", ["message_id"])
    op.create_unique_constraint(
        "uq_inbound_message_per_workflow", "inbound_messages", ["message_id", "workflow_id"]
    )


def downgrade() -> None:
    op.drop_constraint("uq_inbound_message_per_workflow", "inbound_messages", type_="unique")
    op.drop_index("ix_inbound_messages_message_id", "inbound_messages")
    op.create_unique_constraint(
        "inbound_messages_message_id_key", "inbound_messages", ["message_id"]
    )
