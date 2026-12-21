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

import copy
import hashlib
import json
import tempfile
import urllib.parse
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Session, select

from tests.unit.jurisdiction_fixtures import (
    add_jurisdiction,
    add_member,
    add_user,
    client_as,
    jurisdiction_route_app,
)
from tests.unit.template_docx import JUDGMENT, Sdt, content_controls, document_text, make_template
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
    assert ("template.delete", {"code": "ET"}) in _audit(jurisdiction_db)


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


def test_a_hidden_title_sent_by_an_older_page_is_ignored(as_admin, as_et_judge):
    """Titles can no longer be hidden: ``hide_label`` from a page from before its removal
    is accepted, not stored, and not on the judge's or the admin's sample form."""
    template = upload(as_admin).json()
    body = complete(template)
    body["fields"] = [{**f, "hide_label": True} for f in body["fields"]]
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=body)
    assert saved.status_code == 200
    assert all("hide_label" not in f for f in saved.json()["fields"])
    (available,) = as_et_judge.get("/api/jurisdictions/templates").json()
    assert all("hide_label" not in f for f in available["fields"])
    sample = as_admin.get(f"/api/admin/jurisdictions/ET/templates/{template['id']}/form").json()
    assert all("hide_label" not in f for f in sample["fields"])


def test_a_template_saved_while_titles_could_be_hidden_loses_hide_label(as_admin, jurisdiction_db):
    """A template, and its earlier versions, stored with ``hide_label`` before titles could
    no longer be hidden: the admin area is shown it without the key, and putting an earlier
    version back stores it without the key."""
    template = upload(as_admin).json()
    saved = as_admin.put(f"/api/admin/jurisdictions/ET/templates/{template['id']}", json=complete(template)).json()
    hidden = lambda fields: [{**f, "hide_label": True} if f["tag"] == "Party1" else f for f in fields]  # noqa: E731
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        row.fields = hidden(row.fields)
        session.add(row)
        for v in session.exec(select(SettingVersion).where(SettingVersion.object_id == row.id)).all():
            v.snapshot = {**v.snapshot, "fields": hidden(v.snapshot["fields"])}
            session.add(v)
        session.commit()

    (listed,) = as_admin.get("/api/admin/jurisdictions/ET/templates").json()
    assert all("hide_label" not in f for f in listed["fields"])

    number = max(v["number"] for v in _template_history(as_admin, template["id"]))
    restored = _restore(as_admin, {**template, "version": saved["version"]}, number)
    assert restored.status_code == 200, restored.json()
    assert all("hide_label" not in f for f in restored.json()["fields"])
    with Session(jurisdiction_db) as session:
        row = session.get(JurisdictionTemplate, UUID(template["id"]))
        assert all("hide_label" not in f for f in row.fields)
    # The history neither lists hide_label as a change nor says putting that version
    # back again would change something.
    versions = _template_history(as_admin, template["id"])
    assert not any("hide_label" in c["setting"] for v in versions for c in v["changes"])
    assert next(v for v in versions if v["number"] == number)["content_as_now"] is True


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
