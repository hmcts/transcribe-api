"""D34 (DIAAT-547): the live-draft and submission routes have their own permission, behind a flag.

DIAAT-388 (Done) refuses the dictation routes with 403 ``dictation_disabled`` when dictation is off. The four
live-draft and submission routes (``GET/PUT/DELETE /api/live-draft``, ``POST /api/live-transcription/submission``)
also declare ``hearing.own`` (``DRAFT_PERMISSIONS``), which only a Judge holds, and
``authorisation.enforce_permission`` lets a Judge through on it only while the flag ``hearing_draft_routes`` is on.
With the flag off the four are dictation routes exactly as before (the parity gate: DIAAT-388).

Covered here: which routes declare the pair; every caller x dictation on/off x flag on/off x the four routes
(the permission check and its audit rows); the same over HTTP on the real application; the whole path for a
Judge on a real (SQLite) database; and the routes Details needs besides these, which a Judge reaches with
dictation off (D34's claim, checked).
"""

from __future__ import annotations

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from tests.unit.flag_helpers import flags_off, flags_on
from tests.unit.jurisdiction_fixtures import add_jurisdiction, add_member, add_user, client_as
from tests.unit.test_permission_matrix import (
    PERSONAS,
    Route,
    area_of,
    call_dependency,
    guarded,
    routes_of,
    sign_in_as,
    user_for,
)
from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import authorisation
from transcribe_api.domain.auth.authorisation import DRAFT_PERMISSIONS, declared_permissions

DRAFT_ROUTES = {
    ("GET", "/api/live-draft"),
    ("PUT", "/api/live-draft"),
    ("DELETE", "/api/live-draft"),
    ("POST", "/api/live-transcription/submission"),
}


@pytest.fixture(scope="module")
def app():
    from transcribe_api.api.app import create_app

    return create_app()


@pytest.fixture(scope="module")
def routes(app) -> list[Route]:
    return routes_of(app)[0]


@pytest.fixture
def draft_routes(routes) -> list[Route]:
    found = [r for r in guarded(routes) if r.key in DRAFT_ROUTES]
    assert len(found) == len(DRAFT_ROUTES)
    return found


@pytest.fixture
def flags(monkeypatch):
    """Set the two flags (dictation as a stored row, draft routes as its setting with the redesign on) (the tests read them afresh: the cache TTL is 0 in unit tests)."""
    state: dict[str, bool] = {}
    monkeypatch.setattr(feature_flags, "_stored_value", lambda name: (state.get(name), True))
    feature_flags.invalidate_cache()

    def setting(*, dictation: bool, draft_routes: bool) -> None:
        state[feature_flags.DICTATION_ENABLED] = dictation
        # hearing_draft_routes is its setting AND redesign: not a stored row (DIAAT-547, one redesign toggle).
        flags_on(monkeypatch, feature_flags.HEARING_DRAFT_ROUTES) if draft_routes else flags_off(
            monkeypatch, feature_flags.HEARING_DRAFT_ROUTES
        )

    return setting


@pytest.fixture
def audit_rows(monkeypatch):
    rows: list = []
    monkeypatch.setattr(authorisation, "write_audit_event", rows.append)
    return rows


class _Request:
    client = None

    def __init__(self, route: Route):
        self.method = route.method
        self.url = type("url", (), {"path": route.path})


# --- which routes declare the pair ------------------------------------------------------------------


def test_exactly_the_four_draft_and_submission_routes_declare_dictation_use_and_hearing_own(routes):
    """A fifth route declaring the pair would inherit the flag rule: a new one must be a reviewed change."""
    pair = {frozenset(DRAFT_PERMISSIONS)}
    assert DRAFT_PERMISSIONS == ("dictation.use", "hearing.own")
    assert {r.key for r in guarded(routes) if r.permission_sets() == pair} == DRAFT_ROUTES
    # Any other route that mentions hearing.own is a different story: the hearing records (DIAAT-554), which
    # declare it alone, never with dictation.use, so they never read the dictation switch. So does the hearing summary
    # (DIAAT-549b), which reads the switch itself to leave dictation rows out (R4) but is not a dictation route.
    others = {r.key for r in guarded(routes) if any("hearing.own" in s for s in r.permission_sets())} - DRAFT_ROUTES
    # The decision routes (DIAAT-538 area, behind decision_tab) are the third such family: they declare hearing.own
    # alone and never dictation.use, so they never read the dictation switch either.
    assert others and all(
        path.startswith(("/api/hearing-records", "/api/hearing-summary", "/api/decisions")) for _, path in others
    )
    assert all(r.permission_sets() == {frozenset({"hearing.own"})} for r in guarded(routes) if r.key in others)


