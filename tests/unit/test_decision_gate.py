"""DIAAT-562 (D33, D34, D38, D40): the building blocks of the decision routes, with no route mounted.

``api/decision_common.py``: ``require_decision_tab()`` (flag ``decision_tab``), ``require_decision_store()`` (and the
retention guard of D38), ``read_body()`` (``application/octet-stream`` and ``application/json`` bodies, 415, 413,
422 without an echo) and ``DecisionRefusal``. The helpers are tried on a throwaway ``FastAPI()`` app, because the
first real route arrives in ``decision-3``. Also: the audit vocabulary exists (D40), the decision routes' permission is
``hearing.own`` (Judge only) and the dictation switch does not apply to it (D34), and the only routes under
``/api/decisions`` are the preview and the document (``decision-3``, ``decision-4``).
"""

from __future__ import annotations

import asyncio
import json
import logging
from uuid import UUID, uuid4

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from pydantic import BaseModel, ConfigDict

from tests.unit.flag_helpers import flags_off, flags_on
from tests.unit.test_permission_matrix import PERSONAS, user_for
from transcribe_api.api import decision_common
from transcribe_api.api.decision_common import (
    MAX_DECISION_BYTES,
    DecisionRefusal,
    read_body,
    require_decision_store,
    require_decision_tab,
)
from transcribe_api.domain import audit, feature_flags, hearings
from transcribe_api.domain.auth import authorisation
from transcribe_api.domain.auth import permissions as p
from transcribe_api.domain.auth.dependencies_dictation import require_permission
from transcribe_api.runtime import settings_dictation
from transcribe_api.runtime.telemetry_schema import AUDIT_ACTIONS_APP

SEEDED = "The appellant is a credible witness; select the reason from the bundle -- {{Tag}} <u>secret</u>"


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str
    count: int = 0


KNOWN_HEARING = UUID("00000000-0000-4000-8000-000000000001")


async def _decision_body(request: Request) -> Decision:
    return await read_body(request, Decision)


async def _small_body(request: Request) -> Decision:
    return await read_body(request, Decision, max_bytes=200)


def make_app() -> FastAPI:
    """One route per gate, as a decision route will declare them: the gate first, the body after it."""
    app = FastAPI()

    @app.post("/tab")
    async def tab(_on: None = Depends(require_decision_tab), body: Decision = Depends(_decision_body)):
        return {"count": body.count, "text_length": len(body.text)}

    @app.post("/store")
    async def store(_on: None = Depends(require_decision_store), body: Decision = Depends(_decision_body)):
        return {"count": body.count}

    @app.post("/small")
    async def small(_on: None = Depends(require_decision_tab), body: Decision = Depends(_small_body)):
        return {"count": body.count}

    @app.get("/store/{hearing_id}")
    async def one(hearing_id: UUID, _on: None = Depends(require_decision_store)):
        if hearing_id != KNOWN_HEARING:
            raise DecisionRefusal(404, "hearing_not_found", "No such hearing.")
        return {"id": str(hearing_id)}

    @app.get("/tab/{hearing_id}")
    async def one_tab(hearing_id: UUID, _on: None = Depends(require_decision_tab)):
        if hearing_id != KNOWN_HEARING:
            raise DecisionRefusal(404, "hearing_not_found", "No such hearing.")
        return {"id": str(hearing_id)}

    @app.get("/refuse")
    async def refuse():
        raise DecisionRefusal(
            409, "decision_not_ready", "Fill in the gaps first.", problems=[{"tag": "t1", "kind": "dictated"}]
        )

    @app.get("/refuse-plain")
    async def refuse_plain():
        raise DecisionRefusal(409, "decision_issued", "It is issued.")

    return app


@pytest.fixture
def client() -> TestClient:
    return TestClient(make_app())


