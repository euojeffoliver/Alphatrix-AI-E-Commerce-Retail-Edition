"""courier_recipient_event

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-21 09:30:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "0007"
down_revision: Union[str, Sequence[str], None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Allow 'courier' event_type in notification_recipients check constraint."""
    with op.batch_alter_table("notification_recipients", schema=None) as batch_op:
        batch_op.drop_constraint("ck_notification_recipients_event_type", type_="check")
        batch_op.create_check_constraint(
            "ck_notification_recipients_event_type",
            "event_type IN ('sales_reservation', 'exchange', 'delivery_manager', 'human_handoff', 'courier')",
        )


def downgrade() -> None:
    """Restore notification_recipients check constraint without 'courier'."""
    with op.batch_alter_table("notification_recipients", schema=None) as batch_op:
        batch_op.drop_constraint("ck_notification_recipients_event_type", type_="check")
        batch_op.create_check_constraint(
            "ck_notification_recipients_event_type",
            "event_type IN ('sales_reservation', 'exchange', 'delivery_manager', 'human_handoff')",
        )
