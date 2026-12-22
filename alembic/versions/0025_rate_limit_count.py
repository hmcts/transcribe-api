"""rate_limit_count: how much of a limit a user has used, shared by every copy of the API (DIAAT-531).

One row per user and limit, written over when its time is up, so the table needs no clearing. A new table only:
the previous release does not know it and keeps working while this one rolls out (its copies still count in their
own memory).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-21
"""

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rate_limit_count",
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=32), nullable=False),
        sa.Column("used", sa.Integer(), nullable=False),
        sa.Column("resets_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("user_id", "name"),
    )


def downgrade() -> None:
    op.drop_table("rate_limit_count")
