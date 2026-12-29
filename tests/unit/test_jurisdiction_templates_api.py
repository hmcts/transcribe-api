"""DIAAT-344: the product team uploads a jurisdiction's Word template in the admin area,
links each box to a field, and judges choose it and get a document from it, with no
code change or release. Real lookups on SQLite.

AC1: an uploaded template whose boxes are all linked can be used by judges.
AC2: saving with a box unlinked says which box.
AC3: only a JurisdictionAdministrator of the jurisdiction can manage its templates (DIAAT-406: not a
judge, a LegalTextManager, the JurisdictionSuperAdministrator, nor a SystemAdministrator).

DIAAT-346: the product team previews a template with sample details before any judge
sees it, and is told in plain words when the preview fails.

DIAAT-336: a jurisdiction starts a template from a copy of one shared as a base.
DIAAT-339: changes to a template do not disrupt a judge's drafts or finished documents.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import random
import tempfile
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from docx import Document
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from tests.unit.flag_helpers import set_redesign
from tests.unit.jurisdiction_fixtures import (
    add_jurisdiction,
    add_member,
    add_user,
    client_as,
    jurisdiction_route_app,
)
from tests.unit.template_docx import JUDGMENT, Sdt, content_controls, document_text, fill_paragraph, make_template
from transcribe_api.documents.content_loader import get_document_content, save_document_content
from transcribe_api.domain.assignments import add_assignment
from transcribe_api.domain.models_dictation import (
    AuditLog,
    JurisdictionTemplate,
    LiveTranscriptDraft,
    RoleAssignment,
    SettingVersion,
    Transcription,
    TranscriptionJob,
    User,
)
from transcribe_api.domain.models_recording import Hearing, HearingWorkspace
from transcribe_api.jurisdiction_templates import revision_of

pytestmark = pytest.mark.real_jurisdictions


def _legal_frameworks(jurisdiction_id, *frameworks: dict) -> None:
    """The jurisdiction's legal frameworks, in this order, as migration 0021 made them a list:
    the list (id legal_frameworks) that templates saved before content lists choose from.
    With none, the list is there but empty, as when every framework has been deleted."""
    content = copy.deepcopy(get_document_content(jurisdiction_id))
    frameworks_list = {
        "id": "legal_frameworks",
        "name": "Legal frameworks",
        "parts": [
            {"id": "content", "name": "Content", "tag": "LegalFramework", "kind": "long_text"},
            {"id": "issues", "name": "Issues", "tag": "Issues", "kind": "lines"},
        ],
        "items": [
            {
                "id": f["id"],
                "title": f["title"],
                "values": {"content": f.get("content", ""), "issues": f.get("issues", [])},
                "retired": False,
            }
            for f in frameworks
        ],
    }
    others = [lst for lst in content.get("lists", []) if lst.get("id") != "legal_frameworks"]
    save_document_content(jurisdiction_id, {**content, "lists": [frameworks_list, *others]})


TEMPLATE = make_template(JUDGMENT)
OPTIONAL = ("Party2", "Party2Title", "Party2Rep")


@pytest.fixture
def admin_app(jurisdiction_db, monkeypatch):
    from transcribe_api.api import routes_dictation_privileged

    monkeypatch.setattr(routes_dictation_privileged, "get_engine", lambda: jurisdiction_db)
    app = FastAPI()
    app.include_router(routes_dictation_privileged.router, prefix="/api")
    return app


@pytest.fixture
def et(jurisdiction_db):
    return add_jurisdiction(jurisdiction_db, "ET")


@pytest.fixture
def as_admin(jurisdiction_db, admin_app, et):
    admin = add_user(jurisdiction_db, "admin@example.test")
    add_member(jurisdiction_db, admin, et, role="admin")
    return client_as(admin_app, jurisdiction_db, admin, ctx=("ET", "JurisdictionAdministrator"))


@pytest.fixture
def judge_app(jurisdiction_db, monkeypatch):
    from transcribe_api.api import routes_dictation, routes_jurisdictions

    monkeypatch.setattr(routes_jurisdictions, "get_engine", lambda: jurisdiction_db)
    monkeypatch.setattr(routes_dictation, "get_engine", lambda: jurisdiction_db)
    return jurisdiction_route_app()


@pytest.fixture
def as_et_judge(jurisdiction_db, judge_app, et):
    judge = add_user(jurisdiction_db, "judge@example.test")
    add_member(jurisdiction_db, judge, et)
    client = client_as(judge_app, jurisdiction_db, judge)
    client.headers["X-Jurisdiction"] = "ET"
    return client


def upload(client, data=TEMPLATE, name="ET judgment.docx", **params):
    query = f"?{urllib.parse.urlencode(params)}" if params else ""
    return client.post(
        f"/api/admin/jurisdictions/ET/templates{query}",
        content=data,
        headers={"Content-Type": "application/octet-stream", "X-Upload-Filename": urllib.parse.quote(name)},
    )


SIGN_OFF = {"service_lead": "A Lead", "confirmed": True}


def complete(template: dict, **changes) -> dict:
    """The admin's save: the proposed fields, Party 2 optional, with ``changes``."""
    fields = [{**f, "required": False} if f["tag"] in OPTIONAL else f for f in template["fields"]]
    return {
        "name": template["name"],
        "service": None,
        "fields": fields,
        "stage": "live",
        "sign_off": SIGN_OFF,
        "version": template["version"],
        **changes,
    }


def _audit(engine) -> list[tuple[str, dict]]:
    with Session(engine) as session:
        return [(r.event_type, r.detail) for r in session.exec(select(AuditLog)).all()]


# The admin area ---------------------------------------------------------------------


def test_an_upload_lists_the_templates_boxes_as_fields(jurisdiction_db, as_admin):
    response = upload(as_admin)

    assert response.status_code == 201
    template = response.json()
    assert (template["name"], template["file_name"], template["enabled"], template["problems"]) == (
        "ET judgment",
        "ET judgment.docx",
        False,  # not for judges until the admin has checked it
        [],
    )
    fields = {f["tag"]: f for f in template["fields"]}
    assert list(fields) == [b["key"] for b in template["boxes"]]
    assert fields["Party1Title"] == {
        "tag": "Party1Title",
        "label": "Party1Title",
        "type": "dropdown",
        "required": True,
        "options": ["Claimant", "Respondent"],
        "source": None,
    }
    assert fields["JudgmentText"]["type"] == "dictated"
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json() == [template]
    (action, detail), *_ = _audit(jurisdiction_db)
    assert (action, detail) == (
        "template.add",
        {"code": "ET", "change": "uploaded", "boxes": 10, "stage": "draft", "sign_off": None},
    )


def test_a_second_upload_with_the_same_name_gets_a_name_of_its_own(as_admin):
    upload(as_admin)
    assert upload(as_admin).json()["name"] == "ET judgment (2)"


def test_saving_with_a_box_unlinked_names_the_box(as_admin):
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [f for f in body["fields"] if f["tag"] != "Party2Rep"]

    response = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "template_not_ready"
    assert detail["problems"] == ["The box “Party2Rep” (Party2Rep) has no field linked to it."]
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json() == [template]  # nothing saved


def test_a_field_cannot_be_added_and_a_dropdown_needs_options(as_admin):
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [
        {**f, "type": "dropdown", "options": []} if f["tag"] == "Reference" else f for f in body["fields"]
    ] + [{"tag": "Costs", "label": "Costs", "type": "text", "required": False}]

    detail = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()["detail"]

    assert detail["problems"] == [
        "“Reference” needs at least one option, or a content list to choose from.",
        "“Costs” (Costs) is not a box in the template: fields cannot be added.",
    ]


def test_a_choices_options_can_be_up_to_400_characters(as_admin, as_et_judge):
    """DIAAT-525: an option with the full standard wording (the IAC's fee awards) saves,
    on Choose one and Choose several; a longer one is refused, saying which."""
    template = upload(as_admin).json()
    path = f"/api/admin/jurisdictions/ET/templates/{template['id']}"
    longest = "A fee award is made " + "x" * 380
    assert len(longest) == 400
    body = complete(template)
    body["fields"] = [
        {**f, "type": "multi_select", "options": [longest, "No fee award"]} if f["tag"] == "Reference" else f
        for f in body["fields"]
    ]
    body["fields"] = [
        {**f, "options": ["Claimant", longest]} if f["tag"] == "Party1Title" else f for f in body["fields"]
    ]

    saved = as_admin.put(path, json=body)

    assert saved.status_code == 200, saved.text
    stored = {f["tag"]: f["options"] for f in saved.json()["fields"]}
    assert stored["Reference"] == [longest, "No fee award"]
    assert stored["Party1Title"] == ["Claimant", longest]
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    offered = {f["tag"]: [o["value"] for o in f["options"]] for f in available["fields"]}
    assert offered["Party1Title"] == ["Claimant", longest]

    body["version"] = saved.json()["version"]
    body["fields"] = [
        {**f, "options": ["Claimant", longest + "y"]} if f["tag"] == "Party1Title" else f for f in body["fields"]
    ]
    detail = as_admin.put(path, json=body).json()["detail"]
    assert detail["problems"] == ["Option 2 of “Party1Title” is 401 characters: an option can be up to 400."]


def test_the_admin_relabels_retypes_and_reorders_fields_and_switches_it_on(as_admin):
    template = upload(as_admin).json()
    body = complete(template, name="Judgment", service="England and Wales")
    fields = [{**f, "label": "Date of hearing"} if f["tag"] == "HearingDate" else f for f in reversed(body["fields"])]
    body["fields"] = [{**f, "options": ["stray"]} if f["tag"] == "Reference" else f for f in fields]

    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)

    assert saved.status_code == 200
    result = saved.json()
    assert (result["name"], result["service"], result["enabled"], result["problems"]) == (
        "Judgment",
        "England and Wales",
        True,
        [],
    )
    assert [f["tag"] for f in result["fields"]] == [f["tag"] for f in reversed(template["fields"])]
    by_tag = {f["tag"]: f for f in result["fields"]}
    assert by_tag["HearingDate"]["label"] == "Date of hearing"
    assert by_tag["Reference"]["options"] == []  # a text field has no options


def test_a_save_from_a_stale_form_is_refused(as_admin):
    template = upload(as_admin).json()
    path = f"/api/admin/jurisdictions/ET/templates/{template['id']}"
    assert as_admin.put(path, json=complete(template)).status_code == 200
    stale = as_admin.put(path, json=complete(template, name="Other"))
    assert stale.status_code == 409


def test_a_save_sent_as_octet_stream_keeps_text_the_waf_would_block(as_admin):
    """Front Door's WAF blocks a JSON body whose text looks like code, so the browser
    sends the same JSON as application/octet-stream."""
    template = upload(as_admin).json()
    name = "Select the reason from the list -- <u>{{Reference}}</u>"
    saved = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        content=json.dumps(complete(template, name=name)),
        headers={"Content-Type": "application/octet-stream"},
    )
    assert saved.status_code == 200
    assert saved.json()["name"] == name
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]["name"] == name


@pytest.mark.parametrize(
    ("content", "content_type", "status"),
    [
        ("{}", "text/plain", 415),
        ("{}", None, 415),
        ("not json", "application/octet-stream", 422),
        (b"\xff", "application/octet-stream", 422),  # not UTF-8
        ('{"name": "Missing its fields"}', "application/octet-stream", 422),
    ],
)
def test_a_save_in_another_form_is_refused(as_admin, content, content_type, status):
    template = upload(as_admin).json()
    headers = {"Content-Type": content_type} if content_type else {}

    refused = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", content=content, headers=headers)

    assert refused.status_code == status
    if status == 422:
        assert all(error["loc"][0] == "body" for error in refused.json()["detail"])
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json() == [template]  # nothing saved


def test_the_api_description_gives_the_saves_body_in_both_forms(admin_app):
    """The body is read by a dependency, so FastAPI is told what it is."""
    operation = admin_app.openapi()["paths"]["/api/admin/jurisdictions/{code}/templates/{template_id}"]["put"]
    body = operation["requestBody"]
    assert body["required"] is True
    assert set(body["content"]) == {"application/octet-stream", "application/json"}
    schema = body["content"]["application/octet-stream"]["schema"]
    assert {"name", "fields", "version"} <= set(schema["required"])
    rule = schema["properties"]["fields"]["items"]["properties"]["rules"]
    assert "$ref" not in json.dumps(rule)  # nested models written out


def test_a_new_file_keeps_the_linked_fields_and_waits_for_its_new_boxes(as_admin):
    template = upload(as_admin).json()
    path = f"/api/admin/jurisdictions/ET/templates/{template['id']}"
    relabelled = complete(template)
    relabelled["fields"] = [
        {**f, "label": "Case number"} if f["tag"] == "Reference" else f for f in relabelled["fields"]
    ]
    enabled = as_admin.put(path, json=relabelled).json()

    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    stale = upload(as_admin, new_file, "v2.docx", replace=template["id"], version=template["version"])
    assert stale.status_code == 409
    replaced = upload(as_admin, new_file, "v2.docx", replace=template["id"], version=enabled["version"])

    assert replaced.status_code == 200
    result = replaced.json()
    assert (result["file_name"], result["enabled"]) == ("v2.docx", False)  # off until complete
    assert result["problems"] == ["The box “Costs” (Costs) has no field linked to it."]
    assert {f["tag"]: f["label"] for f in result["fields"]}["Reference"] == "Case number"
    assert len(as_admin.get("/api/admin/jurisdictions/ET/templates").json()) == 1


def test_a_long_names_copy_keeps_its_number_within_the_limit(as_admin):
    name = "J" * 210 + ".docx"
    first = upload(as_admin, name=name).json()["name"]
    second = upload(as_admin, name=name).json()["name"]
    assert len(first) == len(second) == 200
    assert second.endswith(" (2)")


def test_a_template_is_deleted(jurisdiction_db, as_admin):
    template = upload(as_admin).json()
    assert as_admin.delete(f"/api/admin/jurisdictions/ET/templates/{template['id']}").status_code == 204
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json() == []
    ((_, detail),) = [a for a in _audit(jurisdiction_db) if a[0] == "template.delete"]
    assert (detail["code"], detail["stage"]) == ("ET", "draft")


# DIAAT-528: only a Draft is deleted, with the redesign on or off (DIAAT-563, T-11) ---------------


@pytest.fixture
def redesign(monkeypatch):
    """The redesign on (so templates_redesign is), every sign-off flag at its default (off)."""
    set_redesign(monkeypatch, True)


def _delete(client, template: dict):
    return client.delete(f"/api/admin/jurisdictions/ET/templates/{template['id']}")


def _listed(client) -> list[str]:
    return [t["id"] for t in client.get("/api/admin/jurisdictions/ET/templates").json()]


def test_with_the_redesign_off_a_live_template_is_not_deleted_either(jurisdiction_db, as_admin):
    live = _enabled_template(as_admin)
    assert live["stage"] == "live"
    refused = _delete(as_admin, live)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "template_not_draft")
    assert _listed(as_admin) == [live["id"]]
    assert not [a for a in _audit(jurisdiction_db) if a[0] == "template.delete"]


@pytest.mark.parametrize("stage", ["live", "test"])
def test_with_the_redesign_on_a_template_that_is_not_a_draft_is_not_deleted(jurisdiction_db, as_admin, redesign, stage):
    template = _enabled_template(as_admin, stage=stage, sign_off=SIGN_OFF if stage == "live" else None)
    assert template["stage"] == stage
    with Session(jurisdiction_db) as session:
        versions_before = len(session.exec(select(SettingVersion)).all())

    refused = _delete(as_admin, template)

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert (detail["code"], detail["stage"]) == ("template_not_draft", stage)
    assert "Please change its status to Draft" in detail["message"]
    # Nothing changed: still listed, in its stage, no history written, nothing audited.
    (kept,) = as_admin.get("/api/admin/jurisdictions/ET/templates").json()
    assert kept["id"] == template["id"]
    assert kept["stage"] == stage
    with Session(jurisdiction_db) as session:
        assert len(session.exec(select(SettingVersion)).all()) == versions_before
    assert not [a for a in _audit(jurisdiction_db) if a[0] == "template.delete"]


def test_with_the_redesign_on_a_draft_is_deleted_and_the_audit_says_its_stage_and_version(
    jurisdiction_db, as_admin, redesign
):
    template = upload(as_admin).json()
    assert template["stage"] == "draft"

    assert _delete(as_admin, template).status_code == 204

    assert _listed(as_admin) == []
    (audit,) = [a for a in _audit(jurisdiction_db) if a[0] == "template.delete"]
    assert audit[1]["code"] == "ET"
    assert audit[1]["stage"] == "draft"
    with Session(jurisdiction_db) as session:
        newest = session.exec(
            select(SettingVersion)
            .where(SettingVersion.object_id == UUID(template["id"]))
            .order_by(SettingVersion.number.desc())  # type: ignore[attr-defined]
        ).first()
    assert newest is not None  # the history is kept
    assert audit[1]["version"] == newest.number


def test_a_live_template_is_deleted_after_it_is_moved_to_draft(jurisdiction_db, as_admin, redesign):
    live = _enabled_template(as_admin)
    assert _delete(as_admin, live).status_code == 409
    drafted = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{live['id']}", json=complete(live, stage="draft", sign_off=None)
    )
    assert drafted.status_code == 200, drafted.text

    assert _delete(as_admin, drafted.json()).status_code == 204
    (audit,) = [a for a in _audit(jurisdiction_db) if a[0] == "template.delete"]
    assert audit[1]["stage"] == "draft"


def test_with_the_redesign_on_a_draft_started_with_a_deleted_template_can_still_be_finished(
    as_admin, as_et_judge, stored, redesign
):
    """DIAAT-339 with the draft-only rule: history and file are kept, so the judge's draft finishes."""
    template = _enabled_template(as_admin)
    started = _offered(as_et_judge)
    drafted = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        json=complete(template, stage="draft", sign_off=None),
    )
    assert drafted.status_code == 200, drafted.text
    assert _delete(as_admin, drafted.json()).status_code == 204

    assert as_et_judge.get("/api/jurisdictions/templates").json() == []
    response = _finish(as_et_judge, started)
    assert response.status_code == 200, response.text
    assert "Case Number: 1234/2026" in document_text(stored[response.json()["document_blob_path"]])


def test_with_the_redesign_on_a_template_of_another_jurisdiction_or_an_unknown_one_is_not_deleted(
    jurisdiction_db, admin_app, as_admin, et, redesign
):
    template = upload(as_admin).json()
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    user = add_user(jurisdiction_db)
    add_member(jurisdiction_db, user, iac, role="admin")
    other = client_as(admin_app, jurisdiction_db, user, ctx=("IAC", "JurisdictionAdministrator"))

    refused = _delete(other, template)  # from the wrong jurisdiction's administrator
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "jurisdiction_not_in_scope"
    # Their own jurisdiction does not have it either.
    assert other.delete(f"/api/admin/jurisdictions/IAC/templates/{template['id']}").status_code == 404
    # (client_as swaps the app's signed-in user, so look in the database, not through as_admin.)
    with Session(jurisdiction_db) as session:
        assert session.get(JurisdictionTemplate, UUID(template["id"])) is not None
    assert other.delete(f"/api/admin/jurisdictions/IAC/templates/{uuid4()}").status_code == 404


# DIAAT-563 (T-4, T-10, S-6.9): with templates_redesign on, a Draft is saved before every box is complete ----

UNLINKED = "The box \u201cParty2Rep\u201d (Party2Rep) has no field linked to it."


def _without_party2_rep(template: dict, **changes) -> dict:
    body = complete(template, **changes)
    body["fields"] = [f for f in body["fields"] if f["tag"] != "Party2Rep"]
    return body


def _template_row(jurisdiction_db, template: dict) -> JurisdictionTemplate:
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert row is not None
        session.expunge(row)
        return row


def _version_count(jurisdiction_db) -> int:
    with Session(jurisdiction_db) as session:
        return len(session.exec(select(SettingVersion)).all())


def test_with_the_redesign_on_a_draft_with_a_box_unlinked_is_saved_with_its_problems(
    jurisdiction_db, as_admin, redesign
):
    template = upload(as_admin).json()
    body = _without_party2_rep(template, name="Work in progress", stage="draft", sign_off=None)

    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)

    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert (result["name"], result["stage"], result["enabled"]) == ("Work in progress", "draft", False)
    assert result["problems"] == [UNLINKED]
    assert [i["message"] for i in result["problem_items"]] == [UNLINKED]
    assert "Party2Rep" not in [f["tag"] for f in result["fields"]]
    assert result["version"] != template["version"]
    # Stored, so a reload finds the same thing.
    (listed,) = as_admin.get(TEMPLATES).json()
    assert listed == result
    # The audit record says it was saved with one problem left.
    edit = [d for a, d in _audit(jurisdiction_db) if a == "template.edit"]
    assert edit == [
        {
            "code": "ET",
            "change": "fields",
            "stage": "draft",
            "sign_off": None,
            "shared_as_base": False,
            "problems": 1,
        }
    ]


def test_with_the_redesign_on_a_draft_with_a_field_that_is_not_complete_is_saved(as_admin, redesign):
    """Problems of the other kind (a choice with nothing to choose from) are kept in a Draft too."""
    template = upload(as_admin).json()
    body = complete(template, stage="draft", sign_off=None)
    body["fields"] = [
        {**f, "type": "dropdown", "options": []} if f["tag"] == "Reference" else f for f in body["fields"]
    ]

    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)

    assert saved.status_code == 200, saved.text
    assert saved.json()["problems"] == [
        "\u201cReference\u201d needs at least one option, or a content list to choose from."
    ]


def test_with_the_redesign_on_a_draft_naming_a_list_the_jurisdiction_does_not_have_is_saved_and_test_refuses_it(
    as_admin, redesign
):
    template = upload(as_admin).json()
    asked = {"type": "dropdown", "options": [], "content_list": "no_such_list"}

    def body(**changes):
        fields = [{**f, **asked} if f["tag"] == "Reference" else f for f in complete(template)["fields"]]
        return {**complete(template, **changes), "fields": fields}

    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body(stage="draft", sign_off=None))
    assert saved.status_code == 200, saved.text
    assert [i["tag"] for i in saved.json()["problem_items"]] == ["Reference"]
    assert saved.json()["problems"] == []  # a list problem is not a field problem: it is in problem_items only

    refused = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body(stage="test", version=saved.json()["version"]))
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "template_not_ready")
    assert refused.json()["detail"]["problems"]


@pytest.mark.parametrize("stage", ["test", "live"])
def test_with_the_redesign_on_test_and_live_still_refuse_a_box_unlinked_and_save_nothing(
    jurisdiction_db, as_admin, redesign, stage
):
    template = upload(as_admin).json()
    before = (_template_row(jurisdiction_db, template).fields, _version_count(jurisdiction_db))
    body = _without_party2_rep(template, name="Renamed", stage=stage, sign_off=SIGN_OFF if stage == "live" else None)

    refused = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)

    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert detail["code"] == "template_not_ready"
    assert detail["problems"] == [UNLINKED]
    assert as_admin.get(TEMPLATES).json() == [template]  # nothing saved: not the name, not the fields
    assert (_template_row(jurisdiction_db, template).fields, _version_count(jurisdiction_db)) == before
    assert not [a for a, _ in _audit(jurisdiction_db) if a == "template.edit"]


def test_with_the_redesign_on_the_same_save_is_kept_as_a_draft_and_refused_as_test_or_live(as_admin, redesign):
    """The stage the save asks for decides, whatever the problems: one body, three stages."""
    template = upload(as_admin).json()
    results = {}
    for stage in ("test", "live", "draft"):
        body = _without_party2_rep(template, stage=stage, sign_off=SIGN_OFF if stage == "live" else None)
        results[stage] = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body).status_code
    assert results == {"test": 400, "live": 400, "draft": 200}


def test_with_the_redesign_on_a_live_template_with_a_problem_is_refused_not_moved_to_draft(as_admin, redesign):
    live = _enabled_template(as_admin)
    assert live["stage"] == "live"

    refused = as_admin.put(f"{TEMPLATES}/{live['id']}", json=_without_party2_rep(live))  # still asks for Live

    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "template_not_ready")
    (kept,) = as_admin.get(TEMPLATES).json()
    assert kept == live  # still Live, still signed off, not changed
    assert kept["sign_off"] is not None

    # Only an explicit move to Draft carries the problem, and it clears the sign-off as any move to Draft does.
    drafted = as_admin.put(f"{TEMPLATES}/{live['id']}", json=_without_party2_rep(live, stage="draft", sign_off=None))
    assert drafted.status_code == 200, drafted.text
    assert (drafted.json()["stage"], drafted.json()["sign_off"], drafted.json()["problems"]) == (
        "draft",
        None,
        [UNLINKED],
    )


def test_with_the_redesign_on_a_save_without_a_stage_follows_enabled_so_off_is_a_draft(as_admin, redesign):
    template = upload(as_admin).json()
    body = _without_party2_rep(template)
    del body["stage"], body["sign_off"]

    assert as_admin.put(f"{TEMPLATES}/{template['id']}", json={**body, "enabled": True}).status_code == 400
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json={**body, "enabled": False})
    assert saved.status_code == 200, saved.text
    assert saved.json()["stage"] == "draft"


def test_with_the_redesign_on_an_incomplete_draft_is_completed_and_then_goes_live(as_admin, redesign):
    template = upload(as_admin).json()
    draft = as_admin.put(
        f"{TEMPLATES}/{template['id']}", json=_without_party2_rep(template, stage="draft", sign_off=None)
    )
    assert draft.json()["problems"] == [UNLINKED]

    fixed = complete(draft.json())
    fixed["fields"] = [*fixed["fields"], *[f for f in template["fields"] if f["tag"] == "Party2Rep"]]
    live = as_admin.put(f"{TEMPLATES}/{template['id']}", json={**fixed, "version": draft.json()["version"]})

    assert live.status_code == 200, live.text
    assert (live.json()["stage"], live.json()["problems"], live.json()["problem_items"]) == ("live", [], [])


