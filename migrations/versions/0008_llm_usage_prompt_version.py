"""prompt fingerprint on each model call

Additive and nullable: safe to apply while the old code is still running (it simply leaves the column empty),
and existing rows are not touched.

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-31 12:00:00
"""
from alembic import op
import sqlalchemy as sa


revision = '0008'
down_revision = '0007'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('llm_usage', sa.Column('prompt_version', sa.String(length=16), nullable=True))


def downgrade():
    op.drop_column('llm_usage', 'prompt_version')
