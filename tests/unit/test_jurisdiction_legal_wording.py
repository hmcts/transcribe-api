"""DIAAT-342: each jurisdiction's Legal Text Manager edits their own jurisdiction's legal
wording (its content lists), and only it.

Real lookups, routes and content loader, on SQLite (the real PostgreSQL behaviour is in
test_jurisdiction_legal_wording_postgres.py).
"""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import (
    IAC_JURISDICTION_ID,
    add_iac_as_migrated,
    add_jurisdiction,
    add_member,
    add_user,
    client_as,
)
from transcribe_api.documents import content_loader
from transcribe_api.domain.models_dictation import AuditLog, DocumentContent

pytestmark = pytest.mark.real_jurisdictions

LISTS = "/api/admin/document-content/lists"
HEARINGS = {"name": "Hearing types", "parts": [{"name": "Hearing text", "kind": "long_text"}]}
IAC = {"X-Jurisdiction": "IAC"}
ET = {"X-Jurisdiction": "ET"}
# The IAC's wording, as migration 0021 left it: one list, id 1's row.
IAC_WORDING = {
    "lists": [
        {
            "id": "hearing_types",
            "name": "Hearing types",
            "parts": [
                {"id": "hearing_description", "name": "Description", "tag": "HearingDescription", "kind": "long_text"}
            ],
            "items": [
                {
                    "id": "face_to_face",
                    "title": "Face to face",
                    "values": {"hearing_description": "In person."},
                    "retired": False,
                }
            ],
        }
    ]
}


def _app() -> FastAPI:
    from tests.unit.jurisdiction_fixtures import jurisdiction_route_app
    from transcribe_api.api.routes_dictation_privileged import router as admin_router

    app = jurisdiction_route_app()
    app.include_router(admin_router, prefix="/api")
    return app


@pytest.fixture
def world(jurisdiction_db, monkeypatch):
    """The IAC (its wording saved) and the ET (none yet), and a user of each kind. The
    "admin" users are LegalTextManagers: legal_text.manage is theirs alone."""
    return make_world(jurisdiction_db, monkeypatch)


def make_world(engine, monkeypatch):
    """The world fixture's: for other modules' tests of the legal wording (DIAAT-527)."""
    from transcribe_api.api import routes_dictation_privileged

    monkeypatch.setattr(routes_dictation_privileged, "get_engine", lambda: engine)
    iac = add_iac_as_migrated(engine)
    et = add_jurisdiction(engine, "ET")
    content_loader.save_document_content(IAC_JURISDICTION_ID, IAC_WORDING)

    class World:
        pass

    w = World()
    w.engine, w.iac, w.et = engine, iac, et
    # The IAC's LegalTextManager (DIAAT-373: a role held in a jurisdiction).
    w.ltm = add_user(engine)
    add_member(engine, w.ltm, iac, role="LegalTextManager")
    # A SystemAdministrator (the Entra role), a judge in the IAC.
    w.sysadmin = add_user(engine, roles=("Judge", "SystemAdministrator"))
    add_member(engine, w.sysadmin, iac)
    # A second LegalTextManager of the IAC, and a JurisdictionAdministrator of the IAC (who has
    # no legal_text.manage, DIAAT-376).
    w.iac_ltm2 = add_user(engine)
    add_member(engine, w.iac_ltm2, iac, role="LegalTextManager")
    w.iac_jadmin = add_user(engine)
    add_member(engine, w.iac_jadmin, iac, role="JurisdictionAdministrator")
    # The ET's LegalTextManager, who is only a judge in the IAC.
    w.et_ltm = add_user(engine)
    add_member(engine, w.et_ltm, iac)
    add_member(engine, w.et_ltm, et, role="LegalTextManager")
    # An ET judge, and an IAC judge.
    w.et_judge = add_user(engine)
    add_member(engine, w.et_judge, et)
    w.iac_judge = add_user(engine)
    add_member(engine, w.iac_judge, iac)
    return w


def client(world, user):
    return client_as(_app(), world.engine, user)


def row(world, jurisdiction) -> DocumentContent | None:
    with Session(world.engine) as session:
        return session.exec(select(DocumentContent).where(DocumentContent.jurisdiction_id == jurisdiction.id)).first()


def _iac_row_snapshot(world):
    stored = row(world, world.iac)
    return None if stored is None else (stored.id, stored.content, stored.updated_at)


def _names(response) -> list[str]:
    return [lst["name"] for lst in response.json()["lists"]]


# ---------------------------------------------------------------------------
# The editor shows only the Legal Text Manager's own jurisdiction's lists
# ---------------------------------------------------------------------------


def test_an_et_legal_text_manager_sees_the_ets_lists_not_the_iacs(world):
    read = client(world, world.et_ltm).get(LISTS, headers=ET)
    assert (read.status_code, _names(read)) == (200, [])  # nothing built in: the ET has no lists yet


def test_an_iac_legal_text_manager_sees_the_iacs_lists(world):
    assert _names(client(world, world.ltm).get(LISTS, headers=IAC)) == ["Hearing types"]


def test_the_editor_follows_the_tabs_jurisdiction(world):
    """The ET's Legal Text Manager, also an IAC judge, sees the ET's in an ET tab, nothing in an IAC tab."""
    c = client(world, world.et_ltm)
    assert c.get(LISTS, headers=ET).status_code == 200
    refused = c.get(LISTS, headers=IAC)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "permission_denied")


