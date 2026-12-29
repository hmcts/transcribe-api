"""Migration 0027 and ``settings-report``: the case reference name and dictation guidance are copied.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it is
part of every run (never the ``transcribe`` database). Each jurisdiction gets the case reference name
from its ``records.column_title`` and the dictation guidance from ``alerts.speech_lost_guidance``;
every old key stays; a blank or too-long name is left blank, never invented or truncated, and is
reported; a value a person already set is kept; a second run changes nothing; the downgrade removes
only the new keys; and the report (the dry run) writes nothing and says the same as the migration.
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text
from sqlmodel import Session, select

from transcribe_api import jurisdictions_admin as admin
from transcribe_api.domain.jurisdictions import parse_settings, resolved_settings
from transcribe_api.domain.models_dictation import Jurisdiction

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0027_four_jurisdiction_settings.py"

LONG_NAME = "N" * 41
LONG_GUIDANCE = "G" * 501
FEATURES = {"hearing_recordings": True}

# code -> (stage, settings as stored before the migration)
ROWS = {
    "IAC": (
        "live",
        {
            "wording": {"records.column_title": "Appeal number", "alerts.speech_lost_guidance": "Use the Tascam."},
            "features": FEATURES,
        },
    ),
    "ET": ("test", {"wording": {"records.column_title": "  Claim number  "}, "features": {}}),
    "BLANK": ("live", {"wording": {"home.intro": "Welcome"}, "features": {}}),
    "GENERIC": ("draft", {"wording": {"records.column_title": "Title"}, "features": {}}),
    "LONGNAME": ("live", {"wording": {"records.column_title": LONG_NAME}, "features": {}}),
    "LONGHELP": ("test", {"wording": {"alerts.speech_lost_guidance": LONG_GUIDANCE}, "features": {}}),
    # A person has already set the new settings (as the Settings form does): kept, not overwritten.
    "SET": (
        "live",
        {
            "wording": {"records.column_title": "Old name", "alerts.speech_lost_guidance": "Old help"},
            "features": {},
            "case_reference": {"name": "New name", "example": "PA/01234/2026"},
            "dictation_stop_guidance": "New help",
        },
    ),
    # A key this release does not know, at the top and inside case_reference, is kept.
    "ODD": (
        "draft",
        {
            "wording": {"records.column_title": "Odd number"},
            "features": {},
            "welsh": {"on": True},
            "case_reference": {"example": "X/1", "later": "kept"},
        },
    ),
}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0027", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE jurisdiction (id CHAR(32) PRIMARY KEY, code VARCHAR(16), stage VARCHAR(8),"
                " settings JSON, updated_datetime VARCHAR)"
            )
        )
        for code, (stage, settings) in ROWS.items():
            connection.execute(
                text(
                    "INSERT INTO jurisdiction (id, code, stage, settings, updated_datetime)"
                    " VALUES (:id, :code, :stage, :settings, '2026-12-01T10:00:00')"
                ),
                {"id": code.lower(), "code": code, "stage": stage, "settings": json.dumps(settings)},
            )
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _settings(connection) -> dict[str, dict]:
    rows = connection.execute(text("SELECT code, settings FROM jurisdiction")).all()
    return {code: json.loads(settings) for code, settings in rows}


def test_each_jurisdiction_gets_its_case_reference_name_and_dictation_guidance(connection):
    _run(connection, "upgrade")
    after = _settings(connection)
    assert after["IAC"]["case_reference"] == {"name": "Appeal number"}
    assert after["IAC"]["dictation_stop_guidance"] == "Use the Tascam."
    # Trimmed.
    assert after["ET"]["case_reference"] == {"name": "Claim number"}
    # No guidance to copy: none stored (blank is not kept).
    assert "dictation_stop_guidance" not in after["ET"]
    assert after["LONGHELP"].get("dictation_stop_guidance") is None


def test_nothing_is_invented_for_a_blank_name_and_a_long_one_is_left_blank_never_truncated(connection):
    _run(connection, "upgrade")
    after = _settings(connection)
    assert "case_reference" not in after["BLANK"]
    assert "case_reference" not in after["LONGNAME"]
    assert after["LONGNAME"]["wording"]["records.column_title"] == LONG_NAME
    assert "dictation_stop_guidance" not in after["LONGHELP"]
    assert after["LONGHELP"]["wording"]["alerts.speech_lost_guidance"] == LONG_GUIDANCE


def test_a_generic_name_is_copied_and_reported(connection):
    _run(connection, "upgrade")
    assert _settings(connection)["GENERIC"]["case_reference"] == {"name": "Title"}


def test_every_old_key_and_everything_else_stays_as_it_was(connection):
    before = _settings(connection)
    _run(connection, "upgrade")
    after = _settings(connection)
    for code, settings in before.items():
        for key, value in settings.items():
            if key in ("case_reference", "dictation_stop_guidance"):
                continue
            assert after[code][key] == value, (code, key)
    assert after["ODD"]["welsh"] == {"on": True}
    assert after["IAC"]["features"] == FEATURES
    # The row's version is left alone: an editor open meanwhile is not refused.
    versions = connection.execute(text("SELECT DISTINCT updated_datetime FROM jurisdiction")).all()
    assert versions == [("2026-12-01T10:00:00",)]


def test_a_value_already_set_in_a_new_setting_is_kept(connection):
    _run(connection, "upgrade")
    after = _settings(connection)["SET"]
    assert after["case_reference"] == {"name": "New name", "example": "PA/01234/2026"}
    assert after["dictation_stop_guidance"] == "New help"


def test_the_example_and_unknown_keys_of_case_reference_are_kept(connection):
    _run(connection, "upgrade")
    assert _settings(connection)["ODD"]["case_reference"] == {
        "example": "X/1",
        "later": "kept",
        "name": "Odd number",
    }


def test_the_resolved_settings_are_the_same_before_and_after(connection):
    def resolved(settings):
        value = resolved_settings(parse_settings(settings))
        return value.model_dump()

    before = _settings(connection)
    _run(connection, "upgrade")
    after = _settings(connection)
    for code in ROWS:
        assert resolved(after[code]) == resolved(before[code]), code


def test_a_second_run_changes_nothing(connection):
    _run(connection, "upgrade")
    once = _settings(connection)
    _run(connection, "upgrade")
    assert _settings(connection) == once


def test_the_downgrade_removes_only_the_new_keys(connection):
    before = _settings(connection)
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    after = _settings(connection)
    for code, settings in before.items():
        # SET and ODD had new keys before the migration ran; the downgrade removes those too.
        expected = {k: v for k, v in settings.items() if k not in ("case_reference", "dictation_stop_guidance")}
        assert after[code] == expected, code
    # Nothing to do the second time.
    _run(connection, "downgrade")
    assert _settings(connection) == after


def test_the_downgrade_says_what_it_cannot_keep(connection, caplog):
    _run(connection, "upgrade")
    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
        _run(connection, "downgrade")
    messages = "\n".join(record.getMessage() for record in caplog.records)
    assert "SET's example case reference is dropped" in messages
    assert "SET's case reference name 'New name' is dropped; the old key says 'Old name'" in messages
    assert "IAC's" not in messages  # its old keys say the same: nothing is lost


def test_the_migration_logs_the_report_before_it_writes(connection, caplog):
    with caplog.at_level(logging.WARNING, logger="alembic.runtime.migration"):
        _run(connection, "upgrade")
    messages = [record.getMessage() for record in caplog.records]
    assert any("IAC (live): case reference name 'Appeal number' -> 'Appeal number'" in m for m in messages)
    assert any("BLANK: Case reference name is blank" in m for m in messages)
    assert any("GENERIC: Case reference name is a generic word" in m for m in messages)
    assert any("LONGNAME: Case reference name is over 40 characters" in m for m in messages)
    assert any("LONGHELP: Dictation guidance is over 500 characters" in m for m in messages)
    assert not any("IAC:" in m for m in messages)  # nothing to look at


def test_offline_it_writes_nothing(connection):
    before = _settings(connection)
    module = _load()
    context = MigrationContext.configure(connection, opts={"as_sql": True, "output_buffer": io.StringIO()})
    with Operations.context(context):
        module.upgrade()
        module.downgrade()
    assert _settings(connection) == before


def test_the_revision_follows_0026():
    module = _load()
    assert (module.revision, module.down_revision) == ("0027", "0026")


# --- settings-report: the dry run --------------------------------------------------------------


@pytest.fixture
def session(request, jurisdiction_db):
    with Session(jurisdiction_db) as session:
        yield session


def _add_all(session) -> dict[str, Jurisdiction]:
    rows = {}
    for code, (stage, settings) in ROWS.items():
        # Codes of ours: the fixture's database may hold others (the IAC).
        row = session.exec(select(Jurisdiction).where(Jurisdiction.code == code)).first() or Jurisdiction(
            code=code, name=code, settings=settings, stage=stage
        )
        row.settings, row.stage = settings, stage
        session.add(row)
        rows[code] = row
    session.commit()
    return rows


def _ours(report: list[dict]) -> dict[str, dict]:
    return {entry["code"]: entry for entry in report if entry["code"] in ROWS}


@pytest.mark.real_jurisdictions
def test_the_report_says_what_would_be_copied_and_what_to_look_at(session):
    _add_all(session)
    report = _ours(admin.settings_report(session))
    assert report["IAC"]["old"] == {
        "records.column_title": "Appeal number",
        "alerts.speech_lost_guidance": "Use the Tascam.",
    }
    assert report["IAC"]["new"]["case_reference"]["name"] == "Appeal number"
    assert report["IAC"]["flags"] == []
    assert report["ET"]["new"]["case_reference"]["name"] == "Claim number"
    assert report["BLANK"]["flags"] == [admin.FLAG_BLANK_NAME]
    assert report["GENERIC"]["flags"] == [admin.FLAG_GENERIC_NAME]
    assert report["LONGNAME"]["flags"] == [admin.FLAG_LONG_NAME]
    assert report["LONGNAME"]["new"]["case_reference"]["name"] == ""
    assert report["LONGHELP"]["flags"] == [admin.FLAG_BLANK_NAME, admin.FLAG_LONG_GUIDANCE]
    assert report["SET"]["new"]["case_reference"] == {"name": "New name", "example": "PA/01234/2026"}
    assert report["SET"]["flags"] == []


@pytest.mark.real_jurisdictions
def test_the_report_writes_nothing(session):
    rows = _add_all(session)
    before = {
        code: (json.dumps(row.settings, sort_keys=True), row.stage, row.updated_datetime) for code, row in rows.items()
    }
    admin.run(["settings-report"], session)
    admin.run(["settings-report", "--json"], session)
    session.expire_all()
    after = {
        row.code: (json.dumps(row.settings, sort_keys=True), row.stage, row.updated_datetime)
        for row in session.exec(select(Jurisdiction)).all()
        if row.code in ROWS
    }
    assert after == before
    assert not session.new and not session.dirty


@pytest.mark.real_jurisdictions
def test_the_command_prints_text_and_json(session):
    _add_all(session)
    text_output = admin.run(["settings-report"], session)
    assert "BLANK (live): case reference name '' -> ''" in text_output
    assert f"  BLANK: {admin.FLAG_MESSAGES[admin.FLAG_BLANK_NAME]}" in text_output
    assert text_output.splitlines()[-1].endswith("need a person to look. Nothing was written.")
    entries = {entry["code"]: entry for entry in json.loads(admin.run(["settings-report", "--json"], session))}
    assert entries["GENERIC"]["flags"] == ["generic_case_reference_name"]


@pytest.mark.real_jurisdictions
def test_the_report_and_the_migration_agree(session):
    """The migration holds its own copy of the rules (a migration does not import application
    code); this keeps the two the same: the same new values and the same things to look at."""
    _add_all(session)
    module = _load()
    report = _ours(admin.settings_report(session))
    for code, (_stage, settings) in ROWS.items():
        planned, problems = module.plan_settings(settings)
        entry = report[code]
        assert (planned.get("case_reference") or {}).get("name", "") == entry["new"]["case_reference"]["name"], code
        assert planned.get("dictation_stop_guidance", "") == entry["new"]["dictation_stop_guidance"], code
        assert problems == [admin.FLAG_MESSAGES[flag] for flag in entry["flags"]], code