@pytest.fixture
def flags(monkeypatch):
    """Set the flags: dictation as a stored row (the unit tests read it afresh: the cache TTL is 0), the decision tab and
    hearing records as their settings with the redesign on (DIAAT-547: no stored row of theirs is read)."""
    state: dict[str, bool] = {}
    monkeypatch.setattr(feature_flags, "_stored_value", lambda name: (state.get(name), True))
    feature_flags.invalidate_cache()

    def setting(*, tab: bool = False, records: bool = False, dictation: bool = True) -> None:
        state[feature_flags.DICTATION_ENABLED] = dictation
        flags_on(
            monkeypatch,
            *[name for name, on in ((feature_flags.DECISION_TAB, tab), (feature_flags.HEARING_RECORDS, records)) if on],
        )
        flags_off(
            monkeypatch,
            *[
                name
                for name, on in ((feature_flags.DECISION_TAB, tab), (feature_flags.HEARING_RECORDS, records))
                if not on
            ],
        )

    return setting


def _environment(monkeypatch, name: str | None, *, retention_agreed: bool = False) -> None:
    """ENVIRONMENT as the deployment sets it, and whether the retention rule is agreed (D38)."""
    if name is None:
        monkeypatch.delenv("ENVIRONMENT", raising=False)
    else:
        monkeypatch.setenv("ENVIRONMENT", name)
    monkeypatch.setenv("HEARING_RETENTION_AGREED", "true" if retention_agreed else "false")
    settings_dictation.get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _fresh_settings():
    settings_dictation.get_settings.cache_clear()
    yield
    settings_dictation.get_settings.cache_clear()


def _body(client: TestClient, path: str, content: bytes | str, content_type: str | None, **headers: str):
    send = {"Content-Type": content_type, **headers} if content_type else dict(headers)
    return client.post(path, content=content, headers=send)


JSON_OK = '{"text": "A decision.", "count": 3}'


# --- require_decision_tab: the flag ----------------------------------------------------------------------------


def test_with_the_flag_off_the_tab_gate_answers_404_decision_tab_off(client, flags):
    flags(tab=False)
    response = _body(client, "/tab", JSON_OK, "application/octet-stream")
    assert response.status_code == 404
    assert response.json() == {"detail": {"code": "decision_tab_off", "message": "Not available."}}


def test_with_the_flag_on_the_tab_gate_lets_the_request_through(client, flags):
    flags(tab=True)
    response = _body(client, "/tab", JSON_OK, "application/octet-stream")
    assert (response.status_code, response.json()) == (200, {"count": 3, "text_length": 11})


def test_the_gate_follows_is_decision_tab_enabled_and_asks_nothing_else(client, flags, monkeypatch):
    """The gate is ``feature_flags.is_decision_tab_enabled()`` as the spec says (BD-decision-1-2)."""
    flags(tab=True)
    assert _body(client, "/tab", JSON_OK, "application/octet-stream").status_code == 200
    monkeypatch.setattr(feature_flags, "is_decision_tab_enabled", lambda: False)
    assert _body(client, "/tab", JSON_OK, "application/octet-stream").json()["detail"]["code"] == "decision_tab_off"


def test_the_tab_gate_is_the_same_whether_or_not_the_hearing_exists(client, flags):
    flags(tab=False)
    known = client.get(f"/tab/{KNOWN_HEARING}")
    unknown = client.get(f"/tab/{uuid4()}")
    assert known.status_code == unknown.status_code == 404
    assert known.json() == unknown.json() == {"detail": {"code": "decision_tab_off", "message": "Not available."}}
    flags(tab=True)
    assert client.get(f"/tab/{KNOWN_HEARING}").status_code == 200
    assert client.get(f"/tab/{uuid4()}").json()["detail"]["code"] == "hearing_not_found"


def test_with_the_flag_off_the_gate_refuses_before_the_body_is_read(client, flags, caplog):
    flags(tab=False)
    with caplog.at_level(logging.DEBUG):
        # Not even the content type is looked at: the route does not exist.
        for content_type in ("text/plain", "application/octet-stream", None):
            response = _body(client, "/tab", "not a decision", content_type)
            assert response.json()["detail"]["code"] == "decision_tab_off", content_type
        assert _body(client, "/tab", b"\xff\xfe" * 10, "application/octet-stream").status_code == 404


