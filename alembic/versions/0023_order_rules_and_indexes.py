"""order_rules_and_indexes

O banco passa a recusar total que nao fecha, desconto negativo, cupom acima de 100% e o mesmo
pagamento em dois pedidos. E indices para o relatorio por data e as buscas por pedido.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-25 23:50:00.000000

"""
from __future__ import annotations

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "0023"
down_revision: Union[str, Sequence[str], None] = "0022"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_CHECKS = (
    ("orders", "ck_orders_discount_non_negative", "discount_amount >= 0"),
    (
        "orders",
        "ck_orders_total_adds_up",
        "ABS(total_amount - (subtotal + shipping_fee - discount_amount)) < 0.005",
    ),
    ("coupons", "ck_coupons_percent_up_to_100", "kind <> 'percent' OR value <= 100"),
)
_INDEXES = (
    ("ix_orders_created_at", "orders", ["created_at"], False),
    ("ix_product_reviews_order_id", "product_reviews", ["order_id"], False),
    ("ix_coupons_user_id", "coupons", ["user_id"], False),
    ("ix_ai_jobs_version_id", "ai_jobs", ["version_id"], False),
    ("uq_payment_tx_provider_payment", "payment_transactions", ["provider", "provider_payment_id"], True),
)


def upgrade() -> None:
    is_sqlite = op.get_bind().dialect.name == "sqlite"
    for table, name, rule in _CHECKS:
        if is_sqlite:
            with op.batch_alter_table(table) as batch:
                batch.create_check_constraint(name, rule)
        else:
            # Vale para tudo que for gravado daqui em diante, sem travar a loja por um pedido antigo
            op.create_check_constraint(name, table, rule, postgresql_not_valid=True)
    for name, table, columns, unique in _INDEXES:
        op.create_index(name, table, columns, unique=unique)


def downgrade() -> None:
    for name, table, _columns, _unique in reversed(_INDEXES):
        op.drop_index(name, table_name=table)
    for table, name, _rule in reversed(_CHECKS):
        if op.get_bind().dialect.name == "sqlite":
            with op.batch_alter_table(table) as batch:
                batch.drop_constraint(name, type_="check")
        else:
            op.drop_constraint(name, table, type_="check")