# ---------------------------------------------------------------------------
# No reading or changing another jurisdiction's lists, either way
# ---------------------------------------------------------------------------


def _every_request(c, headers) -> dict:
    """Every legal wording route, with a valid body, by name."""
    item = {"title": "T", "values": {}}
    return {
        "read": c.get(LISTS, headers=headers),
        "add list": c.post(LISTS, json=HEARINGS | {"name": "New"}, headers=headers),
        "change list": c.put(f"{LISTS}/hearing_types", json={"name": "Renamed", "parts": []}, headers=headers),
        "delete list": c.delete(f"{LISTS}/hearing_types", headers=headers),
        "add item": c.post(f"{LISTS}/hearing_types/items", json=item, headers=headers),
        "change item": c.put(f"{LISTS}/hearing_types/items/face_to_face", json=item, headers=headers),
        "delete item": c.delete(f"{LISTS}/hearing_types/items/face_to_face", headers=headers),
        "order items": c.put(f"{LISTS}/hearing_types/order", json={"item_ids": ["face_to_face"]}, headers=headers),
    }


def test_an_et_legal_text_manager_cannot_read_or_change_the_iacs_lists(world):
    before = _iac_row_snapshot(world)
    for name, response in _every_request(client(world, world.et_ltm), IAC).items():
        assert response.status_code == 403, name
        assert response.json()["detail"]["code"] == "permission_denied", name
    assert _iac_row_snapshot(world) == before


def test_an_iac_legal_text_manager_cannot_read_or_change_the_ets_lists(world):
    """The IAC's do not work in the ET: a tab naming it is out of step with their token's
    context (the IAC), for every route (409: the tab reloads, nothing is changed)."""
    for user in (world.ltm, world.iac_ltm2):
        for name, response in _every_request(client(world, user), ET).items():
            assert response.status_code == 409, name
            assert response.json()["detail"]["code"] == "context_changed", name
    assert row(world, world.et) is None


def test_judges_cannot_read_or_change_lists(world):
    for user, headers in ((world.et_judge, ET), (world.iac_judge, IAC)):
        for name, response in _every_request(client(world, user), headers).items():
            assert response.status_code == 403, name
            assert response.json()["detail"]["code"] == "permission_denied", name


def test_no_other_role_reads_or_changes_the_lists(world):
    """legal_text.manage is the LegalTextManager's alone (DIAAT-376, DIAAT-389): not a
    SystemAdministrator's, nor a JurisdictionAdministrator's."""
    for user in (world.sysadmin, world.iac_jadmin):
        c = client(world, user)
        for response in (c.get(LISTS, headers=IAC), c.post(LISTS, json=HEARINGS | {"name": "New"}, headers=IAC)):
            assert (response.status_code, response.json()["detail"]["code"]) == (403, "permission_denied")
    assert client(world, world.iac_ltm2).post(LISTS, json=HEARINGS | {"name": "New"}, headers=IAC).status_code == 201


def test_a_system_administrator_cannot_name_another_jurisdiction(world):
    for name, response in _every_request(client(world, world.sysadmin), ET).items():
        assert (response.status_code, response.json()["detail"]["code"]) == (409, "context_changed"), name


def test_a_refusal_is_audited_without_the_wording(world):
    client(world, world.et_judge).get(LISTS, headers=ET)
    with Session(world.engine) as session:
        [denied] = session.exec(select(AuditLog).where(AuditLog.event_type == "ACCESS_DENIED")).all()
    assert denied.outcome == "denied"
    assert denied.resource == f"GET {LISTS}"


# ---------------------------------------------------------------------------
# A save is the jurisdiction's alone, audited without its wording, and read at once
# ---------------------------------------------------------------------------


def test_an_et_save_is_the_ets_alone(world):
    iac_before = _iac_row_snapshot(world)
    assert client(world, world.et_ltm).post(LISTS, json=HEARINGS, headers=ET).status_code == 201

    stored = row(world, world.et)
    assert [lst["name"] for lst in stored.content["lists"]] == ["Hearing types"]
    assert stored.id != 1  # id 1 is the IAC's
    assert _iac_row_snapshot(world) == iac_before  # untouched: content and updated_at


def test_a_change_is_audited_by_list_and_never_carries_the_wording(world):
    c = client(world, world.et_ltm)
    created = c.post(LISTS, json=HEARINGS, headers=ET).json()
    c.post(f"{LISTS}/{created['id']}/items", json={"title": "ZEBRA-TITLE", "values": {}}, headers=ET)
    with Session(world.engine) as session:
        edits = session.exec(select(AuditLog).where(AuditLog.event_type == "jurisdiction.edit")).all()
    assert [(e.detail["code"], e.detail["fields"], e.detail["change"]) for e in edits] == [
        ("ET", ["legal_wording"], "created content list"),
        ("ET", ["legal_wording"], "created content list item"),
    ]
    assert all(e.outcome == "success" for e in edits)
    assert "ZEBRA" not in json.dumps([e.detail for e in edits])


def test_the_cache_is_per_jurisdiction_and_follows_a_save(world):
    assert content_loader.get_document_content(world.et.id) == {}
    client(world, world.et_ltm).post(LISTS, json=HEARINGS, headers=ET)
    assert [lst["name"] for lst in content_loader.get_document_content(world.et.id)["lists"]] == ["Hearing types"]
    assert content_loader.get_document_content(IAC_JURISDICTION_ID) == IAC_WORDING
