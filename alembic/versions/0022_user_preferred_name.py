"""user.preferred_name: how a judge wants their name shown on hearing documents.

Set by the judge (POST /api/user), the first time they use recording or later from Your details.
The Hearing Details name field, ``{{Judge}}`` in written text and the transcript's speaker label use
it; NULL (never set) keeps what they used before (the sign-in name). Only future hearings use it:
documents already made are not changed.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-11
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("user", sa.Column("preferred_name", sa.String(length=200), nullable=True))


def downgrade() -> None:
    op.drop_column("user", "preferred_name")
