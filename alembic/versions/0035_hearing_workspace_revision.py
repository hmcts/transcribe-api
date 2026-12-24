"""hearing.workspace_revision: the revision a hearing's next workspace starts at (DIAAT-554, D30).

A judge can clear a hearing's workspace (the row goes) and save again (a new row). The new row started at revision 0 as
the old one had, so a second tab still holding the old revision 0 was not refused and wrote over the new notes. A clear
now leaves the cleared revision plus one here, and the next first save starts from it.

Adds one column with a default; nothing else changes, so the previous release's pods are unaffected while this one rolls
out (they never read it, and a hearing they make gets 0). The downgrade drops the column.

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-24
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0035"
down_revision = "0034"
branch_labels = None
depends_on = None

HEARING = "hearing"


def upgrade() -> None:
    with op.batch_alter_table(HEARING) as batch:
        batch.add_column(sa.Column("workspace_revision", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    with op.batch_alter_table(HEARING) as batch:
        batch.drop_column("workspace_revision")
