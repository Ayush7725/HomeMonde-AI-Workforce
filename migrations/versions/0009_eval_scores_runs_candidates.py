"""AI-quality scores per scenario, a summary per run, and the queue of golden-set candidates

Additive and nullable: safe to apply while the old code is still running, and existing rows are not touched.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-02 12:00:00
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision = '0009'
down_revision = '0008'
branch_labels = None
depends_on = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(), 'postgresql')


def upgrade():
    op.add_column('eval_results', sa.Column('prompt_version', sa.String(length=200), nullable=True))
    op.add_column('eval_results', sa.Column('tier', sa.String(length=60), nullable=True))
    op.add_column('eval_results', sa.Column('scores', JSON_TYPE, nullable=True))
    op.create_table('eval_runs',
                    sa.Column('tenant_id', sa.String(length=64), nullable=False),
                    sa.Column('run_id', sa.String(length=40), nullable=False),
                    sa.Column('strong_model', sa.String(length=150), nullable=False),
                    sa.Column('cheap_model', sa.String(length=150), nullable=False),
                    sa.Column('judge_model', sa.String(length=150), nullable=True),
                    sa.Column('summary', JSON_TYPE, nullable=False),
                    sa.Column('gate', JSON_TYPE, nullable=True),
                    sa.Column('created_at', sa.DateTime(), nullable=False),
                    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id']),
                    sa.PrimaryKeyConstraint('tenant_id', 'run_id'))
    op.create_table('eval_candidates',
                    sa.Column('id', sa.Integer(), nullable=False),
                    sa.Column('tenant_id', sa.String(length=64), nullable=False),
                    sa.Column('work_id', sa.String(length=40), nullable=False),
                    sa.Column('scenario_id', sa.String(length=100), nullable=False),
                    sa.Column('employee', sa.String(length=64), nullable=False),
                    sa.Column('source', sa.String(length=10), nullable=False),
                    sa.Column('note', sa.Text(), nullable=False),
                    sa.Column('draft', sa.Text(), nullable=False),
                    sa.Column('status', sa.String(length=10), nullable=False),
                    sa.Column('created_at', sa.DateTime(), nullable=False),
                    sa.ForeignKeyConstraint(['tenant_id'], ['tenants.id']),
                    sa.ForeignKeyConstraint(['tenant_id', 'work_id'], ['work_items.tenant_id', 'work_items.id']),
                    sa.PrimaryKeyConstraint('id'),
                    sa.UniqueConstraint('tenant_id', 'work_id', name='uq_eval_candidate'))


def downgrade():
    op.drop_table('eval_candidates')
    op.drop_table('eval_runs')
    op.drop_column('eval_results', 'scores')
    op.drop_column('eval_results', 'tier')
    op.drop_column('eval_results', 'prompt_version')
