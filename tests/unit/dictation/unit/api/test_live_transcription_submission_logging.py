"""Regression sentinel: save_live_transcription_submission must not log PII.

DIAAT-298: the endpoint previously dumped the full submission payload verbatim
to Application Insights via json.dumps(payload, indent=2), exposing transcripts,
judicial notes, party names, judge name, and hearing date to the shared
hmcts-prod Log Analytics workspace. 123 submissions from 56 judges were affected.
"""

import logging
import uuid
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from transcribe_api.domain.models_dictation import User

# Sentinel strings that must NEVER appear in any log record.
PII_APPELLANT = "Okonkwo-DIAAT298"
PII_RESPONDENT = "HomeOfficeRespondent-DIAAT298"
PII_JUDGE = "HHJ-Blackwood-DIAAT298"
PII_NOTE = "PrivateJudicialNote-DIAAT298"
PII_TRANSCRIPT = "AppellantStatesDIAAT298sentinel"

# An uploaded template's submission: its answers carry the case's details.
TEMPLATE_ID = "6f1d2c3b-4a5e-4f60-8a7b-9c8d7e6f5a4b"
_ANSWERS = {"Judge": PII_JUDGE, "Appellant": PII_APPELLANT, "Respondent": PII_RESPONDENT, "Heard": "2026-01-15"}

_MINIMAL_BODY = {
    "template_id": TEMPLATE_ID,
    "values": _ANSWERS,
    "messages": {
        "background": [
            {
                "speaker": "Judge",
                "text": PII_TRANSCRIPT,
                "timestamp": "00:00:00",
                "timestampMs": 0,
            }
        ],
        "evidence": [],
        "facts": [],
    },
    "notes": PII_NOTE,
}

PII_EMAIL = "judge@justice.gov.uk"

_PII_SENTINELS = [PII_APPELLANT, PII_RESPONDENT, PII_JUDGE, PII_NOTE, PII_TRANSCRIPT, PII_EMAIL]


def _make_user(roles=None):
    user = User(id=uuid.uuid4(), email="judge@justice.gov.uk", azure_user_id=str(uuid.uuid4()))
    user.__dict__["app_roles"] = roles or []
    user.has_completed_onboarding = True
    return user


def _make_blob_manager_mock():
    blob_manager = AsyncMock()
    blob_manager.create_blob_from_file = AsyncMock(return_value=True)
    blob_manager.set_blob_metadata = AsyncMock(return_value=True)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=blob_manager)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm


@pytest.fixture
def app():
    import transcribe_api.api.routes_dictation
    test_app = FastAPI()
    test_app.include_router(transcribe_api.api.routes_dictation.router, prefix="/api")
    return test_app


@pytest.fixture
def client(app):
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def as_user(app):
    from transcribe_api.domain.auth.dependencies_dictation import get_current_user
    yield lambda user: app.dependency_overrides.__setitem__(get_current_user, lambda: user)
    app.dependency_overrides.pop(get_current_user, None)


def _template_plan(renderer):
    """What the judge's template makes of the submission (routes_dictation._uploaded_template_plan),
    without a template in a database: ``renderer`` makes the document."""
    from transcribe_api.api.routes_dictation import _DocumentPlan

    return _DocumentPlan(
        template="uploaded",
        render_kwargs={"renderer": renderer},
        form_record={"template_id": TEMPLATE_ID, "template_name": "Decision", "template_revision": "r1", "values": _ANSWERS},
        title=f"{PII_APPELLANT} v {PII_RESPONDENT}",
        download_filename="[2026-01-15] Decision.docx",
        version="0123456789ab",
    )