def test_with_the_redesign_on_the_stale_version_is_still_refused_for_a_draft_with_problems(as_admin, redesign):
    template = upload(as_admin).json()
    path = f"{TEMPLATES}/{template['id']}"
    assert as_admin.put(path, json=_without_party2_rep(template, stage="draft", sign_off=None)).status_code == 200

    stale = as_admin.put(path, json=_without_party2_rep(template, stage="draft", sign_off=None))

    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "edit_conflict")


def test_with_the_redesign_on_a_field_that_cannot_be_stored_is_still_refused_in_a_draft(as_admin, redesign):
    template = upload(as_admin).json()
    body = complete(template, stage="draft", sign_off=None)
    for bad in (
        {**body["fields"][0], "label": ""},  # blank label
        {**body["fields"][0], "label": "x" * 1000},  # over-long text
        {**body["fields"][0], "type": "no_such_type"},  # unknown type
    ):
        refused = as_admin.put(f"{TEMPLATES}/{template['id']}", json={**body, "fields": [bad, *body["fields"][1:]]})
        assert refused.status_code == 422, refused.text
    assert as_admin.get(TEMPLATES).json() == [template]


def test_with_the_redesign_on_the_history_records_an_incomplete_draft_as_a_version(jurisdiction_db, as_admin, redesign):
    template = upload(as_admin).json()
    before = _template_history(as_admin, template["id"])

    saved = as_admin.put(
        f"{TEMPLATES}/{template['id']}", json=_without_party2_rep(template, stage="draft", sign_off=None)
    )
    assert saved.status_code == 200, saved.text

    versions = _template_history(as_admin, template["id"])
    assert len(versions) == len(before) + 1
    with Session(jurisdiction_db) as session:
        newest = session.exec(
            select(SettingVersion)
            .where(SettingVersion.object_id == UUID(template["id"]))
            .order_by(SettingVersion.number.desc())  # type: ignore[attr-defined]
        ).first()
    assert newest is not None
    assert "Party2Rep" not in [f["tag"] for f in newest.snapshot["fields"]]
    assert newest.snapshot["stage"] == "draft"


def test_with_the_redesign_on_a_judge_is_not_offered_an_incomplete_draft(as_admin, as_et_judge, redesign):
    live = _enabled_template(as_admin)
    assert [t["id"] for t in as_et_judge.get("/api/jurisdictions/templates").json()] == [live["id"]]

    drafted = as_admin.put(f"{TEMPLATES}/{live['id']}", json=_without_party2_rep(live, stage="draft", sign_off=None))
    assert drafted.status_code == 200, drafted.text

    assert as_et_judge.get("/api/jurisdictions/templates").json() == []


def test_with_the_redesign_off_a_draft_with_a_box_unlinked_is_refused_as_before(jurisdiction_db, as_admin):
    template = upload(as_admin).json()
    body = _without_party2_rep(template, stage="draft", sign_off=None)

    refused = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)

    assert refused.status_code == 400
    detail = refused.json()["detail"]
    assert (detail["code"], detail["problems"]) == ("template_not_ready", [UNLINKED])
    assert as_admin.get(TEMPLATES).json() == [template]
    assert not [a for a, _ in _audit(jurisdiction_db) if a == "template.edit"]


def test_with_the_redesign_on_a_complete_save_has_the_audit_record_it_had_before(jurisdiction_db, as_admin, redesign):
    template = upload(as_admin).json()
    assert (
        as_admin.put(f"{TEMPLATES}/{template['id']}", json=complete(template, stage="draft", sign_off=None)).status_code
        == 200
    )
    (detail,) = [d for a, d in _audit(jurisdiction_db) if a == "template.edit"]
    assert "problems" not in detail  # only a save that leaves problems says so


@pytest.mark.parametrize(
    ("headers", "data", "status"),
    [
        ({"Content-Type": "multipart/form-data; boundary=x", "X-Upload-Filename": "t.docx"}, TEMPLATE, 415),
        ({"Content-Type": "application/octet-stream", "X-Upload-Filename": "t.pdf"}, TEMPLATE, 400),
        (
            {"Content-Type": "application/octet-stream", "X-Upload-Filename": "t.docx"},
            b"x" * (2 * 1024 * 1024 + 1),
            413,
        ),
        ({"Content-Type": "application/octet-stream", "X-Upload-Filename": "t.docx"}, b"not a zip", 400),
    ],
    ids=["multipart", "not-docx-name", "too-large", "not-a-docx"],
)
def test_only_a_raw_docx_within_the_limit_is_taken(jurisdiction_db, as_admin, headers, data, status):
    response = as_admin.post("/api/admin/jurisdictions/ET/templates", content=data, headers=headers)
    assert response.status_code == status
    with Session(jurisdiction_db) as session:
        assert session.exec(select(JurisdictionTemplate)).all() == []


def test_a_file_benchnotes_cannot_fill_says_why(as_admin):
    response = upload(as_admin, make_template([["No boxes here"]]))
    assert (response.status_code, response.json()["detail"]) == (
        400,
        "The document has no fill-in boxes (content controls).",
    )


@pytest.mark.parametrize("role", ["Judge", "LegalTextManager", "JurisdictionSuperAdministrator"])
def test_only_the_jurisdictions_administrator_may_manage_templates(jurisdiction_db, admin_app, et, role):
    user = add_user(jurisdiction_db)
    if role == "JurisdictionSuperAdministrator":
        with Session(jurisdiction_db) as session:
            add_assignment(session, role=role, jurisdiction_id=None, user_id=user.id)
            session.commit()
        client = client_as(admin_app, jurisdiction_db, user, ctx=(None, role))
    else:
        add_member(jurisdiction_db, user, et, role=role)
        client = client_as(admin_app, jurisdiction_db, user, ctx=("ET", role))
    some_id = "00000000-0000-4000-8000-000000000000"
    some = f"/api/admin/jurisdictions/ET/templates/{some_id}"
    for refused in (
        client.get("/api/admin/jurisdictions/ET/templates"),
        upload(client),
        client.put(some, json={}),
        client.delete(some),
        client.post(f"{some}/preview", json={"version": ""}),
        client.post(f"{some}/preview-blocks", json={"version": ""}),
        client.get(f"{some}/form"),
    ):
        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "permission_denied"
    with Session(jurisdiction_db) as session:
        assert session.exec(select(JurisdictionTemplate)).all() == []


def test_a_system_administrator_has_no_part_in_templates(jurisdiction_db, admin_app, et):
    user = add_user(jurisdiction_db, roles=("SystemAdministrator",))
    client = client_as(admin_app, jurisdiction_db, user, ctx=None, sysadmin=True)
    assert client.get("/api/admin/jurisdictions/ET/templates").status_code == 403
    assert upload(client).status_code == 403


def test_an_administrator_manages_only_the_templates_of_the_jurisdiction_they_work_in(jurisdiction_db, admin_app, et):
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    user = add_user(jurisdiction_db)
    add_member(jurisdiction_db, user, iac, role="admin")
    client = client_as(admin_app, jurisdiction_db, user, ctx=("IAC", "JurisdictionAdministrator"))
    refused = client.get("/api/admin/jurisdictions/ET/templates")
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "jurisdiction_not_in_scope"
    assert upload(client).status_code == 403


# Judges --------------------------------------------------------------------------------


def _enabled_template(as_admin, **changes) -> dict:
    template = upload(as_admin).json()
    return as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, **changes)
    ).json()


def _to_draft(as_admin, template: dict) -> dict:
    """Move a template back to draft, as an admin must before deleting it (DIAAT-528)."""
    moved = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        json=complete(template, stage="draft", sign_off=None),
    )
    assert moved.status_code == 200, moved.text
    return moved.json()


def test_judges_see_an_enabled_template_with_the_fields_they_fill(jurisdiction_db, as_admin, as_et_judge, et):
    _legal_frameworks(
        et.id, {"id": "unfair", "title": "Unfair dismissal"}, {"id": "wages", "title": "Unlawful deductions"}
    )
    draft = upload(as_admin).json()
    assert as_et_judge.get("/api/jurisdictions/templates").json() == []  # not enabled

    template = upload(as_admin, name="Issues.docx").json()
    body = complete(template)
    body["fields"] = [{**f, "type": "legal_issues"} if f["tag"] == "Party2Rep" else f for f in body["fields"]]
    as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)

    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert (available["id"], available["name"]) == (template["id"], "Issues")
    fields = {f["tag"]: f for f in available["fields"]}
    # BenchNotes fills the jurisdiction, the year and the judgment: the judge is not asked.
    assert set(fields) == {"Reference", "HearingDate", "Party1", "Party1Title", "Party2", "Party2Title", "Party2Rep"}
    assert fields["Party1Title"]["options"] == [
        {"value": "Claimant", "label": "Claimant"},
        {"value": "Respondent", "label": "Respondent"},
    ]
    assert fields["Party2Rep"]["options"] == [
        {"value": "unfair", "label": "Unfair dismissal"},
        {"value": "wages", "label": "Unlawful deductions"},
    ]
    assert draft["id"] != available["id"]


def test_a_text_field_can_start_with_the_signed_in_judges_name(as_admin, as_et_judge):
    """DIAAT-340: the form fills in the judge's name, as the IAC's does; they can change it."""
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [
        {**f, "prefill": "judge_name"} if f["tag"] in ("Party1", "HearingDate") else f for f in body["fields"]
    ]
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()

    stored = {f["tag"]: f for f in saved["fields"]}
    assert stored["Party1"]["prefill"] == "judge_name"
    # Only a text field starts with a name. A field without one stores nothing new, so
    # the previous release reads it and its revision (DIAAT-339) is unchanged.
    assert "prefill" not in stored["HearingDate"]
    assert "prefill" not in stored["Reference"]
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    offered = {f["tag"]: f["prefill"] for f in available["fields"]}
    assert offered["Party1"] == "judge_name"
    assert offered["HearingDate"] is None


def test_a_question_can_be_shown_without_its_title(as_admin, as_et_judge):
    """DIAAT-438: the judge still answers it; only its title is hidden on the form, and
    on the sample form the admin fills before it goes live."""
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [{**f, "hide_label": True} if f["tag"] == "Party1" else f for f in body["fields"]]
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()

    stored = {f["tag"]: f for f in saved["fields"]}
    assert stored["Party1"]["hide_label"] is True
    assert "hide_label" not in stored["Reference"]  # unchanged for the previous release
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    shown = {f["tag"]: f["hide_label"] for f in available["fields"]}
    assert shown["Party1"] is True
    assert shown["Reference"] is False
    sample = as_admin.get(f"/api/admin/jurisdictions/ET/templates/{template['id']}/form").json()
    assert {f["tag"]: f["hide_label"] for f in sample["fields"]} == shown

    body["fields"] = [{**f, "hide_label": False} for f in body["fields"]]
    body["version"] = saved["version"]
    shown_again = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()
    assert all("hide_label" not in f for f in shown_again["fields"])
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert not any(f["hide_label"] for f in available["fields"])


def test_a_choice_can_offer_other_on_the_judges_form(as_admin, as_et_judge):
    """DIAAT-526: a Choose one question offering "Other" is saved with it and tells the
    judge's form; every other field is saved as before, for the previous release."""
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [{**f, "other": True} if f["tag"] == "Party1Title" else f for f in body["fields"]]
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()

    stored = {f["tag"]: f for f in saved["fields"]}
    assert stored["Party1Title"]["other"] is True
    assert "other" not in stored["Reference"]
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    offered = {f["tag"]: f["other"] for f in available["fields"]}
    assert offered["Party1Title"] is True
    assert offered["Reference"] is False


def test_a_copy_of_a_question_is_on_the_judges_form(as_admin, as_et_judge):
    """A Same as another box box repeating a question: judges see that question under the
    box's title, starting with the answer given there, which they can change."""
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [
        {"tag": "Party2Title", "label": "Their title", "type": "same_as", "same_as": "Party1Title"}
        if f["tag"] == "Party2Title"
        else f
        for f in body["fields"]
    ]
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)
    assert saved.status_code == 200, saved.json()

    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    fields = {f["tag"]: f for f in available["fields"]}
    assert fields["Party2Title"] == {
        **fields["Party1Title"],
        "tag": "Party2Title",
        "label": "Their title",
        "required": False,
        "same_as": "Party1Title",
    }
    assert fields["Party1Title"]["same_as"] is None
    sample = as_admin.get(f"/api/admin/jurisdictions/ET/templates/{template['id']}/form").json()
    assert sample["fields"] == available["fields"]


def _revision_of_row(jurisdiction_db, template_id: str) -> str:
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template_id))
        return revision_of(row.sha256, row.fields)


def test_a_template_with_no_group_keeps_its_revision_and_its_stored_fields_through_a_save(
    jurisdiction_db, as_admin, as_et_judge
):
    """P-4: nothing is written for a field with no group, so a template from before groups has
    the same revision after a save that changes nothing or sets no group, and judges are told
    of no group."""
    template = upload(as_admin).json()
    first = as_admin.put(f"{TEMPLATES}/{template['id']}", json=complete(template))
    assert first.status_code == 200, first.text
    before = _revision_of_row(jurisdiction_db, template["id"])

    # The previous web release sends no group; a newer client may send null or a blank one.
    body = complete(first.json())
    body["fields"] = [{**f, "group": [None, "", "  "][i % 3]} if i < 3 else f for i, f in enumerate(body["fields"])]
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)
    assert saved.status_code == 200, saved.text

    assert not any("group" in f for f in saved.json()["fields"])
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert not any("group" in f for f in row.fields)
    assert _revision_of_row(jurisdiction_db, template["id"]) == before
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert available["revision"] == before
    assert all(f["group"] is None for f in available["fields"])


def test_a_question_can_be_put_in_a_group_and_judges_and_the_sample_form_are_told(
    jurisdiction_db, as_admin, as_et_judge
):
    template = upload(as_admin).json()
    first = as_admin.put(f"{TEMPLATES}/{template['id']}", json=complete(template))
    assert first.status_code == 200, first.text
    ungrouped = _revision_of_row(jurisdiction_db, template["id"])
    groups = {"Party1": "  Parties ", "Party1Title": "Parties", "Reference": "The case", "JudgmentText": "Ignored"}
    body = complete(first.json())
    body["fields"] = [{**f, "group": groups[f["tag"]]} if f["tag"] in groups else f for f in body["fields"]]
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)
    assert saved.status_code == 200, saved.text

    stored = {f["tag"]: f for f in saved.json()["fields"]}
    assert stored["Party1"]["group"] == "Parties"  # stripped
    assert stored["Reference"]["group"] == "The case"
    assert "group" not in stored["HearingDate"]
    assert "group" not in stored["JudgmentText"]  # a dictated section is not on the form
    assert _revision_of_row(jurisdiction_db, template["id"]) != ungrouped
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    offered = {f["tag"]: f["group"] for f in available["fields"]}
    assert (offered["Reference"], offered["Party1"], offered["Party1Title"]) == ("The case", "Parties", "Parties")
    assert offered["HearingDate"] is None
    assert "JudgmentText" not in offered
    sample = as_admin.get(f"{TEMPLATES}/{template['id']}/form").json()
    assert sample["fields"] == available["fields"]
    revision = as_et_judge.get(f"/api/jurisdictions/templates/{template['id']}/revisions/{available['revision']}")
    assert {f["tag"]: f["group"] for f in revision.json()["fields"]} == offered

    # Taking every group away goes back to what was stored before groups.
    body = complete(saved.json())
    body["fields"] = [{k: v for k, v in f.items() if k != "group"} for f in body["fields"]]
    again = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)
    assert again.status_code == 200, again.text
    assert _revision_of_row(jurisdiction_db, template["id"]) == ungrouped


def test_a_copy_of_a_question_is_in_the_group_of_its_own_box(as_admin, as_et_judge):
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [
        {**f, "group": "Claimant"}
        if f["tag"] == "Party1Title"
        else {**f, "type": "same_as", "same_as": "Party1Title", "group": "Respondent"}
        if f["tag"] == "Party2Title"
        else f
        for f in body["fields"]
    ]
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)
    assert saved.status_code == 200, saved.text

    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    fields = {f["tag"]: f for f in available["fields"]}
    assert (fields["Party1Title"]["group"], fields["Party2Title"]["group"]) == ("Claimant", "Respondent")
    assert fields["Party2Title"]["same_as"] == "Party1Title"


def test_a_field_starts_only_with_what_benchnotes_knows(as_admin):
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [{**f, "prefill": "court"} if f["tag"] == "Party1" else f for f in body["fields"]]
    assert as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).status_code == 422


def test_judges_of_another_jurisdiction_never_see_it(jurisdiction_db, as_admin, judge_app):
    _enabled_template(as_admin)
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    judge = add_user(jurisdiction_db)
    add_member(jurisdiction_db, judge, iac)
    client = client_as(judge_app, jurisdiction_db, judge)
    assert client.get("/api/jurisdictions/templates", headers={"X-Jurisdiction": "IAC"}).json() == []


@pytest.fixture
def stored(mocker):
    """The documents the submission stores, by blob path."""
    blobs: dict[str, bytes] = {}

    async def create(path, blob_path):
        blobs[blob_path] = Path(path).read_bytes()
        return True

    manager = MagicMock()
    manager.create_blob_from_file = AsyncMock(side_effect=create)
    manager.set_blob_metadata = AsyncMock(return_value=True)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=manager)
    context.__aexit__ = AsyncMock(return_value=False)
    mocker.patch("transcribe_api.api.routes_dictation.AsyncAzureBlobManager", return_value=context)
    mocker.patch(
        "transcribe_api.api.routes_dictation.get_settings",
        return_value=MagicMock(DIRECT_SDK_ACCESS=False, APP_URL="https://benchnotes.test"),
    )
    return blobs


def _submission(template_id: str, values: dict) -> dict:
    return {
        "template_id": template_id,
        "values": values,
        "messages": {"background": [{"speaker": "Judge", "text": "The claim succeeds.", "timestamp": "00:01"}]},
        "notes": "<p>Costs are reserved.</p>",
    }


VALUES = {"Reference": "1234/2026", "HearingDate": "2026-02-12", "Party1": "A Smith", "Party1Title": "Claimant"}


def test_a_judge_gets_a_document_from_the_template_with_no_release(jurisdiction_db, as_admin, as_et_judge, stored):
    template = _enabled_template(as_admin)

    response = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))

    assert response.status_code == 200, response.text
    document = stored[response.json()["document_blob_path"]]
    assert document_text(document) == [
        "Jurisdiction: ET name",
        "Case Number: 1234/2026",
        "Heard on 12 February 2026",
        "A Smith (Claimant)",
        "The claim succeeds.\n\nCosts are reserved.",
        f"© Crown copyright {document_year()}",
    ]
    assert content_controls(document) == {}  # an ordinary document to edit (DIAAT-437)
    submission = json.loads(stored[response.json()["blob_path"]])
    (offered,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert submission["form_data"] == {
        "template_id": template["id"],
        "template_name": "ET judgment",
        # DIAAT-339: the version it was made from.
        "template_revision": offered["revision"],
        "values": VALUES,
    }
    with Session(jurisdiction_db) as session:
        transcription = session.get(Transcription, UUID(response.json()["transcription_id"]))
        assert transcription.title == "ET judgment: 1234/2026"
        # DIAAT-554 (D41): the first text answer is the case reference; its key is kept, and nothing is linked (D2).
        assert (transcription.reference_key, transcription.hearing_id) == ("12342026", None)
        job = session.exec(select(TranscriptionJob)).one()
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
    assert (job.provenance["template"], job.provenance["template_version"]) == (
        "uploaded",
        hashlib.sha256(row.content).hexdigest()[:12],
    )


def document_year() -> int:
    from datetime import UTC, datetime

    return datetime.now(UTC).year


def test_a_box_set_same_as_another_prints_its_answer_unless_the_judge_changes_it(as_admin, as_et_judge, stored):
    """A value the Word template has under two tags (Party1, and Party1Again further down):
    the admin sets the second Same as the first. The judge's form shows it too, starting
    with the first's answer: left as it is, both print that answer; changed, it prints
    the judge's own."""
    data = make_template([*JUDGMENT, ["Signed for ", Sdt("Party1Again")]])
    template = upload(as_admin, data=data, name="Same as.docx").json()
    body = complete(template)
    body["fields"] = [
        {**f, "type": "same_as", "same_as": "Party1", "required": False} if f["tag"] == "Party1Again" else f
        for f in body["fields"]
    ]
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)
    assert saved.status_code == 200, saved.text
    assert {f["tag"]: f.get("same_as") for f in saved.json()["fields"]}["Party1Again"] == "Party1"

    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    again = {f["tag"]: f for f in available["fields"]}["Party1Again"]
    assert (again["type"], again["required"], again["same_as"]) == ("text", False, "Party1")

    def last_line(values: dict) -> str:
        response = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], values))
        assert response.status_code == 200, response.text
        text = document_text(stored[response.json()["document_blob_path"]])
        assert "A Smith (Claimant)" in text
        return text[-1]

    assert last_line(VALUES) == "Signed for A Smith"  # left empty: the same as Party1
    assert last_line({**VALUES, "Party1Again": "B Jones"}) == "Signed for B Jones"


def test_judge_in_written_text_prints_the_name_the_judge_chose(as_admin, as_et_judge, stored):
    """``{{Judge}}`` prints the judge's preferred name once they have set it (POST /api/user), for
    the hearings submitted from then on."""
    data = make_template([*JUDGMENT, ["Signed by ", Sdt("Signer")]])
    template = upload(as_admin, data=data, name="Signed.docx").json()
    body = complete(template)
    body["fields"] = [
        {**f, "type": "written", "rules": [{"text": "{{Judge}}"}], "required": False} if f["tag"] == "Signer" else f
        for f in body["fields"]
    ]
    assert as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).status_code == 200

    def signed() -> str:
        response = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))
        assert response.status_code == 200, response.text
        return document_text(stored[response.json()["document_blob_path"]])[-1]

    before = signed()
    saved = as_et_judge.post("/api/user", json={"preferred_name": "  HHJ   Alice Smith "})
    assert saved.status_code == 200, saved.text
    assert saved.json()["preferred_name"] == "HHJ Alice Smith"
    assert as_et_judge.get("/api/users/me").json()["preferred_name"] == "HHJ Alice Smith"

    assert signed() == "Signed by HHJ Alice Smith"
    assert before != "Signed by HHJ Alice Smith"


def test_values_that_do_not_fit_the_template_are_refused(as_admin, as_et_judge, stored):
    template = _enabled_template(as_admin)
    response = as_et_judge.post(
        "/api/live-transcription/submission", json=_submission(template["id"], {**VALUES, "Party1Title": "Judge"})
    )
    assert response.status_code == 400
    assert response.json()["detail"]["problems"] == ["“Party1Title” has a choice that is not one of its options."]
    assert stored == {}


def test_a_template_judges_cannot_choose_is_not_used(as_admin, as_et_judge, stored):
    draft = upload(as_admin).json()
    response = as_et_judge.post("/api/live-transcription/submission", json=_submission(draft["id"], VALUES))
    assert response.status_code == 404
    assert stored == {}


def _judge(jurisdiction_db, judge_app, et, email: str, **membership):
    """Another member of the ET working as a Judge there (an administrator does so without
    being given it: DIAAT-373), signed in on an app of their own: signing in on judge_app
    would make every client of it this member."""
    user = add_user(jurisdiction_db, email)
    add_member(jurisdiction_db, user, et, **membership)
    client = client_as(jurisdiction_route_app(), jurisdiction_db, user, ctx=("ET", "Judge"))
    client.headers["X-Jurisdiction"] = "ET"
    return client


def test_a_template_in_test_is_only_for_the_test_group_and_admins(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge, stored
):
    """DIAAT-347: a judge outside the test group does not see it, nor can they submit
    with it; a tester and the jurisdiction's administrator (working as a Judge) do; once
    it is live, every judge of the jurisdiction does."""
    template = _enabled_template(as_admin, stage="test")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)
    lead = _judge(jurisdiction_db, judge_app, et, "lead@example.test", role="admin")

    assert as_et_judge.get("/api/jurisdictions/templates").json() == []
    refused = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))
    assert refused.status_code == 404
    assert stored == {}
    for member in (tester, lead):
        assert [t["id"] for t in member.get("/api/jurisdictions/templates").json()] == [template["id"]]
    assert (
        tester.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES)).status_code == 200
    )

    as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, version=template["version"])
    )
    assert [t["id"] for t in as_et_judge.get("/api/jurisdictions/templates").json()] == [template["id"]]


def test_each_template_offered_says_its_stored_stage_live_or_test(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge
):
    """DIAAT-547 (New hearing): the list says which stage each template is at, from the stored stage,
    so the page can label one in Test. A Draft is still offered to no one."""
    live = _enabled_template(as_admin, name="Live one")
    test = _enabled_template(as_admin, name="Test one", stage="test")
    upload(as_admin, name="Draft one.docx")  # an uploaded template starts as a Draft
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)

    assert {t["id"]: t["stage"] for t in as_et_judge.get("/api/jurisdictions/templates").json()} == {live["id"]: "live"}
    offered = {t["id"]: t["stage"] for t in tester.get("/api/jurisdictions/templates").json()}
    assert offered == {live["id"]: "live", test["id"]: "test"}
    assert "draft" not in offered.values()
    # The same stage on the one-template route (the version a draft started with).
    revision = tester.get(
        f"/api/jurisdictions/templates/{test['id']}/revisions/{_revision_of_row(jurisdiction_db, test['id'])}"
    )
    assert revision.status_code == 200 and revision.json()["stage"] == "test"


