"""audit_hardening_constraints

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-16 04:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0004'
down_revision: Union[str, Sequence[str], None] = '0003'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Apply E6/E8 schema constraints, version FKs, idempotency keys, and PostgreSQL GiST/vector."""
    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.create_index('ix_products_active_version_id', ['active_version_id'], unique=False)
        batch_op.create_index('ix_products_draft_version_id', ['draft_version_id'], unique=False)
        batch_op.create_foreign_key(
            'fk_products_active_version_id',
            'product_versions',
            ['active_version_id'],
            ['id'],
            ondelete='SET NULL',
        )
        batch_op.create_foreign_key(
            'fk_products_draft_version_id',
            'product_versions',
            ['draft_version_id'],
            ['id'],
            ondelete='SET NULL',
        )

    with op.batch_alter_table('product_images', schema=None) as batch_op:
        batch_op.create_foreign_key(
            'fk_product_images_version_id',
            'product_versions',
            ['version_id'],
            ['id'],
            ondelete='SET NULL',
        )

    with op.batch_alter_table('carts', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_carts_valid_status',
            "status IN ('active', 'converting', 'converted', 'abandoned')",
        )
        batch_op.create_index(
            'uq_carts_user_active',
            ['user_id'],
            unique=True,
            sqlite_where=sa.text("user_id IS NOT NULL AND status = 'active'"),
            postgresql_where=sa.text("user_id IS NOT NULL AND status = 'active'"),
        )

    with op.batch_alter_table('orders', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_orders_valid_status',
            "status IN ('pending', 'confirmed', 'preparing', 'shipped', 'delivered', 'cancelled')",
        )
        batch_op.create_check_constraint(
            'ck_orders_valid_payment_status',
            "payment_status IN ('simulated_paid', 'pay_on_pickup', 'pending', 'paid', 'failed', 'refunded')",
        )

    with op.batch_alter_table('reservations', schema=None) as batch_op:
        batch_op.add_column(sa.Column('idempotency_key', sa.String(length=128), nullable=True))
        batch_op.create_check_constraint(
            'ck_reservations_valid_status',
            "status IN ('active', 'expired', 'converted', 'cancelled', 'completed')",
        )
        batch_op.create_index('ix_reservations_status_expires', ['status', 'expires_at'], unique=False)
        batch_op.create_index('ix_reservations_product_status', ['product_id', 'status'], unique=False)
        batch_op.create_index('uq_reservations_idempotency_key', ['idempotency_key'], unique=True)

    with op.batch_alter_table('deliveries', schema=None) as batch_op:
        batch_op.add_column(sa.Column('idempotency_key', sa.String(length=128), nullable=True))
        batch_op.create_check_constraint(
            'ck_deliveries_valid_status',
            "status IN ('scheduled', 'rescheduled', 'in_transit', 'delivered', 'cancelled')",
        )
        batch_op.create_index('uq_deliveries_idempotency_key', ['idempotency_key'], unique=True)

    with op.batch_alter_table('exchange_requests', schema=None) as batch_op:
        batch_op.add_column(sa.Column('idempotency_key', sa.String(length=128), nullable=True))
        batch_op.create_check_constraint(
            'ck_exchange_requests_valid_status',
            "status IN ('open', 'in_review', 'approved', 'rejected', 'completed', 'cancelled')",
        )
        batch_op.create_index('uq_exchange_requests_idempotency_key', ['idempotency_key'], unique=True)

    with op.batch_alter_table('candidates', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_candidates_valid_status',
            "status IN ('forwarded_to_hr', 'talent_bank', 'interviewing', 'hired', 'rejected')",
        )

    with op.batch_alter_table('campaigns', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_campaigns_valid_status',
            "status IN ('prepared', 'scheduled', 'sent', 'cancelled')",
        )

    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_conversations_valid_status',
            "status IN ('active', 'escalated', 'closed', 'archived')",
        )

    with op.batch_alter_table('human_handoffs', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_human_handoffs_valid_priority',
            "priority IN ('low', 'medium', 'high', 'urgent')",
        )
        batch_op.create_check_constraint(
            'ck_human_handoffs_valid_status',
            "status IN ('pending', 'in_progress', 'resolved')",
        )
        batch_op.create_index(
            'ix_human_handoffs_status_priority_created',
            ['status', 'priority', 'created_at'],
            unique=False,
        )

    with op.batch_alter_table('notification_dispatch_logs', schema=None) as batch_op:
        batch_op.create_check_constraint(
            'ck_dispatch_logs_valid_status',
            "status IN ('sent', 'failed', 'logged_only', 'pending_retry')",
        )
        batch_op.create_index(
            'ix_dispatch_logs_event_created',
            ['event_type', 'created_at'],
            unique=False,
        )

    if op.get_bind().dialect.name == 'postgresql':
        op.execute('CREATE EXTENSION IF NOT EXISTS btree_gist')
        op.execute('CREATE EXTENSION IF NOT EXISTS vector')
        op.execute(
            "ALTER TABLE deliveries "
            "ADD CONSTRAINT ex_deliveries_no_active_overlap "
            "EXCLUDE USING gist (tstzrange(scheduled_start, scheduled_end, '[)') WITH &&) "
            "WHERE (status IN ('scheduled', 'rescheduled', 'in_transit'))"
        )
        op.execute('ALTER TABLE products ADD COLUMN IF NOT EXISTS embedding_vec vector')


