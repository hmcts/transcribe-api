"""Route-level tests for api/privileged_routes.py.

Auth is mocked via dependency_overrides.
"""

import uuid
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from transcribe_api.domain.models_dictation import Transcription, TranscriptionJob, User


def _make_user(roles: list[str] | None = None, email: str = "admin@justice.gov.uk") -> User:
    user = User(id=uuid.uuid4(), email=email, azure_user_id="admin-oid")
    user.__dict__["app_roles"] = roles or []
    return user


def _make_transcription(owner: User | None = None) -> Transcription:
    owner = owner or _make_user(roles=["Judge"], email="judge@justice.gov.uk")
    t = Transcription(
        id=uuid.uuid4(),
        user_id=owner.id,
        jurisdiction_id=IAC_JURISDICTION_ID,  # the admin works in the IAC too (DIAAT-334)
        title="Test Hearing",
        created_datetime=datetime(2026, 1, 15, 10, 0, 0, tzinfo=UTC),
    )
    t.user = owner
    t.transcription_jobs = []
    t.tags = []
    return t


def _make_transcription_with_doc(owner: User | None = None) -> Transcription:
    owner = owner or _make_user(roles=["Judge"], email="judge@justice.gov.uk")
    t = _make_transcription(owner)
    job = TranscriptionJob(
        id=uuid.uuid4(),
        transcription_id=t.id,
        dialogue_entries=[],
        s3_audio_url="user-uploads/judge@justice.gov.uk/hearing-document-20260115.docx",
    )
    t.transcription_jobs = [job]
    return t


@pytest.fixture
def app():
    from fastapi import FastAPI

    from transcribe_api.api.routes_dictation_privileged import router as admin_router

    test_app = FastAPI()
    test_app.include_router(admin_router, prefix="/api")
    return test_app


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def as_user(app):
    from transcribe_api.domain.auth.dependencies_dictation import get_current_user

    yield lambda user: app.dependency_overrides.__setitem__(get_current_user, lambda: user)
    app.dependency_overrides.pop(get_current_user, None)


# ---------------------------------------------------------------------------
# GET /api/admin/me — admin.access
# ---------------------------------------------------------------------------


def test_admin_me_returns_200_for_legal_text_manager(client, as_user):
    as_user(_make_user(roles=["LegalTextManager"]))
    response = client.get("/api/admin/me")
    assert response.status_code == 200
    assert response.json() == {
        "email": "admin@justice.gov.uk",
        "role": "LegalTextManager",
        "user_id": response.json()["user_id"],
    }


@pytest.mark.parametrize("role", ["JurisdictionAdministrator", "JurisdictionSuperAdministrator"])
def test_admin_me_returns_200_for_the_administrator_roles(client, as_user, role):
    as_user(_make_user(roles=[role]))
    assert client.get("/api/admin/me").status_code == 200


def test_admin_me_returns_200_for_a_system_administrator_acting_as_one(client, as_user):
    from transcribe_api.domain.auth.app_token import Context
    from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
    from transcribe_api.domain.auth.dependencies_dictation import get_current_user

    client.app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        db_user=_make_user(), ctx=Context(None, "SystemAdministrator"), sysadmin=True
    )
    response = client.get("/api/admin/me")
    assert response.status_code == 200
    assert response.json()["role"] == "SystemAdministrator"


def test_admin_me_returns_403_for_a_system_administrator_acting_as_a_judge(client, as_user):
    from transcribe_api.domain.auth.app_token import Context
    from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
    from transcribe_api.domain.auth.dependencies_dictation import get_current_user

    client.app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        db_user=_make_user(), ctx=Context("IAC", "Judge"), sysadmin=True
    )
    response = client.get("/api/admin/me")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "permission_denied"


def test_admin_me_returns_403_for_judge_only(client, as_user):
    as_user(_make_user(roles=["Judge"]))
    response = client.get("/api/admin/me")
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "permission_denied"


