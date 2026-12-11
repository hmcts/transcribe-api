"""feedback_report: the reports of a problem, or feedback, sent from inside BenchNotes (DIAAT-461).

A SystemAdministrator reads them in Admin. A report's screen recording is a blob in the audio container
(``recording_blob``). The worker deletes a report and its recording FEEDBACK_RETENTION_DAYS after it was
received. A new table only: the previous release does not know it and keeps working while this one rolls
out. The downgrade drops the table, and the reports with it; their recordings stay until the storage is
cleared by hand (``feedback/`` in the audio container).

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-11
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

# revision identifiers, used by Alembic.
revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "feedback_report",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sender_id", sa.Uuid(), nullable=False),
        sa.Column("may_contact", sa.Boolean(), nullable=False),
        sa.Column("jurisdiction", sa.String(length=16), nullable=True),
        sa.Column("role", sa.String(length=32), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("impact", sa.String(length=16), nullable=True),
        sa.Column("description", sa.String(), nullable=False),
        sa.Column("hearing_id", sa.Uuid(), nullable=True),
        sa.Column("day_id", sa.Uuid(), nullable=True),
        sa.Column("day_date", sa.Date(), nullable=True),
        sa.Column("day_status", sa.String(length=32), nullable=True),
        sa.Column("technical", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("recording_blob", sa.String(length=128), nullable=True),
        sa.Column("recording_mime_type", sa.String(length=32), nullable=True),
        sa.Column("recording_seconds", sa.Float(), nullable=True),
        sa.Column("recording_with_voice", sa.Boolean(), nullable=True),
        sa.Column("recording_bytes", sa.Integer(), nullable=True),
        sa.Column("api_version", sa.String(), nullable=False),
        sa.Column("request_id", sa.String(), nullable=True),
        sa.ForeignKeyConstraint(["sender_id"], ["user.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint("kind IN ('problem', 'idea', 'praise')", name="ck_feedback_report_kind"),
        sa.CheckConstraint("impact IN ('stuck', 'slowed_down', 'minor')", name="ck_feedback_report_impact"),
    )
    op.create_index(op.f("ix_feedback_report_received_at"), "feedback_report", ["received_at"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_feedback_report_received_at"), table_name="feedback_report")
    op.drop_table("feedback_report")