def test_the_stage_comes_from_the_stored_template_not_from_the_client(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge
):
    """The stage is read from the stored template: a query string or header naming one changes nothing."""
    test = _enabled_template(as_admin, stage="test")
    assert as_et_judge.get("/api/jurisdictions/templates", params={"stage": "test"}).json() == []
    live = _enabled_template(as_admin, name="Live one")
    (offered,) = as_et_judge.get(
        "/api/jurisdictions/templates", params={"stage": "test"}, headers={"X-Stage": "test"}
    ).json()
    assert (offered["id"], offered["stage"]) == (live["id"], "live")
    assert test["id"] != offered["id"]


def test_a_user_without_the_judge_permissions_is_still_refused_the_template_list(jurisdiction_db, judge_app, et):
    user = add_user(jurisdiction_db, "manager@example.test")
    add_member(jurisdiction_db, user, et, role="LegalTextManager")
    client = client_as(judge_app, jurisdiction_db, user, ctx=("ET", "LegalTextManager"))
    client.headers["X-Jurisdiction"] = "ET"
    refused = client.get("/api/jurisdictions/templates")
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "permission_denied")


def test_a_judge_put_in_the_test_group_later_sees_a_template_in_test_and_taken_out_does_not(
    jurisdiction_db, judge_app, et, as_admin
):
    """The test group is who the admin area marks as in it now: no new sign-in needed."""
    template = _enabled_template(as_admin, stage="test")
    judge = _judge(jurisdiction_db, judge_app, et, "later@example.test")
    assert judge.get("/api/jurisdictions/templates").json() == []

    def mark(tester: bool) -> None:
        with Session(jurisdiction_db) as session:
            user = session.exec(select(User).where(User.email == "later@example.test")).one()
            row = session.exec(select(RoleAssignment).where(RoleAssignment.user_id == user.id)).one()
            row.tester = tester
            session.add(row)
            session.commit()

    mark(True)
    assert [t["id"] for t in judge.get("/api/jurisdictions/templates").json()] == [template["id"]]
    mark(False)
    assert judge.get("/api/jurisdictions/templates").json() == []


def test_a_template_goes_live_only_with_the_service_leads_sign_off(jurisdiction_db, as_admin):
    template = upload(as_admin).json()
    path = f"/api/admin/jurisdictions/ET/templates/{template['id']}"

    refused = as_admin.put(path, json={**complete(template), "sign_off": None})
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "sign_off_required")
    # The previous web release's switch is live too, so it needs the sign-off as well.
    legacy = {k: v for k, v in complete(template).items() if k not in ("stage", "sign_off")}
    assert as_admin.put(path, json={**legacy, "enabled": True}).json()["detail"]["code"] == "sign_off_required"

    live = as_admin.put(path, json=complete(template)).json()
    assert (live["stage"], live["enabled"], live["sign_off"]["service_lead"]) == ("live", True, "A Lead")
    kept = as_admin.put(path, json={**complete(live, name="Renamed"), "sign_off": None}).json()
    assert kept["sign_off"] == live["sign_off"]  # already live: not asked again

    back = as_admin.put(path, json=complete(kept, stage="test")).json()
    assert (back["stage"], back["enabled"], back["sign_off"]) == ("test", False, None)
    with Session(jurisdiction_db) as session:
        edits = [r.detail for r in session.exec(select(AuditLog)).all() if r.event_type == "template.edit"]
    assert [(e["stage"], (e["sign_off"] or {}).get("service_lead")) for e in edits] == [
        ("live", "A Lead"),
        ("live", "A Lead"),
        ("test", None),
    ]


def test_a_new_file_that_leaves_a_box_unlinked_takes_a_live_template_back_to_draft(
    jurisdiction_db, as_admin, as_et_judge
):
    template = _enabled_template(as_admin)
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])

    replaced = upload(as_admin, new_file, "v2.docx", replace=template["id"], version=template["version"]).json()

    assert (replaced["stage"], replaced["sign_off"]) == ("draft", None)
    assert as_et_judge.get("/api/jurisdictions/templates").json() == []
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail["change"], detail["stage"], detail["sign_off"]) == (
        "template.edit",
        "file_replaced",
        "draft",
        None,
    )


@pytest.mark.parametrize("stage", ["draft", "test"])
def test_the_previous_release_cannot_switch_on_a_template_that_is_not_live(jurisdiction_db, as_admin, stage):
    """Its pods write ``enabled`` alone: switching on a draft or a template in test would
    reach every judge there, without the test group or the sign-off. The database
    refuses it, and the template is as it was."""
    template = upload(as_admin).json()
    if stage == "test":
        path = f"/api/admin/jurisdictions/ET/templates/{template['id']}"
        template = as_admin.put(path, json=complete(template, stage="test")).json()

    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.enabled = True
        session.add(row)
        with pytest.raises(IntegrityError, match="ck_jurisdiction_template_enabled_is_live"):
            session.commit()

    (listed,) = as_admin.get("/api/admin/jurisdictions/ET/templates").json()
    assert (listed["stage"], listed["enabled"], listed["version"]) == (stage, False, template["version"])


def test_a_submission_names_a_template_with_its_values(as_admin, as_et_judge, stored):
    template = _enabled_template(as_admin)
    # No template: the retired decision form's, from a page from before. Told to reload.
    neither = {"messages": {"background": [], "evidence": [], "facts": []}}
    refused = as_et_judge.post("/api/live-transcription/submission", json=neither)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "submission_without_template")
    no_values = {k: v for k, v in _submission(template["id"], VALUES).items() if k != "values"}
    assert as_et_judge.post("/api/live-transcription/submission", json=no_values).status_code == 422


# Previewing (DIAAT-346) ---------------------------------------------------------------


def preview(client, template: dict, values: dict, version: str | None = None):
    return client.post(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}/preview",
        json={"values": values, "version": template["version"] if version is None else version},
    )


def test_a_template_is_previewed_as_a_judge_would_get_it_before_judges_see_it(as_admin, as_et_judge, mocker):
    folders = mocker.spy(tempfile, "mkdtemp")
    template = upload(as_admin).json()
    saved = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, stage="draft")
    ).json()
    assert as_et_judge.get("/api/jurisdictions/templates").json() == []  # judges cannot choose it yet

    response = preview(as_admin, saved, VALUES)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    )
    assert response.headers["content-disposition"] == "attachment; filename*=UTF-8''Preview%20-%20ET%20judgment.docx"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert not Path(folders.spy_return).exists()  # removed once sent
    # The judge's document (test_a_judge_gets_a_document_from_the_template_with_no_release),
    # with sample text where the dictation goes.
    assert document_text(response.content) == [
        "Jurisdiction: ET name",
        "Case Number: 1234/2026",
        "Heard on 12 February 2026",
        "A Smith (Claimant)",
        (
            "This is where the judge's dictation for “Judgment text” goes.\n\n"
            "Each paragraph the judge dictates appears here, in this box's style."
        ),
        f"© Crown copyright {document_year()}",
    ]
    assert content_controls(response.content) == {}


def test_the_sample_details_form_is_the_judges_before_judges_can_choose_it(as_admin, et):
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal"})
    template = upload(as_admin).json()
    body = complete(template, stage="draft")
    body["fields"] = [{**f, "type": "legal_issues"} if f["tag"] == "Party2Rep" else f for f in body["fields"]]
    as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)

    response = as_admin.get(f"/api/admin/jurisdictions/ET/templates/{template['id']}/form")

    assert response.status_code == 200
    form = response.json()
    assert (form["id"], form["name"]) == (template["id"], "ET judgment")
    fields = {f["tag"]: f for f in form["fields"]}
    # As in test_judges_see_an_enabled_template_with_the_fields_they_fill.
    assert set(fields) == {"Reference", "HearingDate", "Party1", "Party1Title", "Party2", "Party2Title", "Party2Rep"}
    assert fields["Party2Rep"]["options"] == [{"value": "unfair", "label": "Unfair dismissal"}]
    unknown = "00000000-0000-4000-8000-000000000000"
    assert as_admin.get(f"/api/admin/jurisdictions/ET/templates/{unknown}/form").status_code == 404


def test_a_preview_of_an_incomplete_template_says_what_is_missing(as_admin):
    template = upload(as_admin).json()
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    replaced = upload(as_admin, new_file, "v2.docx", replace=template["id"], version=template["version"]).json()

    response = preview(as_admin, replaced, VALUES)

    assert response.status_code == 400
    assert response.json()["detail"] == {
        "code": "template_not_ready",
        "message": "The template cannot be previewed yet. The box “Costs” (Costs) has no field linked to it.",
        "problems": ["The box “Costs” (Costs) has no field linked to it."],
    }


def test_sample_details_that_do_not_fit_say_which(as_admin):
    template = _enabled_template(as_admin)

    response = preview(as_admin, template, {**VALUES, "Party1Title": "Judge", "HearingDate": "", "Extra": "x"})

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["code"] == "template_values_invalid"
    assert detail["problems"] == [
        "“Extra” is not a field of this template.",
        "“Hearing date” is required.",
        "“Party1Title” has a choice that is not one of its options.",
    ]
    assert detail["message"].startswith("The hearing details do not fit the template. ")


def test_a_preview_is_named_after_its_template_with_every_character_encoded(as_admin):
    template = _enabled_template(as_admin, name="Judgment / Reasons; final")

    response = preview(as_admin, template, VALUES)

    assert response.headers["content-disposition"] == (
        "attachment; filename*=UTF-8''Preview%20-%20Judgment%20%2F%20Reasons%3B%20final.docx"
    )


def test_a_preview_of_a_template_changed_meanwhile_is_refused(as_admin):
    template = _enabled_template(as_admin)
    assert preview(as_admin, template, VALUES, version="2020-01-01T00:00:00").status_code == 409


def test_a_file_that_cannot_be_filled_is_explained(as_admin, mocker):
    template = _enabled_template(as_admin)
    mocker.patch("transcribe_api.jurisdiction_templates.fill_template", side_effect=KeyError("rId9"))
    folders = mocker.spy(tempfile, "mkdtemp")

    response = preview(as_admin, template, VALUES)

    assert (response.status_code, response.json()["detail"]) == (
        400,
        (
            "BenchNotes could not fill this Word file, so judges would not get a document from it either. "
            "Check that it opens in Word, then upload it again."
        ),
    )
    assert not Path(folders.spy_return).exists()


def test_a_local_web_app_may_send_the_files_name(monkeypatch):
    """Local development calls the API from another origin: the preflight must allow it."""
    from fastapi.testclient import TestClient

    from transcribe_api.api.app import create_app

    monkeypatch.setenv("ENVIRONMENT", "local")
    response = TestClient(create_app()).options(
        "/api/admin/jurisdictions/ET/templates",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-upload-filename",
        },
    )
    assert response.status_code == 200
    assert "x-upload-filename" in response.headers["access-control-allow-headers"].lower()


def test_a_local_web_app_may_send_the_new_templates_name_and_service(monkeypatch):
    """The upload sends X-Template-Name and X-Template-Service too: the preflight must allow them."""
    from fastapi.testclient import TestClient

    from transcribe_api.api.app import create_app

    monkeypatch.setenv("ENVIRONMENT", "local")
    response = TestClient(create_app()).options(
        "/api/admin/jurisdictions/ET/templates",
        headers={
            "Origin": "http://localhost:3000",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-upload-filename,x-template-name,x-template-service",
        },
    )
    assert response.status_code == 200
    allowed = response.headers["access-control-allow-headers"].lower()
    assert "x-template-name" in allowed
    assert "x-template-service" in allowed


# DIAAT-348: who changed a template, when, what it was before; going back ----------------


def _template_history(client, template_id: str) -> list[dict]:
    response = client.get(f"/api/admin/jurisdictions/ET/templates/{template_id}/history")
    assert response.status_code == 200, response.json()
    return response.json()["versions"]


def _restore(client, template: dict, number: int):
    return client.post(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}/history/{number}/restore",
        json={"version": template["version"]},
    )


def test_a_templates_history_says_who_changed_what_and_what_it_was_before(as_admin):
    template = upload(as_admin).json()
    live = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template)).json()
    new_file = make_template([*JUDGMENT, ["Signed by the judge"]])
    upload(as_admin, new_file, "v2.docx", replace=template["id"], version=live["version"])

    replaced, saved, uploaded = _template_history(as_admin, template["id"])

    assert (uploaded["number"], uploaded["first"], uploaded["saved_by"]["email"]) == (1, True, "admin@example.test")
    assert {"setting": "stage", "before": "draft", "after": "live"} in saved["changes"]
    assert {"setting": "signed_off_by", "before": None, "after": "A Lead"} in saved["changes"]
    assert {"setting": "fields.Party2.required", "before": True, "after": False} in saved["changes"]
    (file_change,) = replaced["changes"]
    assert (file_change["setting"], file_change["before"].split(" (")[0], file_change["after"].split(" (")[0]) == (
        "file",
        "ET judgment.docx",
        "v2.docx",
    )


def test_going_back_gives_judges_the_earlier_template_from_then_on(jurisdiction_db, as_admin, as_et_judge):
    """A change broke a live template: going back puts its earlier file and fields back,
    for judges at once; it stays live, with the sign-off it had."""
    good = _enabled_template(as_admin)
    body = complete(good, sign_off=None)
    body["fields"] = [{**f, "label": "Broken"} if f["tag"] == "Party1" else f for f in body["fields"]]
    broken = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{good['id']}", json=body).json()
    broken = upload(
        as_admin,
        make_template([*JUDGMENT, ["Wrong footer"]]),
        "broken.docx",
        replace=good["id"],
        version=broken["version"],
    ).json()
    (judges,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert {f["tag"]: f["label"] for f in judges["fields"]}["Party1"] == "Broken"
    # The version it went live with.
    number = next(
        v["number"]
        for v in _template_history(as_admin, good["id"])
        if v["restored_from"] is None and any(c["setting"] == "stage" for c in v["changes"])
    )

    restored = _restore(as_admin, broken, number)

    assert restored.status_code == 200, restored.json()
    back = restored.json()
    assert (back["file_name"], back["fields"], back["stage"], back["sign_off"]) == (
        good["file_name"],
        good["fields"],
        "live",
        good["sign_off"],
    )
    (judges,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert {f["tag"]: f["label"] for f in judges["fields"]}["Party1"] == "Party1Name"
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(good["id"]))
        assert row.content == TEMPLATE
    newest = _template_history(as_admin, good["id"])[0]
    assert (newest["restored_from"], newest["content_as_now"]) == (number, True)
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail["change"], detail["restored_from"]) == ("template.edit", "restored", number)


def test_going_back_to_a_version_with_a_box_unlinked_keeps_a_live_template_live(as_admin):
    """Going back never takes a template past draft with a box unlinked: such a version
    is refused while the template is live."""
    template = _enabled_template(as_admin)
    costs = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    unlinked = upload(as_admin, costs, "costs.docx", replace=template["id"], version=template["version"]).json()
    assert (unlinked["stage"], unlinked["problems"] != []) == ("draft", True)
    incomplete = _template_history(as_admin, template["id"])[0]["number"]
    complete_again = _restore(as_admin, unlinked, incomplete - 1).json()  # still a draft: who sees it stays
    assert complete_again["stage"] == "draft"
    live = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(complete_again)).json()

    refused = _restore(as_admin, live, incomplete)

    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "template_not_ready")
    current = as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]
    assert (current["stage"], current["file_name"]) == ("live", "ET judgment.docx")


def test_going_back_from_a_stale_page_or_to_no_such_version_is_refused(as_admin):
    template = upload(as_admin).json()
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template)).json()

    stale = _restore(as_admin, template, 1)
    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "edit_conflict")
    assert _restore(as_admin, saved, 99).status_code == 404


# DIAAT-415: the legal framework text, mapped into any jurisdiction's template -------------

FRAMEWORK_TEMPLATE = make_template(
    [
        ["Case Number: ", Sdt("Reference")],
        ["Issues: ", Sdt("Issues")],
        [Sdt("LegalFramework", "Legal framework")],
        [Sdt("JudgmentText", "Judgment text")],
    ]
)


def _framework_setup(jurisdiction_db, admin_app, judge_app, code: str, frameworks: list[dict], **framework):
    """In jurisdiction ``code``: its legal frameworks (a list, as migration 0021 made it), a
    live template whose Issues box asks for legal issues and whose LegalFramework box prints
    their text, and a judge. Both are proposed, from the boxes' tags; the admin changes only
    the Issues box, to print the titles chosen."""
    jurisdiction = add_jurisdiction(jurisdiction_db, code)
    _legal_frameworks(jurisdiction.id, *frameworks)
    admin = add_user(jurisdiction_db, f"admin@{code.lower()}.test")
    add_member(jurisdiction_db, admin, jurisdiction, role="admin")
    as_admin = client_as(admin_app, jurisdiction_db, admin, ctx=(code, "JurisdictionAdministrator"))
    template = as_admin.post(
        f"/api/admin/jurisdictions/{code}/templates",
        content=FRAMEWORK_TEMPLATE,
        headers={"Content-Type": "application/octet-stream", "X-Upload-Filename": f"{code}.docx"},
    ).json()
    proposed = {f["tag"]: f for f in template["fields"]}
    assert (proposed["Issues"]["type"], proposed["Issues"]["content_list"]) == ("multi_select", "legal_frameworks")
    assert (
        proposed["LegalFramework"]["type"],
        proposed["LegalFramework"]["question"],
        proposed["LegalFramework"]["part"],
    ) == ("from_list", "Issues", "content")
    fields = [
        {**f, "required": False, "part": None, "print_as": None}
        if f["tag"] == "Issues"
        else {**f, **framework}
        if f["tag"] == "LegalFramework"
        else f
        for f in template["fields"]
    ]
    saved = as_admin.put(
        f"/api/admin/jurisdictions/{code}/templates/{template['id']}", json=complete(template, fields=fields)
    )
    assert saved.status_code == 200, saved.text
    judge = add_user(jurisdiction_db, f"judge@{code.lower()}.test")
    add_member(jurisdiction_db, judge, jurisdiction)

    def as_judge():
        # Signed in afresh each time: a client_as signs in every client of the app.
        client = client_as(judge_app, jurisdiction_db, judge, ctx=(code, "Judge"))
        client.headers["X-Jurisdiction"] = code
        return client

    return saved.json(), as_judge


def _decision(as_judge, stored, template: dict, issues: list[str] | None) -> list[str]:
    values = {"Reference": "1/2026", **({"Issues": issues} if issues is not None else {})}
    response = as_judge().post("/api/live-transcription/submission", json=_submission(template["id"], values))
    assert response.status_code == 200, response.text
    return document_text(stored[response.json()["document_blob_path"]])


def test_the_chosen_legal_frameworks_text_is_in_each_jurisdictions_document(
    jurisdiction_db, admin_app, judge_app, stored
):
    et, et_judge = _framework_setup(
        jurisdiction_db,
        admin_app,
        judge_app,
        "ET",
        [
            {"id": "unfair", "title": "Unfair dismissal", "content": "**Section 98**\n\n1. reason\n2. fairness"},
            {"id": "wages", "title": "Unlawful deductions", "content": "Section 13 **ERA 1996**."},
        ],
    )
    sscs, sscs_judge = _framework_setup(
        jurisdiction_db,
        admin_app,
        judge_app,
        "SSCS",
        [{"id": "demo_rule", "title": "Demo Rule", "content": "The Demo Rule applies.\n\n- a point"}],
        empty_text="No legal framework applies.",
    )

    # Several frameworks: each once, in the Legal Text Manager's order, lists written out.
    assert _decision(et_judge, stored, et, ["wages", "unfair"]) == [
        "Case Number: 1/2026",
        "Issues: Unfair dismissal, Unlawful deductions",
        "Section 98",
        "(a) reason",
        "(b) fairness",
        "Section 13 ERA 1996.",
        "The claim succeeds.\n\nCosts are reserved.",
    ]
    # Another jurisdiction, its own frameworks, the same code.
    assert _decision(sscs_judge, stored, sscs, ["demo_rule"])[1:4] == [
        "Issues: Demo Rule",
        "The Demo Rule applies.",
        "• a point",
    ]
    # None chosen: the ET's box and its line go; the SSCS prints its "when left empty" text.
    assert _decision(et_judge, stored, et, None) == [
        "Case Number: 1/2026",
        "The claim succeeds.\n\nCosts are reserved.",
    ]
    assert _decision(sscs_judge, stored, sscs, [])[1] == "No legal framework applies."
    # A framework of the other jurisdiction is not one of this template's choices.
    refused = et_judge().post(
        "/api/live-transcription/submission", json=_submission(et["id"], {"Reference": "1", "Issues": ["demo_rule"]})
    )
    assert refused.status_code == 400


def test_a_legal_framework_box_cannot_be_saved_without_a_question_on_the_list(as_admin, et):
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal"})
    template = upload(as_admin, data=FRAMEWORK_TEMPLATE).json()
    body = complete(template)
    body["fields"] = [
        {"tag": f["tag"], "label": f["label"], "type": "text"} if f["tag"] == "Issues" else f for f in body["fields"]
    ]
    response = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)
    assert response.status_code == 400
    assert (
        "Choose the question whose answers “Legal framework” prints: one that chooses from a list."
        in response.json()["detail"]["problems"]
    )


FRAMEWORKS = "/api/admin/document-content/lists/legal_frameworks/items"


def _issues_asked(template: dict, *, required: bool, stage: str) -> dict:
    """The admin's save with the Issues box asking for legal frameworks and printing their
    titles (proposed: their issues), for the test group."""
    body = complete(template, stage=stage, sign_off=None)
    body["fields"] = [
        {**f, "type": "multi_select", "content_list": "legal_frameworks", "required": required, "part": None}
        if f["tag"] == "Issues"
        else f
        for f in body["fields"]
    ]
    return body


def test_judges_are_never_asked_a_required_legal_issues_question_with_nothing_to_choose(jurisdiction_db, admin_app, et):
    """DIAAT-415: such a template cannot reach judges while its jurisdiction has no legal
    framework, and the last framework cannot go while such a template is with judges."""
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    ltm = add_user(jurisdiction_db, "ltm@et.test")
    add_member(jurisdiction_db, ltm, et, role="LegalTextManager")

    def as_ltm():
        return client_as(admin_app, jurisdiction_db, ltm, ctx=("ET", "LegalTextManager"))

    _legal_frameworks(et.id)  # the list, with nothing in it yet
    template = upload(as_admin(), data=FRAMEWORK_TEMPLATE).json()
    url = f"/api/admin/jurisdictions/ET/templates/{template['id']}"

    # No framework yet: kept as a draft, never given to judges.
    refused = as_admin().put(url, json=_issues_asked(template, required=True, stage="test"))
    assert refused.status_code == 400
    nothing_to_choose = (
        "“Issues” must be answered, but the list “Legal frameworks” has nothing to choose from yet. Ask the"
        " Legal Text Manager to add to it in Document Content, or make the question optional."
    )
    assert refused.json()["detail"]["problems"] == [nothing_to_choose]
    draft = as_admin().put(url, json=_issues_asked(template, required=True, stage="draft"))
    assert draft.status_code == 200, draft.text
    # An optional question can go to judges without one: the box prints its empty text.
    optional = as_admin().put(url, json=_issues_asked(draft.json(), required=False, stage="test"))
    assert optional.status_code == 200, optional.text

    # Once there are frameworks, the required question can go to judges.
    _legal_frameworks(
        et.id,
        {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."},
        {"id": "wages", "title": "Unlawful deductions", "content": "Section 13."},
    )
    required = as_admin().put(url, json=_issues_asked(optional.json(), required=True, stage="test"))
    assert required.status_code == 200, required.text

    # Any but the last can be deleted; the last stays while judges must choose one.
    assert as_ltm().delete(f"{FRAMEWORKS}/wages").status_code == 204
    last = as_ltm().delete(f"{FRAMEWORKS}/unfair")
    assert last.status_code == 409
    assert "Judges must choose one in “ET judgment”" in last.json()["detail"]
    listed = {lst["id"]: lst for lst in as_ltm().get("/api/admin/document-content/lists").json()["lists"]}
    assert [i["id"] for i in listed["legal_frameworks"]["items"]] == ["unfair"]

    # Back to draft, a judge's unfinished decision made from the required version still
    # needs it (DIAAT-339: a draft keeps the version it started with), for a day.
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        started_with = revision_of(row.sha256, row.fields)
        judge = add_user(jurisdiction_db, "judge@et.test")
        draft = LiveTranscriptDraft(
            user_id=judge.id,
            jurisdiction_id=et.id,
            transcript={},
            # Not answered yet: its version must have one chosen (a chosen item is kept anyway).
            form_data={"template": {"id": template["id"], "values": {"Issues": []}, "revision": started_with}},
        )
        session.add(draft)
        session.commit()
        draft_id = draft.id
    unfinished = "A judge's unfinished decision made from “ET judgment” must have one chosen"
    # Only its stage changed: the draft's version is still the template's own.
    moved = as_admin().put(url, json=_issues_asked(required.json(), required=True, stage="draft"))
    assert moved.status_code == 200
    kept = as_ltm().delete(f"{FRAMEWORKS}/unfair")
    assert kept.status_code == 409
    assert unfinished in kept.json()["detail"]
    assert "Judges must choose one" not in kept.json()["detail"]
    # Made optional, the template is a new version: the draft's is now an earlier one.
    back = as_admin().put(url, json=_issues_asked(moved.json(), required=False, stage="draft"))
    assert back.status_code == 200
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert revision_of(row.sha256, row.fields) != started_with
    kept = as_ltm().delete(f"{FRAMEWORKS}/unfair")
    assert kept.status_code == 409
    assert unfinished in kept.json()["detail"]
    with Session(jurisdiction_db) as session:
        # A day old (an UPDATE: every ORM save stamps updated_datetime with now).
        session.execute(
            update(LiveTranscriptDraft)
            .where(LiveTranscriptDraft.id == draft_id)
            .values(updated_datetime=datetime.now(UTC) - timedelta(hours=25))
        )
        session.commit()
    gone = as_ltm().delete(f"{FRAMEWORKS}/unfair")
    assert gone.status_code == 204, gone.text

    # Nor can going back to a version with the required question put it in front of judges.
    with_judges = as_admin().put(url, json=_issues_asked(back.json(), required=False, stage="test")).json()
    versions = _template_history(as_admin(), template["id"])
    # Newest first: upload, draft (required), test (optional), test (required), draft (required),
    # draft (optional), test (optional).
    assert len(versions) == 7
    restored = _restore(as_admin(), with_judges, versions[-2]["number"])
    assert restored.status_code == 400
    assert "has nothing to choose from yet" in restored.json()["detail"]["problems"][0]


# Text depending on an answer (DIAAT-411) --------------------------------------------

ANSWER_TEMPLATE = make_template(
    [
        ["Case Number: ", Sdt("Reference")],
        ["Appellant: ", Sdt("Attendance", kind="dropdown", options=["Attended", "Did not attend"])],
        [Sdt("Represented", "Respondent represented")],
        [Sdt("Rule28", "Rule 28")],
        [Sdt("JudgmentText", "Judgment text")],
    ]
)
ABSENT_TEXT = "The appellant failed to attend the hearing. I considered **rule 28** because [REASONS]."


def _answer_text_template(as_admin, rules: list[dict], **more: dict):
    template = upload(as_admin, data=ANSWER_TEMPLATE, name="Rule 28.docx").json()
    body = complete(template)
    changes = {
        "Represented": {"type": "yes_no"},
        "Rule28": {"type": "benchnotes", "source": "answer_text", "required": False, "rules": rules},
        **more,
    }
    body["fields"] = [{**f, **changes.get(f["tag"], {})} for f in body["fields"]]
    return as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)


