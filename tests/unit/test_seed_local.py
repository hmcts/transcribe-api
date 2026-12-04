"""tests/data/seed_local.py: what it refuses, the personas it creates, and a full seed of a migrated database."""

import os
from contextlib import suppress
from uuid import uuid4

import pytest
from azure.core.exceptions import ResourceNotFoundError
from azure.storage.blob import BlobServiceClient
from sqlmodel import Session, select

from tests.data import seed_local
from tests.unit.recording.blob_stores import AZURITE_ACCOUNT, AZURITE_KEY, storage_settings

CONTRACT_PERSONAS = {
    "judge-et": ([("ET", "Judge")], False),
    "judge-iac": ([("IAC", "Judge")], False),
    "multi": ([("ET", "Judge"), ("IAC", "JurisdictionAdministrator")], False),
    "many": (
        [("IAC", "Judge"), ("ET", "Judge"), ("ET", "LegalTextManager"), ("SSCS", "JurisdictionAdministrator")],
        False,
    ),
    "jadmin-iac": ([("IAC", "JurisdictionAdministrator")], False),
    "jadmin-et": ([("ET", "JurisdictionAdministrator")], False),
    "legal-iac": ([("IAC", "LegalTextManager")], False),
    "jsuper": ([(None, "JurisdictionSuperAdministrator")], False),
    "sysadmin": ([], True),
    "no-role": ([], False),
}
DEMO_SCENARIOS = ["baseline", "clean", "corrected", "failed", "needs_review", "running"]


def _clear_settings_caches():
    from transcribe_api.runtime import settings_dictation, settings_recording

    settings_dictation.get_settings.cache_clear()
    settings_recording.get_settings.cache_clear()


def _connection_string(
    account: str = AZURITE_ACCOUNT, endpoint: str = "http://127.0.0.1:10000/devstoreaccount1"
) -> str:
    return f"DefaultEndpointsProtocol=http;AccountName={account};AccountKey={AZURITE_KEY};BlobEndpoint={endpoint};"


def _container_names() -> list[str]:
    from transcribe_api.runtime import settings_dictation, settings_recording

    return [
        settings_recording.get_settings().AZURE_STORAGE_CONTAINER_NAME,
        settings_dictation.get_settings().AZURE_STORAGE_TRANSCRIPTION_CONTAINER,
    ]


@pytest.fixture
def azurite(azurite_connection_string, monkeypatch):
    """Azurite as the storage the settings name, with container names nothing has made yet."""
    audio, transcriptions = f"seed-audio-{uuid4().hex[:12]}", f"seed-text-{uuid4().hex[:12]}"
    monkeypatch.setenv("AZURE_STORAGE_TRANSCRIPTION_CONTAINER", transcriptions)
    storage_settings(monkeypatch, connection_string=azurite_connection_string, container=audio)
    with BlobServiceClient.from_connection_string(azurite_connection_string) as service:
        yield service
        for name in (audio, transcriptions):
            with suppress(ResourceNotFoundError):
                service.delete_container(name)
    _clear_settings_caches()


def test_refuses_outside_local_mode_without_connecting(monkeypatch, capsys):
    monkeypatch.setattr(seed_local, "create_engine", lambda *a, **k: pytest.fail("must not connect"))
    monkeypatch.setenv("ENVIRONMENT", "production")

    assert seed_local.main() == 1
    assert "ENVIRONMENT is not local" in capsys.readouterr().out


@pytest.mark.parametrize(
    "url",
    [
        "postgresql://user:secret@prod-db.postgres.database.azure.com:5432/transcribe",
        "postgresql://user:secret@10.0.0.5:5432/transcribe",
        "postgresql://user:secret@localhost/db?host=shared-db",
    ],
)
def test_refuses_a_database_that_is_not_the_developers_own_without_connecting(monkeypatch, capsys, url):
    monkeypatch.setattr(seed_local, "create_engine", lambda *a, **k: pytest.fail("must not connect"))
    monkeypatch.setenv("ENVIRONMENT", "local")
    monkeypatch.setenv("DATABASE_CONNECTION_STRING", url)
    _clear_settings_caches()

    assert seed_local.main() == 1
    out = capsys.readouterr().out
    assert "Refusing to run against DATABASE_CONNECTION_STRING" in out
    assert "secret" not in out