def test_the_tab_flag_is_read_through_the_flag_layer_not_the_setting_alone(client, flags, monkeypatch):
    """The gate reads ``feature_flags.is_decision_tab_enabled`` (a database read on a miss), in the threadpool."""
    seen: list[str] = []

    def reads() -> bool:
        import threading

        seen.append(threading.current_thread().name)
        return True

    monkeypatch.setattr(feature_flags, "is_decision_tab_enabled", reads)
    assert _body(client, "/tab", JSON_OK, "application/json").status_code == 200
    assert seen and seen[0] != "MainThread"


# --- require_decision_store: the flag and the retention guard ---------------------------------------------------


def test_the_store_gate_is_404_when_the_tab_is_off(client, flags):
    flags(tab=False, records=True)
    response = _body(client, "/store", JSON_OK, "application/octet-stream")
    assert (response.status_code, response.json()["detail"]) == (
        404,
        {"code": "decision_tab_off", "message": "Not available."},
    )


def test_the_store_gate_is_404_when_the_tab_is_on_but_hearing_records_is_off(client, flags, monkeypatch):
    _environment(monkeypatch, "local")
    flags(tab=True, records=False)
    response = _body(client, "/store", JSON_OK, "application/octet-stream")
    assert (response.status_code, response.json()["detail"]) == (
        404,
        {"code": "decision_tab_off", "message": "Not available."},
    )


def test_the_store_gate_passes_when_both_hold_outside_production(client, flags, monkeypatch):
    _environment(monkeypatch, "local")
    flags(tab=True, records=True)
    assert _body(client, "/store", JSON_OK, "application/octet-stream").status_code == 200


@pytest.mark.parametrize("environment", ["prod", "production", "something-new", None])
def test_in_production_both_flags_on_still_store_nothing_until_the_retention_rule_is_agreed(
    client, flags, monkeypatch, environment
):
    """D38: the guard is not one flag staying off. Any environment that is not a known non-production one counts as
    production, an unset one included."""
    _environment(monkeypatch, environment)
    flags(tab=True, records=True)
    response = _body(client, "/store", JSON_OK, "application/octet-stream")
    assert (response.status_code, response.json()["detail"]["code"]) == (404, "decision_tab_off")
    # The stateless routes store nothing and need only the tab flag.
    assert _body(client, "/tab", JSON_OK, "application/octet-stream").status_code == 200


def test_production_with_the_retention_rule_agreed_passes(client, flags, monkeypatch):
    _environment(monkeypatch, "prod", retention_agreed=True)
    flags(tab=True, records=True)
    assert _body(client, "/store", JSON_OK, "application/octet-stream").status_code == 200


def test_the_store_gate_is_the_same_whether_or_not_the_hearing_exists(client, flags, monkeypatch):
    _environment(monkeypatch, "prod")
    flags(tab=True, records=True)
    known, unknown = client.get(f"/store/{KNOWN_HEARING}"), client.get(f"/store/{uuid4()}")
    assert known.status_code == unknown.status_code == 404
    assert known.json() == unknown.json() == {"detail": {"code": "decision_tab_off", "message": "Not available."}}


# --- read_body ------------------------------------------------------------------------------------------------


@pytest.fixture
def on(flags):
    flags(tab=True)


@pytest.mark.parametrize(
    "content_type", ["application/octet-stream", "application/json", "Application/JSON; charset=utf-8"]
)
def test_a_body_is_read_as_octet_stream_or_json(client, on, content_type):
    response = _body(client, "/tab", JSON_OK, content_type)
    assert (response.status_code, response.json()["count"]) == (200, 3)