def test_a_box_prints_text_depending_on_the_judges_answers(as_admin, as_et_judge, stored):
    rules = [
        {"field": "Attendance", "answer": "Did not attend", "text": ABSENT_TEXT},
        {"field": "Represented", "answer": "no", "text": "The respondent was not represented."},
    ]
    saved = _answer_text_template(as_admin, rules)
    assert saved.status_code == 200, saved.text
    assert {f["tag"]: f for f in saved.json()["fields"]}["Rule28"]["rules"] == rules
    # The judge is not asked for it: their answers decide it.
    (offered,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert "Rule28" not in [f["tag"] for f in offered["fields"]]

    def document(values: dict) -> list[str]:
        response = as_et_judge.post(
            "/api/live-transcription/submission", json=_submission(saved.json()["id"], {"Reference": "1", **values})
        )
        assert response.status_code == 200, response.text
        return document_text(stored[response.json()["document_blob_path"]])

    assert document({"Attendance": "Did not attend", "Represented": False}) == [
        "Case Number: 1",
        "Appellant: Did not attend",
        "No",
        "The appellant failed to attend the hearing. I considered rule 28 because [REASONS].",
        "The respondent was not represented.",
        "The claim succeeds.\n\nCosts are reserved.",
    ]
    assert document({"Attendance": "Attended", "Represented": True}) == [
        "Case Number: 1",
        "Appellant: Attended",
        "Yes",
        "The claim succeeds.\n\nCosts are reserved.",
    ]


def test_a_rule_prints_the_judges_answers_in_its_sentence(as_admin, as_et_judge, stored):
    """DIAAT-412: as the IAC's "J Bloggs, Home Office Presenting Officer"."""
    saved = _answer_text_template(
        as_admin,
        [{"field": "Represented", "answer": "yes", "text": "{{Reference}}, Home Office Presenting Officer"}],
        Reference={"required": False},
    )
    assert saved.status_code == 200, saved.text

    def document(values: dict) -> list[str]:
        response = as_et_judge.post("/api/live-transcription/submission", json=_submission(saved.json()["id"], values))
        assert response.status_code == 200, response.text
        return document_text(stored[response.json()["document_blob_path"]])

    named = {"Reference": "J Bloggs", "Attendance": "Attended", "Represented": True}
    assert document(named)[3] == "J Bloggs, Home Office Presenting Officer"
    # No name: the sentence without it, and no gap.
    assert document({**named, "Reference": ""})[2] == "Home Office Presenting Officer"


def test_a_rule_printing_no_question_is_refused(as_admin):
    response = _answer_text_template(as_admin, [{"field": "Represented", "answer": "no", "text": "{{Counsel}}"}])
    assert response.status_code == 400
    assert response.json()["detail"]["problems"] == [
        "Paragraph 1 of “Rule 28” prints the answer to “Counsel”, which is not a question the judge answers."
    ]


def test_rules_on_an_answer_the_question_does_not_have_are_refused(as_admin):
    response = _answer_text_template(as_admin, [{"field": "Attendance", "answer": "Absent", "text": "Text."}])
    assert response.status_code == 400
    assert response.json()["detail"]["problems"] == [
        "Paragraph 1 of “Rule 28” depends on an answer “Attendance” no longer has: choose another."
    ]


# Dictation sections (DIAAT-416) ---------------------------------------------------

SECTIONS_TEMPLATE = make_template(
    [
        ["Case Number: ", Sdt("Reference")],
        [Sdt("Background", "Background")],
        [Sdt("Findings", "Findings of fact")],
        [Sdt("Decision", "Decision")],
    ]
)
SECTION_TAGS = ("Background", "Findings", "Decision")


def _sections_template(as_admin) -> dict:
    """A template whose admin made three of its boxes dictation sections."""
    template = upload(as_admin, data=SECTIONS_TEMPLATE, name="Sections.docx").json()
    body = complete(template)
    body["fields"] = [
        {**f, "type": "dictated", "required": False} if f["tag"] in SECTION_TAGS else {**f, "type": "text"}
        for f in body["fields"]
    ]
    response = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def _said(text: str) -> list[dict]:
    return [{"speaker": "Judge", "text": text, "timestamp": "00:01"}]


def test_judges_are_given_the_templates_sections_in_its_order(as_admin, as_et_judge):
    _sections_template(as_admin)

    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert available["sections"] == [
        {"tag": "Background", "label": "Background"},
        {"tag": "Findings", "label": "Findings of fact"},
        {"tag": "Decision", "label": "Decision"},
    ]
    # Dictated, not asked on the Hearing Details form.
    assert [f["tag"] for f in available["fields"]] == ["Reference"]


def test_each_sections_dictation_goes_in_its_own_box_and_an_empty_one_leaves_no_line(as_admin, as_et_judge, stored):
    template = _sections_template(as_admin)
    body = {
        **_submission(template["id"], {"Reference": "1234/2026"}),
        "messages": {"background": _said("Heard today.") + _said("The claim succeeds.")},
        "sections": {"Background": _said("Heard today."), "Decision": _said("The claim succeeds.")},
    }

    response = as_et_judge.post("/api/live-transcription/submission", json=body)

    assert response.status_code == 200, response.text
    # Nothing was dictated for the findings: that line is gone. The typed notes follow
    # the last section's dictation, as they followed the one box's before sections.
    assert document_text(stored[response.json()["document_blob_path"]]) == [
        "Case Number: 1234/2026",
        "Heard today.",
        "The claim succeeds.\n\nCosts are reserved.",
    ]
    submission = json.loads(stored[response.json()["blob_path"]])
    assert {tag: [m["text"] for m in said] for tag, said in submission["sections"].items()} == {
        "Background": ["Heard today."],
        "Decision": ["The claim succeeds."],
    }


def test_dictation_for_a_section_the_template_no_longer_has_is_refused(as_admin, as_et_judge, stored):
    template = _sections_template(as_admin)
    body = {**_submission(template["id"], {"Reference": "1234/2026"}), "sections": {"Evidence": _said("Seen.")}}

    response = as_et_judge.post("/api/live-transcription/submission", json=body)

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "template_sections_changed"
    assert response.json()["detail"]["problems"] == ["No dictation section “Evidence” in this template."]
    assert stored == {}


def test_a_page_from_before_sections_has_its_dictation_put_in_the_first(as_admin, as_et_judge, stored):
    template = _sections_template(as_admin)

    response = as_et_judge.post(
        "/api/live-transcription/submission", json=_submission(template["id"], {"Reference": "1234/2026"})
    )

    assert response.status_code == 200, response.text
    assert document_text(stored[response.json()["document_blob_path"]]) == [
        "Case Number: 1234/2026",
        "The claim succeeds.\n\nCosts are reserved.",
    ]
    assert "sections" not in json.loads(stored[response.json()["blob_path"]])


def test_sections_that_do_not_hold_all_the_dictation_are_refused(as_admin, as_et_judge, stored):
    template = _sections_template(as_admin)
    body = {
        **_submission(template["id"], {"Reference": "1234/2026"}),
        "messages": {"background": _said("Heard today.") + _said("Left out of every section.")},
        "sections": {"Background": _said("Heard today.")},
    }

    response = as_et_judge.post("/api/live-transcription/submission", json=body)

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "template_sections_mismatch"
    assert stored == {}


def test_sections_are_only_for_a_template():
    from pydantic import ValidationError

    from transcribe_api.api.routes_dictation import LiveTranscriptionSubmissionRequest

    form = {
        "location": "Taylor House",
        "hearingDate": "2026-02-12",
        "judgeName": "Judge",
        "appellantName": "A Person",
        "respondent": "SSHD",
        "hearingType": "Substantive",
        "appealableDecisionDate": "2026-01-01",
        "documentType": "Decision",
    }
    body = {"form_data": form, "messages": {"background": _said("Heard.")}}
    LiveTranscriptionSubmissionRequest.model_validate(body)  # the IAC decision, as before
    with pytest.raises(ValidationError, match="Send sections only with a template_id"):
        LiveTranscriptionSubmissionRequest.model_validate({**body, "sections": {"Background": _said("Heard.")}})


def test_a_submission_takes_a_section_for_every_box_a_template_can_have():
    from pydantic import ValidationError

    from transcribe_api.api.routes_dictation import LiveTranscriptionSubmissionRequest

    def body(count: int) -> dict:
        sections = {f"Box{n}": _said("Said.") for n in range(count)}
        return {"template_id": str(uuid4()), "values": {}, "messages": [], "sections": sections}

    # As many as the template editor takes fields (500), not fewer.
    LiveTranscriptionSubmissionRequest.model_validate(body(500))
    with pytest.raises(ValidationError):
        LiveTranscriptionSubmissionRequest.model_validate(body(501))


# A shared base template (DIAAT-336) ------------------------------------------------------
# AC1: a jurisdiction that changes one field label changes only its own version.
# AC2: when the base is updated, a jurisdiction's own version is kept.


def _admin_of(jurisdiction_db, admin_app, code: str, jurisdiction=None):
    """An administrator of jurisdiction ``code`` (new unless given): a client signed in
    afresh for each use, since signing one in signs in every client of the app."""
    jurisdiction = jurisdiction or add_jurisdiction(jurisdiction_db, code)
    admin = add_user(jurisdiction_db, f"admin@{code.lower()}.test")
    add_member(jurisdiction_db, admin, jurisdiction, role="admin")
    return lambda: client_as(admin_app, jurisdiction_db, admin, ctx=(code, "JurisdictionAdministrator"))


def _labels(template: dict) -> dict[str, str]:
    return {f["tag"]: f["label"] for f in template["fields"]}


def _relabel(template: dict, tag: str, label: str, **changes) -> dict:
    body = complete(template, **changes)
    body["fields"] = [{**f, "label": label} if f["tag"] == tag else f for f in body["fields"]]
    return body


def _shared_base(as_admin) -> dict:
    template = upload(as_admin, name="Generic judgment.docx").json()
    saved = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, shared_as_base=True)
    )
    assert saved.status_code == 200, saved.text
    return saved.json()


def _start_from(client, code: str, base: dict):
    return client.post(f"/api/admin/jurisdictions/{code}/templates/from-base", json={"template_id": base["id"]})


def test_a_shared_template_is_offered_to_every_jurisdictions_admin(jurisdiction_db, admin_app, et):
    as_et = _admin_of(jurisdiction_db, admin_app, "ET", et)
    as_sscs = _admin_of(jurisdiction_db, admin_app, "SSCS")
    upload(as_et(), name="Not shared.docx")
    base = _shared_base(as_et())
    assert base["shared_as_base"] is True

    offered = as_sscs().get("/api/admin/jurisdictions/SSCS/base-templates")

    assert offered.status_code == 200
    assert offered.json() == [
        {
            "id": base["id"],
            "name": "Generic judgment",
            "service": None,
            "jurisdiction": "ET",
            "jurisdiction_name": "ET name",
            "field_count": len(base["fields"]),
        }
    ]


def test_a_jurisdiction_starts_from_a_copy_and_its_changes_are_its_own(jurisdiction_db, admin_app, et):
    """AC1."""
    as_et = _admin_of(jurisdiction_db, admin_app, "ET", et)
    as_sscs = _admin_of(jurisdiction_db, admin_app, "SSCS")
    as_cic = _admin_of(jurisdiction_db, admin_app, "CIC")
    base = _shared_base(as_et())

    response = _start_from(as_sscs(), "SSCS", base)

    assert response.status_code == 201, response.text
    copy = response.json()
    assert copy["id"] != base["id"]
    assert (copy["name"], copy["file_name"], copy["stage"], copy["shared_as_base"], copy["problems"]) == (
        "Generic judgment",
        "Generic judgment.docx",
        "draft",  # for the admin to check before any judge sees it
        False,
        [],
    )
    assert copy["fields"] == base["fields"]
    assert copy["boxes"] == base["boxes"]
    assert {k: v for k, v in copy["started_from"].items() if k != "copied_at"} == {
        "template_id": base["id"],
        "name": "Generic judgment",
        "jurisdiction": "ET",
        "jurisdiction_name": "ET name",
    }

    relabelled = as_sscs().put(
        f"/api/admin/jurisdictions/SSCS/templates/{copy['id']}",
        json=_relabel(copy, "Reference", "Appeal reference"),
    )
    assert relabelled.status_code == 200, relabelled.text
    assert _labels(relabelled.json())["Reference"] == "Appeal reference"

    # Only SSCS's version has it: not the base, nor another jurisdiction's copy.
    (et_base,) = as_et().get("/api/admin/jurisdictions/ET/templates").json()
    assert _labels(et_base)["Reference"] == _labels(base)["Reference"]
    cic_copy = _start_from(as_cic(), "CIC", base).json()
    assert _labels(cic_copy)["Reference"] == _labels(base)["Reference"]


def test_updating_the_base_keeps_each_jurisdictions_own_version(jurisdiction_db, admin_app, et):
    """AC2: copies are the jurisdiction's own; the base changing does not change them."""
    as_et = _admin_of(jurisdiction_db, admin_app, "ET", et)
    as_sscs = _admin_of(jurisdiction_db, admin_app, "SSCS")
    base = _shared_base(as_et())
    copy = _start_from(as_sscs(), "SSCS", base).json()
    own = as_sscs().put(
        f"/api/admin/jurisdictions/SSCS/templates/{copy['id']}",
        json=_relabel(copy, "Reference", "Appeal reference", stage="draft", sign_off=None),
    )
    assert own.status_code == 200, own.text

    updated = as_et().put(
        f"/api/admin/jurisdictions/ET/templates/{base['id']}", json=_relabel(base, "Reference", "Case number")
    )
    assert updated.status_code == 200, updated.text
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    replaced = upload(as_et(), new_file, "v2.docx", replace=base["id"], version=updated.json()["version"])
    assert replaced.status_code == 200

    (kept,) = as_sscs().get("/api/admin/jurisdictions/SSCS/templates").json()
    assert kept["version"] == own.json()["version"]
    assert (kept["file_name"], kept["fields"], kept["problems"]) == ("Generic judgment.docx", own.json()["fields"], [])
    assert _labels(kept)["Reference"] == "Appeal reference"


def test_a_base_must_be_complete_and_shared_to_be_copied(jurisdiction_db, admin_app, et):
    as_et = _admin_of(jurisdiction_db, admin_app, "ET", et)
    as_sscs = _admin_of(jurisdiction_db, admin_app, "SSCS")
    base = _shared_base(as_et())

    # A new file with a box not linked yet: no longer shared, so neither offered nor
    # copied, until its admin has completed it and shares it again.
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    incomplete = upload(as_et(), new_file, "v2.docx", replace=base["id"], version=base["version"]).json()
    assert incomplete["shared_as_base"] is False
    assert as_sscs().get("/api/admin/jurisdictions/SSCS/base-templates").json() == []
    gone = _start_from(as_sscs(), "SSCS", base)
    assert gone.status_code == 404
    assert gone.json()["detail"] == "That template is no longer shared as a base."

    fields = [*complete(incomplete)["fields"], {**incomplete["fields"][0], "tag": "Costs", "label": "Costs"}]
    shared = as_et().put(
        f"/api/admin/jurisdictions/ET/templates/{base['id']}",
        json=complete(incomplete, fields=fields, shared_as_base=True, sign_off=None, stage="draft"),
    )
    assert shared.status_code == 200, shared.text
    assert [t["id"] for t in as_sscs().get("/api/admin/jurisdictions/SSCS/base-templates").json()] == [base["id"]]

    # Going back to a version with a box unlinked (a draft may): not offered, nor copied.
    restored = _restore(as_et(), shared.json(), 3)
    assert restored.status_code == 200, restored.text
    assert restored.json()["problems"]
    assert as_sscs().get("/api/admin/jurisdictions/SSCS/base-templates").json() == []
    refused = _start_from(as_sscs(), "SSCS", base)
    assert refused.status_code == 400
    assert refused.json()["detail"]["problems"] == ["The box “Costs” (Costs) has no field linked to it."]


def test_a_save_from_the_previous_web_release_keeps_it_shared(as_admin):
    base = _shared_base(as_admin)
    body = complete(base)  # no shared_as_base
    assert "shared_as_base" not in body
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{base['id']}", json=body)
    assert saved.json()["shared_as_base"] is True


def test_a_copy_has_a_name_of_its_own_and_a_new_file_makes_it_an_ordinary_template(
    jurisdiction_db, admin_app, as_admin
):
    base = _shared_base(as_admin)
    copy = _start_from(as_admin, "ET", base).json()
    assert copy["name"] == "Generic judgment (2)"
    assert copy["started_from"]["template_id"] == base["id"]

    replaced = upload(as_admin, TEMPLATE, "Own layout.docx", replace=copy["id"], version=copy["version"]).json()
    assert replaced["started_from"] is None


def test_a_template_with_no_history_yet_can_still_be_finished_once_deleted(
    jurisdiction_db, as_admin, as_et_judge, stored
):
    """DIAAT-339 AC3: one not saved since before the history began (DIAAT-348) is
    recorded as it was at its next change: since DIAAT-528, moving it back to draft, which
    it must be before it is deleted."""
    template = _enabled_template(as_admin)
    started = _offered(as_et_judge)
    with Session(jurisdiction_db) as session:
        for version in session.exec(select(SettingVersion)).all():
            session.delete(version)
        session.commit()

    draft = _to_draft(as_admin, template)
    assert as_admin.delete(f"/api/admin/jurisdictions/ET/templates/{draft['id']}").status_code == 204

    response = _finish(as_et_judge, started)
    assert response.status_code == 200, response.text
    assert "Case Number: 1234/2026" in document_text(stored[response.json()["document_blob_path"]])


def test_a_copy_is_recorded_in_the_new_templates_history(jurisdiction_db, as_admin):
    base = _shared_base(as_admin)
    copy = _start_from(as_admin, "ET", base).json()
    (version,) = _template_history(as_admin, copy["id"])
    assert version["number"] == 1
    assert any(
        event == "template.add" and detail.get("change") == "from_base" and detail["base"]["template_id"] == base["id"]
        for event, detail in _audit(jurisdiction_db)
    )


def test_only_an_administrator_of_the_jurisdiction_starts_one_there(jurisdiction_db, admin_app, et, judge_app):
    as_et = _admin_of(jurisdiction_db, admin_app, "ET", et)
    as_sscs = _admin_of(jurisdiction_db, admin_app, "SSCS")
    base = _shared_base(as_et())

    into_et = _start_from(as_sscs(), "ET", base)
    assert into_et.status_code == 403
    assert into_et.json()["detail"]["code"] == "jurisdiction_not_in_scope"
    assert as_sscs().get("/api/admin/jurisdictions/ET/base-templates").status_code == 403

    judge = add_user(jurisdiction_db, "judge@sscs.test")
    add_member(jurisdiction_db, judge, add_jurisdiction(jurisdiction_db, "CIC"))
    as_judge = client_as(admin_app, jurisdiction_db, judge, ctx=("CIC", "Judge"))
    assert as_judge.get("/api/admin/jurisdictions/CIC/base-templates").status_code == 403
    assert _start_from(as_judge, "CIC", base).status_code == 403


# Template changes do not disrupt a judge's work (DIAAT-339) -------------------------------
# AC1: a finished document stays exactly as it was.
# AC2: a draft keeps the version of the template it was started with.
# AC3: a template switched off cannot be picked for a new document, but drafts already
# started with it can be finished.

COSTS_TEMPLATE = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])


def _offered(as_judge) -> dict:
    (offered,) = as_judge.get("/api/jurisdictions/templates").json()
    return offered


def _finish(as_judge, offered: dict, values: dict = VALUES, **changes):
    body = {**_submission(offered["id"], values), "template_revision": offered["revision"], **changes}
    return as_judge.post("/api/live-transcription/submission", json=body)


def _change_the_template(as_admin, template: dict) -> dict:
    """A new file with a Costs box the judge must fill, and Reference relabelled."""
    replaced = upload(as_admin, COSTS_TEMPLATE, "v2.docx", replace=template["id"], version=template["version"]).json()
    fields = [
        *replaced["fields"],
        {"tag": "Costs", "label": "Costs order", "type": "text", "required": True, "options": [], "source": None},
    ]
    saved = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        json=_relabel(replaced, "Reference", "Claim number", fields=fields),
    )
    assert saved.status_code == 200, saved.text
    return saved.json()


def test_a_finished_document_stays_as_it_was_made(jurisdiction_db, as_admin, as_et_judge, stored):
    """AC1: the document is filled once, when it is submitted, and stored; nothing fills
    it again from the template."""
    template = _enabled_template(as_admin)
    response = _finish(as_et_judge, _offered(as_et_judge))
    assert response.status_code == 200, response.text
    document_path = response.json()["document_blob_path"]
    made = stored[document_path]

    changed = _to_draft(as_admin, _change_the_template(as_admin, template))
    assert as_admin.delete(f"/api/admin/jurisdictions/ET/templates/{changed['id']}").status_code == 204

    assert stored[document_path] == made
    assert "Case Number: 1234/2026" in document_text(made)
    with Session(jurisdiction_db) as session:
        job = session.exec(select(TranscriptionJob)).one()
    assert job.provenance["template_version"] == hashlib.sha256(TEMPLATE).hexdigest()[:12]


def test_a_draft_is_finished_with_the_version_it_was_started_with(as_admin, as_et_judge, stored):
    """AC2."""
    template = _enabled_template(as_admin)
    started = _offered(as_et_judge)
    _change_the_template(as_admin, template)
    now = _offered(as_et_judge)
    assert now["revision"] != started["revision"]
    assert "Costs" in [f["tag"] for f in now["fields"]]

    # The draft's form, as it started.
    form = as_et_judge.get(f"/api/jurisdictions/templates/{started['id']}/revisions/{started['revision']}")
    assert form.status_code == 200
    assert form.json() == started

    response = _finish(as_et_judge, started)
    assert response.status_code == 200, response.text
    text = document_text(stored[response.json()["document_blob_path"]])
    assert "Case Number: 1234/2026" in text
    assert not any(line.startswith("Costs") for line in text)
    submission = json.loads(stored[response.json()["blob_path"]])
    assert submission["form_data"]["template_revision"] == started["revision"]

    # A new document, and a page from before DIAAT-339, have the template as it is now.
    refused = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))
    assert refused.status_code == 400
    assert "Costs order" in refused.text
    current = _finish(as_et_judge, now, {**VALUES, "Costs": "None"})
    assert current.status_code == 200, current.text
    assert "Costs: None" in document_text(stored[current.json()["document_blob_path"]])


@pytest.mark.parametrize("switch_off", ["draft", "delete"])
def test_a_template_switched_off_cannot_be_picked_but_its_drafts_can_be_finished(
    as_admin, as_et_judge, stored, switch_off
):
    """AC3."""
    template = _enabled_template(as_admin)
    started = _offered(as_et_judge)
    off = _to_draft(as_admin, template)
    if switch_off == "delete":  # only once it is a draft (DIAAT-528)
        assert as_admin.delete(f"/api/admin/jurisdictions/ET/templates/{off['id']}").status_code == 204

    assert as_et_judge.get("/api/jurisdictions/templates").json() == []
    new = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))
    assert new.status_code == 404

    form = as_et_judge.get(f"/api/jurisdictions/templates/{started['id']}/revisions/{started['revision']}")
    assert form.status_code == 200
    response = _finish(as_et_judge, started)
    assert response.status_code == 200, response.text
    assert "Case Number: 1234/2026" in document_text(stored[response.json()["document_blob_path"]])


