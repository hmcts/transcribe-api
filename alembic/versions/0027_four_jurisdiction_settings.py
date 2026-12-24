"""Four settings: each jurisdiction's case reference name and dictation guidance are copied (DIAAT-547, D36).

Four settings are to replace the 16 screen-wording keys (manageother-19 added the first two beside the
wording, with a dual-read and a mirror-write on every save). This copies, per jurisdiction, what it
already has into them:

- ``case_reference.name`` from ``wording["records.column_title"]`` (trimmed; never truncated: a value
  over 40 characters is left blank and reported, so a person chooses what it is called);
- ``dictation_stop_guidance`` from ``wording["alerts.speech_lost_guidance"]`` (over 500 likewise).

Nothing is invented: a blank ``records.column_title`` leaves the new name blank and reported. The case
reference name is required only when a jurisdiction leaves Draft, so a Live one with it blank stays
Live. A value a person already set in a new setting is kept (a second run changes nothing). Party names
and Welsh are not touched. Every old key stays as it is, so the previous release's pods, which read
only those, keep working through a rolling deploy.

Dry run first: ``python -m transcribe_api.jurisdictions_admin settings-report`` prints, per
jurisdiction, what this would do and what a person must look at, and writes nothing. This migration
logs the same report (one line per jurisdiction, then each thing to look at) before it writes, so a
run against a real environment always has it in its output. Run the report in AAT first.

The table is locked against changes while its rows are rewritten (as 0021 does: retried until free), so
a pod of the previous release saving a jurisdiction meanwhile waits rather than being overwritten.
Plain reads go on. A row's ``updated_datetime`` (its version) is left as it is, and no version is added
to the setting history: the migration is not a person's change, and an editor open meanwhile is not
refused. A save that omits the new settings keeps them (manageother-19), so such an editor loses nothing.

The downgrade removes only the new keys (``case_reference`` and ``dictation_stop_guidance``) from
every row. The old keys, which every save has mirrored, remain, so the previous release reads what the
screens showed. What it cannot keep is a new setting with no old key to hold it (the example
reference), and a new value the old key no longer matches: the downgrade logs each of those rows.

It reads each row to rewrite it, so it runs against a database only: offline (``--sql``) it writes
nothing, as there is no schema to change. The service migrates online at startup. Tested on SQLite
and on the throwaway Postgres only, never the ``transcribe`` database.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-19
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None

logger = logging.getLogger("alembic.runtime.migration")

# EXCLUSIVE: no writes and no row locks (a settings save takes FOR UPDATE) while the rows are
# rewritten; plain reads go on. Taken only once those finish.
LOCK = "LOCK TABLE jurisdiction IN EXCLUSIVE MODE"
LOCK_TIMEOUT = "500ms"
LOCK_ATTEMPTS = 120
LOCK_NOT_AVAILABLE = "55P03"

CASE_REFERENCE_WORDING_KEY = "records.column_title"
DICTATION_GUIDANCE_WORDING_KEY = "alerts.speech_lost_guidance"
NEW_KEYS = ("case_reference", "dictation_stop_guidance")
MAX_CASE_REFERENCE_LENGTH = 40
MAX_GUIDANCE_LENGTH = 500
# Words that say nothing about the jurisdiction's own name for a case reference (compared in lower case).
GENERIC_CASE_REFERENCE_NAMES = ("title", "case reference", "record")

# These four match jurisdictions_admin.settings_report (tests/unit/test_migration_0027_four_settings.py
# holds the two together; a migration does not import application code, which moves on).
BLANK_NAME = "Case reference name is blank: a person must choose it before the jurisdiction can leave Draft."
GENERIC_NAME = "Case reference name is a generic word: a person should confirm what this jurisdiction calls it."
LONG_NAME = f"Case reference name is over {MAX_CASE_REFERENCE_LENGTH} characters: left blank, a person must choose a shorter one."
LONG_GUIDANCE = f"Dictation guidance is over {MAX_GUIDANCE_LENGTH} characters: left blank, a person must shorten it."


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def plan_settings(settings: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """What a jurisdiction's settings become, and what a person must look at.

    The settings returned are the stored ones with the two new settings filled in where they are
    blank and the old key has a value that fits; every other key, known or not, is as it was. A
    new value already set is never overwritten. Blank is not stored."""
    wording = settings.get("wording")
    wording = wording if isinstance(wording, dict) else {}
    reference = settings.get("case_reference")
    reference = reference if isinstance(reference, dict) else {}

    old_name = _text(wording.get(CASE_REFERENCE_WORDING_KEY))
    old_guidance = _text(wording.get(DICTATION_GUIDANCE_WORDING_KEY))
    name = _text(reference.get("name"))
    guidance = _text(settings.get("dictation_stop_guidance"))
    problems: list[str] = []

    if not name and len(old_name) > MAX_CASE_REFERENCE_LENGTH:
        problems.append(LONG_NAME)
    elif not name:
        name = old_name
    if not name:
        if LONG_NAME not in problems:
            problems.append(BLANK_NAME)
    elif name.lower() in GENERIC_CASE_REFERENCE_NAMES:
        problems.append(GENERIC_NAME)

    if not guidance and len(old_guidance) > MAX_GUIDANCE_LENGTH:
        problems.append(LONG_GUIDANCE)
    elif not guidance:
        guidance = old_guidance

    planned = {key: value for key, value in settings.items() if key not in NEW_KEYS}
    example = _text(reference.get("example"))
    # A key inside case_reference that this release does not know is kept as it was.
    unknown = {key: value for key, value in reference.items() if key not in ("name", "example")}
    kept_reference = {**unknown, **{key: value for key, value in (("name", name), ("example", example)) if value}}
    if kept_reference:
        planned["case_reference"] = kept_reference
    if guidance:
        planned["dictation_stop_guidance"] = guidance
    return planned, problems


def report_lines(rows: list[tuple[str, str, dict[str, Any]]]) -> list[str]:
    """The dry run as lines of text: one per jurisdiction, then what to look at."""
    lines: list[str] = []
    for code, stage, settings in rows:
        planned, problems = plan_settings(settings)
        wording = settings.get("wording") if isinstance(settings.get("wording"), dict) else {}
        name = (planned.get("case_reference") or {}).get("name", "")
        guidance = planned.get("dictation_stop_guidance", "")
        lines.append(
            f"{code} ({stage}): case reference name {_text(wording.get(CASE_REFERENCE_WORDING_KEY))!r}"
            f" -> {name!r}; dictation guidance {_text(wording.get(DICTATION_GUIDANCE_WORDING_KEY))!r}"
            f" -> {guidance!r}"
        )
        lines.extend(f"  {code}: {problem}" for problem in problems)
    return lines


def _json(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    return value if isinstance(value, dict) else {}


def _lock(bind) -> None:
    """Take LOCK, retrying in a savepoint until it is free (0021's ``_lock``)."""
    bind.execute(sa.text(f"SET LOCAL lock_timeout = '{LOCK_TIMEOUT}'"))
    for attempt in range(1, LOCK_ATTEMPTS + 1):
        savepoint = bind.begin_nested()
        try:
            bind.execute(sa.text(LOCK))
        except sa.exc.OperationalError as exc:
            savepoint.rollback()
            if getattr(exc.orig, "pgcode", None) != LOCK_NOT_AVAILABLE or attempt == LOCK_ATTEMPTS:
                raise
            logger.info("0027: jurisdiction busy, trying again (attempt %d)", attempt)
            time.sleep(0.25)
        else:
            savepoint.commit()
            return


def _read_rows(bind) -> list[tuple[Any, str, str, dict[str, Any]]]:
    if bind.dialect.name == "postgresql":
        _lock(bind)
    rows = bind.execute(sa.text("SELECT id, code, stage, settings FROM jurisdiction ORDER BY code")).all()
    return [(row_id, code, stage, _json(settings)) for row_id, code, stage, settings in rows]


def _write(bind, row_id: Any, settings: dict[str, Any]) -> None:
    cast = "CAST(:settings AS jsonb)" if bind.dialect.name == "postgresql" else ":settings"
    bind.execute(
        sa.text(f"UPDATE jurisdiction SET settings = {cast} WHERE id = :id"),
        {"settings": json.dumps(settings), "id": row_id},
    )


def upgrade() -> None:
    if op.get_context().as_sql:
        return  # offline: the rows are only there online (see the module's docstring)
    bind = op.get_bind()
    rows = _read_rows(bind)
    # The dry run, in this run's output, before anything is written.
    for line in report_lines([(code, stage, settings) for _, code, stage, settings in rows]):
        logger.warning("0027 settings report: %s", line)
    copied = 0
    for row_id, _code, _stage, settings in rows:
        planned, _problems = plan_settings(settings)
        if planned != settings:
            _write(bind, row_id, planned)
            copied += 1
    logger.info("0027: %d of %d jurisdiction(s) changed", copied, len(rows))


def downgrade() -> None:
    if op.get_context().as_sql:
        return
    bind = op.get_bind()
    removed = 0
    for row_id, code, _stage, settings in _read_rows(bind):
        if not any(key in settings for key in NEW_KEYS):
            continue
        wording = settings.get("wording") if isinstance(settings.get("wording"), dict) else {}
        reference = settings.get("case_reference") if isinstance(settings.get("case_reference"), dict) else {}
        for new, old, key in (
            (_text(reference.get("name")), _text(wording.get(CASE_REFERENCE_WORDING_KEY)), "case reference name"),
            (
                _text(settings.get("dictation_stop_guidance")),
                _text(wording.get(DICTATION_GUIDANCE_WORDING_KEY)),
                "dictation guidance",
            ),
        ):
            if new != old:
                logger.warning("0027 downgrade: %s's %s %r is dropped; the old key says %r", code, key, new, old)
        if _text(reference.get("example")):
            logger.warning("0027 downgrade: %s's example case reference is dropped (no old key holds it)", code)
        _write(bind, row_id, {key: value for key, value in settings.items() if key not in NEW_KEYS})
        removed += 1
    logger.info("0027: new settings removed from %d jurisdiction(s)", removed)