@pytest.mark.parametrize(
    "content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None]
)
def test_another_content_type_is_415(client, on, content_type):
    response = _body(client, "/tab", JSON_OK, content_type)
    assert response.status_code == 415
    assert response.json() == {"detail": "Send the decision as application/octet-stream."}


def test_an_invalid_body_is_422_and_the_text_that_was_sent_is_not_in_the_response(client, on, caplog):
    seeded = json.dumps(SEEDED)
    bad = [
        (json.dumps({"text": SEEDED, "count": "SECRETCOUNT"}), "wrong type"),
        (json.dumps({"text": SEEDED, "unknown_key": SEEDED}), "extra key and value"),
        ('{"text": ' + seeded + ", ", "truncated json"),
        ("SEEDED-NOT-JSON " + SEEDED, "not json"),
        ((SEEDED + "\xff").encode("latin-1"), "not utf-8"),
        ("[" + seeded + "]", "wrong shape"),
    ]
    with caplog.at_level(logging.DEBUG):
        for content, label in bad:
            for content_type in ("application/octet-stream", "application/json"):
                response = _body(client, "/tab", content, content_type)
                assert response.status_code == 422, (label, response.text)
                body = response.text
                for word in ("credible", "appellant", "select the reason", "SECRET", "SEEDED", "{{Tag}}", "<u>"):
                    assert word not in body, (label, word)
                assert all(error["loc"][0] == "body" for error in response.json()["detail"]), label
                assert all("input" not in error for error in response.json()["detail"]), label
    assert "credible" not in caplog.text and "SECRET" not in caplog.text


def test_a_body_over_the_limit_is_413_too_large(client, on):
    padding = "x" * 300
    response = _body(client, "/small", json.dumps({"text": padding}), "application/octet-stream")
    assert response.status_code == 413
    assert response.json() == {"detail": {"code": "too_large", "message": "The decision is too large."}}
    assert _body(client, "/small", '{"text": "ok", "count": 1}', "application/octet-stream").status_code == 200


def test_the_limit_is_refused_from_the_declared_length_before_the_body_is_read(on):
    app = make_app()
    read: list[bool] = []

    @app.post("/spy")
    async def spy(request: Request, _on: None = Depends(require_decision_tab)):
        original = request.body

        async def body():
            read.append(True)
            return await original()

        request.body = body  # type: ignore[method-assign]
        return await read_body(request, Decision, max_bytes=100)

    response = TestClient(app).post(
        "/spy", content=b"{}", headers={"Content-Type": "application/octet-stream", "Content-Length": "5000"}
    )
    assert response.status_code == 413
    assert read == []


def test_the_limit_is_8_mb_like_a_workspace_save_and_a_larger_body_is_413(client, on):
    assert MAX_DECISION_BYTES == 8 * 1024 * 1024 == hearings.MAX_WORKSPACE_BYTES
    prefix = b'{"text": "'
    at_limit = prefix + b"a" * (MAX_DECISION_BYTES - len(prefix) - 2) + b'"}'
    assert len(at_limit) == MAX_DECISION_BYTES
    assert _body(client, "/tab", at_limit, "application/octet-stream").status_code == 200
    over = prefix + b"a" * (MAX_DECISION_BYTES - len(prefix) - 1) + b'"}'
    response = _body(client, "/tab", over, "application/octet-stream")
    assert (response.status_code, response.json()["detail"]["code"]) == (413, "too_large")


def test_the_body_helper_is_the_shared_one_not_a_second_copy():
    """One helper reads this kind of body (``api/request_body.py``): this area adds only its limit and code."""
    import inspect

    from transcribe_api.api import request_body

    source = inspect.getsource(decision_common.read_body)
    assert "read_json_body(" in source
    assert decision_common.read_json_body is request_body.read_json_body
    assert request_body.UPLOAD_CONTENT_TYPE == "application/octet-stream"


# --- DecisionRefusal --------------------------------------------------------------------------------------------