def test_the_four_routes_depend_on_require_draft_permission(draft_routes):
    from transcribe_api.domain.auth.dependencies_dictation import require_draft_permission

    for route in draft_routes:
        assert require_draft_permission in route.calls(), route.key
        assert declared_permissions(require_draft_permission) == frozenset({"dictation.use", "hearing.own"})


def test_everything_else_that_is_dictation_use_only_stays_dictation_use_only(routes):
    """Nothing else changes (D34): the speech token, the summary, transcriptions*, langfuse, upload-audio and
    get-upload-url are still ``dictation.use`` alone (the speech token's own fix is DIAAT-531)."""
    only = {frozenset({"dictation.use"})}
    untouched = [
        r
        for r in guarded(routes)
        if r.path.startswith(
            (
                "/api/get-speech-token",
                "/api/generate-",
                "/api/upload-audio",
                "/api/get-upload-url",
                "/api/transcriptions",
                "/api/langfuse",
            )
        )
    ]
    assert len(untouched) >= 10  # not vacuous
    assert [r.key for r in untouched if any("hearing.own" in perms for perms in r.permission_sets())] == []
    named = {
        ("GET", "/api/get-speech-token"),
        ("POST", "/api/generate-realtime-summary"),
        ("PUT", "/api/upload-audio"),
        ("POST", "/api/get-upload-url"),
        ("POST", "/api/langfuse/score"),
        ("POST", "/api/langfuse/trace"),
    }
    assert named <= {r.key for r in untouched}
    assert [r.key for r in untouched if r.key in named and r.permission_sets() != only] == []
    dictation_only = [r for r in guarded(routes) if r.permission_sets() == only]
    assert len(dictation_only) >= 21  # the 25 of DIAAT-388 less the four that declare the pair now
    assert not any(r.key in DRAFT_ROUTES for r in dictation_only)


# --- every caller x dictation x flag x the four routes ----------------------------------------------


@pytest.mark.parametrize("dictation", [True, False], ids=["dictation-on", "dictation-off"])
@pytest.mark.parametrize("flag", [True, False], ids=["flag-on", "flag-off"])
def test_every_caller_on_every_draft_route(draft_routes, flags, audit_rows, dictation, flag):
    flags(dictation=dictation, draft_routes=flag)
    wrong = []
    for route in draft_routes:
        for persona in PERSONAS.values():
            audit_rows.clear()
            user = user_for(persona, area_of(route))
            try:
                outcome = _call(route, user)
            except Exception as refused:
                code = (
                    getattr(refused, "detail", {}).get("code")
                    if getattr(refused, "status_code", None) == 403
                    else repr(refused)
                )
                outcome = None
            else:
                code = None
            acting_judge = persona.ctx is not None and persona.ctx.role == "Judge"
            if persona.ctx is None:
                want_code, want_audit, want_asked = "context_required", 0, None
            elif acting_judge and (dictation or flag):
                want_code, want_audit, want_asked = None, 0, None
            elif acting_judge:
                # Dictation off, flag off: refused exactly as DIAAT-388 refuses a dictation route.
                want_code, want_audit, want_asked = "dictation_disabled", 1, ["dictation.use"]
            else:
                # Holds neither permission: permission_denied. The permissions named in the audit row are the ones
                # that applied: dictation.use alone with the flag off (as before), both with it on.
                want_code, want_audit = "permission_denied", 1
                want_asked = ["dictation.use", "hearing.own"] if flag else ["dictation.use"]
            where = f"{route.key} as {persona.name} (dictation={dictation}, flag={flag})"
            if code != want_code:
                wrong.append(f"{where}: {code!r}, expected {want_code!r}")
            if want_code is None and outcome is not user:
                wrong.append(f"{where}: did not return the authenticated user")
            if len(audit_rows) != want_audit:
                wrong.append(f"{where}: {len(audit_rows)} audit rows, expected {want_audit}")
            elif want_audit:
                (row,) = audit_rows
                if row.detail != {"reason": want_code} or row.required_roles != want_asked:
                    wrong.append(f"{where}: audit row {row.detail} {row.required_roles}")
    assert wrong == []


