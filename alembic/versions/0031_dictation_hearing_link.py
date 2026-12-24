"""transcription: the hearing a dictation is linked to, and its normalised case reference (DIAAT-554, D2, D20).

A dictation (a ``transcription`` row) can be linked to a hearing by the judge who made it. Both columns are
nullable with no default, so the previous release's pods keep inserting transcriptions without them while this
one rolls out, and nothing reads them until the hearing-record routes do.

* ``hearing_id``: the hearing it is linked to. **NULL for every row that exists, and nothing links one
  automatically (D2)**: a link is a judge's confirm (``PUT /api/hearing-records/{id}/dictations/{id}``). The
  foreign key is ``ON DELETE SET NULL``: a hearing deleted by mistake, or by the delete of a hearing, never
  deletes a dictation, it only unlinks it (D4, BD-F).
* ``reference_key``: the case reference the dictation was made with, normalised
  (``domain/hearings.normalise_reference``), the key of match suggestions (D5). NULL here: new submissions set
  it, and the explicit command ``python -m transcribe_api.domain.hearings backfill-reference-keys`` (with a dry
  run) derives it for the old ones, because the migration must not import application code that changes later.

The downgrade drops the two indexes, the foreign key and the two columns; the dictations stay as they are, and
only the links and keys written since the upgrade are lost.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-19
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0031"
down_revision = "0030"
branch_labels = None
depends_on = None

FOREIGN_KEY = "fk_transcription_hearing_id_hearing"
HEARING_INDEX = "ix_transcription_hearing_id"
REFERENCE_INDEX = "ix_transcription_reference_key"


def upgrade() -> None:
    with op.batch_alter_table("transcription") as batch:
        batch.add_column(sa.Column("hearing_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("reference_key", sa.String(length=200), nullable=True))
        batch.create_foreign_key(FOREIGN_KEY, "hearing", ["hearing_id"], ["id"], ondelete="SET NULL")
    op.create_index(HEARING_INDEX, "transcription", ["hearing_id"], unique=False)
    op.create_index(REFERENCE_INDEX, "transcription", ["user_id", "jurisdiction_id", "reference_key"], unique=False)


def downgrade() -> None:
    op.drop_index(REFERENCE_INDEX, table_name="transcription")
    op.drop_index(HEARING_INDEX, table_name="transcription")
    with op.batch_alter_table("transcription") as batch:
        batch.drop_constraint(FOREIGN_KEY, type_="foreignkey")
        batch.drop_column("reference_key")
        batch.drop_column("hearing_id")
