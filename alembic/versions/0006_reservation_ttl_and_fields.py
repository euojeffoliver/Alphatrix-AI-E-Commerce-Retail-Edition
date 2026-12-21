"""reservation_ttl_and_fields

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-16 11:30:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "0005"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add configurable reservation timeout in minutes and customer/order fields on reservations."""
    with op.batch_alter_table("store_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "reservation_ttl_minutes",
                sa.Integer(),
                server_default="5",
                nullable=False,
            )
        )
        batch_op.create_check_constraint(
            "ck_store_settings_reservation_ttl",
            "reservation_ttl_minutes >= 1 AND reservation_ttl_minutes <= 1440",
        )

    with op.batch_alter_table("reservations", schema=None) as batch_op:
        batch_op.add_column(sa.Column("customer_name", sa.String(length=160), nullable=True))
        batch_op.add_column(sa.Column("customer_phone", sa.String(length=32), nullable=True))
        batch_op.add_column(sa.Column("payment_method", sa.String(length=48), nullable=True))
        batch_op.add_column(sa.Column("order_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            "fk_reservations_order_id",
            "orders",
            ["order_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch_op.create_index("ix_reservations_customer_phone", ["customer_phone"], unique=False)
        batch_op.create_index("ix_reservations_order_id", ["order_id"], unique=False)


def downgrade() -> None:
    """Drop reservation timeout and extended customer/order reservation fields."""
    with op.batch_alter_table("reservations", schema=None) as batch_op:
        batch_op.drop_index("ix_reservations_order_id")
        batch_op.drop_index("ix_reservations_customer_phone")
        batch_op.drop_constraint("fk_reservations_order_id", type_="foreignkey")
        batch_op.drop_column("order_id")
        batch_op.drop_column("payment_method")
        batch_op.drop_column("customer_phone")
        batch_op.drop_column("customer_name")

    with op.batch_alter_table("store_settings", schema=None) as batch_op:
        batch_op.drop_constraint("ck_store_settings_reservation_ttl", type_="check")
        batch_op.drop_column("reservation_ttl_minutes")
