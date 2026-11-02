"""row-level security policies on every table holding company rows

No effect on the table owner or a superuser, so this is safe while the system runs. It binds once the application
connects as its own non-owner role with WORKFORCE_RLS=true (docs/SECURITY.md).

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-02 12:30:00
"""
from alembic import op
from sqlalchemy import inspect, text

from workforce.db import apply_rls

revision = '0012'
down_revision = '0011'
branch_labels = None
depends_on = None


def upgrade():
    apply_rls(op.get_bind())


def downgrade():
    conn = op.get_bind()
    if conn.dialect.name != "postgresql":
        return
    insp = inspect(conn)
    for table in insp.get_table_names():
        if any(c["name"] == "tenant_id" for c in insp.get_columns(table)):
            conn.execute(text(f'DROP POLICY IF EXISTS tenant_scope ON "{table}"'))
            conn.execute(text(f'ALTER TABLE "{table}" DISABLE ROW LEVEL SECURITY'))
