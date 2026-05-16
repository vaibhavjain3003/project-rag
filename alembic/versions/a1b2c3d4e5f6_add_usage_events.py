"""add_usage_events

Revision ID: a1b2c3d4e5f6
Revises: 2985d7fcd411
Create Date: 2026-05-13 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 'a1b2c3d4e5f6'
down_revision: Union[str, None] = '2985d7fcd411'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'usage_events',
        sa.Column('id', postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            'tenant_id',
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey('tenants.id', ondelete='CASCADE'),
            nullable=False,
        ),
        sa.Column('event_type', sa.String(50), nullable=False),
        sa.Column('model', sa.String(100), nullable=True),
        sa.Column('input_tokens', sa.Integer(), default=0, nullable=False),
        sa.Column('output_tokens', sa.Integer(), default=0, nullable=False),
        sa.Column('cost_microdollars', sa.BigInteger(), default=0, nullable=False),
        sa.Column('document_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
    )
    # Indexes for common query patterns (billing aggregation, per-tenant dashboards)
    op.create_index('ix_usage_events_tenant_id',   'usage_events', ['tenant_id'])
    op.create_index('ix_usage_events_event_type',  'usage_events', ['event_type'])
    op.create_index('ix_usage_events_created_at',  'usage_events', ['created_at'])
    op.create_index('ix_usage_events_document_id', 'usage_events', ['document_id'])


def downgrade() -> None:
    op.drop_index('ix_usage_events_document_id', table_name='usage_events')
    op.drop_index('ix_usage_events_created_at',  table_name='usage_events')
    op.drop_index('ix_usage_events_event_type',  table_name='usage_events')
    op.drop_index('ix_usage_events_tenant_id',   table_name='usage_events')
    op.drop_table('usage_events')