def test_a_refusal_is_code_message_and_problems(client):
    response = client.get("/refuse")
    assert response.status_code == 409
    assert response.json() == {
        "detail": {
            "code": "decision_not_ready",
            "message": "Fill in the gaps first.",
            "problems": [{"tag": "t1", "kind": "dictated"}],
        }
    }


def test_a_refusal_without_problems_has_no_problems_key(client):
    assert client.get("/refuse-plain").json() == {"detail": {"code": "decision_issued", "message": "It is issued."}}


# --- the audit vocabulary (D40) ---------------------------------------------------------------------------------


def test_the_decision_audit_actions_exist_in_the_vocabulary_and_as_constants():
    constants = {
        "DECISION_EXPORTED": "decision.export",
        "DECISION_READY": "decision.ready",
        "DECISION_ISSUED": "decision.issue",
        "DECISION_REOPENED": "decision.reopen",
        "DECISION_RESTORED": "decision.restore",
    }
    for name, action in constants.items():
        assert getattr(audit, name) == action
        assert action in AUDIT_ACTIONS_APP, action
    assert sorted(a for a in AUDIT_ACTIONS_APP if a.startswith("decision.")) == sorted(constants.values())
    assert len(set(AUDIT_ACTIONS_APP)) == len(AUDIT_ACTIONS_APP)


@pytest.mark.parametrize(
    "action",
    [
        audit.DECISION_EXPORTED,
        audit.DECISION_READY,
        audit.DECISION_ISSUED,
        audit.DECISION_REOPENED,
        audit.DECISION_RESTORED,
    ],
)
def test_a_decision_audit_row_is_a_hearing_row_with_controlled_values_only(tmp_path, monkeypatch, action):
    """A decision belongs to one hearing: its rows use object type ``hearing`` and the hearing's id (so the hearing's
    history finds them), through the writer every area uses (``audited`` and ``record_audit`` take plain strings)."""
    from sqlmodel import Session, select

    from tests.unit.recording.unit.async_upload_helpers import new_engine
    from transcribe_api.domain.models_dictation import AuditLog

    engine = new_engine(tmp_path / "audit.db")
    monkeypatch.setattr(audit, "get_engine", lambda: engine)
    hearing_id, actor = uuid4(), uuid4()
    # Off the event loop the insert is synchronous.
    assert audit.record_audit(
        action,
        actor_id=actor,
        outcome=audit.SUCCESS,
        object_type="hearing",
        object_id=hearing_id,
        detail={"version": 2},
    )
    with Session(engine) as session:
        (row,) = session.exec(select(AuditLog).where(AuditLog.event_type == action)).all()
    engine.dispose()
    assert (row.object_type, row.object_id, row.outcome, row.detail) == (
        "hearing",
        str(hearing_id),
        "success",
        {"version": 2},
    )
    assert row.user_id == str(actor)


# --- the permission: hearing.own, Judge only, not the dictation switch (D34, DA-4) --------------------------------


class _Request:
    method = "GET"
    client = None

    class url:
        path = "/api/decisions/probe"


_HEARING_OWN = require_permission("hearing.own")


def _call(user):
    return asyncio.run(_HEARING_OWN(request=_Request(), current_user=user))


@pytest.fixture
def audit_rows(monkeypatch):
    rows: list = []
    monkeypatch.setattr(authorisation, "write_audit_event", rows.append)
    monkeypatch.setattr(authorisation, "record_audit", lambda *a, **k: rows.append((a, k)))
    return rows


def test_this_area_adds_no_permission_and_hearing_own_is_held_by_a_judge_only():
    """DA-4: decision routes use ``hearing.own``; the earlier idea of a ``decision.*`` permission was dropped."""
    assert not [name for name in p.PERMISSIONS if name.startswith("decision")]
    assert "hearing.own" in p.PERMISSIONS and "hearing.own" not in p.UNGRANTED_PERMISSIONS
    for role in p.STORED_ROLES:
        for sysadmin in (False, True):
            assert ("hearing.own" in p.permissions_for(role, sysadmin)) is (role == "Judge"), (role, sysadmin)
    assert "hearing.own" not in p.SYSTEM_ADMIN_PERMISSIONS
    assert authorisation.declared_permissions(_HEARING_OWN) == frozenset({"hearing.own"})