def test_a_version_the_judge_could_never_choose_is_not_used(jurisdiction_db, as_admin, as_et_judge, stored):
    template = upload(as_admin).json()
    # Saved as a draft, then a test: never live, and the judge is not a tester.
    draft = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        json=complete(template, stage="draft", sign_off=None),
    ).json()
    as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        json=complete(draft, stage="test", sign_off=None),
    )
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        revision = revision_of(row.sha256, row.fields)
    guessed = {"id": template["id"], "revision": revision}

    assert as_et_judge.get(f"/api/jurisdictions/templates/{template['id']}/revisions/{revision}").status_code == 404
    assert _finish(as_et_judge, guessed).status_code == 404
    unknown = {"id": template["id"], "revision": "0" * 32}
    assert _finish(as_et_judge, unknown).status_code == 404
    assert _finish(as_et_judge, {"id": str(uuid4()), "revision": revision}).status_code == 404


def test_a_version_of_another_jurisdictions_template_is_not_used(jurisdiction_db, admin_app, judge_app, et, stored):
    as_sscs = _admin_of(jurisdiction_db, admin_app, "SSCS")
    uploaded = as_sscs().post(
        "/api/admin/jurisdictions/SSCS/templates",
        content=TEMPLATE,
        headers={"Content-Type": "application/octet-stream", "X-Upload-Filename": "SSCS.docx"},
    )
    shared = uploaded.json()
    live = as_sscs().put(f"/api/admin/jurisdictions/SSCS/templates/{shared['id']}", json=complete(shared))
    assert live.status_code == 200, live.text
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(shared["id"]))
        revision = revision_of(row.sha256, row.fields)

    judge = add_user(jurisdiction_db, "judge@et.test")
    add_member(jurisdiction_db, judge, et)
    as_et_judge = client_as(judge_app, jurisdiction_db, judge, ctx=("ET", "Judge"))
    as_et_judge.headers["X-Jurisdiction"] = "ET"
    assert _finish(as_et_judge, {"id": shared["id"], "revision": revision}).status_code == 404


def test_a_revision_is_only_for_a_template():
    from pydantic import ValidationError

    from transcribe_api.api.routes_dictation import LiveTranscriptionSubmissionRequest

    form = {
        "location": "Taylor House",
        "hearingDate": "2026-02-12",
        "judgeName": "Judge",
        "appellantName": "A Person",
        "respondent": "SSHD",
        "hearingType": "Substantive",
        "appealableDecisionDate": "2026-01-01",
        "documentType": "Decision",
    }
    body = {"form_data": form, "messages": {"background": _said("Heard.")}}
    LiveTranscriptionSubmissionRequest.model_validate(body)
    with pytest.raises(ValidationError, match="Send template_revision only with a template_id"):
        LiveTranscriptionSubmissionRequest.model_validate({**body, "template_revision": "abc"})


# Content lists ----------------------------------------------------------------------------

LISTS = "/api/admin/document-content/lists"
HEARING_TEMPLATE = make_template(
    [
        ["Case Number: ", Sdt("Reference")],
        ["Heard by ", Sdt("HearingType", "Hearing type")],
        [Sdt("HearingText", "Hearing text")],
        [Sdt("JudgmentText", "Judgment text")],
    ]
)


def _hearing_list_setup(jurisdiction_db, admin_app, et):
    """ET's Legal Text Manager adds a Hearing types list, its parts and two items."""
    ltm = add_user(jurisdiction_db, "ltm@et.test")
    add_member(jurisdiction_db, ltm, et, role="LegalTextManager")

    def as_ltm():
        return client_as(admin_app, jurisdiction_db, ltm, ctx=("ET", "LegalTextManager"))

    created = as_ltm().post(
        LISTS,
        json={
            "name": "Hearing types",
            "parts": [{"name": "Hearing text", "kind": "long_text"}, {"name": "Rooms", "kind": "lines"}],
        },
    )
    assert created.status_code == 201, created.text
    lst = created.json()
    text, rooms = (p["id"] for p in lst["parts"])
    assert [p["tag"] for p in lst["parts"]] == ["HearingText", "Rooms"]
    items = {}
    for title, wording in (
        ("Video (CVP)", "The hearing was by **video**."),
        ("In person", "The hearing was in person."),
    ):
        added = as_ltm().post(f"{LISTS}/{lst['id']}/items", json={"title": title, "values": {text: wording, rooms: []}})
        assert added.status_code == 201, added.text
        items[title] = added.json()["id"]
    return as_ltm, lst, items


def test_a_jurisdictions_own_list_is_chosen_from_and_printed_with_no_release(
    jurisdiction_db, admin_app, et, as_et_judge, stored
):
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    # Only the jurisdiction's own: nothing is built in.
    assert [x["name"] for x in as_ltm().get(LISTS).json()["lists"]] == ["Hearing types"]
    # The template's administrator sees the lists' parts and item titles, not their wording.
    (offered,) = as_admin().get("/api/admin/jurisdictions/ET/content-lists").json()
    assert [i["title"] for i in offered["items"]] == ["Video (CVP)", "In person"]
    assert "values" not in offered["items"][0]

    # Boxes named for the list and its part are proposed as its question and what it prints.
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    fields = {f["tag"]: f for f in template["fields"]}
    assert (fields["HearingType"]["type"], fields["HearingType"]["content_list"]) == ("dropdown", lst["id"])
    assert (fields["HearingText"]["type"], fields["HearingText"]["question"]) == ("from_list", "HearingType")
    saved = as_admin().put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template))
    assert saved.status_code == 200, saved.text

    # Judges choose by title; the document prints the item's wording.
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    (question,) = [f for f in available["fields"] if f["tag"] == "HearingType"]
    assert [(o["value"], o["label"]) for o in question["options"]] == [
        (items["Video (CVP)"], "Video (CVP)"),
        (items["In person"], "In person"),
    ]
    values = {"Reference": "1/2026", "HearingType": items["Video (CVP)"]}
    response = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], values))
    assert response.status_code == 200, response.text
    assert document_text(stored[response.json()["document_blob_path"]])[1:3] == [
        "Heard by Video (CVP)",
        "The hearing was by video.",
    ]

    # Used by the template: the list and the part it prints stay.
    (listed,) = as_ltm().get(LISTS).json()["lists"]
    assert listed["used_by"] == ["ET judgment"]
    assert list(listed["parts_used_by"]) == [lst["parts"][0]["id"]]
    assert as_ltm().delete(f"{LISTS}/{lst['id']}").status_code == 409
    without_text = {"name": "Hearing types", "parts": [lst["parts"][1]]}
    assert as_ltm().put(f"{LISTS}/{lst['id']}", json=without_text).status_code == 409
    # A part no template prints can go.
    without_rooms = {"name": "Hearings", "parts": [lst["parts"][0]]}
    renamed = as_ltm().put(f"{LISTS}/{lst['id']}", json=without_rooms)
    assert renamed.status_code == 200, renamed.text
    assert (renamed.json()["name"], len(renamed.json()["parts"])) == ("Hearings", 1)


def test_an_item_a_draft_chose_is_retired_not_deleted_and_the_last_one_stays(jurisdiction_db, admin_app, et):
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    saved = as_admin().put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template)).json()
    url = f"{LISTS}/{lst['id']}/items"
    with Session(jurisdiction_db) as session:
        judge = add_user(jurisdiction_db, "judge@et.test")
        session.add(
            LiveTranscriptDraft(
                user_id=judge.id,
                jurisdiction_id=et.id,
                transcript={},
                form_data={
                    "template": {"id": saved["id"], "values": {"HearingType": items["In person"]}, "revision": "x"}
                },
            )
        )
        session.commit()
    chosen = as_ltm().delete(f"{url}/{items['In person']}")
    assert chosen.status_code == 409
    assert "Retire it instead" in chosen.json()["detail"]
    retired = as_ltm().put(f"{url}/{items['In person']}", json={"title": "In person", "retired": True})
    assert retired.status_code == 200, retired.text
    # The live template must have a hearing type chosen: the last one judges can choose stays.
    last = as_ltm().delete(f"{url}/{items['Video (CVP)']}")
    assert last.status_code == 409
    assert "last item judges can choose in “Hearing types”" in last.json()["detail"]
    # Items are put in order as a whole.
    order = as_ltm().put(f"{LISTS}/{lst['id']}/order", json={"item_ids": [items["In person"], items["Video (CVP)"]]})
    assert order.status_code == 204
    assert as_ltm().put(f"{LISTS}/{lst['id']}/order", json={"item_ids": []}).status_code == 400


def test_legal_frameworks_are_a_list_like_any_other(jurisdiction_db, admin_app, et):
    """As migration 0021 left them: items added, the list renamed and deleted as any list's."""
    as_ltm, _, _ = _hearing_list_setup(jurisdiction_db, admin_app, et)
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal"})
    added = as_ltm().post(f"{LISTS}/legal_frameworks/items", json={"title": "Unlawful deductions"})
    assert added.status_code == 201, added.text
    renamed = as_ltm().put(f"{LISTS}/legal_frameworks", json={"name": "Statutes", "parts": []})
    assert (renamed.status_code, renamed.json()["name"]) == (200, "Statutes")
    assert as_ltm().delete(f"{LISTS}/legal_frameworks").status_code == 204
    assert as_ltm().delete(f"{LISTS}/missing").status_code == 404


def test_a_list_and_its_part_stay_while_a_draft_started_with_a_version_using_them(jurisdiction_db, admin_app, et):
    """DIAAT-339: a draft keeps the version it started with, so what that version uses
    stays though the template no longer uses it."""
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    url = f"/api/admin/jurisdictions/ET/templates/{template['id']}"
    saved = as_admin().put(url, json=complete(template)).json()
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        started_with = revision_of(row.sha256, row.fields)
        judge = add_user(jurisdiction_db, "judge@et.test")
        session.add(
            LiveTranscriptDraft(
                user_id=judge.id,
                jurisdiction_id=et.id,
                transcript={},
                form_data={
                    "template": {
                        "id": template["id"],
                        "values": {"HearingType": items["In person"]},
                        "revision": started_with,
                    }
                },
            )
        )
        session.commit()
    # The template stops using the list: its boxes become text.
    body = complete(saved)
    body["fields"] = [
        {"tag": f["tag"], "label": f["label"], "type": "text", "required": False}
        if f["tag"] in ("HearingType", "HearingText")
        else f
        for f in body["fields"]
    ]
    assert as_admin().put(url, json=body).status_code == 200
    (listed,) = as_ltm().get(LISTS).json()["lists"]
    assert listed["used_by"] == ["ET judgment"]
    assert as_ltm().delete(f"{LISTS}/{lst['id']}").status_code == 409
    without_text = {"name": "Hearing types", "parts": [lst["parts"][1]]}
    assert as_ltm().put(f"{LISTS}/{lst['id']}", json=without_text).status_code == 409


def test_a_legal_framework_a_draft_chose_stays(jurisdiction_db, admin_app, et):
    as_ltm, _, _ = _hearing_list_setup(jurisdiction_db, admin_app, et)
    _legal_frameworks(
        et.id,
        {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."},
        {"id": "wages", "title": "Unlawful deductions", "content": "Section 13."},
    )
    with Session(jurisdiction_db) as session:
        judge = add_user(jurisdiction_db, "judge@et.test")
        session.add(
            LiveTranscriptDraft(
                user_id=judge.id,
                jurisdiction_id=et.id,
                transcript={},
                form_data={"template": {"id": str(uuid4()), "values": {"Issues": ["unfair"]}}},
            )
        )
        session.commit()
    chosen = as_ltm().delete(f"{FRAMEWORKS}/unfair")
    assert chosen.status_code == 409
    assert "has chosen this item" in chosen.json()["detail"]
    assert as_ltm().delete(f"{FRAMEWORKS}/wages").status_code == 204


def test_an_item_a_draft_chose_in_a_copy_of_a_question_stays(jurisdiction_db, admin_app, et):
    """The answer to a copy of a question on a list (Same as another box) is a choice from
    that list too: its document cannot be made without the item."""
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    body = complete(template)
    body["fields"] = [
        {"tag": "Reference", "label": "Reference", "type": "same_as", "same_as": "HearingType"}
        if f["tag"] == "Reference"
        else f
        for f in body["fields"]
    ]
    saved = as_admin().put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()
    with Session(jurisdiction_db) as session:
        judge = add_user(jurisdiction_db, "judge@et.test")
        session.add(
            LiveTranscriptDraft(
                user_id=judge.id,
                jurisdiction_id=et.id,
                transcript={},
                form_data={
                    "template": {
                        "id": saved["id"],
                        "values": {"HearingType": items["In person"], "Reference": items["Video (CVP)"]},
                    }
                },
            )
        )
        session.commit()
    url = f"{LISTS}/{lst['id']}/items"
    assert as_ltm().delete(f"{url}/{items['Video (CVP)']}").status_code == 409
    assert as_ltm().delete(f"{url}/{items['In person']}").status_code == 409


def test_only_a_drafts_answers_from_the_list_keep_its_items(jurisdiction_db, admin_app, et):
    """A typed answer that happens to match an item's id does not keep the item; the
    answer to the question on the list does."""
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    saved = as_admin().put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template)).json()
    with Session(jurisdiction_db) as session:
        judge = add_user(jurisdiction_db, "judge@et.test")
        session.add(
            LiveTranscriptDraft(
                user_id=judge.id,
                jurisdiction_id=et.id,
                transcript={},
                form_data={
                    "template": {
                        "id": saved["id"],
                        "values": {"HearingType": items["In person"], "Reference": items["Video (CVP)"]},
                    }
                },
            )
        )
        session.commit()
    url = f"{LISTS}/{lst['id']}/items"
    assert as_ltm().delete(f"{url}/{items['In person']}").status_code == 409
    assert as_ltm().delete(f"{url}/{items['Video (CVP)']}").status_code == 204


# DIAAT-528: only a draft can be deleted -------------------------------------------


@pytest.mark.parametrize("stage", ["live", "test"])
def test_a_template_judges_can_choose_cannot_be_deleted(as_admin, stage):
    template = _enabled_template(as_admin, stage=stage)
    assert template["stage"] == stage
    path = f"/api/admin/jurisdictions/ET/templates/{template['id']}"

    refused = as_admin.delete(path)

    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert (detail["code"], detail["stage"]) == ("template_not_draft", stage)
    now = "currently live" if stage == "live" else "in test, so its test group can choose it"
    assert detail["message"] == (
        f"This template is {now} and cannot be deleted. Please change its status to Draft"
        " before attempting to delete it."
    )
    assert [t["id"] for t in as_admin.get("/api/admin/jurisdictions/ET/templates").json()] == [template["id"]]


def test_a_template_moved_back_to_draft_can_be_deleted(as_admin):
    template = _to_draft(as_admin, _enabled_template(as_admin))

    assert as_admin.delete(f"/api/admin/jurisdictions/ET/templates/{template['id']}").status_code == 204
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json() == []


# DIAAT-554 (D30): a hearing's workspace is a draft that never expires --------------------


def _workspace(
    engine, jurisdiction, *, template_id=None, revision=None, form_data, age: timedelta = timedelta(0), judge=None
) -> UUID:
    """A hearing of ``jurisdiction`` pinned to ``template_id`` at ``revision``, with a stored workspace last saved
    ``age`` ago. Returns the hearing's id."""
    judge = judge or add_user(engine, f"judge-{uuid4()}@et.test")
    with Session(engine) as session:
        hearing = Hearing(
            user_id=judge.id,
            jurisdiction_id=jurisdiction.id,
            template_id=template_id,
            template_revision=revision,
            durable=True,
        )
        session.add(hearing)
        session.commit()
        session.add(
            HearingWorkspace(
                hearing_id=hearing.id,
                transcript={"background": [{"speaker": "Judge", "text": "dictated", "timestamp": "1"}]},
                form_data=form_data,
                revision=0,
                updated_by=judge.id,
                updated_datetime=datetime.now(UTC) - age,
            )
        )
        session.commit()
        return hearing.id


def _started_with(engine, template_id: str) -> str:
    with Session(engine) as session:
        row = session.get(JurisdictionTemplate, UUID(template_id))
        return revision_of(row.sha256, row.fields)


def test_an_item_only_a_workspace_chose_is_retired_not_deleted_and_its_template_is_named(
    jurisdiction_db, admin_app, et
):
    """The refusal that protects what an unfinished decision chose, for a hearing's stored answers: the hearing's pin
    says which version the answers are for."""
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    saved = as_admin().put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template)).json()
    _workspace(
        jurisdiction_db,
        et,
        template_id=UUID(saved["id"]),
        revision=_started_with(jurisdiction_db, saved["id"]),
        form_data={"template": {"id": saved["id"], "values": {"HearingType": items["In person"]}}},
    )
    url = f"{LISTS}/{lst['id']}/items"

    chosen = as_ltm().delete(f"{url}/{items['In person']}")

    assert chosen.status_code == 409
    assert "Retire it instead" in chosen.json()["detail"]
    assert as_ltm().delete(f"{url}/{items['Video (CVP)']}").status_code == 204  # nobody chose it
    # It is the last one judges can choose, and the hearing's answers are made from a template that needs one: the
    # refusal names that template (a judge's unfinished decision, as for a live draft).
    retired = as_ltm().put(f"{url}/{items['In person']}", json={"title": "In person", "retired": True})
    assert retired.status_code == 409
    assert "A judge's unfinished decision made from “ET judgment” must have one chosen" in retired.json()["detail"]


def test_a_legal_framework_only_a_workspace_chose_stays_though_the_hearing_has_no_template(
    jurisdiction_db, admin_app, et
):
    """A hearing with no pin cannot say which version its answers are for, so every answer counts (the safe reading)."""
    as_ltm, _, _ = _hearing_list_setup(jurisdiction_db, admin_app, et)
    _legal_frameworks(
        et.id,
        {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."},
        {"id": "wages", "title": "Unlawful deductions", "content": "Section 13."},
    )
    _workspace(jurisdiction_db, et, form_data={"template": {"id": str(uuid4()), "values": {"Issues": ["unfair"]}}})

    chosen = as_ltm().delete(f"{FRAMEWORKS}/unfair")

    assert chosen.status_code == 409
    assert "has chosen this item" in chosen.json()["detail"]
    assert as_ltm().delete(f"{FRAMEWORKS}/wages").status_code == 204


def test_a_workspace_never_expires_where_a_live_draft_does(jurisdiction_db, admin_app, et):
    as_ltm, _, _ = _hearing_list_setup(jurisdiction_db, admin_app, et)
    _legal_frameworks(
        et.id,
        {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."},
        {"id": "wages", "title": "Unlawful deductions", "content": "Section 13."},
    )
    judge = add_user(jurisdiction_db, "judge@et.test")
    old = datetime.now(UTC) - timedelta(days=400)
    with Session(jurisdiction_db) as session:
        session.add(
            LiveTranscriptDraft(
                user_id=judge.id,
                jurisdiction_id=et.id,
                transcript={},
                form_data={"template": {"id": str(uuid4()), "values": {"Issues": ["unfair"]}}},
                updated_datetime=old,
            )
        )
        session.commit()
    # A draft this old is expired: it protects nothing (as today).
    assert as_ltm().delete(f"{FRAMEWORKS}/unfair").status_code == 204
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."})
    _workspace(
        jurisdiction_db,
        et,
        form_data={"template": {"id": str(uuid4()), "values": {"Issues": ["unfair"]}}},
        age=timedelta(days=400),
    )

    assert as_ltm().delete(f"{FRAMEWORKS}/unfair").status_code == 409  # a year on, still the hearing's work


def test_a_workspace_of_another_jurisdiction_changes_nothing(jurisdiction_db, admin_app, et):
    as_ltm, _, _ = _hearing_list_setup(jurisdiction_db, admin_app, et)
    _legal_frameworks(
        et.id,
        {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."},
        {"id": "wages", "title": "Unlawful deductions", "content": "Section 13."},
    )
    other = add_jurisdiction(jurisdiction_db, "CT")
    _workspace(jurisdiction_db, other, form_data={"template": {"id": str(uuid4()), "values": {"Issues": ["unfair"]}}})

    from transcribe_api import jurisdiction_templates

    with Session(jurisdiction_db) as session:
        assert jurisdiction_templates.items_chosen_in_drafts(session, et.id) == set()
        assert jurisdiction_templates.items_chosen_in_drafts(session, other.id) == {"unfair"}
    assert as_ltm().delete(f"{FRAMEWORKS}/unfair").status_code == 204


def test_the_template_version_a_workspaces_hearing_is_pinned_to_stays_in_use(jurisdiction_db, admin_app, et):
    """DIAAT-339 for a hearing: what the version it started with uses stays though the template no longer uses it."""
    as_ltm, lst, items = _hearing_list_setup(jurisdiction_db, admin_app, et)
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)
    template = upload(as_admin(), data=HEARING_TEMPLATE).json()
    url = f"/api/admin/jurisdictions/ET/templates/{template['id']}"
    saved = as_admin().put(url, json=complete(template)).json()
    started_with = _started_with(jurisdiction_db, template["id"])
    _workspace(
        jurisdiction_db,
        et,
        template_id=UUID(template["id"]),
        revision=started_with,
        # What the web stored with the answers is not trusted: only its values are read.
        form_data={
            "template": {"id": str(uuid4()), "revision": "not-the-pin", "values": {"HearingType": items["In person"]}}
        },
    )
    # The template stops using the list: its boxes become text.
    body = complete(saved)
    body["fields"] = [
        {"tag": f["tag"], "label": f["label"], "type": "text", "required": False}
        if f["tag"] in ("HearingType", "HearingText")
        else f
        for f in body["fields"]
    ]
    assert as_admin().put(url, json=body).status_code == 200
    assert _started_with(jurisdiction_db, template["id"]) != started_with

    (listed,) = as_ltm().get(LISTS).json()["lists"]

    assert listed["used_by"] == ["ET judgment"]  # the pinned version's, which still uses the list
    assert as_ltm().delete(f"{LISTS}/{lst['id']}").status_code == 409
    without_text = {"name": "Hearing types", "parts": [lst["parts"][1]]}
    assert as_ltm().put(f"{LISTS}/{lst['id']}", json=without_text).status_code == 409
    # And the item its answers chose stays, read with the version the hearing is pinned to.
    assert as_ltm().delete(f"{LISTS}/{lst['id']}/items/{items['In person']}").status_code == 409


def test_a_workspace_is_read_with_its_hearings_pin_not_the_template_part_the_web_stored(jurisdiction_db, et):
    from transcribe_api import jurisdiction_templates

    template_id = uuid4()
    other_id = uuid4()
    _workspace(
        jurisdiction_db,
        et,
        template_id=template_id,
        revision="pinnedrev1234",
        form_data={
            "notes": "<p>kept</p>",
            "template": {"id": str(other_id), "revision": "storedrev9999", "values": {"Issues": ["unfair"]}},
        },
    )
    _workspace(jurisdiction_db, et, form_data={"template": {"id": str(other_id), "values": {"Issues": ["wages"]}}})
    _workspace(jurisdiction_db, et, template_id=template_id, form_data={"notes": "<p>only notes</p>"})
    _workspace(
        jurisdiction_db, et, template_id=template_id, form_data={"template": {"id": "x", "values": "not a dict"}}
    )

    with Session(jurisdiction_db) as session:
        forms = jurisdiction_templates._live_forms(session, et.id)

    templates = sorted(
        (f["template"] for f in forms if "template" in f), key=lambda t: (t["revision"] or "", str(t["values"]))
    )
    assert templates == [
        {"id": None, "revision": None, "values": {"Issues": ["wages"]}},  # no pin: no id, every answer counts
        {"id": str(template_id), "revision": "pinnedrev1234", "values": {"Issues": ["unfair"]}},
    ]
    assert sum("template" not in f for f in forms) == 2  # no answers: no template part
    assert [f["notes"] for f in forms if "notes" in f and "template" in f] == ["<p>kept</p>"]  # the rest as stored


def test_reading_the_workspaces_for_a_deletion_never_loads_a_transcript(jurisdiction_db, et):
    from sqlalchemy import event

    from transcribe_api import jurisdiction_templates

    _workspace(jurisdiction_db, et, form_data={"template": {"id": str(uuid4()), "values": {"Issues": ["unfair"]}}})
    statements: list[str] = []

    def record(conn, cursor, statement, *rest):
        statements.append(statement)

    event.listen(jurisdiction_db, "before_cursor_execute", record)
    try:
        with Session(jurisdiction_db) as session:
            jurisdiction_templates.items_chosen_in_drafts(session, et.id)
    finally:
        event.remove(jurisdiction_db, "before_cursor_execute", record)

    reads = [s for s in statements if "hearing_workspace" in s]
    assert reads, "the workspaces were not read"
    assert not any("hearing_workspace.transcript" in s for s in reads)  # megabytes of dictation, never needed here


# DIAAT-563: what the list and the editor need in a template record -----------------------

TEMPLATES = "/api/admin/jurisdictions/ET/templates"
NEW_KEYS = ("updated_at", "problem_items", "proposals")


def test_a_template_with_every_box_linked_has_no_proposals_or_problem_items(as_admin):
    template = upload(as_admin).json()

    assert template["problems"] == [] and template["problem_items"] == [] and template["proposals"] == {}
    updated = datetime.fromisoformat(template["updated_at"])
    assert updated.utcoffset() == timedelta(0)
    listed = as_admin.get(TEMPLATES).json()
    assert listed == [template]
    assert all(key in listed[0] for key in NEW_KEYS)


def test_updated_at_changes_with_a_save(as_admin):
    template = upload(as_admin).json()
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=complete(template, stage="draft", sign_off=None)).json()

    assert datetime.fromisoformat(saved["updated_at"]) > datetime.fromisoformat(template["updated_at"])
    assert as_admin.get(TEMPLATES).json()[0]["updated_at"] == saved["updated_at"]


def test_a_new_file_proposes_a_field_for_each_box_it_adds(jurisdiction_db, as_admin, et):
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."})
    template = upload(as_admin).json()
    new_file = make_template(
        [*JUDGMENT, ["Issues: ", Sdt("LegalIssues")], [Sdt("LegalFramework")], ["Judge: ", Sdt("Judge")]]
    )

    replaced = upload(as_admin, new_file, "v2.docx", replace=template["id"], version=template["version"]).json()

    assert replaced["problems"] == [
        "The box “LegalIssues” (LegalIssues) has no field linked to it.",
        "The box “LegalFramework” (LegalFramework) has no field linked to it.",
        "The box “Judge” (Judge) has no field linked to it.",
    ]
    assert [(i["tag"], i["setting"]) for i in replaced["problem_items"]] == [
        ("LegalIssues", "field"),
        ("LegalFramework", "field"),
        ("Judge", "field"),
    ]
    proposals = replaced["proposals"]
    assert list(proposals) == ["LegalIssues", "LegalFramework", "Judge"]
    # A box named for a content list asks for its items...
    assert (proposals["LegalIssues"]["type"], proposals["LegalIssues"]["content_list"]) == (
        "multi_select",
        "legal_frameworks",
    )
    # ...a box named for a part of it prints that part of what was chosen, linked to that question...
    assert (proposals["LegalFramework"]["type"], proposals["LegalFramework"]["question"]) == (
        "from_list",
        "LegalIssues",
    )
    assert proposals["LegalFramework"]["part"] == "content"
    # ...and a judge's name box starts with the signed-in judge's.
    assert (proposals["Judge"]["type"], proposals["Judge"]["prefill"]) == ("text", "judge_name")
    # A proposal is a field as it would be stored: the admin's own save of it is accepted.
    body = complete(replaced, stage="draft", sign_off=None)
    body["fields"] = [*replaced["fields"], *proposals.values()]
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["proposals"] == {} and saved.json()["problem_items"] == []


def test_a_new_box_prints_a_part_of_a_question_the_template_already_has(as_admin, et):
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."})
    first = upload(as_admin, make_template([*JUDGMENT, ["Issues: ", Sdt("LegalIssues")]])).json()
    assert {f["tag"]: f for f in first["fields"]}["LegalIssues"]["content_list"] == "legal_frameworks"
    new_file = make_template([*JUDGMENT, ["Issues: ", Sdt("LegalIssues")], [Sdt("LegalFramework")]])

    replaced = upload(as_admin, new_file, "v2.docx", replace=first["id"], version=first["version"]).json()

    assert list(replaced["proposals"]) == ["LegalFramework"]
    assert replaced["proposals"]["LegalFramework"]["type"] == "from_list"
    assert replaced["proposals"]["LegalFramework"]["question"] == "LegalIssues"
    # The existing fields are not touched by proposing.
    assert [f["tag"] for f in replaced["fields"]] == [f["tag"] for f in first["fields"]]


def test_the_list_proposes_only_for_a_template_with_an_unlinked_box(mocker, as_admin):
    from transcribe_api import jurisdiction_templates

    template = upload(as_admin).json()
    upload(as_admin, name="Second.docx")
    propose = mocker.spy(jurisdiction_templates, "propose_field")

    assert [t["proposals"] for t in as_admin.get(TEMPLATES).json()] == [{}, {}]
    assert propose.call_count == 0
    upload(
        as_admin,
        make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]]),
        "v2.docx",
        replace=template["id"],
        version=template["version"],
    )
    assert propose.call_count == 1  # the one box, in the call that made it
    propose.reset_mock()
    listed = as_admin.get(TEMPLATES).json()
    assert [bool(t["proposals"]) for t in listed] == [True, False]
    assert propose.call_count == 1