def _call(route: Route, user):
    import asyncio

    (dependency,) = {c for c in route.calls() if declared_permissions(c) is not None}
    return asyncio.run(dependency(request=_Request(route), current_user=user))


def test_the_matrix_is_not_vacuous():
    """The callers include every role, a SystemAdministrator and a caller with no context."""
    names = set(PERSONAS)
    assert {
        "Judge",
        "LegalTextManager",
        "JurisdictionAdministrator",
        "JurisdictionSuperAdministrator",
        "SystemAdministrator",
        "no-role",
    } <= names
    assert call_dependency is not None  # the shared helper is the one the generated matrix uses


def test_the_flag_is_read_afresh_so_a_change_applies_at_once(draft_routes, flags, audit_rows):
    route = draft_routes[0]
    judge = user_for(PERSONAS["Judge"], "dictation")
    flags(dictation=False, draft_routes=False)
    with pytest.raises(Exception) as refused:
        _call(route, judge)
    assert refused.value.detail["code"] == "dictation_disabled"
    flags(dictation=False, draft_routes=True)
    assert _call(route, judge) is judge
    flags(dictation=False, draft_routes=False)
    with pytest.raises(Exception) as again:
        _call(route, judge)
    assert again.value.detail["code"] == "dictation_disabled"


def test_hearing_own_alone_never_opens_another_route(routes, flags, audit_rows):
    """The flag only matters for the routes declaring the pair: a route asking for ``dictation.use`` alone ignores
    it and a Judge with dictation off is still refused (the speech token, DIAAT-531)."""
    flags(dictation=False, draft_routes=True)
    route = next(r for r in guarded(routes) if r.path == "/api/get-speech-token")
    judge = user_for(PERSONAS["Judge"], "dictation")
    with pytest.raises(Exception) as refused:
        _call(route, judge)
    assert refused.value.detail["code"] == "dictation_disabled"
    assert [r.detail for r in audit_rows] == [{"reason": "dictation_disabled"}]


# --- over HTTP on the real application --------------------------------------------------------------


def _url(route: Route) -> str:
    return route.path


@pytest.mark.parametrize(
    "persona_name",
    ["LegalTextManager", "JurisdictionAdministrator", "JurisdictionSuperAdministrator", "SystemAdministrator"],
)
def test_with_the_flag_on_no_other_role_reaches_a_handler_over_http(
    app, routes, draft_routes, flags, audit_rows, persona_name
):
    flags(dictation=False, draft_routes=True)
    persona = PERSONAS[persona_name]
    sign_in_as(app, routes, {area: user_for(persona, area) for area in ("dictation", "recording")})
    client = TestClient(app, raise_server_exceptions=False)
    try:
        for route in draft_routes:
            audit_rows.clear()
            response = client.request(route.method, _url(route))
            assert (response.status_code, response.json()["detail"]["code"]) == (403, "permission_denied"), route.key
            assert len(audit_rows) == 1 and audit_rows[0].detail == {"reason": "permission_denied"}, route.key
    finally:
        app.dependency_overrides.clear()


def test_with_both_off_a_judge_is_refused_over_http_and_each_refusal_is_audited_once(
    app, routes, draft_routes, flags, audit_rows
):
    flags(dictation=False, draft_routes=False)
    sign_in_as(app, routes, {area: user_for(PERSONAS["Judge"], area) for area in ("dictation", "recording")})
    client = TestClient(app, raise_server_exceptions=False)
    try:
        for route in draft_routes:
            audit_rows.clear()
            response = client.request(route.method, _url(route))
            assert (response.status_code, response.json()["detail"]["code"]) == (403, "dictation_disabled"), route.key
            assert [r.detail for r in audit_rows] == [{"reason": "dictation_disabled"}], route.key
    finally:
        app.dependency_overrides.clear()


# --- a Judge, the real routes and a real (SQLite) database ------------------------------------------


@pytest.fixture
def judge_client(jurisdiction_db, jurisdiction_app, monkeypatch):
    from transcribe_api.api import routes_dictation, routes_jurisdictions

    monkeypatch.setattr(routes_jurisdictions, "get_engine", lambda: jurisdiction_db)
    monkeypatch.setattr(routes_dictation, "get_engine", lambda: jurisdiction_db)
    iac = add_jurisdiction(jurisdiction_db, "IAC", settings={"features": {"hearing_recordings": True}})
    judge = add_user(jurisdiction_db)
    add_member(jurisdiction_db, judge, iac)
    return client_as(jurisdiction_app, jurisdiction_db, judge)


