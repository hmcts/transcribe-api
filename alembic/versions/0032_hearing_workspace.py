"""hearing_workspace: a hearing's durable notes, My notes and Details answers (DIAAT-554, D30).

Today a judge's in-progress dictation, notes and answers are one ``live_transcript_draft`` per user per jurisdiction,
read back for 24 hours. This gives a hearing its own copy of that shape, without the limit: one row per hearing,
created by the first save of the hearing-record workspace route (``PUT /api/hearing-records/{id}/workspace``,
behind the flag ``hearing_records`` and the retention guard of D38). Nothing reads or writes it until that route does,
and no existing row is touched, so the previous release's pods are unaffected while this one rolls out.

* ``hearing_id``: the key and a foreign key to ``hearing`` with ``ON DELETE CASCADE``: a hearing deleted takes its
  workspace with it (D4), and nothing else here references the table.
* ``transcript`` and ``form_data``: JSONB, kept as the web gives them.
* ``revision``: 0 at the first save, one more at each save (optimistic concurrency, when a client sends the one it read).
* ``notes_words``, ``notes_sections``, ``has_content``: counts and a boolean written by every save, so the hearing
  summary list can show them for a page of hearings without reading bodies that can be megabytes. Never text.
* ``created_datetime``, ``updated_datetime``: timestamptz. ``updated_by``: the user who saved last (no foreign key).

No index beyond the key. The downgrade drops the table: whatever judges saved there since the upgrade is lost, so
roll back only with the flag off.

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

# revision identifiers, used by Alembic.
revision = "0032"
down_revision = "0031"
branch_labels = None
depends_on = None

TABLE = "hearing_workspace"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("hearing_id", sa.Uuid(), nullable=False),
        sa.Column("transcript", JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("form_data", JSONB().with_variant(sa.JSON(), "sqlite"), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("notes_words", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("notes_sections", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("has_content", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_datetime", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_datetime", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_by", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["hearing_id"], ["hearing.id"], name="fk_hearing_workspace_hearing_id_hearing", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("hearing_id", name="pk_hearing_workspace"),
    )


def downgrade() -> None:
    op.drop_table(TABLE)