def test_the_list_reads_the_content_lists_once_and_without_a_lock(mocker, as_admin):
    from transcribe_api import jurisdiction_templates

    upload(as_admin)
    upload(as_admin, name="Second.docx")
    upload(as_admin, name="Third.docx")
    spy = mocker.spy(jurisdiction_templates, "lists_in")

    assert len(as_admin.get(TEMPLATES).json()) == 3

    assert spy.call_count == 1
    assert spy.call_args.kwargs == {"lock": None}


def test_a_problem_a_save_would_find_in_the_content_lists_is_a_problem_item_but_not_in_problems(
    jurisdiction_db, as_admin, et
):
    _legal_frameworks(et.id)  # the list, with nothing in it yet
    template = upload(as_admin, data=FRAMEWORK_TEMPLATE).json()
    url = f"{TEMPLATES}/{template['id']}"

    # A draft may ask a required question of an empty list (no judge can choose it yet).
    draft = as_admin.put(url, json=_issues_asked(template, required=True, stage="draft")).json()
    assert draft["problems"] == [] and draft["problem_items"] == []
    # An optional one can go to the test group.
    testing = as_admin.put(url, json=_issues_asked(draft, required=False, stage="test")).json()
    assert testing["problem_items"] == []

    # Made required behind the editor's back (the list was emptied since): a save would refuse it.
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = [{**f, "required": True} if f["tag"] == "Issues" else f for f in row.fields]
        session.add(row)
        session.commit()
    nothing_to_choose = (
        "“Issues” must be answered, but the list “Legal frameworks” has nothing to choose from yet. Ask the"
        " Legal Text Manager to add to it in Document Content, or make the question optional."
    )
    (after,) = as_admin.get(TEMPLATES).json()
    assert after["problems"] == []  # field problems only: what the previous web release shows
    assert after["problem_items"] == [{"tag": "Issues", "setting": "list", "index": None, "message": nothing_to_choose}]
    refused = as_admin.put(url, json=_issues_asked({**after, "version": after["version"]}, required=True, stage="test"))
    assert refused.json()["detail"]["problems"] == [nothing_to_choose]


def test_a_template_saved_before_content_lists_is_returned_as_the_types_that_replace_its_own(
    jurisdiction_db, as_admin, et
):
    """P-6: reading changes nothing in storage; the first save stores the modern types, which
    changes the revision a judge's draft pins, as any edit does."""
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."})
    boxes = [
        ["Case Number: ", Sdt("Reference")],
        ["Issues: ", Sdt("Issues")],
        [Sdt("LegalFramework", "Legal framework")],
        ["Jurisdiction: ", Sdt("Jurisdiction")],
        [Sdt("JudgmentText", "Judgment text")],
    ]
    template = upload(as_admin, data=make_template(boxes)).json()
    legacy = [
        {"tag": "Reference", "label": "Case number", "type": "text", "required": True, "options": [], "source": None},
        {"tag": "Issues", "label": "Issues", "type": "legal_issues", "required": True, "options": [], "source": None},
        {
            "tag": "LegalFramework",
            "label": "Legal framework",
            "type": "benchnotes",
            "required": False,
            "options": [],
            "source": "legal_framework",
        },
        {
            "tag": "Jurisdiction",
            "label": "Jurisdiction",
            "type": "benchnotes",
            "required": False,
            "options": [],
            "source": "jurisdiction",
        },
        {
            "tag": "JudgmentText",
            "label": "Judgment",
            "type": "dictated",
            "required": False,
            "options": [],
            "source": None,
        },
    ]
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = legacy
        before = revision_of(row.sha256, row.fields)
        session.add(row)
        session.commit()

    (record,) = as_admin.get(TEMPLATES).json()
    by_tag = {f["tag"]: f for f in record["fields"]}
    assert (by_tag["Issues"]["type"], by_tag["Issues"]["content_list"]) == ("multi_select", "legal_frameworks")
    assert (by_tag["LegalFramework"]["type"], by_tag["LegalFramework"]["question"]) == ("from_list", "Issues")
    assert by_tag["Jurisdiction"]["type"] == "written"
    assert not {f["type"] for f in record["fields"]} & {"legal_issues", "benchnotes"}
    with Session(jurisdiction_db) as session:  # storage is as it was
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert revision_of(row.sha256, row.fields) == before
        assert {f["type"] for f in row.fields} >= {"legal_issues", "benchnotes"}

    body = complete(record, stage="draft", sign_off=None)
    saved = as_admin.put(f"{TEMPLATES}/{template['id']}", json=body)
    assert saved.status_code == 200, saved.text
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert not {f["type"] for f in row.fields} & {"legal_issues", "benchnotes"}
        assert revision_of(row.sha256, row.fields) != before


# DIAAT-563 (S-6.10): say what is in a Word file before creating anything, and name it on create ----------


def _inspect(client, data=TEMPLATE, name="ET judgment.docx", code="ET"):
    return client.post(
        f"/api/admin/jurisdictions/{code}/templates/inspect",
        content=data,
        headers={"Content-Type": "application/octet-stream", "X-Upload-Filename": urllib.parse.quote(name)},
    )


def _create(client, data=TEMPLATE, file_name="ET judgment.docx", name=None, service=None):
    headers = {"Content-Type": "application/octet-stream", "X-Upload-Filename": urllib.parse.quote(file_name)}
    if name is not None:
        headers["X-Template-Name"] = urllib.parse.quote(name)
    if service is not None:
        headers["X-Template-Service"] = urllib.parse.quote(service)
    return client.post("/api/admin/jurisdictions/ET/templates", content=data, headers=headers)


def _row_count(jurisdiction_db) -> tuple[int, int]:
    with Session(jurisdiction_db) as session:
        return (
            len(session.exec(select(JurisdictionTemplate)).all()),
            len(session.exec(select(SettingVersion)).all()),
        )


def test_inspecting_a_file_reports_its_boxes_and_a_field_for_each_and_creates_nothing(jurisdiction_db, as_admin):
    response = _inspect(as_admin)

    assert response.status_code == 200
    found = response.json()
    assert (found["file_name"], found["size"], found["name_suggestion"]) == (
        "ET judgment.docx",
        len(TEMPLATE),
        "ET judgment",
    )
    assert [b["key"] for b in found["boxes"]] == list(found["proposals"])
    assert set(found["boxes"][0]) == {"key", "label", "kind", "count"}
    kinds = [b["kind"] for b in found["boxes"]]
    assert found["counts"] == {kind: kinds.count(kind) for kind in ("text", "dropdown", "date")}
    assert sum(found["counts"].values()) == len(found["boxes"]) == 10
    assert found["proposals"]["Party1Title"]["type"] == "dropdown"
    assert found["proposals"]["JudgmentText"]["type"] == "dictated"
    # The fields are those an upload would make.
    assert list(found["proposals"].values()) == upload(as_admin).json()["fields"]
    # ... and the inspect before it made no row: only that one upload did.
    assert _row_count(jurisdiction_db)[0] == 1


def test_inspecting_creates_no_template_and_no_history(jurisdiction_db, as_admin):
    assert _row_count(jurisdiction_db) == (0, 0)
    assert _inspect(as_admin).status_code == 200
    assert _row_count(jurisdiction_db) == (0, 0)
    assert _audit(jurisdiction_db) == []


def test_inspecting_suggests_a_name_the_jurisdiction_does_not_have(as_admin):
    upload(as_admin)
    assert _inspect(as_admin).json()["name_suggestion"] == "ET judgment (2)"
    upload(as_admin)
    assert _inspect(as_admin).json()["name_suggestion"] == "ET judgment (3)"


def test_inspecting_proposes_a_choice_from_a_list_the_jurisdiction_has(jurisdiction_db, as_admin, et):
    _legal_frameworks(et.id, {"id": "a", "title": "Framework A", "content": "A", "issues": ["One"]})
    data = make_template([["Legal: ", Sdt("LegalFramework")]])
    found = _inspect(as_admin, data).json()
    assert found["counts"] == {"text": 1, "dropdown": 0, "date": 0}
    # A box named like a list the jurisdiction has is proposed as a choice from it.
    assert found["proposals"]["LegalFramework"]["type"] == "multi_select"
    assert found["proposals"]["LegalFramework"]["content_list"] == "legal_frameworks"


@pytest.mark.parametrize(
    ("data", "name", "status", "detail"),
    [
        (TEMPLATE, "t.pdf", 400, "Upload a Word document (.docx)."),
        (b"x" * (2 * 1024 * 1024 + 1), "t.docx", 413, "The file is larger than 2 MB."),
        (b"not a zip", "t.docx", 400, None),
        (b"", "t.docx", 400, None),
        (make_template([["No boxes here"]]), "t.docx", 400, "The document has no fill-in boxes (content controls)."),
    ],
    ids=["not-docx-name", "too-large", "not-a-docx", "empty", "no-boxes"],
)
def test_a_file_benchnotes_cannot_use_is_refused_by_inspect_as_the_upload_refuses_it(
    jurisdiction_db, as_admin, data, name, status, detail
):
    inspected = _inspect(as_admin, data, name)
    uploaded = upload(as_admin, data, name)

    assert inspected.status_code == uploaded.status_code == status
    assert inspected.json()["detail"] == uploaded.json()["detail"]
    assert isinstance(inspected.json()["detail"], str) and inspected.json()["detail"]
    if detail is not None:
        assert inspected.json()["detail"] == detail
    assert _row_count(jurisdiction_db) == (0, 0)


def test_inspect_takes_only_a_raw_upload(as_admin):
    refused = as_admin.post(
        "/api/admin/jurisdictions/ET/templates/inspect",
        content=TEMPLATE,
        headers={"Content-Type": "multipart/form-data; boundary=x", "X-Upload-Filename": "t.docx"},
    )
    assert refused.status_code == 415


def test_a_template_is_created_with_the_name_and_service_sent(jurisdiction_db, as_admin):
    response = _create(as_admin, name="  Judgment (final)  ", service="Employment Tribunal")

    assert response.status_code == 201
    template = response.json()
    assert (template["name"], template["service"], template["file_name"], template["stage"]) == (
        "Judgment (final)",
        "Employment Tribunal",
        "ET judgment.docx",
        "draft",
    )
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json() == [template]


def test_a_name_with_characters_beyond_ascii_goes_through_the_header_and_comes_back(as_admin):
    name, service = "Dyfarniad “Tribiwnlys” – 判決", "Gwasanaeth été"
    template = _create(as_admin, name=name, service=service).json()
    assert (template["name"], template["service"]) == (name, service)
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]["name"] == name


def test_a_name_that_looks_like_code_to_a_firewall_is_kept_as_typed(as_admin):
    name = "Select the reason from -- <u>{{Tag}}</u>"
    assert _create(as_admin, name=name).json()["name"] == name


def test_a_name_that_a_template_already_has_is_refused_in_plain_words_and_nothing_is_added(jurisdiction_db, as_admin):
    first = _create(as_admin, name="Judgment").json()
    before = _row_count(jurisdiction_db)

    response = _create(as_admin, name="Judgment")

    assert response.status_code == 400
    assert response.json()["detail"] == "There is already a template called “Judgment” in this jurisdiction."
    assert _row_count(jurisdiction_db) == before
    assert [t["id"] for t in as_admin.get("/api/admin/jurisdictions/ET/templates").json()] == [first["id"]]


def test_a_taken_name_is_refused_the_same_after_trimming(as_admin):
    _create(as_admin, name="Judgment")
    response = _create(as_admin, name="  Judgment ")
    assert (response.status_code, response.json()["detail"]) == (
        400,
        "There is already a template called “Judgment” in this jurisdiction.",
    )


def test_a_name_over_the_limit_is_refused_and_a_blank_one_is_as_none(jurisdiction_db, as_admin):
    too_long = _create(as_admin, name="x" * 201)
    assert (too_long.status_code, too_long.json()["detail"]) == (
        400,
        "The template's name must be 1 to 200 characters.",
    )
    assert _row_count(jurisdiction_db) == (0, 0)
    assert _create(as_admin, name="x" * 200).json()["name"] == "x" * 200
    # Blank: as no name, so the name comes from the file.
    blank = _create(as_admin, name="   ", service="   ")
    assert (blank.status_code, blank.json()["name"], blank.json()["service"]) == (201, "ET judgment", None)


def test_a_bad_file_with_a_name_creates_nothing(jurisdiction_db, as_admin):
    response = _create(as_admin, make_template([["No boxes here"]]), name="Judgment")
    assert response.status_code == 400
    assert _row_count(jurisdiction_db) == (0, 0)


def test_with_no_name_sent_the_name_still_comes_from_the_file_and_is_numbered_when_taken(as_admin):
    assert _create(as_admin).json()["name"] == "ET judgment"
    assert _create(as_admin).json()["name"] == "ET judgment (2)"
    # Even when a name was typed that the automatic one would have hit.
    assert _create(as_admin, name="ET judgment (3)").status_code == 201
    assert _create(as_admin).json()["name"] == "ET judgment (4)"


def test_a_new_file_for_a_template_ignores_a_name_header(as_admin):
    template = upload(as_admin).json()
    replaced = as_admin.post(
        f"/api/admin/jurisdictions/ET/templates?replace={template['id']}&version={urllib.parse.quote(template['version'])}",
        content=TEMPLATE,
        headers={
            "Content-Type": "application/octet-stream",
            "X-Upload-Filename": "Other.docx",
            "X-Template-Name": "Renamed",
        },
    )
    assert (replaced.status_code, replaced.json()["name"], replaced.json()["file_name"]) == (
        200,
        template["name"],
        "Other.docx",
    )


def test_the_inspect_route_is_for_the_jurisdictions_administrator_of_that_jurisdiction_only(
    jurisdiction_db, admin_app, et
):
    for role in ("Judge", "LegalTextManager"):
        user = add_user(jurisdiction_db)
        add_member(jurisdiction_db, user, et, role=role)
        refused = _inspect(client_as(admin_app, jurisdiction_db, user, ctx=("ET", role)))
        assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "permission_denied")
    sysadmin = add_user(jurisdiction_db, roles=("SystemAdministrator",))
    assert _inspect(client_as(admin_app, jurisdiction_db, sysadmin, ctx=None, sysadmin=True)).status_code == 403
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    other = add_user(jurisdiction_db)
    add_member(jurisdiction_db, other, iac, role="admin")
    refused = _inspect(client_as(admin_app, jurisdiction_db, other, ctx=("IAC", "JurisdictionAdministrator")))
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "jurisdiction_not_in_scope")


# The preview on screen (DIAAT-563, D10) ------------------------------------------------


def preview_blocks(client, template: dict, values: dict, version: str | None = None):
    return client.post(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}/preview-blocks",
        json={"values": values, "version": template["version"] if version is None else version},
    )


DICTATION_SAMPLE = (
    "This is where the judge's dictation for “Judgment text” goes.\n\n"
    "Each paragraph the judge dictates appears here, in this box's style."
)


def test_the_preview_on_screen_is_the_filled_document_as_blocks(as_admin):
    template = _enabled_template(as_admin, stage="draft")

    response = preview_blocks(as_admin, template, VALUES)

    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "blocks": [
            {"kind": "paragraph", "text": "Jurisdiction: ET name"},
            {"kind": "paragraph", "text": "Case Number: 1234/2026"},
            {"kind": "paragraph", "text": "Heard on 12 February 2026"},
            {"kind": "paragraph", "text": "A Smith (Claimant)"},
            {"kind": "paragraph", "text": DICTATION_SAMPLE, "dictated": True, "tag": "JudgmentText"},
            {"kind": "paragraph", "text": f"© Crown copyright {document_year()}"},
        ],
        "dictated_tags": ["JudgmentText"],
        "truncated": False,
    }


@pytest.mark.parametrize(
    "values",
    [
        VALUES,  # Party 2 left empty: its line goes
        {**VALUES, "Party2": "B Ltd", "Party2Title": "Respondent", "Party2Rep": "Ms Jones"},
    ],
)
def test_the_text_on_screen_is_the_paragraphs_of_the_download(as_admin, values):
    """The guard against drift: the blocks are read from the file ``.../preview`` sends."""
    template = _enabled_template(as_admin, stage="draft")

    download = preview(as_admin, template, values)
    blocks = preview_blocks(as_admin, template, values)

    assert (download.status_code, blocks.status_code) == (200, 200)
    assert [b["text"] for b in blocks.json()["blocks"]] == document_text(download.content)


def test_an_empty_value_takes_its_line_off_the_screen_as_it_does_from_the_document(as_admin):
    template = _enabled_template(as_admin, stage="draft")

    without = [b["text"] for b in preview_blocks(as_admin, template, VALUES).json()["blocks"]]
    with_rep = [
        b["text"]
        for b in preview_blocks(
            as_admin, template, {**VALUES, "Party2": "B Ltd", "Party2Title": "Respondent", "Party2Rep": "Ms Jones"}
        ).json()["blocks"]
    ]

    assert not any(text.startswith("For the") for text in without)
    assert "For the Respondent: Ms Jones" in with_rep


def _table_template(as_admin) -> dict:
    document = Document()
    fill_paragraph(document.add_paragraph(), ["Judgment"])
    document.paragraphs[0].style = document.styles["Heading 1"]
    table = document.add_table(rows=3, cols=2)
    fill_paragraph(table.cell(0, 0).paragraphs[0], ["Case number"])
    fill_paragraph(table.cell(0, 1).paragraphs[0], [Sdt("Reference")])
    fill_paragraph(table.cell(1, 0).paragraphs[0], ["Claimant"])
    fill_paragraph(table.cell(1, 1).paragraphs[0], [Sdt("Party1")])
    fill_paragraph(table.cell(2, 0).paragraphs[0], ["Representative"])
    fill_paragraph(table.cell(2, 1).paragraphs[0], [Sdt("Party1Rep")])
    fill_paragraph(document.add_paragraph(), [Sdt("JudgmentText", "Judgment text")])
    out = io.BytesIO()
    document.save(out)
    template = upload(as_admin, out.getvalue()).json()
    fields = [{**f, "required": False} if f["tag"] == "Party1Rep" else f for f in template["fields"]]
    return as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}",
        json={**complete(template, stage="draft"), "fields": fields},
    ).json()


def test_a_table_is_its_rows_and_a_heading_has_its_level(as_admin):
    template = _table_template(as_admin)
    values = {"Reference": "1234/2026", "Party1": "A Smith"}

    response = preview_blocks(as_admin, template, values)

    assert response.status_code == 200, response.text
    blocks = response.json()["blocks"]
    assert blocks[0] == {"kind": "heading", "level": 1, "text": "Judgment"}
    # Each row once, its cells side by side; the row with nothing in its box has only its label.
    assert blocks[1:4] == [
        {"kind": "table_row", "text": "Case number | 1234/2026", "cells": ["Case number", "1234/2026"]},
        {"kind": "table_row", "text": "Claimant | A Smith", "cells": ["Claimant", "A Smith"]},
        {"kind": "table_row", "text": "Representative | ", "cells": ["Representative", ""]},
    ]
    assert blocks[4]["dictated"] is True
    # What is in the cells is what the download has in its paragraphs.
    texts = document_text(preview(as_admin, template, values).content)
    cells = [cell for b in blocks if b["kind"] == "table_row" for cell in b["cells"] if cell]
    assert cells == ["Case number", "1234/2026", "Claimant", "A Smith", "Representative"]
    assert [*texts[:1], *texts[1:6], texts[-1]] == ["Judgment", *cells, blocks[4]["text"]]


def test_the_screen_refuses_what_the_download_refuses(as_admin):
    incomplete = upload(as_admin).json()
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    incomplete = upload(as_admin, new_file, "v2.docx", replace=incomplete["id"], version=incomplete["version"]).json()

    refused_blocks = preview_blocks(as_admin, incomplete, VALUES)
    refused_download = preview(as_admin, incomplete, VALUES)

    assert refused_blocks.status_code == refused_download.status_code == 400
    assert refused_blocks.json() == refused_download.json()
    assert refused_blocks.json()["detail"]["code"] == "template_not_ready"


def test_sample_details_that_do_not_fit_are_refused_as_the_download_refuses_them(as_admin):
    template = _enabled_template(as_admin)
    values = {**VALUES, "Party1Title": "Judge", "HearingDate": "", "Extra": "x"}

    refused_blocks = preview_blocks(as_admin, template, values)
    refused_download = preview(as_admin, template, values)

    assert refused_blocks.status_code == refused_download.status_code == 400
    assert refused_blocks.json() == refused_download.json()
    assert refused_blocks.json()["detail"]["code"] == "template_values_invalid"


def test_a_screen_preview_of_a_template_changed_meanwhile_is_refused(as_admin):
    template = _enabled_template(as_admin)
    assert preview_blocks(as_admin, template, VALUES, version="2020-01-01T00:00:00").status_code == 409


def test_a_template_that_does_not_exist_has_no_screen_preview(as_admin):
    unknown = {"id": "00000000-0000-4000-8000-000000000000", "version": ""}
    assert preview_blocks(as_admin, unknown, VALUES).status_code == 404


def test_a_file_that_cannot_be_filled_is_explained_on_screen_too(as_admin, mocker):
    template = _enabled_template(as_admin)
    mocker.patch("transcribe_api.jurisdiction_templates.fill_template", side_effect=KeyError("rId9"))
    folders = mocker.spy(tempfile, "mkdtemp")

    response = preview_blocks(as_admin, template, VALUES)

    assert response.status_code == 400
    assert response.json()["detail"].startswith("BenchNotes could not fill this Word file")
    assert not Path(folders.spy_return).exists()


def test_the_folder_of_a_screen_preview_is_removed(as_admin, mocker):
    folders = mocker.spy(tempfile, "mkdtemp")
    template = _enabled_template(as_admin, stage="draft")

    assert preview_blocks(as_admin, template, VALUES).status_code == 200

    assert not Path(folders.spy_return).exists()