@pytest.mark.real_jurisdictions
def test_with_dictation_off_and_the_flag_on_a_judge_can_read_save_delete_a_draft_and_submit(judge_client, flags):
    flags(dictation=False, draft_routes=True)
    assert judge_client.get("/api/live-draft").status_code == 404  # no draft yet: not a refusal
    saved = judge_client.put("/api/live-draft", json={"transcript": {"evidence": []}, "form_data": {"a": "b"}})
    assert saved.status_code == 204
    read = judge_client.get("/api/live-draft")
    assert read.status_code == 200 and read.json()["form_data"] == {"a": "b"}
    assert judge_client.delete("/api/live-draft").status_code == 204
    assert judge_client.get("/api/live-draft").status_code == 404
    # The submission's own validation is reached (and untouched): a submission with no template is 400.
    submitted = judge_client.post(
        "/api/live-transcription/submission",
        json={"messages": []},
    )
    assert (submitted.status_code, submitted.json()["detail"]["code"]) == (400, "submission_without_template")


@pytest.mark.real_jurisdictions
def test_with_dictation_off_and_the_flag_off_a_judge_is_refused_on_all_four_as_before(judge_client, flags):
    flags(dictation=False, draft_routes=False)
    responses = [
        judge_client.get("/api/live-draft"),
        judge_client.put("/api/live-draft", json={"transcript": {}, "form_data": {}}),
        judge_client.delete("/api/live-draft"),
        judge_client.post("/api/live-transcription/submission", json={"messages": []}),
    ]
    assert [(r.status_code, r.json()["detail"]["code"]) for r in responses] == [(403, "dictation_disabled")] * 4


@pytest.mark.real_jurisdictions
@pytest.mark.parametrize("flag", [True, False], ids=["flag-on", "flag-off"])
def test_with_dictation_on_nothing_changes_for_a_judge_whatever_the_flag(judge_client, flags, flag):
    flags(dictation=True, draft_routes=flag)
    assert judge_client.get("/api/live-draft").status_code == 404
    assert judge_client.put("/api/live-draft", json={"transcript": {}, "form_data": {}}).status_code == 204
    assert judge_client.get("/api/live-draft").status_code == 200
    assert judge_client.delete("/api/live-draft").status_code == 204


@pytest.mark.real_jurisdictions
def test_a_legal_text_manager_gets_permission_denied_with_dictation_off_and_the_flag_on(
    jurisdiction_db, jurisdiction_app, flags
):
    flags(dictation=False, draft_routes=True)
    iac = add_jurisdiction(jurisdiction_db, "IAC")
    manager = add_user(jurisdiction_db, roles=("LegalTextManager",))
    add_member(jurisdiction_db, manager, iac, role="LegalTextManager")
    client = client_as(jurisdiction_app, jurisdiction_db, manager)
    refused = [
        client.get("/api/live-draft"),
        client.put("/api/live-draft", json={"transcript": {}, "form_data": {}}),
        client.delete("/api/live-draft"),
        client.post("/api/live-transcription/submission", json={"messages": []}),
    ]
    assert [(r.status_code, r.json()["detail"]["code"]) for r in refused] == [(403, "permission_denied")] * 4


# --- the other routes Details needs (D34's claim, checked) ------------------------------------------


@pytest.mark.real_jurisdictions
def test_with_dictation_off_and_the_flag_on_a_judge_reaches_the_other_routes_details_needs(judge_client, flags):
    """The template forms (with their content lists resolved into each form's options), one version of a template,
    and the jurisdiction's own setup need no dictation switch: ``recording.own`` or ``dictation.use`` (the first two,
    and a Judge holds both) and ``app.access``. D34 says Details can use them; this is the check."""
    flags(dictation=False, draft_routes=True)
    current = judge_client.get("/api/jurisdictions/current")
    assert current.status_code == 200 and current.json()["code"] == "IAC"
    templates = judge_client.get("/api/jurisdictions/templates")
    assert templates.status_code == 200 and isinstance(templates.json(), list)
    # No such template: the route is reached and answers its own 404, not a refusal for dictation being off.
    revision = judge_client.get(f"/api/jurisdictions/templates/{uuid4()}/revisions/abc")
    assert (revision.status_code, revision.json()["detail"]) == (404, "That version of the template is not available.")