def _patch_submission_deps(mocker, *, direct_sdk_access: bool = False):
    """Patch the heavy dependencies of save_live_transcription_submission."""
    mocker.patch("transcribe_api.api.routes_dictation.AsyncAzureBlobManager", return_value=_make_blob_manager_mock())

    mock_doc_path = MagicMock(spec=Path)
    mock_doc_path.__str__ = lambda _: "/tmp/test-doc.docx"
    mock_doc_path.exists.return_value = False
    mocker.patch(
        "transcribe_api.api.routes_dictation._uploaded_template_plan",
        return_value=_template_plan(lambda **_: mock_doc_path),
    )

    saved_transcription = MagicMock()
    saved_transcription.id = uuid.uuid4()
    mocker.patch("transcribe_api.api.routes_dictation.save_transcription", return_value=saved_transcription)
    mocker.patch("transcribe_api.api.routes_dictation.save_transcription_job")

    mock_settings = MagicMock()
    mock_settings.DIRECT_SDK_ACCESS = direct_sdk_access
    mock_settings.APP_URL = "http://localhost:8000"
    mock_settings.DOWNLOAD_URL_TTL_MINUTES = 60
    mock_settings.AZURE_STORAGE_CONTAINER_NAME = "test-container"
    mocker.patch("transcribe_api.api.routes_dictation.get_settings", return_value=mock_settings)

    if direct_sdk_access:
        mocker.patch(
            "transcribe_api.api.routes_dictation.generate_blob_download_url",
            return_value="https://storage.example.com/doc?sas=token",
        )

    return saved_transcription


def _assert_no_pii_in_logs(caplog):
    # Include hmcts_azure_auth.dependencies — that logger now has an email-redaction
    # filter (applied by utils/dependencies.py at import time) so it no longer emits
    # raw email addresses to any handler.  Including it here verifies the filter is
    # effective end-to-end; omitting it would leave role-check denials untested.
    our_records = [
        r for r in caplog.records
        if r.name.startswith(("transcribe_api.", "hmcts_azure_auth."))
    ]
    all_log_text = " ".join(r.getMessage() for r in our_records)
    for sentinel in _PII_SENTINELS:
        assert sentinel not in all_log_text, (
            f"PII sentinel '{sentinel}' must not appear in any log record from app/api loggers"
        )


def test_submission_does_not_log_pii(client, as_user, mocker, caplog):
    """PII strings from the request body must not appear in any log record."""
    user = _make_user(roles=["Judge"])
    as_user(user)
    _patch_submission_deps(mocker)

    with caplog.at_level(logging.DEBUG):
        response = client.post("/api/live-transcription/submission", json=_MINIMAL_BODY)

    assert response.status_code == 200, (
        f"Expected 200 so log assertions are non-vacuous, got {response.status_code}: {response.text}"
    )
    _assert_no_pii_in_logs(caplog)


def test_the_submissions_new_job_is_saved_without_an_ownership_lookup(client, as_user, mocker):
    """Its ID is the server's (a new job of the transcription just made), so the SEC-1
    owner check, a locking read, has nothing to guard."""
    as_user(_make_user(roles=["Judge"]))
    _patch_submission_deps(mocker)
    save = mocker.patch("transcribe_api.api.routes_dictation.save_transcription_job")

    assert client.post("/api/live-transcription/submission", json=_MINIMAL_BODY).status_code == 200
    assert save.call_args.kwargs == {"check_owner": False}


def test_submission_does_not_log_pii_sdk_branch(client, as_user, mocker, caplog):
    """PII must not appear in logs when DIRECT_SDK_ACCESS=True (the SDK download-URL branch)."""
    user = _make_user(roles=["Judge"])
    as_user(user)
    _patch_submission_deps(mocker, direct_sdk_access=True)

    with caplog.at_level(logging.DEBUG):
        response = client.post("/api/live-transcription/submission", json=_MINIMAL_BODY)

    assert response.status_code == 200, (
        f"Expected 200 so log assertions are non-vacuous, got {response.status_code}: {response.text}"
    )
    _assert_no_pii_in_logs(caplog)