def test_a_template_of_nearly_2_mb_has_a_screen_preview_cut_at_200_kb(as_admin):
    """The upload cap is 2 MB: the response does not grow with the file."""
    from transcribe_api.documents.docx_blocks import MAX_PREVIEW_TEXT_BYTES
    from transcribe_api.documents.uploaded_templates import MAX_TEMPLATE_BYTES

    noise = random.Random(7).randbytes(1_700_000)
    text = base64.b64encode(noise).decode()
    big = make_template([*JUDGMENT, *([text[i : i + 40_000]] for i in range(0, len(text), 40_000))])
    assert 1_000_000 < len(big) <= MAX_TEMPLATE_BYTES
    template = upload(as_admin, big).json()
    template = as_admin.put(
        f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template, stage="draft")
    ).json()

    response = preview_blocks(as_admin, template, VALUES)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is True
    assert sum(len(b["text"].encode()) for b in body["blocks"]) <= MAX_PREVIEW_TEXT_BYTES
    assert len(response.content) < 2 * MAX_PREVIEW_TEXT_BYTES
    assert body["blocks"][0]["text"] == "Jurisdiction: ET name"


# DIAAT-563 (D32, SD-3): a Live template keeps serving its live version while a new one is worked on ----
#
# Nothing in this unit sets the two columns (the lifecycle does, later): these tests set them as it will,
# by recording the version judges get (``live_version``) and then changing the row, which is the working copy.

JUDGMENT_V2 = make_template([*JUDGMENT[:1], ["Ref no: ", Sdt("Reference")], *JUDGMENT[2:]])


def _edit_working_copy(
    engine, template: dict, *, name=None, fields_change=None, file=None, stage=None, live_version=None
) -> None:
    """What a save of the version in progress does to the row, kept as a numbered version. With
    ``live_version`` the row starts one: the pointer is set to that version, which must be the latest."""
    from transcribe_api import setting_history

    with Session(engine) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert row is not None
        setting_history.catch_up(session, row)
        if live_version is not None:
            assert setting_history.latest_number(session, row) == live_version
            row.live_version = live_version
        if stage is not None:
            row.revision_stage = stage
        if name is not None:
            row.name = name
        if fields_change is not None:
            row.fields = [fields_change(dict(f)) for f in row.fields]
        if file is not None:
            row.content, row.sha256 = file, hashlib.sha256(file).hexdigest()
        row.updated_datetime = datetime.now(UTC)
        session.add(row)
        setting_history.record(session, row, None)
        session.commit()


def _start_revision(engine, template: dict, *, live_version: int = 2, stage="draft", **changes) -> None:
    _edit_working_copy(engine, template, live_version=live_version, stage=stage, **changes)


def _relabel_date(field: dict) -> dict:
    return {**field, "label": "Date it was heard"} if field["tag"] == "HearingDate" else field


def _available(client) -> list[dict]:
    return client.get("/api/jurisdictions/templates").json()


def _label(offered: dict, tag: str) -> str:
    return next(f["label"] for f in offered["fields"] if f["tag"] == tag)


@pytest.fixture(params=["flags_off", "flags_on"])
def versioning_flags(request, monkeypatch):
    """The pointer is honoured whatever the flags say, so switching template_versioning off never
    shows judges a version still being worked on."""
    on = request.param == "flags_on"
    set_redesign(monkeypatch, on, *(["template_versioning"] if on else []))


def test_a_judge_gets_the_live_version_while_a_new_one_is_worked_on(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge, versioning_flags
):
    """S-6.11, analyst 1.4: judges keep the live one; only the test group (and administrators) get the
    version in Test; an administrator's preview and form are the working copy."""
    template = _enabled_template(as_admin, name="Judgment")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)
    lead = _judge(jurisdiction_db, judge_app, et, "lead@example.test", role="admin")
    (before,) = _available(as_et_judge)

    _start_revision(jurisdiction_db, template, name="Judgment v2", fields_change=_relabel_date, file=JUDGMENT_V2)

    for member in (as_et_judge, tester, lead):  # a version in Draft is for no judge, tester or not
        (offered,) = _available(member)
        assert (offered["name"], offered["revision"], _label(offered, "HearingDate")) == (
            "Judgment",
            before["revision"],
            "Hearing date",
        )
    form = as_admin.get(f"/api/admin/jurisdictions/ET/templates/{template['id']}/form").json()
    assert (form["name"], _label(form, "HearingDate")) == ("Judgment v2", "Date it was heard")

    _edit_working_copy(jurisdiction_db, template, stage="test")

    (judges,) = _available(as_et_judge)
    assert (judges["name"], judges["revision"]) == ("Judgment", before["revision"])
    for member in (tester, lead):
        (testers,) = _available(member)
        assert (testers["name"], _label(testers, "HearingDate")) == ("Judgment v2", "Date it was heard")
        assert testers["revision"] != before["revision"]


def test_a_judge_submits_on_the_live_file_while_a_new_file_is_worked_on(
    jurisdiction_db, as_admin, as_et_judge, stored, versioning_flags
):
    template = _enabled_template(as_admin, name="Judgment")
    _start_revision(jurisdiction_db, template, name="Judgment v2", file=JUDGMENT_V2)

    response = as_et_judge.post("/api/live-transcription/submission", json=_submission(template["id"], VALUES))

    assert response.status_code == 200, response.text
    assert document_text(stored[response.json()["document_blob_path"]])[1] == "Case Number: 1234/2026"
    submission = json.loads(stored[response.json()["blob_path"]])
    assert submission["form_data"]["template_name"] == "Judgment"


def test_a_hearing_keeps_its_version_through_the_working_copy_changing(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge, stored
):
    """AC 1.3.2: a draft started on version N is still served after the working copy changes, and
    is made from that version's file; a tester's draft started on the version in Test is too."""
    template = _enabled_template(as_admin, name="Judgment")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)
    (live,) = _available(as_et_judge)
    _start_revision(jurisdiction_db, template, name="Judgment v2", fields_change=_relabel_date, file=JUDGMENT_V2)
    _edit_working_copy(jurisdiction_db, template, stage="test")
    (testing,) = _available(tester)

    _edit_working_copy(jurisdiction_db, template, name="Judgment v3", stage="draft")

    for member, started in ((as_et_judge, live), (tester, live), (tester, testing)):
        form = member.get(f"/api/jurisdictions/templates/{template['id']}/revisions/{started['revision']}")
        assert form.status_code == 200
        assert form.json()["name"] == started["name"]
    body = {**_submission(template["id"], VALUES), "template_revision": live["revision"]}
    response = as_et_judge.post("/api/live-transcription/submission", json=body)
    assert response.status_code == 200, response.text
    assert document_text(stored[response.json()["document_blob_path"]])[1] == "Case Number: 1234/2026"
    # The version that was in Test is not the judges', so a judge's draft cannot name it.
    assert (
        as_et_judge.get(f"/api/jurisdictions/templates/{template['id']}/revisions/{testing['revision']}").status_code
        == 404
    )


def test_a_live_template_with_an_incomplete_working_copy_is_still_offered_to_judges(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge
):
    template = _enabled_template(as_admin, name="Judgment")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)

    _start_revision(jurisdiction_db, template, name="Judgment v2")
    with Session(jurisdiction_db) as session:  # the working copy loses a box's field (unit 5 allows it)
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = [f for f in row.fields if f["tag"] != "Party2Rep"]
        session.add(row)
        session.commit()
    for stage in ("draft", "test"):
        _edit_working_copy(jurisdiction_db, template, stage=stage)
        for member in (as_et_judge, tester):  # a tester has no incomplete version: they get the live one
            assert [o["name"] for o in _available(member)] == ["Judgment"]
    with Session(jurisdiction_db) as session:
        (record,) = jurisdiction_templates_records(session)
    assert record["problems"] and record["live_version"] == 2


def jurisdiction_templates_records(session) -> list[dict]:
    from transcribe_api import jurisdiction_templates

    return jurisdiction_templates.records_of(session, "ET", jurisdiction_templates.templates_of(session, "ET"))


def _user(engine, et, email: str, **membership):
    user = add_user(engine, email)
    add_member(engine, user, et, **membership)
    return user


def test_a_snapshot_of_a_working_copy_is_not_served_by_the_history_to_those_who_may_not_have_it(
    jurisdiction_db, et, as_admin
):
    """A Draft version taken for a Live one would be served to every judge: the snapshot carries the
    stage of its own version."""
    from transcribe_api import jurisdiction_templates

    template = _enabled_template(as_admin, name="Judgment")
    judge, tester = (
        _user(jurisdiction_db, et, "j@example.test"),
        _user(jurisdiction_db, et, "t@example.test", tester=True),
    )
    _start_revision(jurisdiction_db, template, name="Judgment v2", fields_change=_relabel_date)
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        working = revision_of(row.sha256, row.fields)
        live = revision_of(row.sha256, setting_history_fields(session, row, 2))

    def served(user, revision):
        with Session(jurisdiction_db) as session:
            found = jurisdiction_templates.template_version(session, et.id, UUID(template["id"]), user.id, revision)
        return found and found.name

    assert [served(u, working) for u in (judge, tester)] == [None, None]  # Draft: no one but the admin's form
    _edit_working_copy(jurisdiction_db, template, stage="test")
    assert served(tester, working) == "Judgment v2" and served(judge, working) is None
    _edit_working_copy(jurisdiction_db, template, name="Judgment v3", stage="draft")  # moved on
    assert served(tester, working) == "Judgment v2" and served(judge, working) is None  # the Test snapshot
    assert [served(u, live) for u in (judge, tester)] == ["Judgment", "Judgment"]


def setting_history_fields(session, row, number: int) -> list:
    from transcribe_api import setting_history

    found = setting_history.version_of(session, setting_history.KIND_TEMPLATE, row.id, number)
    return found.snapshot["fields"]


def test_snapshots_are_as_they_were_unless_a_version_is_in_progress(jurisdiction_db, as_admin):
    from transcribe_api import setting_history

    template = _enabled_template(as_admin, name="Judgment")
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert (row.live_version, row.revision_stage) == (None, None)  # every existing row
        latest = setting_history.version_of(session, "template", row.id, setting_history.latest_number(session, row))
        snapshot = setting_history.snapshot_of(row)
        assert latest.snapshot == snapshot  # saved before and after this change alike
        assert set(snapshot) == {
            "name", "service", "stage", "signed_off_by", "file_name", "sha256", "boxes", "fields",
        }  # fmt: skip
    _start_revision(jurisdiction_db, template, name="Judgment v2", stage="test")
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        snapshot = setting_history.snapshot_of(row)
        assert (snapshot["stage"], snapshot["revision_stage"], snapshot["live_version"]) == ("test", "test", 2)
        assert snapshot["signed_off_by"] == SIGN_OFF["service_lead"]  # the live version's sign-off
        assert row.stage == "live"  # the row's stage is the live version's
        before = len(session.exec(select(SettingVersion)).all())
        setting_history.record(session, row, None)  # a save that changed nothing
        assert len(session.exec(select(SettingVersion)).all()) == before
        assert setting_history.latest_number(session, row) == 3
        assert setting_history.version_of(session, "template", row.id, 2).snapshot["stage"] == "live"


def test_a_list_the_live_version_uses_is_not_freed_by_a_working_copy_that_dropped_it(jurisdiction_db, admin_app, et):
    """P-20: what keeps a list's last item and what a Legal Text Manager's change affects read the live
    version; the usage counts both copies."""
    from transcribe_api import jurisdiction_templates

    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."})
    as_admin = _admin_of(jurisdiction_db, admin_app, "ET", et)()
    template = upload(as_admin, data=FRAMEWORK_TEMPLATE).json()
    body = {**_issues_asked(template, required=True, stage="test"), "stage": "live", "sign_off": SIGN_OFF}
    template = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body).json()
    assert template["stage"] == "live"

    def asks_nothing(field: dict) -> dict:
        if field["tag"] != "Issues":
            return field
        return {"tag": "Issues", "label": "Issues", "type": "text", "required": False}

    def asks_for_frameworks(field: dict) -> dict:
        if field["tag"] != "Issues":
            return field
        return {**field, "type": "multi_select", "content_list": "legal_frameworks", "required": True, "part": None}

    def needed():
        with Session(jurisdiction_db) as session:
            return jurisdiction_templates.frameworks_needed(session, et.id, "legal_frameworks").templates

    def used():
        with Session(jurisdiction_db) as session:
            return jurisdiction_templates.list_usage(session, et.id).lists.get("legal_frameworks")

    name = template["name"]
    assert (needed(), used()) == ([name], [name])
    _start_revision(jurisdiction_db, template, name="Working copy", fields_change=asks_nothing)

    assert needed() == [name]  # a working copy in Draft keeps nothing; the live version does
    assert used() == [name]  # the working copy does not use the list: only the live version
    _edit_working_copy(jurisdiction_db, template, fields_change=asks_for_frameworks)
    assert sorted(used()) == sorted([name, "Working copy"])  # both copies use it
    assert needed() == [name]
    _edit_working_copy(jurisdiction_db, template, stage="test")
    assert needed() == [name, "Working copy"]  # the test group chooses the version in Test too


def test_sharing_offers_and_copies_the_live_version(jurisdiction_db, et, as_admin):
    from transcribe_api import jurisdiction_templates

    template = _enabled_template(as_admin, name="Judgment")
    with Session(jurisdiction_db) as session:
        session.exec(update(JurisdictionTemplate).values(shared_as_base=True))
        session.commit()
    other = add_jurisdiction(jurisdiction_db, "CT")
    _start_revision(jurisdiction_db, template, name="Judgment v2", file=JUDGMENT_V2)
    with Session(jurisdiction_db) as session:  # and the working copy is not complete
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = [f for f in row.fields if f["tag"] != "Party2Rep"]
        session.add(row)
        session.commit()

    with Session(jurisdiction_db) as session:
        ((base, home),) = jurisdiction_templates.shared_templates(session)
        record = jurisdiction_templates.shared_template_record(base, home)
        copy_ = jurisdiction_templates.add_from_base(session, "CT", UUID(template["id"]))
        session.refresh(copy_)
        copied = (copy_.name, copy_.sha256, copy_.content, copy_.stage, len(copy_.fields), copy_.started_from["name"])
        assert copy_.jurisdiction_id == other.id

    assert (record["name"], record["field_count"], record["jurisdiction"]) == (
        "Judgment",
        len(template["fields"]),
        "ET",
    )
    assert copied == (
        "Judgment",
        hashlib.sha256(TEMPLATE).hexdigest(),
        TEMPLATE,
        "draft",
        len(template["fields"]),
        "Judgment",
    )


def test_the_record_says_which_version_is_live_and_which_is_in_progress(jurisdiction_db, as_admin):
    from sqlalchemy import event

    first = _enabled_template(as_admin, name="Judgment")
    second = _enabled_template(as_admin, name="Other judgment")  # a second upload, never versioned
    plain_before = as_admin.get("/api/admin/jurisdictions/ET/templates").json()
    _start_revision(jurisdiction_db, first, name="Judgment v2")

    records = {r["name"]: r for r in as_admin.get("/api/admin/jurisdictions/ET/templates").json()}

    working = records["Judgment v2"]
    assert (working["live_version"], working["revision_stage"], working["version_number"], working["live_stage"]) == (
        2,
        "draft",
        3,
        "live",
    )
    assert working["stage"] == "live" and working["enabled"] is True  # what judges get
    plain = records["Other judgment"]
    assert (plain["live_version"], plain["revision_stage"], plain["live_stage"]) == (None, None, None)
    assert plain["version_number"] == 2
    assert {k: v for k, v in plain.items() if k != "version_number"} == {
        k: v for k, v in next(r for r in plain_before if r["id"] == second["id"]).items() if k != "version_number"
    } | {"live_version": None, "revision_stage": None, "live_stage": None}
    # The latest numbers of all the rows are one query, not one each.
    statements: list[str] = []

    def count(conn, cursor, statement, *args):
        statements.append(statement)

    event.listen(jurisdiction_db, "before_cursor_execute", count)
    try:
        with Session(jurisdiction_db) as session:
            jurisdiction_templates_records(session)
    finally:
        event.remove(jurisdiction_db, "before_cursor_execute", count)
    assert sum("max(setting_version.number)" in s.lower() for s in statements) == 1
    assert sum("from setting_version" in s.lower() for s in statements) == 1


# DIAAT-563 (T-12, D32, D40, D42): start a version on save, move it, publish it with sign-off -----------
#
# Discard and Go back are the next unit's. D32 and D42 are provisional: a Draft revision, no hot-fix path,
# a typed name and a tick, an optimistic token and no lock (decisions/templates-10-api-versioning-lifecycle.md).


@pytest.fixture
def versioning(monkeypatch):
    """The redesign on and the setting of template_versioning on, every other flag at its default."""
    set_redesign(monkeypatch, True, "template_versioning")


def _path(template: dict) -> str:
    return f"/api/admin/jurisdictions/ET/templates/{template['id']}"


def _relabelled(template: dict, label: str = "Date it was heard", **changes) -> dict:
    """A save of a Live template: the HearingDate box relabelled, the stage kept, no sign-off sent."""
    return complete(
        template,
        fields=[{**f, "label": label} if f["tag"] == "HearingDate" else f for f in complete(template)["fields"]],
        sign_off=None,
        **changes,
    )


def _save(client, template: dict, **changes) -> dict:
    response = client.put(_path(template), json=_relabelled(template, **changes))
    assert response.status_code == 200, response.text
    return response.json()


def _move(client, template: dict, revision_stage: str, **changes):
    return client.put(
        _path(template),
        json={**complete(template, sign_off=None), "revision_stage": revision_stage, **changes},
    )


def _revisions(engine, template: dict) -> list[dict]:
    with Session(engine) as session:
        return [
            v.snapshot
            for v in session.exec(
                select(SettingVersion)
                .where(SettingVersion.object_id == UUID(template["id"]))
                .order_by(SettingVersion.number)
            ).all()
        ]


def test_saving_a_live_template_starts_a_version_and_judges_keep_the_live_one(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge, versioning
):
    """S-6.11: a change to a Live template starts a new version in Draft; judges keep the live one; only the
    test group (and administrators) get the version once it is in Test."""
    template = _enabled_template(as_admin, name="Judgment")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)
    (before,) = _available(as_et_judge)

    started = _save(as_admin, template, name="Judgment v2")

    assert (started["live_version"], started["revision_stage"], started["version_number"]) == (2, "draft", 3)
    assert (started["stage"], started["live_stage"], started["enabled"]) == ("live", "live", True)
    assert started["sign_off"] == template["sign_off"]  # what judges get keeps its sign-off
    assert (started["name"], _label(started, "HearingDate")) == ("Judgment v2", "Date it was heard")
    for member in (as_et_judge, tester):  # a version in Draft is for no judge, tester or not
        (offered,) = _available(member)
        assert (offered["name"], offered["revision"], _label(offered, "HearingDate")) == (
            "Judgment",
            before["revision"],
            "Hearing date",
        )

    more = _save(as_admin, started, label="Date of hearing")  # more work on it is still version 3 onwards
    assert (more["live_version"], more["revision_stage"], more["version_number"]) == (2, "draft", 4)

    tested = _move(as_admin, more, "test")
    assert tested.status_code == 200, tested.text
    assert (tested.json()["live_version"], tested.json()["revision_stage"]) == (2, "test")
    assert tested.json()["version_number"] == 5  # a stage move is a numbered version (SD-24)
    (judges,) = _available(as_et_judge)
    assert (judges["name"], judges["revision"]) == ("Judgment", before["revision"])
    (testers,) = _available(tester)
    assert (testers["name"], _label(testers, "HearingDate")) == ("Judgment v2", "Date of hearing")
    assert testers["revision"] != before["revision"]

    back = _move(as_admin, tested.json(), "draft").json()  # and back to Draft: the tester has the live one again
    assert back["revision_stage"] == "draft"
    assert _available(tester)[0]["revision"] == before["revision"]


def test_with_a_version_in_progress_the_stage_is_that_of_the_version_offered(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge, versioning
):
    """A judge keeps the live version of a Live template (stage "live"); the test group gets the version in
    Test (stage "test"); a version still in Draft is offered to no one."""
    template = _enabled_template(as_admin, name="Judgment")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)
    started = _save(as_admin, template, name="Judgment v2")
    for member in (as_et_judge, tester):
        assert [(t["name"], t["stage"]) for t in _available(member)] == [("Judgment", "live")]

    assert _move(as_admin, started, "test").status_code == 200
    assert [(t["name"], t["stage"]) for t in _available(as_et_judge)] == [("Judgment", "live")]
    assert [(t["name"], t["stage"]) for t in _available(tester)] == [("Judgment v2", "test")]


def test_a_save_that_changes_nothing_starts_no_version(jurisdiction_db, as_admin, versioning):
    template = _enabled_template(as_admin, name="Judgment")
    versions = len(_revisions(jurisdiction_db, template))

    same = as_admin.put(_path(template), json=complete(template, sign_off=None))

    assert same.status_code == 200, same.text
    assert (same.json()["live_version"], same.json()["revision_stage"]) == (None, None)
    assert len(_revisions(jurisdiction_db, template)) == versions


def test_a_save_that_changes_nothing_starts_no_version_for_a_template_saved_before_content_lists(
    jurisdiction_db, as_admin, et, versioning
):
    """The web sends back the modernised fields of a legacy row; they never equal the raw stored ones, but
    they are not a change (BD-templates-10-2). Sharing alone is saved without a version too."""
    _legal_frameworks(et.id, {"id": "unfair", "title": "Unfair dismissal", "content": "Section 98."})
    boxes = [
        ["Case Number: ", Sdt("Reference")],
        ["Issues: ", Sdt("Issues")],
        ["Jurisdiction: ", Sdt("Jurisdiction")],
        [Sdt("JudgmentText", "Judgment text")],
    ]
    template = upload(as_admin, data=make_template(boxes)).json()
    legacy = [
        {"tag": "Reference", "label": "Case number", "type": "text", "required": True, "options": [], "source": None},
        {"tag": "Issues", "label": "Issues", "type": "legal_issues", "required": True, "options": [], "source": None},
        {
            "tag": "Jurisdiction",
            "label": "Jurisdiction",
            "type": "benchnotes",
            "required": False,
            "options": [],
            "source": "jurisdiction",
        },
        {
            "tag": "JudgmentText",
            "label": "Judgment",
            "type": "dictated",
            "required": False,
            "options": [],
            "source": None,
        },
    ]
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = legacy
        session.add(row)
        session.commit()
    (record,) = as_admin.get(TEMPLATES).json()
    live = as_admin.put(_path(record), json=complete(record, stage="live"))
    assert live.status_code == 200, live.text
    with Session(jurisdiction_db) as session:  # stored as the modern types after that first save: make it legacy again
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = legacy
        session.add(row)
        session.commit()
    (record,) = as_admin.get(TEMPLATES).json()
    assert record["live_version"] is None
    versions = len(_revisions(jurisdiction_db, record))

    same = as_admin.put(_path(record), json=complete(record, sign_off=None))
    shared = as_admin.put(_path(record), json={**complete(record, sign_off=None), "shared_as_base": True})

    for response in (same, shared):
        assert response.status_code == 200, response.text
        assert (response.json()["live_version"], response.json()["revision_stage"]) == (None, None)
    assert shared.json()["shared_as_base"] is True
    assert len(_revisions(jurisdiction_db, record)) <= versions + 1  # catch_up may record the row; no version of a save


def test_sharing_a_live_template_is_not_a_version(as_admin, versioning):
    template = _enabled_template(as_admin, name="Judgment")

    shared = as_admin.put(_path(template), json={**complete(template, sign_off=None), "shared_as_base": True}).json()

    assert (shared["shared_as_base"], shared["live_version"]) == (True, None)


def test_a_version_in_progress_is_published_only_with_the_service_leads_sign_off(
    jurisdiction_db, as_admin, as_et_judge, versioning
):
    """S-6.11: Draft, Test, Live with sign-off. Publishing is a numbered version of its own, the sign-off is
    the new one (who recorded it and when), and judges get the version from their next new hearing."""
    template = _enabled_template(as_admin, name="Judgment")
    (live,) = _available(as_et_judge)
    started = _save(as_admin, template, name="Judgment v2")

    refused = _move(as_admin, started, "live")
    assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "sign_off_required")
    assert _available(as_et_judge)[0]["name"] == "Judgment"
    blank = _move(as_admin, started, "live", sign_off={"service_lead": "   ", "confirmed": True})
    assert blank.status_code == 422  # a blank name is not a sign-off

    published = _move(as_admin, started, "live", sign_off={"service_lead": "Second  Lead", "confirmed": True})

    assert published.status_code == 200, published.text
    body = published.json()
    assert (body["live_version"], body["revision_stage"], body["live_stage"]) == (None, None, None)
    assert (body["stage"], body["enabled"], body["name"]) == ("live", True, "Judgment v2")
    assert body["sign_off"]["service_lead"] == "Second Lead"
    assert body["sign_off"] != template["sign_off"]
    assert body["version_number"] == started["version_number"] + 1
    (now,) = _available(as_et_judge)
    assert (now["name"], _label(now, "HearingDate")) == ("Judgment v2", "Date it was heard")
    assert now["revision"] != live["revision"]
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert (row.live_version, row.revision_stage) == (None, None)
        assert row.signed_off_recorded_by is not None
    # The previous live version stays in the history.
    assert [s["name"] for s in _revisions(jurisdiction_db, template)][-3:] == ["Judgment", "Judgment v2", "Judgment v2"]


def test_a_version_with_problems_is_kept_in_draft_but_not_moved_to_test_or_live(as_admin, as_et_judge, versioning):
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)
    incomplete = [f for f in started["fields"] if f["tag"] != "Party2Rep"]

    saved = as_admin.put(_path(started), json={**complete(started, sign_off=None), "fields": incomplete})
    assert saved.status_code == 200, saved.text  # a Draft version carries problems
    kept = saved.json()
    assert kept["problems"] and kept["revision_stage"] == "draft"
    assert [o["name"] for o in _available(as_et_judge)] == ["Judgment"]  # judges are not affected

    for stage in ("test", "live"):
        refused = _move(as_admin, kept, stage, sign_off=SIGN_OFF)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (400, "template_not_ready")
        assert refused.json()["detail"]["problems"]
    (still,) = [t for t in as_admin.get("/api/admin/jurisdictions/ET/templates").json()]
    assert (still["revision_stage"], still["version"]) == ("draft", kept["version"])  # nothing was saved

    # Saving the content and asking for Test in one request is refused the same way, and saves nothing.
    both = as_admin.put(
        _path(kept), json={**complete(kept, sign_off=None), "fields": incomplete, "revision_stage": "test"}
    )
    assert both.status_code == 400


