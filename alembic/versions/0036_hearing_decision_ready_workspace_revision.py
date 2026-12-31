"""hearing_decision.ready_workspace_revision: the workspace revision the last ready mark checked (DIAAT-542).

The hearing list reads a ready decision as drafting when the hearing's workspace has been saved since the ready mark. It
compared times, and a workspace save gives its time before it commits: a save that overlapped a ready mark could carry an
earlier time than the mark and go unseen. The mark now records the workspace revision it checked, given in the save's own
write, and the list compares revisions.

Adds one nullable column; nothing else changes, so the previous release's pods are unaffected while this one rolls out
(they never read it, and a decision they mark ready has none, which the list reads by the times as before). Existing rows
get none for the same reason. The downgrade drops the column.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-30
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0036"
down_revision = "0035"
branch_labels = None
depends_on = None

HEARING_DECISION = "hearing_decision"


def upgrade() -> None:
    with op.batch_alter_table(HEARING_DECISION) as batch:
        batch.add_column(sa.Column("ready_workspace_revision", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(HEARING_DECISION) as batch:
        batch.drop_column("ready_workspace_revision")
