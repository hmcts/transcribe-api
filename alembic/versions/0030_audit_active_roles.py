"""audit_log.active_roles: the set of roles that applied to the action (DIAAT-555, D1 (2)).

With the union of roles (``union_roles``) a person who is a Judge and a JurisdictionAdministrator in the
jurisdiction they act in is authorised by one role or the other, according to the route. Every audit row keeps
the jurisdiction (``active_jurisdiction_id``), records the role that authorised the action (``active_role``, as
before: one stored role, which the role history reads) and now records the set of roles that applied
(``active_roles``, a JSON list). With the flag off the set is the one role.

The column is nullable with no default and no index: adding a nullable column is a metadata-only change in
PostgreSQL (``audit_log`` is large and nothing deletes from it), and nothing queries by it. Rows already written
stay NULL, and a reader treats NULL as "the role in ``active_role`` only". The previous release's pods neither
read nor write it, so they keep working while this one rolls out. The downgrade drops the column, which loses
only the set of roles of rows written after the upgrade (``active_role`` stays).

Revision ID: 0030
Revises: 0029
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "0030"
down_revision = "0029"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The model declares none_as_null: no set is SQL NULL, not a JSON null.
    op.add_column("audit_log", sa.Column("active_roles", postgresql.JSONB(none_as_null=True), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("audit_log") as batch:
        batch.drop_column("active_roles")
