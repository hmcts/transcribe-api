"""hearing: normalised reference, date, pinned template, durable, create key and last activity (DIAAT-554).

Extends the ``hearing`` table of 0019 for the redesigned Hearings pages; it does not create a hearing entity.
Every column is nullable or defaulted, so the previous release's pods keep inserting hearings without them
while this one rolls out, and nothing reads them until later units do.

* ``reference_key``: the case reference a judge sees, normalised (domain/hearings.normalise_reference), the
  key of match suggestions (D5). Left NULL here: the backfill is the explicit command
  ``python -m transcribe_api.domain.hearings backfill-reference-keys`` (with a dry run, D2), because the
  migration must not import application code that changes later.
* ``hearing_date``: the hearing's own date (each day keeps its own on the job).
* ``template_id``, ``template_revision``: the template the hearing started with. No foreign key: a template
  deleted in Draft keeps working through its history snapshots (DIAAT-339).
* ``durable``: true for a hearing that holds more than its recordings. Defaults to false.
* ``create_key``: makes creating a hearing idempotent per user. NULLs are distinct, so no partial index.
* ``last_activity_at``: the sort key of the hearing summary list, backfilled here from the row's own dates.

The downgrade drops exactly these columns and their indexes; nothing else holds data in them.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-19
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None

REFERENCE_INDEX = "ix_hearing_reference_key"
CREATE_KEY_INDEX = "ix_hearing_user_create_key"
ACTIVITY_INDEX = "ix_hearing_last_activity"


def upgrade() -> None:
    with op.batch_alter_table("hearing") as batch:
        batch.add_column(sa.Column("reference_key", sa.String(length=200), nullable=True))
        batch.add_column(sa.Column("hearing_date", sa.Date(), nullable=True))
        batch.add_column(sa.Column("template_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("template_revision", sa.String(length=32), nullable=True))
        batch.add_column(sa.Column("durable", sa.Boolean(), nullable=False, server_default=sa.false()))
        batch.add_column(sa.Column("create_key", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("last_activity_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(REFERENCE_INDEX, "hearing", ["user_id", "jurisdiction_id", "reference_key"], unique=False)
    op.create_index(CREATE_KEY_INDEX, "hearing", ["user_id", "create_key"], unique=True)
    op.create_index(ACTIVITY_INDEX, "hearing", ["user_id", "jurisdiction_id", "last_activity_at"], unique=False)
    op.execute("UPDATE hearing SET last_activity_at = COALESCE(updated_datetime, created_datetime)")


def downgrade() -> None:
    op.drop_index(ACTIVITY_INDEX, table_name="hearing")
    op.drop_index(CREATE_KEY_INDEX, table_name="hearing")
    op.drop_index(REFERENCE_INDEX, table_name="hearing")
    with op.batch_alter_table("hearing") as batch:
        batch.drop_column("last_activity_at")
        batch.drop_column("create_key")
        batch.drop_column("durable")
        batch.drop_column("template_revision")
        batch.drop_column("template_id")
        batch.drop_column("hearing_date")
        batch.drop_column("reference_key")
