"""legal_text_change: who changed a jurisdiction's legal wording, when, and what it was before (DIAAT-527).

One row per save in the Legal Text Manager, with what it changed: each list, part and item, with what it
was and what it became. A new table only: the previous release does not know it and keeps working while
this one rolls out (its saves are not recorded). The history starts with this release. The downgrade
drops the table, and the history with it.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-17
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "legal_text_change",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("jurisdiction_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("changes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("saved_by", sa.Uuid(), nullable=True),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["jurisdiction_id"], ["jurisdiction.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("jurisdiction_id", "number", name="uq_legal_text_change_number"),
    )
    op.create_index(
        op.f("ix_legal_text_change_jurisdiction_id"), "legal_text_change", ["jurisdiction_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_legal_text_change_jurisdiction_id"), table_name="legal_text_change")
    op.drop_table("legal_text_change")
