"""hearing_decision and hearing_decision_version: a hearing's stored decision (DIAAT-562, DIAAT-539, D33, D38).

A judge's decision is a document built from the hearing's template, answers and dictation (``documents/decision_preview``).
This stores what the judge decides about it: its status (draft, ready, issued), the template version it started with
(D32), the judge's edits and quotes, and a numbered version for each thing that happens to it, an issued one locked.
Nothing reads or writes either table until the decision routes do, behind the flags ``decision_tab`` and
``hearing_records`` (and, in production, the retention guard of D38); no existing table is touched, so the previous
release's pods are unaffected while this one rolls out.

* ``hearing_decision``: one row per hearing (``hearing_id`` is unique and a foreign key to ``hearing`` with
  ``ON DELETE CASCADE``: a hearing deleted takes its decision and so its versions with it, D4). ``status`` is the stored
  status; ``version`` the newest version's number, the token a write names; ``ready_hash`` the content hash the decision
  had when it was marked ready (effective state, DA-13); ``gap_count`` the gaps at the last write (for the list);
  ``edits`` and ``quotes`` JSONB written by later units; ``issued_at`` null until issued.
* ``hearing_decision_version``: ``decision_id`` (foreign key, ``ON DELETE CASCADE``) and ``number`` are unique together;
  ``kind``, ``summary`` (plain-words lines), ``locked``, ``snapshot`` (JSONB) and ``content_hash``.

The downgrade drops both tables: whatever judges stored since the upgrade is lost, so roll back only with the flags off.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-20
"""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

# revision identifiers, used by Alembic.
revision = "0033"
down_revision = "0032"
branch_labels = None
depends_on = None

DECISION = "hearing_decision"
VERSION = "hearing_decision_version"


def _json():
    return JSONB().with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    op.create_table(
        DECISION,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("created_datetime", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_datetime", sa.DateTime(timezone=True), nullable=True),
        sa.Column("hearing_id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("jurisdiction_id", sa.Uuid(), nullable=False),
        sa.Column("template_id", sa.Uuid(), nullable=False),
        sa.Column("template_revision", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("ready_hash", sa.String(length=64), nullable=True),
        sa.Column("gap_count", sa.Integer(), nullable=True),
        sa.Column("edits", _json(), nullable=False),
        sa.Column("quotes", _json(), nullable=False),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["hearing_id"], ["hearing.id"], name="fk_hearing_decision_hearing_id_hearing", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_hearing_decision"),
        sa.UniqueConstraint("hearing_id", name="uq_hearing_decision_hearing_id"),
    )
    op.create_table(
        VERSION,
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("decision_id", sa.Uuid(), nullable=False),
        sa.Column("number", sa.Integer(), nullable=False),
        sa.Column("created_datetime", sa.DateTime(timezone=True), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(length=24), nullable=False),
        sa.Column("summary", _json(), nullable=False),
        sa.Column("locked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("snapshot", _json(), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["decision_id"],
            [f"{DECISION}.id"],
            name="fk_hearing_decision_version_decision_id_hearing_decision",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_hearing_decision_version"),
        sa.UniqueConstraint("decision_id", "number", name="uq_hearing_decision_version_number"),
    )


def downgrade() -> None:
    op.drop_table(VERSION)
    op.drop_table(DECISION)
