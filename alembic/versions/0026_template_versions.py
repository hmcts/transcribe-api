"""jurisdiction_template.live_version and revision_stage: a Live template keeps serving its live
version while a new one is worked on (DIAAT-563, D32, SD-3).

Version N is the template's existing ``setting_version.number`` (every save is a numbered version).
Two nullable columns, both NULL for every row that exists and for every row until the new
``template_versioning`` flag is used:

- ``live_version``: the version judges get while a new one is being worked on. NULL: none is in
  progress and the row itself is live. While it is set the row's own columns (name, file, fields)
  are the working copy, and ``stage`` and the sign-off stay those of the live version.
- ``revision_stage``: the stage of the version in progress, 'draft' or 'test'; NULL when none.

Additive. The previous release's pods ignore both columns, so one reading a row with a version in
progress would serve its working copy to every judge: publish or discard every version in
progress before rolling the API back. The downgrade drops both columns; a version in progress is
then just the row as it is (its working copy), and the live version stays in ``setting_version``.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-19
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

CONSTRAINT = "ck_jurisdiction_template_revision_stage"


def upgrade() -> None:
    # Batch mode: the same statements on PostgreSQL, and SQLite (where the tests run) can add a check.
    with op.batch_alter_table("jurisdiction_template") as batch:
        batch.add_column(sa.Column("live_version", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("revision_stage", sa.String(length=8), nullable=True))
        batch.create_check_constraint(CONSTRAINT, "revision_stage IN ('draft', 'test')")


def downgrade() -> None:
    with op.batch_alter_table("jurisdiction_template") as batch:
        batch.drop_constraint(CONSTRAINT, type_="check")
        batch.drop_column("revision_stage")
        batch.drop_column("live_version")