def test_hmcts_azure_auth_email_filter(caplog):
    """_RedactEmailFilter must be attached by the module-level loop to every hmcts_azure_auth.* logger.

    Observed in production: 'JWT verification passed for user: x@justice.gov.uk',
    'Role check passed for user x@justice.gov.uk', 'Authentication validated — email=...'
    all reached Application Insights unredacted because Python logging filters do NOT
    propagate from a parent logger to child loggers — hmcts_azure_auth.dependencies was
    the only logger covered, while hmcts_azure_auth.jwt, .roles, .auth etc. were not.

    The loop runs when the module is first imported, so the test emits through the loggers
    as that import left them. This proves the PRODUCTION code path attaches the filter —
    not a manual addFilter call in the test — so a regression in the loop would be caught.
    """
    import transcribe_api.domain.auth.dependencies_dictation  # noqa: F401 - importing it runs the loop

    # Synthetic addresses — not real people's data.
    # Cover local parts beyond [a-z0-9._%+-]: RFC 5322 permits ! # $ % & ' * + / = ?
    # ^ _ ` { | } ~ and '.'. These should still be redacted.
    sentinels = [
        "sentinel@example.test",
        "o'brien@example.test",
        "foo!bar@example.test",
        "a.b#c$d%e&f@example.test",
        "user+tag@example.test",
    ]
    # One message through each of the three sub-loggers that emitted PII in the live incident,
    # and one through easy_auth, which only the loop's scan of existing loggers reaches. Each
    # holds every sentinel address, so every RFC 5322 local-part variant is exercised at once;
    # comparing the exact text catches an address only partly redacted, such as o'[redacted].
    sentinel_msg = " and ".join(sentinels)
    redacted = " and ".join("[redacted]" for _ in sentinels)
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("hmcts_azure_auth.dependencies").info(
            "Found existing user: %s", sentinel_msg
        )
        logging.getLogger("hmcts_azure_auth.jwt").info(
            "JWT verification passed for user: %s", sentinel_msg
        )
        logging.getLogger("hmcts_azure_auth.roles").info(
            "Role check passed for user %s (roles=['Judge'])", sentinel_msg
        )
        logging.getLogger("hmcts_azure_auth.easy_auth").debug(
            "Easy Auth identity resolved: user_id=%s email=%s", "oid-1", sentinel_msg
        )

    assert [(r.name, r.getMessage()) for r in caplog.records if r.name.startswith("hmcts_azure_auth.")] == [
        ("hmcts_azure_auth.dependencies", f"Found existing user: {redacted}"),
        ("hmcts_azure_auth.jwt", f"JWT verification passed for user: {redacted}"),
        ("hmcts_azure_auth.roles", f"Role check passed for user {redacted} (roles=['Judge'])"),
        ("hmcts_azure_auth.easy_auth", f"Easy Auth identity resolved: user_id=oid-1 email={redacted}"),
    ]


def test_submission_logs_submission_id_and_user_id(client, as_user, mocker, caplog):
    """The endpoint must emit audit-safe identifiers so submissions are traceable."""
    user = _make_user(roles=["Judge"])
    as_user(user)
    _patch_submission_deps(mocker)

    with caplog.at_level(logging.INFO):
        response = client.post("/api/live-transcription/submission", json=_MINIMAL_BODY)

    assert response.status_code == 200, f"Expected 200, got {response.status_code}: {response.text}"

    our_records = [r for r in caplog.records if r.name.startswith("transcribe_api.")]
    all_log_text = " ".join(r.getMessage() for r in our_records)
    assert "submission_id=" in all_log_text, "Expected submission_id= in application logs"
    assert "user_id=" in all_log_text, "Expected user_id= in application logs"


# DIAAT-205: the same sentinels must not reach any exported telemetry (spans, logs,
# lifecycle events, metrics), not just log records captured by caplog.


@pytest.mark.parametrize("direct_sdk_access", [False, True])
def test_submission_exports_no_pii_in_telemetry(app, client, as_user, mocker, direct_sdk_access):
    from hmcts_otel.fastapi import instrument_fastapi
    from hmcts_otel.testing import capture_telemetry

    user = _make_user(roles=["Judge"])
    as_user(user)
    _patch_submission_deps(mocker, direct_sdk_access=direct_sdk_access)

    with capture_telemetry() as telemetry:
        # Instrument inside the capture so request spans go to the capture's provider
        # (instrumentation binds to the provider active when it is applied).
        instrument_fastapi(app)
        response = client.post("/api/live-transcription/submission", json=_MINIMAL_BODY)
        assert response.status_code == 200, response.text
        server_spans = [s for s in telemetry.finished_spans() if s.kind.name == "SERVER"]
        assert server_spans, "no request span captured: the span check would be vacuous"
        telemetry.assert_no_prohibited_content(*_PII_SENTINELS)