def test_a_draft_started_on_the_live_version_finishes_on_it_after_the_next_one_is_published(
    as_admin, as_et_judge, versioning, stored
):
    """AC 1.3.2: hearings already started keep their version; new hearings get the published one."""
    template = _enabled_template(as_admin, name="Judgment")
    (live,) = _available(as_et_judge)
    started = _save(as_admin, template)
    published = _move(as_admin, started, "live", sign_off=SIGN_OFF)
    assert published.status_code == 200, published.text

    (new,) = _available(as_et_judge)
    assert new["revision"] != live["revision"]
    old = as_et_judge.get(f"/api/jurisdictions/templates/{template['id']}/revisions/{live['revision']}")
    assert (old.status_code, old.json()["name"]) == (200, "Judgment")
    finished = as_et_judge.post(
        "/api/live-transcription/submission",
        json={**_submission(template["id"], VALUES), "template_revision": live["revision"]},
    )
    assert finished.status_code == 200, finished.text
    assert document_text(stored[finished.json()["document_blob_path"]])[1] == "Case Number: 1234/2026"


def test_the_templates_own_stage_cannot_move_while_a_version_is_in_progress_but_the_same_stage_is_accepted(
    jurisdiction_db, as_admin, versioning
):
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)
    number = started["version_number"]

    for stage in ("draft", "test"):
        refused = as_admin.put(_path(started), json=_relabelled(started, stage=stage))
        assert (refused.status_code, refused.json()["detail"]) == (
            400,
            {"code": "version_in_progress", "message": f"Discard version {number} or publish it first."},
        )
    legacy = {k: v for k, v in _relabelled(started).items() if k not in ("stage", "sign_off")}
    assert as_admin.put(_path(started), json={**legacy, "enabled": False}).status_code == 400
    with Session(jurisdiction_db) as session:
        assert session.get(JurisdictionTemplate, UUID(template["id"])).stage == "live"

    same = as_admin.put(_path(started), json=_relabelled(started, label="Heard on"))  # the editor's save: stage sent
    assert same.status_code == 200, same.text
    assert (same.json()["stage"], same.json()["live_version"]) == ("live", 2)


def test_without_a_version_in_progress_the_template_moves_stage_as_before(as_admin, versioning):
    """Rule 4: Live to Test or Draft, Draft to Test, with no version in progress: as today."""
    template = _enabled_template(as_admin, name="Judgment")

    test = as_admin.put(_path(template), json=complete(template, stage="test")).json()
    assert (test["stage"], test["sign_off"], test["live_version"]) == ("test", None, None)
    # Content saved while it is in Test is saved as it is today: it is not a Live template.
    again = as_admin.put(_path(test), json=complete(test, stage="test", name="In test")).json()
    assert (again["name"], again["live_version"]) == ("In test", None)
    live = as_admin.put(_path(again), json=complete(again)).json()
    assert (live["stage"], live["live_version"]) == ("live", None)
    draft = as_admin.put(_path(live), json=complete(live, stage="draft")).json()
    assert (draft["stage"], draft["live_version"]) == ("draft", None)


def test_a_version_cannot_be_moved_when_none_is_in_progress(as_admin, versioning):
    live = _enabled_template(as_admin, name="Judgment")
    draft = upload(as_admin, TEMPLATE, "other.docx").json()

    for template, stage in ((live, "live"), (draft, "draft")):
        refused = _move(as_admin, template, "test", stage=stage)
        assert (refused.status_code, refused.json()["detail"]) == (400, "There is no version in progress to move.")
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]["live_version"] is None


def test_a_new_file_for_a_live_template_is_a_version_and_judges_stay_on_the_live_one(
    jurisdiction_db, as_admin, as_et_judge, versioning
):
    template = _enabled_template(as_admin, name="Judgment")
    (live,) = _available(as_et_judge)
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])  # a box with no field

    replaced = upload(as_admin, new_file, "v2.docx", replace=template["id"], version=template["version"]).json()

    # Not taken back to Draft: the problems are the working copy's alone.
    assert (replaced["stage"], replaced["sign_off"]) == ("live", template["sign_off"])
    assert (replaced["live_version"], replaced["revision_stage"], replaced["version_number"]) == (2, "draft", 3)
    assert replaced["problems"] and replaced["file_name"] == "v2.docx"
    (offered,) = _available(as_et_judge)
    assert offered["revision"] == live["revision"]
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail["change"], detail["stage"], detail["live_version"], detail["version_started"]) == (
        "template.edit",
        "file_replaced",
        "live",
        2,
        True,
    )

    # A second new file replaces the working copy and is not another start.
    again = upload(as_admin, TEMPLATE, "v3.docx", replace=template["id"], version=replaced["version"]).json()
    assert (again["live_version"], again["file_name"], again["problems"]) == (2, "v3.docx", [])
    assert "version_started" not in _audit(jurisdiction_db)[-1][1]
    assert _available(as_et_judge)[0]["revision"] == live["revision"]


def test_a_new_file_with_problems_takes_a_version_in_test_back_to_draft(as_admin, versioning):
    template = _enabled_template(as_admin, name="Judgment")
    in_test = _move(as_admin, _save(as_admin, template), "test").json()
    assert in_test["revision_stage"] == "test"

    unlinked = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    replaced = upload(as_admin, unlinked, "v2.docx", replace=in_test["id"], version=in_test["version"]).json()

    assert (replaced["stage"], replaced["live_version"], replaced["revision_stage"]) == ("live", 2, "draft")


def test_a_version_is_audited_with_the_jurisdiction_and_role(jurisdiction_db, as_admin, versioning):
    """D40: each change records who and where (record_audit adds the acting role and jurisdiction), and
    publishing says the version it made and the live one it replaced."""
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)
    saved = _save(as_admin, started, label="Heard")
    tested = _move(as_admin, saved, "test").json()
    published = _move(as_admin, tested, "live", sign_off={"service_lead": "Second Lead", "confirmed": True}).json()

    with Session(jurisdiction_db) as session:
        rows = [r for r in session.exec(select(AuditLog)).all() if r.event_type == "template.edit"]
    details = [r.detail for r in rows][1:]  # the first is the template going live
    assert [(d["change"], d["live_version"], d["revision_stage"], d["version"]) for d in details[:3]] == [
        ("version_started", 2, "draft", 3),
        ("version_saved", 2, "draft", 4),
        ("version_moved", 2, "test", 5),
    ]
    assert details[3] == {
        "code": "ET",
        "change": "version_published",
        "stage": "live",
        "sign_off": published["sign_off"],
        "shared_as_base": False,
        "version": published["version_number"],
        "previous_live": 2,
    }
    assert published["version_number"] == 6
    assert all(r.user_id is not None and r.object_type == "template" for r in rows)


def test_deleting_is_refused_while_a_version_is_in_progress(as_admin, versioning):
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)

    refused = as_admin.delete(_path(started))

    assert (refused.status_code, refused.json()["detail"]) == (
        400,
        {
            "code": "version_in_progress",
            "message": "“Judgment” has a version in progress. "
            "Discard it, then move the template to Draft, then delete it.",
        },
    )
    assert [t["id"] for t in as_admin.get("/api/admin/jurisdictions/ET/templates").json()] == [started["id"]]


def test_a_stale_page_cannot_start_move_or_publish_a_version(as_admin, versioning):
    """D42: the optimistic token stays, with no lock and no second approver."""
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)  # the page's `template` is now stale

    for body in (_relabelled(template), {**complete(template, sign_off=SIGN_OFF), "revision_stage": "live"}):
        stale = as_admin.put(_path(template), json=body)
        assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "edit_conflict")
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]["revision_stage"] == "draft"
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]["version"] == started["version"]


@pytest.mark.parametrize("flags", ["redesign_only", "none"])
def test_with_versioning_off_a_version_in_progress_cannot_be_moved_or_published(
    as_admin, as_et_judge, monkeypatch, versioning, flags
):
    """A Templates page left open before the switch went off cannot publish the version: only discarding is left."""
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template, name="Judgment v2")
    set_redesign(monkeypatch, flags == "redesign_only")

    for stage, sign_off in (("live", SIGN_OFF), ("test", None), ("draft", None)):
        refused = _move(as_admin, started, stage, sign_off=sign_off)
        assert refused.status_code == 400, refused.text
        assert "switched off" in refused.json()["detail"]
    assert _available(as_et_judge)[0]["name"] == "Judgment"
    kept = as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]
    assert (kept["live_version"], kept["revision_stage"], kept["name"]) == (2, "draft", "Judgment v2")
    assert _discard(as_admin, started).status_code == 200


@pytest.mark.parametrize("flags", ["redesign_only", "none"])
def test_with_versioning_off_a_save_and_a_new_file_behave_as_today(
    jurisdiction_db, as_admin, as_et_judge, monkeypatch, flags
):
    """The parity gate: a save of a Live template reaches judges at once, a new file that leaves a box
    unlinked takes it back to Draft, and the new key is ignored."""

    template = _enabled_template(as_admin, name="Judgment")
    on = flags == "redesign_only"
    set_redesign(monkeypatch, on)

    saved = _save(as_admin, template, name="Renamed", revision_stage="test")

    assert (saved["name"], saved["stage"]) == ("Renamed", "live")
    assert (saved["live_version"], saved["revision_stage"], saved["live_stage"]) == (None, None, None)
    assert _available(as_et_judge)[0]["name"] == "Renamed"
    unlinked = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    replaced = upload(as_admin, unlinked, "v2.docx", replace=template["id"], version=saved["version"]).json()
    assert (replaced["stage"], replaced["sign_off"], replaced["live_version"]) == ("draft", None, None)
    assert _available(as_et_judge) == []
    detail = _audit(jurisdiction_db)[-1][1]
    assert "live_version" not in detail and "version_started" not in detail
    # A Draft is deleted with or without the redesign.
    assert as_admin.delete(_path(replaced)).status_code == 204


def test_with_versioning_off_but_a_version_in_progress_judges_still_get_the_live_one(
    jurisdiction_db, as_admin, as_et_judge, monkeypatch, versioning
):
    """Switching the flag off is the rollback: it must not publish a draft. A save then goes to the
    working copy and the template's stage cannot be moved from under the version."""

    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template, name="Judgment v2")
    set_redesign(monkeypatch, False)  # the redesign switched off: the rollback

    assert _available(as_et_judge)[0]["name"] == "Judgment"
    again = as_admin.put(_path(started), json=_relabelled(started, name="Judgment v3"))
    assert again.status_code == 200, again.text
    assert (again.json()["name"], again.json()["live_version"]) == ("Judgment v3", 2)
    assert _available(as_et_judge)[0]["name"] == "Judgment"
    refused = as_admin.put(_path(started), json={**_relabelled(again.json()), "stage": "draft"})
    assert refused.json()["detail"]["code"] == "version_in_progress"


def test_the_old_editor_saving_a_template_without_the_new_key_works_with_versioning_on(as_admin, versioning):
    """A newer API with an older web: no ``revision_stage`` key anywhere (the key is optional)."""
    template = _enabled_template(as_admin, name="Judgment")
    body = _relabelled(template)
    assert "revision_stage" not in body

    started = as_admin.put(_path(template), json=body).json()

    assert (started["live_version"], started["revision_stage"]) == (2, "draft")


# DIAAT-563 (T-12, D32, D40): discard the version in progress, and Go back under versioning ---------------
#
# decisions/templates-32-api-versioning-discard-goback.md


def _discard(client, template: dict, **body):
    return client.post(f"{_path(template)}/revision/discard", json={"version": template["version"], **body})


def _go_back(client, template: dict, number: int):
    return client.post(
        f"{_path(template)}/history/{number}/restore",
        json={"version": template["version"]},
    )


def _published_relabel(client, template: dict, label: str) -> dict:
    """A Live template whose live version is now a relabelled one (versions: started, tested, published)."""
    tested = _move(client, _save(client, template, label=label), "test").json()
    published = _move(client, tested, "live", sign_off={"service_lead": "Second Lead", "confirmed": True})
    assert published.status_code == 200, published.text
    return published.json()


def test_going_back_on_a_live_template_starts_a_draft_version_and_judges_keep_the_live_one(
    jurisdiction_db, as_admin, as_et_judge, versioning
):
    """D32: with nothing in progress, Go back is a version in Draft, not a change judges get at once."""
    template = _enabled_template(as_admin, name="Judgment")
    published = _published_relabel(as_admin, template, "Date it was heard")
    assert published["live_version"] is None
    (live,) = _available(as_et_judge)
    assert _label(live, "HearingDate") == "Date it was heard"
    original = published["version_number"] - 3  # the version the template first went live as

    back = _go_back(as_admin, published, original)

    assert back.status_code == 200, back.text
    started = back.json()
    assert (started["stage"], started["live_stage"], started["sign_off"]) == ("live", "live", published["sign_off"])
    assert (started["live_version"], started["revision_stage"]) == (published["version_number"], "draft")
    assert started["version_number"] == published["version_number"] + 1
    assert _label(started, "HearingDate") == "Hearing date"  # the working copy is the earlier content
    (offered,) = _available(as_et_judge)  # judges keep the live version
    assert (offered["revision"], _label(offered, "HearingDate")) == (live["revision"], "Date it was heard")
    newest = _template_history(as_admin, template["id"])[0]
    assert (newest["number"], newest["restored_from"]) == (started["version_number"], original)
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail["change"], detail["restored_from"]) == ("template.edit", "version_started", original)
    assert (detail["live_version"], detail["revision_stage"], detail["version"], detail["code"]) == (
        published["version_number"],
        "draft",
        started["version_number"],
        "ET",
    )
    assert detail["stage"] == "live"


def test_going_back_to_a_version_with_problems_is_a_draft_version_not_a_refusal_when_the_template_is_live(
    jurisdiction_db, as_admin, as_et_judge, versioning
):
    """Past Draft a version with a box unlinked is refused as before (D32 only moves where it goes): on a
    Live template under versioning it goes to the working copy, which a Draft may carry problems in."""
    template = _enabled_template(as_admin, name="Judgment")
    (live,) = _available(as_et_judge)
    unlinked = upload(
        as_admin,
        make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]]),
        "costs.docx",
        replace=template["id"],
        version=template["version"],
    ).json()
    assert unlinked["problems"] and unlinked["stage"] == "live"
    with_problems = unlinked["version_number"]
    discarded = _discard(as_admin, unlinked).json()  # the working copy goes; the version that had problems is kept

    back = _go_back(as_admin, discarded, with_problems)

    assert back.status_code == 200, back.text
    assert (back.json()["stage"], back.json()["revision_stage"], bool(back.json()["problems"])) == ("live", "draft", True)
    assert _available(as_et_judge)[0]["revision"] == live["revision"]


def test_going_back_while_a_version_is_in_progress_replaces_the_working_copy_and_puts_it_back_to_draft(
    jurisdiction_db, judge_app, et, as_admin, as_et_judge, versioning
):
    template = _enabled_template(as_admin, name="Judgment")
    tester = _judge(jurisdiction_db, judge_app, et, "tester@example.test", tester=True)
    (live,) = _available(as_et_judge)
    started = _save(as_admin, template, label="Date it was heard", name="Judgment v2")
    in_test = _move(as_admin, started, "test").json()
    assert (_available(tester)[0]["name"], in_test["revision_stage"]) == ("Judgment v2", "test")

    back = _go_back(as_admin, in_test, 2)  # the live version's own content

    assert back.status_code == 200, back.text
    replaced = back.json()
    assert (replaced["live_version"], replaced["revision_stage"], replaced["stage"]) == (2, "draft", "live")
    assert (replaced["name"], _label(replaced, "HearingDate")) == ("Judgment", "Hearing date")
    assert replaced["version_number"] == in_test["version_number"] + 1
    for member in (as_et_judge, tester):  # back in Draft: the tester has the live version again too
        assert _available(member)[0]["revision"] == live["revision"]
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail["change"], detail["restored_from"], detail["revision_stage"]) == (
        "template.edit",
        "version_moved",
        2,
        "draft",
    )
    # Going back again in Draft is more work on the version, not another start.
    again = _go_back(as_admin, replaced, 1)
    assert again.status_code == 200, again.text
    assert (again.json()["live_version"], _audit(jurisdiction_db)[-1][1]["change"]) == (2, "version_saved")


def test_going_back_while_a_version_is_in_progress_is_honoured_when_the_flags_are_off(
    jurisdiction_db, as_admin, as_et_judge, monkeypatch, versioning
):

    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template, name="Judgment v2")
    set_redesign(monkeypatch, False)  # the redesign switched off: the rollback
    (live,) = _available(as_et_judge)

    back = _go_back(as_admin, started, 2)

    assert back.status_code == 200, back.text
    assert (back.json()["live_version"], back.json()["name"]) == (2, "Judgment")
    assert _available(as_et_judge)[0]["revision"] == live["revision"]


@pytest.mark.parametrize("flags", ["redesign_only", "none"])
def test_with_versioning_off_going_back_gives_judges_the_earlier_template_at_once_as_before(
    jurisdiction_db, as_admin, as_et_judge, monkeypatch, flags
):

    on = flags == "redesign_only"
    set_redesign(monkeypatch, on)
    template = _enabled_template(as_admin, name="Judgment")
    relabelled = _save(as_admin, template, label="Date it was heard")
    assert (relabelled["live_version"], _available(as_et_judge)[0]["fields"][0]["label"] != "") == (None, True)
    assert _label(_available(as_et_judge)[0], "HearingDate") == "Date it was heard"

    back = _go_back(as_admin, relabelled, 2)

    assert back.status_code == 200, back.text
    assert (back.json()["live_version"], back.json()["revision_stage"]) == (None, None)
    assert _label(_available(as_et_judge)[0], "HearingDate") == "Hearing date"
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail["change"], detail["restored_from"]) == ("template.edit", "restored", 2)
    assert "live_version" not in detail and "revision_stage" not in detail


def test_going_back_on_a_draft_or_test_template_is_as_before_with_versioning_on(as_admin, versioning):
    draft = upload(as_admin).json()
    saved = as_admin.put(_path(draft), json=complete(draft, stage="test")).json()
    renamed = as_admin.put(_path(saved), json=complete(saved, stage="test", name="Renamed")).json()

    back = _go_back(as_admin, renamed, 1)

    assert back.status_code == 200, back.text
    assert (back.json()["name"], back.json()["stage"], back.json()["live_version"]) == ("ET judgment", "test", None)


def test_a_version_in_progress_is_discarded_and_judges_are_untouched(
    jurisdiction_db, as_admin, as_et_judge, versioning
):
    template = _enabled_template(as_admin, name="Judgment")
    (live,) = _available(as_et_judge)
    new_file = make_template([*JUDGMENT, ["Costs: ", Sdt("Costs")]])
    upload(as_admin, new_file, "v2.docx", replace=template["id"], version=template["version"])
    started = as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]
    started = _save(as_admin, started, name="Judgment v2", label="Date it was heard")
    assert (started["live_version"], started["file_name"], started["version_number"]) == (2, "v2.docx", 4)

    discarded = _discard(as_admin, started)

    assert discarded.status_code == 200, discarded.text
    record = discarded.json()
    assert (record["live_version"], record["revision_stage"], record["live_stage"]) == (None, None, None)
    assert (record["stage"], record["enabled"], record["sign_off"]) == ("live", True, template["sign_off"])
    assert (record["name"], record["file_name"], record["problems"]) == ("Judgment", "ET judgment.docx", [])
    assert _label(record, "HearingDate") == "Hearing date"
    assert record["version_number"] == 5  # a new numbered version: the history is not rewritten
    assert record["version"] != started["version"]
    with Session(jurisdiction_db) as session:
        assert session.get(JurisdictionTemplate, UUID(template["id"])).content == TEMPLATE
    (offered,) = _available(as_et_judge)
    assert offered["revision"] == live["revision"]
    history = _template_history(as_admin, template["id"])
    assert [v["number"] for v in history] == [5, 4, 3, 2, 1]  # nothing removed
    assert (history[0]["restored_from"], history[0]["content_as_now"]) == (2, True)
    action, detail = _audit(jurisdiction_db)[-1]
    assert (action, detail) == (
        "template.edit",
        {
            "code": "ET",
            "change": "version_discarded",
            "version": 5,
            "live": 2,
            "stage": "live",
            "sign_off": template["sign_off"],
        },
    )
    # Nothing is in progress now, so another save starts the next one.
    assert _save(as_admin, record, label="Heard on")["live_version"] == 5


def test_a_version_in_test_is_discarded_too(as_admin, versioning):
    template = _enabled_template(as_admin, name="Judgment")
    in_test = _move(as_admin, _save(as_admin, template, name="Judgment v2"), "test").json()

    record = _discard(as_admin, in_test).json()

    assert (record["name"], record["live_version"], record["revision_stage"], record["stage"]) == (
        "Judgment",
        None,
        None,
        "live",
    )


@pytest.mark.parametrize("flags", ["flags_on", "redesign_only", "none"])
def test_discarding_with_no_version_in_progress_is_a_409_and_changes_nothing(
    jurisdiction_db, as_admin, monkeypatch, flags
):

    set_redesign(monkeypatch, flags != "none", *(["template_versioning"] if flags == "flags_on" else []))
    live = _enabled_template(as_admin, name="Judgment")
    draft = upload(as_admin, TEMPLATE, "other.docx").json()
    audited = len(_audit(jurisdiction_db))

    for template in (live, draft):
        refused = _discard(as_admin, template)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (409, "edit_conflict")
        assert refused.json()["detail"]["message"] == "There is no version in progress to discard."

    assert [(t["version"], t["live_version"]) for t in as_admin.get("/api/admin/jurisdictions/ET/templates").json()] == [
        (live["version"], None),
        (draft["version"], None),
    ]
    assert [v["number"] for v in _template_history(as_admin, live["id"])] == [2, 1]  # no version was made
    assert len(_audit(jurisdiction_db)) == audited


def test_a_version_can_be_discarded_after_the_flags_are_switched_off(
    as_admin, as_et_judge, monkeypatch, versioning
):
    """Switching template_versioning off is the rollback: the way out of a version in progress stays."""

    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template, name="Judgment v2")
    set_redesign(monkeypatch, False)  # the redesign switched off: the rollback

    discarded = _discard(as_admin, started)

    assert discarded.status_code == 200, discarded.text
    assert (discarded.json()["name"], discarded.json()["live_version"]) == ("Judgment", None)
    assert _available(as_et_judge)[0]["name"] == "Judgment"


def test_discarding_from_a_stale_page_or_an_unknown_template_is_refused(as_admin, versioning):
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)  # the page's `template` is stale

    stale = _discard(as_admin, template)
    assert (stale.status_code, stale.json()["detail"]["code"]) == (409, "edit_conflict")
    assert as_admin.get("/api/admin/jurisdictions/ET/templates").json()[0]["live_version"] == 2
    missing = as_admin.post(
        f"/api/admin/jurisdictions/ET/templates/{UUID(int=1)}/revision/discard", json={"version": started["version"]}
    )
    assert missing.status_code == 404
    assert as_admin.post(f"{_path(started)}/revision/discard", json={}).status_code == 422


def test_the_discard_route_is_for_the_jurisdictions_administrator_of_that_jurisdiction_only(
    jurisdiction_db, admin_app, et, as_admin, versioning
):
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)

    for role in ("Judge", "LegalTextManager"):
        user = add_user(jurisdiction_db)
        add_member(jurisdiction_db, user, et, role=role)
        refused = _discard(client_as(admin_app, jurisdiction_db, user, ctx=("ET", role)), started)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "permission_denied")
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    other = add_user(jurisdiction_db)
    add_member(jurisdiction_db, other, iac, role="admin")
    refused = _discard(client_as(admin_app, jurisdiction_db, other, ctx=("IAC", "JurisdictionAdministrator")), started)
    assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "jurisdiction_not_in_scope")
    with Session(jurisdiction_db) as session:  # the clients above share one app: read the row, not the route
        assert session.get(JurisdictionTemplate, UUID(template["id"])).live_version == 2


def test_the_refusal_to_delete_a_version_in_progress_can_be_followed(as_admin, versioning):
    """"Discard it, then move the template to Draft, then delete it": every step of it is possible."""
    template = _enabled_template(as_admin, name="Judgment")
    started = _save(as_admin, template)
    assert as_admin.delete(_path(started)).json()["detail"]["code"] == "version_in_progress"

    discarded = _discard(as_admin, started).json()
    assert as_admin.delete(_path(discarded)).json()["detail"]["code"] == "template_not_draft"
    draft = as_admin.put(_path(discarded), json=complete(discarded, stage="draft")).json()
    assert (draft["stage"], draft["live_version"]) == ("draft", None)

    assert as_admin.delete(_path(draft)).status_code == 204


def test_a_version_cannot_be_started_on_a_row_the_history_has_not_recorded(jurisdiction_db, as_admin, monkeypatch):
    """Not an assert (stripped under ``python -O``): a history that has no version for the row is refused."""
    from transcribe_api import jurisdiction_templates, setting_history

    template = _enabled_template(as_admin, name="Judgment")
    monkeypatch.setattr(setting_history, "latest_number", lambda session, row: None)
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        with pytest.raises(RuntimeError, match="no saved version"):
            jurisdiction_templates._start_revision(session, row)
        assert row.live_version is None