# ---------------------------------------------------------------------------
# GET /api/admin/roles — {"roles": [...]} (DIAAT-374)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("role", "sysadmin", "expected"),
    [
        ("JurisdictionAdministrator", False, ["Judge", "LegalTextManager"]),
        ("JurisdictionSuperAdministrator", False, ["JurisdictionAdministrator"]),
        ("SystemAdministrator", True, ["JurisdictionSuperAdministrator"]),
        ("JurisdictionSuperAdministrator", True, ["JurisdictionAdministrator"]),
    ],
)
def test_admin_roles_is_an_object_with_the_roles_the_caller_may_assign(client, app, role, sysadmin, expected):
    from transcribe_api.domain.auth.app_token import Context
    from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
    from transcribe_api.domain.auth.dependencies_dictation import get_current_user

    ctx = Context(None if role in ("JurisdictionSuperAdministrator", "SystemAdministrator") else "IAC", role)
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(
        db_user=_make_user(), ctx=ctx, sysadmin=sysadmin
    )

    response = client.get("/api/admin/roles")

    assert response.status_code == 200
    # The shape the web app reads (DIAAT-374): an object, not a bare array.
    assert list(response.json()) == ["roles", "tester_roles"]
    assert response.json()["roles"] == expected
    # Of those, the ones that can be in a jurisdiction's test group.
    assert response.json()["tester_roles"] == [r for r in expected if r in ("Judge", "LegalTextManager")]
    assert "SystemAdministrator" not in response.json()["roles"]
    assert "Normal" not in response.json()["roles"]


@pytest.mark.parametrize("role", ["Judge", "LegalTextManager"])
def test_admin_roles_is_refused_to_those_who_assign_nothing(client, as_user, role):
    as_user(_make_user(roles=[role]))
    assert client.get("/api/admin/roles").status_code == 403


# The built-in wording routes are gone: the wording is content lists (/lists routes)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/admin/document-content"),
        ("post", "/api/admin/document-content/hearing-types"),
        ("put", "/api/admin/document-content/hearing-types/face_to_face"),
        ("delete", "/api/admin/document-content/hearing-types/face_to_face"),
        ("post", "/api/admin/document-content/legal-frameworks"),
        ("put", "/api/admin/document-content/legal-frameworks/refugee"),
        ("delete", "/api/admin/document-content/legal-frameworks/refugee"),
        ("put", "/api/admin/document-content/anonymity-statuses/anonymised"),
    ],
)
def test_the_built_in_wording_routes_no_longer_exist(client, as_user, method, path):
    as_user(_make_user(roles=["LegalTextManager"]))
    assert getattr(client, method)(path).status_code in (404, 405)


# ---------------------------------------------------------------------------
# DIAAT-389: /api/admin/transcriptions* are gone: no role needs another user's dictation records
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("roles", [["SystemAdministrator"], ["LegalTextManager"], ["Judge"]])
def test_the_admin_transcription_endpoints_no_longer_exist(client, as_user, roles):
    as_user(_make_user(roles=roles))
    some_id = uuid.uuid4()
    for path in (
        "/api/admin/transcriptions",
        f"/api/admin/transcriptions/{some_id}",
        f"/api/admin/transcriptions/{some_id}/document-download",
    ):
        assert client.get(path).status_code == 404, path


def test_the_admin_user_role_and_delete_endpoints_no_longer_exist(client, as_user):
    as_user(_make_user(roles=["SystemAdministrator"]))
    user_id = uuid.uuid4()
    assert client.put(f"/api/admin/users/{user_id}/role", json={"role": "Judge"}).status_code == 404
    # Nor is there a path by a user's id any more (users are listed with their assignments: DIAAT-383).
    assert client.delete(f"/api/admin/users/{user_id}").status_code == 404
    assert client.get(f"/api/admin/users/{user_id}").status_code == 404