def downgrade() -> None:
    """Revert E6/E8 constraints, version FKs, idempotency keys, and PostgreSQL extensions."""
    if op.get_bind().dialect.name == 'postgresql':
        op.execute('ALTER TABLE products DROP COLUMN IF EXISTS embedding_vec')
        op.execute('ALTER TABLE deliveries DROP CONSTRAINT IF EXISTS ex_deliveries_no_active_overlap')

    with op.batch_alter_table('notification_dispatch_logs', schema=None) as batch_op:
        batch_op.drop_index('ix_dispatch_logs_event_created')
        batch_op.drop_constraint('ck_dispatch_logs_valid_status', type_='check')

    with op.batch_alter_table('human_handoffs', schema=None) as batch_op:
        batch_op.drop_index('ix_human_handoffs_status_priority_created')
        batch_op.drop_constraint('ck_human_handoffs_valid_status', type_='check')
        batch_op.drop_constraint('ck_human_handoffs_valid_priority', type_='check')

    with op.batch_alter_table('conversations', schema=None) as batch_op:
        batch_op.drop_constraint('ck_conversations_valid_status', type_='check')

    with op.batch_alter_table('campaigns', schema=None) as batch_op:
        batch_op.drop_constraint('ck_campaigns_valid_status', type_='check')

    with op.batch_alter_table('candidates', schema=None) as batch_op:
        batch_op.drop_constraint('ck_candidates_valid_status', type_='check')

    with op.batch_alter_table('exchange_requests', schema=None) as batch_op:
        batch_op.drop_index('uq_exchange_requests_idempotency_key')
        batch_op.drop_constraint('ck_exchange_requests_valid_status', type_='check')
        batch_op.drop_column('idempotency_key')

    with op.batch_alter_table('deliveries', schema=None) as batch_op:
        batch_op.drop_index('uq_deliveries_idempotency_key')
        batch_op.drop_constraint('ck_deliveries_valid_status', type_='check')
        batch_op.drop_column('idempotency_key')

    with op.batch_alter_table('reservations', schema=None) as batch_op:
        batch_op.drop_index('uq_reservations_idempotency_key')
        batch_op.drop_index('ix_reservations_product_status')
        batch_op.drop_index('ix_reservations_status_expires')
        batch_op.drop_constraint('ck_reservations_valid_status', type_='check')
        batch_op.drop_column('idempotency_key')

    with op.batch_alter_table('orders', schema=None) as batch_op:
        batch_op.drop_constraint('ck_orders_valid_payment_status', type_='check')
        batch_op.drop_constraint('ck_orders_valid_status', type_='check')

    with op.batch_alter_table('carts', schema=None) as batch_op:
        batch_op.drop_index(
            'uq_carts_user_active',
            sqlite_where=sa.text("user_id IS NOT NULL AND status = 'active'"),
            postgresql_where=sa.text("user_id IS NOT NULL AND status = 'active'"),
        )
        batch_op.drop_constraint('ck_carts_valid_status', type_='check')

    with op.batch_alter_table('product_images', schema=None) as batch_op:
        batch_op.drop_constraint('fk_product_images_version_id', type_='foreignkey')

    with op.batch_alter_table('products', schema=None) as batch_op:
        batch_op.drop_constraint('fk_products_draft_version_id', type_='foreignkey')
        batch_op.drop_constraint('fk_products_active_version_id', type_='foreignkey')
        batch_op.drop_index('ix_products_draft_version_id')
        batch_op.drop_index('ix_products_active_version_id')
