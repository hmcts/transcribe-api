"""transcription_job.review_counts: a cached count of the passages still to check (DIAAT-549b, D29).

``review_counts`` is a read-repair cache, nothing writes it at the write sites. It holds
``{"passages_to_check": n, "threshold": 0.65, "announcements": false, "basis": "<updated_datetime>",
"computed_at": "<iso>"}``; ``domain/review_counts.py`` uses it when the threshold, the announcements flag and the
basis (the job's ``updated_datetime``, which every correction moves) still match, and otherwise recomputes it from
that one job's transcript and writes this column only. So the hearing list never loads a transcript.

The column is nullable and holds NULL until a list or ``python -m transcribe_api.domain.review_counts warm``
fills it, so the previous release's pods keep working while this one rolls out (they neither read nor write it).
No index: nothing queries by it. The downgrade drops the column, which only ever held values that can be
computed again.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-19
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The model declares none_as_null (SQL NULL, not a JSON null, when there is none), as it does for ``provenance``.
    op.add_column("transcription_job", sa.Column("review_counts", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("transcription_job") as batch:
        batch.drop_column("review_counts")
