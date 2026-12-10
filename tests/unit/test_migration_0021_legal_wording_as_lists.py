"""Migration 0021: legal wording kept apart becomes content lists like any other.

Runs the migration's own upgrade() and downgrade() through Alembic's operations on SQLite, so it
is part of every run (the real database's run, from 0001, is in
test_document_content_live_edits.py, which needs TEST_POSTGRES_URL): each jurisdiction's legal
frameworks become a list, in rank order, and its hearing types and anonymity text only where it
used the decision template; every word is kept; nothing else changes; a second run changes
nothing; and the downgrade puts the wording back where the previous release reads it.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import create_engine, text

MIGRATION = Path(__file__).resolve().parents[2] / "alembic" / "versions" / "0021_legal_wording_as_lists.py"

FRAMEWORKS = [
    {"id": "b", "title": "Second", "rank": 2, "content": "Two **bold**.", "issues": ["Issue b", " "]},
    {"id": "a", "title": "First", "rank": 1, "content": "One.", "issues": []},
]
HEARING_TYPES = [{"id": "cvp", "title": "Video (CVP)", "hearing_title": "Remote", "hearing_description": "By video."}]
ANONYMITY = {"statuses": [{"id": "none", "title": "No order", "content": "[DELETE]", "header": "", "identifier": ""}]}
OWN = {"id": "docs", "name": "Documents considered", "parts": [], "items": []}


def _load():
    spec = importlib.util.spec_from_file_location("migration_0021", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def connection():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE jurisdiction (id CHAR(32) PRIMARY KEY, settings JSON)"))
        connection.execute(
            text("CREATE TABLE document_content (id INTEGER PRIMARY KEY, jurisdiction_id CHAR(32), content JSON)")
        )
        for jurisdiction, settings in (("iac", {"template": "iac_decision"}), ("et", {}), ("sscs", {})):
            connection.execute(
                text("INSERT INTO jurisdiction (id, settings) VALUES (:id, :settings)"),
                {"id": jurisdiction, "settings": json.dumps(settings)},
            )
        rows = (
            (1, "iac", {"legal_frameworks": FRAMEWORKS, "hearing_types": HEARING_TYPES, "anonymity": ANONYMITY}),
            # Without the decision template: the bundled copy of the IAC's hearing types and anonymity.
            (
                2,
                "et",
                {
                    "legal_frameworks": FRAMEWORKS,
                    "hearing_types": HEARING_TYPES,
                    "anonymity": ANONYMITY,
                    "lists": [OWN],
                },
            ),
            (3, "sscs", {"legal_frameworks": [], "hearing_types": HEARING_TYPES, "anonymity": ANONYMITY}),
        )
        for row_id, jurisdiction, content in rows:
            connection.execute(
                text("INSERT INTO document_content (id, jurisdiction_id, content) VALUES (:id, :j, :c)"),
                {"id": row_id, "j": jurisdiction, "c": json.dumps(content)},
            )
        yield connection
    engine.dispose()


def _run(connection, step: str) -> None:
    with Operations.context(MigrationContext.configure(connection)):
        getattr(_load(), step)()


def _content(connection) -> dict[str, dict]:
    rows = connection.execute(
        text("SELECT j.id, d.content FROM document_content d JOIN jurisdiction j ON j.id = d.jurisdiction_id")
    ).all()
    return {jurisdiction: json.loads(content) for jurisdiction, content in rows}


def test_the_iacs_wording_becomes_its_three_lists_keeping_every_word(connection):
    _run(connection, "upgrade")
    iac = _content(connection)["iac"]
    assert set(iac) == {"lists"}
    lists = {lst["id"]: lst for lst in iac["lists"]}
    assert [(lst["id"], lst["name"]) for lst in iac["lists"]] == [
        ("legal_frameworks", "Legal frameworks"),
        ("hearing_types", "Hearing types"),
        ("anonymity", "Anonymity"),
    ]
    frameworks = lists["legal_frameworks"]
    assert [(p["id"], p["tag"], p["kind"]) for p in frameworks["parts"]] == [
        ("content", "LegalFramework", "long_text"),
        ("issues", "Issues", "lines"),
    ]
    # In rank order, each word kept (a blank issue line dropped), none retired.
    assert frameworks["items"] == [
        {"id": "a", "title": "First", "values": {"content": "One.", "issues": []}, "retired": False},
        {"id": "b", "title": "Second", "values": {"content": "Two **bold**.", "issues": ["Issue b"]}, "retired": False},
    ]
    assert lists["hearing_types"]["items"][0]["values"] == {
        "hearing_title": "Remote",
        "hearing_description": "By video.",
    }
    assert lists["anonymity"]["items"][0]["values"]["content"] == "[DELETE]"


def test_without_the_decision_template_only_the_legal_frameworks_become_a_list(connection):
    _run(connection, "upgrade")
    content = _content(connection)
    # The ET's own list stays first; its frameworks follow; the bundled copies are dropped.
    assert [lst["id"] for lst in content["et"]["lists"]] == ["docs", "legal_frameworks"]
    assert set(content["et"]) == {"lists"}
    # No frameworks: no list at all.
    assert content["sscs"] == {"lists": []}


def test_a_list_of_the_jurisdictions_own_keeps_its_name(connection):
    own = {"id": "mine", "name": "Legal frameworks", "parts": [], "items": []}
    connection.execute(
        text("UPDATE document_content SET content = :c WHERE id = 2"),
        {"c": json.dumps({"legal_frameworks": FRAMEWORKS, "lists": [own]})},
    )
    _run(connection, "upgrade")
    names = [lst["name"] for lst in _content(connection)["et"]["lists"]]
    assert names == ["Legal frameworks", "Legal frameworks (kept before content lists)"]


def test_a_second_run_changes_nothing(connection):
    _run(connection, "upgrade")
    once = _content(connection)
    _run(connection, "upgrade")
    assert _content(connection) == once


def test_the_downgrade_puts_the_wording_back_where_the_previous_release_reads_it(connection):
    _run(connection, "upgrade")
    _run(connection, "downgrade")
    content = _content(connection)
    iac = content["iac"]
    assert [(f["id"], f["rank"], f["content"], f["issues"]) for f in iac["legal_frameworks"]] == [
        ("a", 1, "One.", []),
        ("b", 2, "Two **bold**.", ["Issue b"]),
    ]
    assert iac["hearing_types"][0]["hearing_description"] == "By video."
    assert iac["anonymity"]["statuses"][0]["content"] == "[DELETE]"
    assert iac["lists"] == []
    assert [lst["id"] for lst in content["et"]["lists"]] == ["docs"]


def _add_part(connection, *, text_in_it: str) -> None:
    """As a Legal Text Manager can after the upgrade: a part of their own on Legal frameworks."""
    content = _content(connection)["iac"]
    frameworks = next(lst for lst in content["lists"] if lst["id"] == "legal_frameworks")
    frameworks["parts"].append({"id": "notes", "name": "Notes", "tag": "Notes", "kind": "long_text"})
    frameworks["items"][0]["values"]["notes"] = text_in_it
    connection.execute(text("UPDATE document_content SET content = :c WHERE id = 1"), {"c": json.dumps(content)})


def test_the_downgrade_refuses_to_drop_wording_in_a_part_added_since(connection):
    _run(connection, "upgrade")
    _add_part(connection, text_in_it="Only here.")
    before = _content(connection)

    with pytest.raises(RuntimeError, match=r"row 1: .*Legal frameworks: Notes\. Move it"):
        _run(connection, "downgrade")
    assert _content(connection) == before  # nothing written


def test_the_downgrade_goes_ahead_over_a_part_added_since_left_empty(connection):
    _run(connection, "upgrade")
    _add_part(connection, text_in_it="  ")

    _run(connection, "downgrade")
    assert [f["id"] for f in _content(connection)["iac"]["legal_frameworks"]] == ["a", "b"]


def test_the_downgrade_gives_each_part_its_original_kind_back(connection):
    """A part whose kind was changed since the upgrade is put back as the previous release
    reads it: issues as a list (not a text it would read letter by letter), text as text."""
    _run(connection, "upgrade")
    content = _content(connection)["iac"]
    frameworks = next(lst for lst in content["lists"] if lst["id"] == "legal_frameworks")
    hearings = next(lst for lst in content["lists"] if lst["id"] == "hearing_types")
    frameworks["parts"][1]["kind"] = "long_text"  # Issues: Lines -> Long text
    frameworks["items"][1]["values"]["issues"] = "Issue b\n\nIssue c"
    hearings["parts"][1]["kind"] = "lines"  # Description: Long text -> Lines
    hearings["items"][0]["values"]["hearing_description"] = ["By video.", "Both parties joined."]
    connection.execute(text("UPDATE document_content SET content = :c WHERE id = 1"), {"c": json.dumps(content)})

    _run(connection, "downgrade")
    iac = _content(connection)["iac"]
    assert [f["issues"] for f in iac["legal_frameworks"]] == [[], ["Issue b", "Issue c"]]
    assert iac["hearing_types"][0]["hearing_description"] == "By video.\nBoth parties joined."

    _run(connection, "upgrade")  # and round trip
    again = next(lst for lst in _content(connection)["iac"]["lists"] if lst["id"] == "legal_frameworks")
    assert again["items"][1]["values"]["issues"] == ["Issue b", "Issue c"]


def test_the_downgrade_writes_no_null_text(connection):
    """An item saved with a title only, or a text part removed since: the previous release
    appends to these texts, so they go back empty, never null."""
    _run(connection, "upgrade")
    content = _content(connection)["iac"]
    hearings = next(lst for lst in content["lists"] if lst["id"] == "hearing_types")
    hearings["parts"] = [part for part in hearings["parts"] if part["id"] != "hearing_description"]
    for item in hearings["items"]:
        item["values"].pop("hearing_description", None)
    hearings["items"].append({"id": "paper", "title": "Paper", "values": {}, "retired": False})
    connection.execute(text("UPDATE document_content SET content = :c WHERE id = 1"), {"c": json.dumps(content)})

    _run(connection, "downgrade")
    rows = _content(connection)["iac"]["hearing_types"]
    assert [(r["id"], r["hearing_title"], r["hearing_description"]) for r in rows] == [
        ("cvp", "Remote", ""),
        ("paper", "", ""),
    ]


def _settings(connection, jurisdiction: str) -> dict:
    return json.loads(
        connection.execute(text("SELECT settings FROM jurisdiction WHERE id = :id"), {"id": jurisdiction}).scalar_one()
    )


def test_a_settings_save_then_a_downgrade_then_an_upgrade_keeps_the_decision_lists(connection):
    """A settings save after the upgrade drops the retired template setting. The downgrade puts
    it back where the jurisdiction has the decision's lists, so the previous release reads
    them, and upgrading again keeps them."""
    _run(connection, "upgrade")
    saved = {"wording": {"help.subtitle": "Saved meanwhile"}, "features": {"hearing_recordings": True}}
    connection.execute(  # the save: the retired key gone, the rest kept
        text("UPDATE jurisdiction SET settings = :s WHERE id = 'iac'"), {"s": json.dumps(saved)}
    )
    lists = [lst["id"] for lst in _content(connection)["iac"]["lists"]]

    _run(connection, "downgrade")
    assert _settings(connection, "iac") == {**saved, "template": "iac_decision"}  # that key alone added
    assert _content(connection)["iac"]["hearing_types"][0]["id"] == "cvp"
    # Jurisdictions without those lists are left as they are.
    assert _settings(connection, "et") == {}
    assert _settings(connection, "sscs") == {}

    _run(connection, "upgrade")
    assert [lst["id"] for lst in _content(connection)["iac"]["lists"]] == lists
