"""hearing_decision.revision: a concurrency token that changes on every write (DIAAT-562, DIAAT-539).

``hearing_decision.version`` is the number of the newest version row. A save batched into the newest version (DA-12) does
not add a row, so the number did not change and a second tab that had read before that save was not refused. ``revision``
goes up by one on every write, a batched save included, and is the token the routes send and compare (the document's
``version``). It starts as the current ``version`` of each existing row, so a token a client already holds stays valid.

Adds one column with a default; nothing else changes, so the previous release's pods are unaffected while this one rolls
out (they never read it). The downgrade drops the column.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-20
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0034"
down_revision = "0033"
branch_labels = None
depends_on = None

DECISION = "hearing_decision"


def upgrade() -> None:
    with op.batch_alter_table(DECISION) as batch:
        batch.add_column(sa.Column("revision", sa.Integer(), nullable=False, server_default="1"))
    op.execute(f"UPDATE {DECISION} SET revision = version")


def downgrade() -> None:
    with op.batch_alter_table(DECISION) as batch:
        batch.drop_column("revision")