def test_the_personas_are_the_contracts():
    from transcribe_api.domain.auth.dev_personas import PERSONAS

    assert {name: (list(p.assignments), p.sysadmin) for name, p in PERSONAS.items()} == CONTRACT_PERSONAS
    assert {p.email for p in PERSONAS.values()} == {f"{name}@localhost.test" for name in CONTRACT_PERSONAS}
    assert len({p.azure_user_id for p in PERSONAS.values()}) == len(PERSONAS)


@pytest.mark.real_jurisdictions
def test_creates_the_personas_jurisdictions_users_and_assignments_and_is_idempotent(jurisdiction_db):
    from transcribe_api.domain.models_dictation import Jurisdiction, RoleAssignment, User

    with Session(jurisdiction_db) as session:
        first = seed_local.seed_personas(session)
        session.commit()
    with Session(jurisdiction_db) as session:
        second = seed_local.seed_personas(session)
        session.commit()
        jurisdictions = {j.code: j for j in session.exec(select(Jurisdiction)).all()}
        users = session.exec(select(User)).all()
        assignments = session.exec(select(RoleAssignment)).all()

    assert sorted(first["jurisdictions"]) == ["ET", "IAC", "SSCS"]
    assert len(first["users"]) == 10 and len(first["assignments"]) == 12
    assert second == {"jurisdictions": [], "users": [], "assignments": []}
    assert jurisdictions["ET"].name == "Employment Tribunal"
    assert jurisdictions["IAC"].name == "Immigration and Asylum Chamber" and jurisdictions["IAC"].enabled
    assert len(users) == 10 and len(assignments) == 12
    assert all(u.role is None and u.is_active for u in users)


@pytest.mark.real_jurisdictions
def test_leaves_an_existing_iac_and_existing_assignments_as_they_are(jurisdiction_db):
    from tests.unit.jurisdiction_fixtures import add_iac_as_migrated
    from transcribe_api.domain.models_dictation import Jurisdiction

    iac = add_iac_as_migrated(jurisdiction_db)
    with Session(jurisdiction_db) as session:
        seed_local.seed_personas(session)
        session.commit()
        row = session.exec(select(Jurisdiction).where(Jurisdiction.code == "IAC")).one()
    assert row.id == iac.id and row.settings == iac.settings


@pytest.mark.parametrize(
    ("connection_string", "reason"),
    [
        ("", "AZURE_STORAGE_CONNECTION_STRING is not set"),
        (
            _connection_string(account="sharedaccount", endpoint="https://sharedaccount.blob.core.windows.net"),
            "AZURE_STORAGE_CONNECTION_STRING is not Azurite's",
        ),
        (
            _connection_string(endpoint="http://azurite.shared.example.test:10000/devstoreaccount1"),
            "AZURE_STORAGE_CONNECTION_STRING is not on this machine",
        ),
        (
            _connection_string(endpoint="http://[::1:10000/devstoreaccount1"),
            "AZURE_STORAGE_CONNECTION_STRING is malformed",
        ),
        (
            _connection_string()
            + "ACCOUNTNAME=sharedaccount;BLOBENDPOINT=https://sharedaccount.blob.core.windows.net;",
            "AZURE_STORAGE_CONNECTION_STRING is not Azurite's",
        ),
        (
            _connection_string() + "blobendpoint=http://azurite.shared.example.test:10000/devstoreaccount1;",
            "AZURE_STORAGE_CONNECTION_STRING is not on this machine",
        ),
        (
            _connection_string(endpoint="http://azurite.shared.example.test\\@127.0.0.1:10000/devstoreaccount1"),
            "AZURE_STORAGE_CONNECTION_STRING is not on this machine",
        ),
        (_connection_string(), None),
        (_connection_string(endpoint="http://localhost:10000/devstoreaccount1"), None),
        (_connection_string(endpoint="http://[::1]:10000/devstoreaccount1"), None),
    ],
)
def test_demo_jobs_need_an_azurite_on_this_machine(monkeypatch, connection_string, reason):
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", connection_string)
    _clear_settings_caches()

    service, unavailable = seed_local.local_azurite()
    if service:
        service.close()

    assert (unavailable, service is None) == (reason, reason is not None)


