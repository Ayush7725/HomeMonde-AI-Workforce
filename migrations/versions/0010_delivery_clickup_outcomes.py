"""brief deliveries, ClickUp tasks and decision outcomes

Only adds new tables, so it is safe on a live database and old code keeps working next to it.

Revision ID: 0010
Revises: 0009
Create Date: 2026-11-02 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0010'
down_revision = '0009'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('deliveries',
                    sa.Column('id', sa.Integer(), nullable=False),
                    sa.Column('tenant_id', sa.String(length=64), nullable=False),
                    sa.Column('report_id', sa.String(length=40), nullable=False),
                    sa.Column('channel', sa.String(length=64), nullable=False),
                    sa.Column('kind', sa.String(length=16), nullable=False),
                    sa.Column('recipient_key', sa.String(length=64), nullable=False),
                    sa.Column('recipient', sa.String(length=254), nullable=False),
                    sa.Column('status', sa.String(length=20), nullable=False),
                    sa.Column('attempts', sa.Integer(), nullable=False),
                    sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
                    sa.Column('attempted_at', sa.DateTime(), nullable=True),
                    sa.Column('sent_at', sa.DateTime(), nullable=True),
                    sa.Column('external_ref', sa.String(length=200), nullable=False),
                    sa.Column('last_error', sa.Text(), nullable=False),
                    sa.Column('created_at', sa.DateTime(), nullable=False),
                    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id']),
                    sa.ForeignKeyConstraint(['tenant_id', 'report_id'], ['reports.tenant_id', 'reports.id']),
                    sa.PrimaryKeyConstraint('id'),
                    sa.UniqueConstraint('tenant_id', 'report_id', 'channel', 'recipient_key', name='uq_delivery'))
    op.create_index('ix_delivery_tenant_status', 'deliveries', ['tenant_id', 'status'])

    op.create_table('clickup_tasks',
                    sa.Column('id', sa.Integer(), nullable=False),
                    sa.Column('tenant_id', sa.String(length=64), nullable=False),
                    sa.Column('idempotency_key', sa.String(length=120), nullable=False),
                    sa.Column('purpose', sa.String(length=16), nullable=False),
                    sa.Column('work_id', sa.String(length=40), nullable=False),
                    sa.Column('approval_id', sa.String(length=40), nullable=True),
                    sa.Column('action_record_id', sa.Integer(), nullable=True),
                    sa.Column('list_id', sa.String(length=64), nullable=False),
                    sa.Column('state', sa.String(length=20), nullable=False),
                    sa.Column('task_id', sa.String(length=64), nullable=False),
                    sa.Column('url', sa.String(length=300), nullable=False),
                    sa.Column('status', sa.String(length=64), nullable=False),
                    sa.Column('status_type', sa.String(length=20), nullable=False),
                    sa.Column('closed_at', sa.DateTime(), nullable=True),
                    sa.Column('attempts', sa.Integer(), nullable=False),
                    sa.Column('attempted_at', sa.DateTime(), nullable=True),
                    sa.Column('next_attempt_at', sa.DateTime(), nullable=True),
                    sa.Column('polled_at', sa.DateTime(), nullable=True),
                    sa.Column('last_error', sa.Text(), nullable=False),
                    sa.Column('created_at', sa.DateTime(), nullable=False),
                    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id']),
                    sa.ForeignKeyConstraint(['action_record_id'], ['actions.id']),
                    sa.ForeignKeyConstraint(['tenant_id', 'work_id'], ['work_items.tenant_id', 'work_items.id']),
                    sa.ForeignKeyConstraint(['tenant_id', 'approval_id'], ['approvals.tenant_id', 'approvals.id']),
                    sa.PrimaryKeyConstraint('id'),
                    sa.UniqueConstraint('idempotency_key'))
    op.create_index('ix_clickup_tenant_state', 'clickup_tasks', ['tenant_id', 'state'])
    op.create_index('ix_clickup_tenant_approval', 'clickup_tasks', ['tenant_id', 'approval_id'])

    op.create_table('decision_outcomes',
                    sa.Column('tenant_id', sa.String(length=64), nullable=False),
                    sa.Column('approval_id', sa.String(length=40), nullable=False),
                    sa.Column('work_id', sa.String(length=40), nullable=False),
                    sa.Column('status', sa.String(length=16), nullable=False),
                    sa.Column('basis', sa.Text(), nullable=False),
                    sa.Column('clickup_status', sa.String(length=64), nullable=False),
                    sa.Column('clickup_closed_at', sa.DateTime(), nullable=True),
                    sa.Column('checked_at', sa.DateTime(), nullable=False),
                    sa.Column('settled_at', sa.DateTime(), nullable=True),
                    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id']),
                    sa.ForeignKeyConstraint(['tenant_id', 'approval_id'], ['approvals.tenant_id', 'approvals.id']),
                    sa.PrimaryKeyConstraint('tenant_id', 'approval_id'))
    op.create_index('ix_decision_outcome_status', 'decision_outcomes', ['tenant_id', 'status'])


def downgrade():
    op.drop_index('ix_decision_outcome_status', table_name='decision_outcomes')
    op.drop_table('decision_outcomes')
    op.drop_index('ix_clickup_tenant_approval', table_name='clickup_tasks')
    op.drop_index('ix_clickup_tenant_state', table_name='clickup_tasks')
    op.drop_table('clickup_tasks')
    op.drop_index('ix_delivery_tenant_status', table_name='deliveries')
    op.drop_table('deliveries')