@pytest.mark.parametrize("dictation", [True, False], ids=["dictation-on", "dictation-off"])
def test_the_dictation_check_does_not_apply_to_hearing_own(flags, audit_rows, dictation):
    """A Judge reaches a ``hearing.own`` route with dictation on or off (an ET judge with dictation off in production
    gets the Decision tab); nobody else does, and a refusal is ``permission_denied``, never ``dictation_disabled``."""
    flags(tab=True, dictation=dictation)
    wrong = []
    for persona in PERSONAS.values():
        audit_rows.clear()
        user = user_for(persona, "dictation")
        try:
            outcome = _call(user)
        except Exception as refused:
            code = refused.detail.get("code") if getattr(refused, "status_code", None) == 403 else repr(refused)
            outcome = None
        else:
            code = None
        if persona.ctx is None:
            want = "context_required"
        elif persona.ctx.role == "Judge":
            want = None
        else:
            want = "permission_denied"
        if code != want:
            wrong.append(f"{persona.name}: {code!r}, expected {want!r}")
        if want is None and outcome is not user:
            wrong.append(f"{persona.name}: did not return the user")
        reasons = [getattr(row, "detail", None) for row in audit_rows]
        if {"reason": "dictation_disabled"} in reasons:
            wrong.append(f"{persona.name}: a dictation_disabled row for a hearing.own route")
    assert wrong == []


# --- nothing is reachable -------------------------------------------------------------------------------------


def test_the_only_routes_under_api_decisions_are_the_stateless_ones_and_the_stored_ones():
    """``decision-3`` mounts ``POST /api/decisions/preview`` and ``decision-4`` ``POST /api/decisions/document``;
    ``decision-5`` the stored decision (``GET`` and ``PUT /{hearing_id}``, ``GET /{hearing_id}/document``, ``POST
    /{hearing_id}/status``), ``decision-6`` the edit of a box (``PUT /{hearing_id}/blocks/{tag}``, ``DELETE
    /{hearing_id}/blocks/{tag}/edit``), ``decision-7`` the versions (``GET /{hearing_id}/versions``, ``GET
    /{hearing_id}/versions/{number}``, ``POST /{hearing_id}/versions`` the judge's "Create version", ``POST
    /{hearing_id}/versions/{number}/restore``), ``decision-8`` the quotes (``POST
    /{hearing_id}/quotes``, ``DELETE /{hearing_id}/quotes/{quote_id}``)."""
    from tests.unit.test_permission_matrix import routes_of
    from transcribe_api.api.app import create_app

    found, _plain = routes_of(create_app())
    assert len(found) > 80  # not vacuous
    assert sorted(route.key for route in found if route.path.startswith("/api/decisions")) == [
        ("DELETE", "/api/decisions/{hearing_id}/blocks/{tag}/edit"),
        ("DELETE", "/api/decisions/{hearing_id}/quotes/{quote_id}"),
        ("GET", "/api/decisions/{hearing_id}"),
        ("GET", "/api/decisions/{hearing_id}/document"),
        ("GET", "/api/decisions/{hearing_id}/versions"),
        ("GET", "/api/decisions/{hearing_id}/versions/{number}"),
        ("POST", "/api/decisions/document"),
        ("POST", "/api/decisions/preview"),
        ("POST", "/api/decisions/{hearing_id}/quotes"),
        ("POST", "/api/decisions/{hearing_id}/status"),
        ("POST", "/api/decisions/{hearing_id}/versions"),
        ("POST", "/api/decisions/{hearing_id}/versions/{number}/restore"),
        ("PUT", "/api/decisions/{hearing_id}"),
        ("PUT", "/api/decisions/{hearing_id}/blocks/{tag}"),
    ]