def test_an_azurite_that_does_not_answer_leaves_the_demo_jobs_out(monkeypatch, unused_tcp_port):
    endpoint = f"http://127.0.0.1:{unused_tcp_port}/devstoreaccount1"
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", _connection_string(endpoint=endpoint))
    _clear_settings_caches()

    service, unavailable = seed_local.open_azurite()

    assert service is None and unavailable.startswith("Azurite is not answering")


def test_a_connection_string_the_storage_client_refuses_leaves_the_demo_jobs_out(monkeypatch):
    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", _connection_string() + "stray")
    _clear_settings_caches()

    assert seed_local.open_azurite() == (None, "AZURE_STORAGE_CONNECTION_STRING is malformed")


def test_creates_the_containers_the_api_expects_once(azurite):
    names = _container_names()

    assert seed_local.create_containers(azurite) == names
    assert seed_local.create_containers(azurite) == []
    assert all(azurite.get_container_client(name).exists() for name in names)


def test_opening_azurite_makes_its_containers(azurite, azurite_connection_string, monkeypatch, capsys):
    # Testcontainers' Azurite is not on localhost on every CI host.
    client = BlobServiceClient.from_connection_string(azurite_connection_string)
    monkeypatch.setattr(seed_local, "local_azurite", lambda: (client, None))

    service, unavailable = seed_local.open_azurite()

    assert unavailable is None
    with service:
        assert all(service.get_container_client(name).exists() for name in _container_names())
    assert "storage containers: seed-audio-" in capsys.readouterr().out


@pytest.mark.real_jurisdictions
def test_seeds_a_freshly_migrated_database_and_replaces_its_demo_jobs_when_run_again(fresh_postgres, azurite):
    """Run against every migration: a migration that breaks the seed fails here, before it is pushed."""
    from transcribe_api.domain.auth.dev_personas import PERSONAS
    from transcribe_api.domain.models_dictation import Jurisdiction, RoleAssignment, User
    from transcribe_api.domain.models_recording import SpeechBatchJob

    seed_local.create_containers(azurite)
    audio = azurite.get_container_client(_container_names()[0])
    first_personas, first_jobs = seed_local.seed(fresh_postgres, audio=audio)
    second_personas, second_jobs = seed_local.seed(fresh_postgres, audio=audio)

    with Session(fresh_postgres) as session:
        owner = session.exec(select(User).where(User.azure_user_id == PERSONAS["judge-iac"].azure_user_id)).one()
        iac = session.exec(select(Jurisdiction).where(Jurisdiction.code == "IAC")).one()
        users = session.exec(select(User)).all()
        assignments = session.exec(select(RoleAssignment)).all()
        jobs = session.exec(select(SpeechBatchJob)).all()

    assert len(first_personas["users"]) == 10 and len(first_personas["assignments"]) == 12
    assert second_personas == {"jurisdictions": [], "users": [], "assignments": []}
    assert len(users) == 10 and len(assignments) == 12

    assert {job.id for job in jobs} == {job.id for job in second_jobs}
    assert sorted(job.metadata_["seed_scenario"] for job in jobs) == DEMO_SCENARIOS
    assert all(job.user_id == owner.id and job.jurisdiction_id == iac.id for job in jobs)
    assert all(audio.get_blob_client(job.audio_blob_path).get_blob_properties().size > 0 for job in second_jobs)
    assert not any(audio.get_blob_client(job.audio_blob_path).exists() for job in first_jobs)


@pytest.mark.real_jurisdictions
def test_seeds_only_the_personas_without_demo_jobs(fresh_postgres):
    from transcribe_api.domain.models_recording import SpeechBatchJob

    created, jobs = seed_local.seed(fresh_postgres, audio=None)

    with Session(fresh_postgres) as session:
        assert session.exec(select(SpeechBatchJob)).all() == []
    assert len(created["users"]) == 10 and jobs == []


@pytest.mark.real_jurisdictions
def test_the_script_seeds_the_personas_and_says_why_there_are_no_demo_jobs(fresh_postgres, monkeypatch, capsys):
    monkeypatch.setenv("ENVIRONMENT", "local")
    monkeypatch.setenv("DATABASE_CONNECTION_STRING", os.environ["TEST_POSTGRES_URL"])
    _clear_settings_caches()

    assert seed_local.main() == 0

    out = capsys.readouterr().out
    assert "demo jobs: not seeded, AZURE_STORAGE_CONNECTION_STRING is not set" in out
    assert "docker compose up -d" in out and "Personas: judge-et" in out
