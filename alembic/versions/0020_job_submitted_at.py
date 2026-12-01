"""transcription_job.submitted_at: when a job went to Azure Speech (DIAAT-435).

The web shows how far a long recording has got: the worker prepares it (PENDING), its parts are
transcribed (SUBMITTED, RUNNING), then it is assembled. submitted_at is when the job became SUBMITTED:
its Azure job was created (one file), or the last of its parts was (a recording in parts).

Additive only: nullable, so the previous release's pods keep writing jobs while this one rolls out
(their jobs have no submitted_at, as every job from before has none). The downgrade drops the column.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-01
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("transcription_job", sa.Column("submitted_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("transcription_job", "submitted_at")
