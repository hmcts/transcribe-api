"""hearing_decision.ready_workspace_hash: the ready mark the workspace revision was recorded for (DIAAT-542).

``ready_workspace_revision`` (0036) is the workspace revision the last ready mark checked. A pod from before 0036, still
running while this release rolls out, marks a decision ready without writing that column, so the revision a newer pod
recorded for an earlier mark would be read against the new one. The newer pods now also record the ``ready_hash`` the
revision was taken for; the list trusts the revision only while the decision's ``ready_hash`` is still that one, and
reads any other mark by the times, as before 0036.

Adds one nullable column; nothing else changes, so the previous release's pods are unaffected (they never read it).
Existing rows get none, so their marks are read by the times until they are marked again. The downgrade drops the
column.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-31
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0037"
down_revision = "0036"
branch_labels = None
depends_on = None

HEARING_DECISION = "hearing_decision"


def upgrade() -> None:
    with op.batch_alter_table(HEARING_DECISION) as batch:
        batch.add_column(sa.Column("ready_workspace_hash", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table(HEARING_DECISION) as batch:
        batch.drop_column("ready_workspace_hash")
