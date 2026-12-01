"""Unit tests for API routes."""

import asyncio
import sys
import time
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.unit.async_upload_helpers import tone
from transcribe_api.api.app import create_app
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.models_recording import JobStatus, SpeechBatchJob, User
from transcribe_api.runtime.settings_recording import get_settings

_TEST_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_MISSING_SEGMENT = f"seg_{'0' * 32}"

# Real (tiny) audio: every upload is checked from its header before anything else, whatever the flag.
_MP3 = tone(".mp3", 1)
_M4A = tone(".m4a", 1)


def _sid(job: SpeechBatchJob, index: int = 0) -> str:
    from transcribe_api.api.routes_recording import _entries_with_ids

    return _entries_with_ids(job)[index]["id"]


def _make_job(
    status: JobStatus = JobStatus.PENDING,
    user_id: uuid.UUID | None = _TEST_USER_ID,
) -> SpeechBatchJob:
    from datetime import UTC, datetime

    job = SpeechBatchJob(
        id=uuid.uuid4(),
        caller_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        user_id=user_id,
        audio_url="https://storage.example.com/audio.wav?sig=token",
        locale="en-GB",
        status=status,
        metadata_={},
        dialogue_entries=[],
    )
    job.created_datetime = datetime(2026, 1, 1, tzinfo=UTC)
    return job


@pytest.fixture
def client():
    app = create_app()
    return TestClient(app)


def _make_user() -> User:
    from datetime import UTC, datetime

    return User(
        id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        azure_user_id="test-azure-user",
        email="test@example.com",
        role="Judge",
        created_datetime=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def as_current_user(client):
    from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
    from transcribe_api.domain.auth.dependencies_recording import get_current_user

    user = _make_user()
    current_user = AuthenticatedUser(db_user=user, ctx=Context("IAC", "Judge"))
    app = client.app
    app.dependency_overrides[get_current_user] = lambda: current_user
    yield current_user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def as_sysadmin_only(client):
    """A SystemAdministrator who has chosen no context (system pages only)."""
    from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
    from transcribe_api.domain.auth.dependencies_recording import get_current_user

    current_user = AuthenticatedUser(db_user=_make_user(), ctx=None, sysadmin=True)
    client.app.dependency_overrides[get_current_user] = lambda: current_user
    yield current_user
    client.app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture
def as_admin_user(client):
    from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
    from transcribe_api.domain.auth.dependencies_recording import get_current_user

    user = _make_user()
    # A SystemAdministrator who is also acting as a Judge: the Entra role adds nothing over their own recordings.
    current_user = AuthenticatedUser(db_user=user, ctx=Context("IAC", "Judge"), sysadmin=True)
    app = client.app
    app.dependency_overrides[get_current_user] = lambda: current_user
    yield current_user
    app.dependency_overrides.pop(get_current_user, None)


class TestHealth:
    def test_returns_ok(self, client):
        response = client.get("/api/v1/health")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"

    def test_no_auth_required(self, client):
        response = client.get("/api/v1/health")
        assert response.status_code == 200


class TestVersion:
    def test_returns_local_version_without_a_build(self, client, monkeypatch, tmp_path):
        self._reload_version(monkeypatch, tmp_path, app_version=None, build_version=None)
        response = client.get("/api/v1/version")
        assert response.status_code == 200
        assert response.json() == {"version": "0.0.999"}

    def test_returns_baked_build_version(self, client, monkeypatch, tmp_path):
        self._reload_version(monkeypatch, tmp_path, app_version=None, build_version="1112c85\n")
        assert client.get("/api/v1/version").json() == {"version": "1112c85"}

    def test_app_version_overrides_build_version(self, client, monkeypatch, tmp_path):
        self._reload_version(monkeypatch, tmp_path, app_version="1.2.3", build_version="1112c85")
        assert client.get("/api/v1/version").json() == {"version": "1.2.3"}

    def test_matches_health_version(self, client):
        assert client.get("/api/v1/version").json()["version"] == client.get("/api/health").json()["version"]

    def test_no_auth_required(self, client):
        response = client.get("/api/v1/version")
        assert response.status_code == 200

    @staticmethod
    def _reload_version(monkeypatch, tmp_path, *, app_version, build_version):
        from transcribe_api.api import routes_recording
        from transcribe_api.runtime import version

        build_file = tmp_path / "BUILD_VERSION"
        if build_version is not None:
            build_file.write_text(build_version)
        monkeypatch.setattr(version, "BUILD_VERSION_FILE", build_file)
        if app_version is None:
            monkeypatch.delenv("APP_VERSION", raising=False)
        else:
            monkeypatch.setenv("APP_VERSION", app_version)
        monkeypatch.setattr(routes_recording, "APP_VERSION", version.read_version())


def _patch_normalize(mocker, wav_bytes=b"WAVDATA"):
    """Stand in for ffmpeg: record each input, write wav_bytes to the output path."""

    async def fake(input_path, output_path):
        fake.inputs.append((input_path.suffix, input_path.read_bytes()))
        output_path.write_bytes(wav_bytes)

    fake.inputs = []
    mocker.patch("transcribe_api.api.routes_recording.normalize_to_wav", new=fake)
    return fake


class TestUploadAudio:
    def _mock_blob_manager(self, mocker, *, upload_ok=True, blob_url="https://x/y.wav"):
        manager = mocker.AsyncMock()
        manager.create_blob_from_bytes = mocker.AsyncMock(return_value=upload_ok)
        # The WAV is streamed from its temp file; capture the bytes before the
        # temp directory is removed.
        manager.stored = {}

        async def from_file(path, blob_name, *args, **kwargs):
            manager.stored[blob_name] = path.read_bytes()
            return upload_ok

        manager.create_blob_from_file = mocker.AsyncMock(side_effect=from_file)
        manager.build_blob_url = mocker.Mock(return_value=blob_url)
        manager.__aenter__ = mocker.AsyncMock(return_value=manager)
        manager.__aexit__ = mocker.AsyncMock(return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager", return_value=manager)
        return manager

    def _mock_normalize(self, mocker, wav_bytes=b"WAVDATA"):
        """Patch out the ffmpeg transcode so uploads never touch real ffmpeg."""
        return _patch_normalize(mocker, wav_bytes)

    def test_returns_201_with_audio_url(self, client, as_current_user, mocker):
        self._mock_blob_manager(mocker)
        self._mock_normalize(mocker)

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 201
        body = response.json()
        assert body["audio_url"] == "https://x/y.wav"
        # Stored object is the transcoded WAV, keeping the sanitised stem.
        assert body["blob_name"].endswith("hearing.wav")

    def test_stores_normalized_wav_bytes(self, client, as_current_user, mocker):
        manager = self._mock_blob_manager(mocker)
        self._mock_normalize(mocker, wav_bytes=b"WAVDATA")

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 201
        # Streamed from disk, never buffered as bytes.
        manager.create_blob_from_bytes.assert_not_called()
        assert list(manager.stored.values()) == [b"WAVDATA"]
        assert list(manager.stored) == [response.json()["blob_name"]]

    def test_transcodes_the_upload_from_a_file_with_its_extension(self, client, as_current_user, mocker):
        self._mock_blob_manager(mocker)
        normalize = self._mock_normalize(mocker)

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.M4A", _M4A, "audio/mp4")},
        )
        assert response.status_code == 201
        assert normalize.inputs == [(".m4a", _M4A)]

    def test_returns_413_when_upload_exceeds_the_cap(self, client, as_current_user, mocker):
        manager = self._mock_blob_manager(mocker)
        normalize = self._mock_normalize(mocker)
        mocker.patch.object(get_settings(), "MAX_UPLOAD_BYTES", 10)
        mocker.patch("transcribe_api.api.routes_recording._UPLOAD_CHUNK_BYTES", 4)

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", b"x" * 11, "audio/mpeg")},
        )
        assert response.status_code == 413
        assert normalize.inputs == []
        manager.create_blob_from_file.assert_not_called()

    def test_writes_the_upload_with_an_async_file_api(self, client, as_current_user, mocker):
        """Up to 1 GiB is written per upload: the writes must not block the event loop."""
        import aiofiles

        from transcribe_api.api import routes_recording

        self._mock_blob_manager(mocker)
        normalize = self._mock_normalize(mocker)
        opened = mocker.patch.object(routes_recording.aiofiles, "open", wraps=aiofiles.open)

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 201
        assert opened.call_args.args[1] == "wb"
        assert normalize.inputs == [(".mp3", _MP3)]

    def test_returns_503_when_ffmpeg_is_not_installed(self, client, as_current_user, mocker):
        manager = self._mock_blob_manager(mocker)
        mocker.patch(
            "transcribe_api.api.routes_recording.normalize_to_wav",
            new=mocker.AsyncMock(side_effect=FileNotFoundError(2, "No such file or directory", "ffmpeg")),
        )

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 503
        assert "audio conversion is unavailable" in response.json()["detail"].lower()
        manager.create_blob_from_file.assert_not_called()
        manager.create_blob_from_bytes.assert_not_called()

    def test_returns_422_when_audio_cannot_be_decoded(self, client, as_current_user, mocker):
        from transcribe_api.stt.preprocessing import AudioDecodeError

        manager = self._mock_blob_manager(mocker)
        mocker.patch(
            "transcribe_api.api.routes_recording.normalize_to_wav",
            new=mocker.AsyncMock(side_effect=AudioDecodeError("bad")),
        )

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 422
        # No blob is stored for an undecodable upload — no doomed job is created.
        manager.create_blob_from_file.assert_not_called()
        manager.create_blob_from_bytes.assert_not_called()

    def test_rejects_unsupported_extension(self, client, as_current_user):
        response = client.post(
            "/api/v1/uploads",
            files={"file": ("notes.txt", b"hello", "text/plain")},
        )
        assert response.status_code == 422

    def test_returns_502_when_storage_upload_fails(self, client, as_current_user, mocker):
        self._mock_blob_manager(mocker, upload_ok=False)
        self._mock_normalize(mocker)

        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 502

    def test_requires_auth(self, client):
        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code in (401, 422)


class TestUploadAudioLocalBackend:
    @pytest.fixture(autouse=True)
    def local_backend(self, tmp_path, monkeypatch):
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        monkeypatch.setenv("LOCAL_AUDIO_BASE_URL", "https://abc123.ngrok-free.app")
        get_settings.cache_clear()
        yield
        get_settings.cache_clear()

    def test_stores_locally_and_returns_tunnel_url(self, client, as_current_user, mocker):
        _patch_normalize(mocker, b"WAVDATA")
        response = client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )
        assert response.status_code == 201
        body = response.json()
        assert body["audio_url"].startswith("https://abc123.ngrok-free.app/api/v1/local-audio/")

        # The URL is signed: the tunnel can fetch it with no bearer token.
        assert "?expires=" in body["audio_url"] and "&sig=" in body["audio_url"]
        get_response = client.get(body["audio_url"].replace("https://abc123.ngrok-free.app", ""))
        assert get_response.status_code == 200
        # The stored/served bytes are the transcoded WAV, not the raw upload.
        assert get_response.content == b"WAVDATA"

    def test_never_touches_azure_blob_manager(self, client, as_current_user, mocker):
        blob_manager_cls = mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager")
        _patch_normalize(mocker, b"WAVDATA")

        client.post(
            "/api/v1/uploads",
            files={"file": ("hearing.mp3", _MP3, "audio/mpeg")},
        )

        blob_manager_cls.assert_not_called()


class TestLocalAudio:
    """The one route with no bearer token (Azure Speech cannot send ours): its URL is signed and
    expires (DIAAT-376), and it 404s unless the local backend is on."""

    @pytest.fixture
    def local_backend(self, tmp_path, monkeypatch):
        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        monkeypatch.setenv("LOCAL_AUDIO_BASE_URL", "https://abc123.ngrok-free.app")
        get_settings.cache_clear()
        yield tmp_path
        get_settings.cache_clear()

    def _signed(self, blob_name):
        from transcribe_api.stt import local_storage

        local_storage.save(b"WAVDATA", blob_name)
        return local_storage.build_url(blob_name).replace("https://abc123.ngrok-free.app", "")

    def test_404_when_backend_is_not_local(self, client):
        response = client.get("/api/v1/local-audio/uploads/x/hearing.wav")
        assert response.status_code == 404

    def test_404_when_backend_is_not_local_even_with_a_signature(self, client, local_backend, monkeypatch):
        url = self._signed("uploads/x/hearing.wav")
        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "azure")
        get_settings.cache_clear()
        assert client.get(url).status_code == 404

    def test_serves_the_file_with_a_valid_signature_and_needs_no_bearer_token(self, client, local_backend):
        response = client.get(self._signed("uploads/x/hearing.wav"))
        assert response.status_code == 200
        assert response.content == b"WAVDATA"

    def test_404_without_a_signature(self, client, local_backend):
        self._signed("uploads/x/hearing.wav")
        assert client.get("/api/v1/local-audio/uploads/x/hearing.wav").status_code == 404

    def test_404_for_a_wrong_signature_or_another_files_signature(self, client, local_backend):
        from transcribe_api.stt import local_storage

        url = self._signed("uploads/x/hearing.wav")
        path, _, query = url.partition("?")
        assert client.get(f"{path}?{query[:-4]}0000").status_code == 404
        local_storage.save(b"OTHER", "uploads/x/other.wav")
        assert client.get(f"/api/v1/local-audio/uploads/x/other.wav?{query}").status_code == 404

    def test_404_not_500_for_a_signature_with_non_ascii_characters(self, client, local_backend):
        """Review finding S-low (d): ``hmac.compare_digest`` raises TypeError for a non-ASCII str."""
        from transcribe_api.stt import local_storage

        url = self._signed("uploads/x/hearing.wav")
        path, _, query = url.partition("?")
        expires = query.split("&")[0]
        assert client.get(f"{path}?{expires}&sig=%C3%A9%E2%82%AC%F0%9F%98%80").status_code == 404
        assert client.get(f"{path}?{expires}&sig=%ED%B2%80").status_code == 404  # a lone surrogate
        assert local_storage.signature_is_valid("uploads/x/hearing.wav", int(time.time()) + 60, "é€") is False

    def test_404_when_the_url_has_expired(self, client, local_backend):
        from transcribe_api.stt import local_storage

        local_storage.save(b"WAVDATA", "uploads/x/hearing.wav")
        expired = int(time.time()) - 10
        sig = local_storage.sign("uploads/x/hearing.wav", expired)
        assert client.get(f"/api/v1/local-audio/uploads/x/hearing.wav?expires={expired}&sig={sig}").status_code == 404

    def test_404_for_path_traversal_even_when_signed(self, client, local_backend):
        from transcribe_api.stt import local_storage

        expires = int(time.time()) + 60
        sig = local_storage.sign("../../etc/passwd", expires)
        response = client.get(f"/api/v1/local-audio/../../etc/passwd?expires={expires}&sig={sig}")
        assert response.status_code == 404

    def test_404_for_path_traversal(self, local_backend, client):
        response = client.get("/api/v1/local-audio/../../etc/passwd")
        assert response.status_code == 404

    def test_the_signature_is_not_the_token_key_and_changes_with_it(self, local_backend, monkeypatch):
        from transcribe_api.stt import local_storage

        before = local_storage.sign("uploads/x/hearing.wav", 4102444800)
        monkeypatch.setenv("APP_JWT_SIGNING_KEY", "another-signing-key-0123456789abcdefghij")
        from transcribe_api.runtime import settings_dictation

        settings_dictation.get_settings.cache_clear()
        assert local_storage.sign("uploads/x/hearing.wav", 4102444800) != before


class TestGetJobAudio:
    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.get(f"/api/v1/jobs/{uuid.uuid4()}/audio")
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job()
        job.user_id = uuid.uuid4()
        job.audio_blob_path = "uploads/x/hearing.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        response = client.get(f"/api/v1/jobs/{job.id}/audio")
        assert response.status_code == 404

    def test_returns_404_when_job_has_no_blob_path(self, client, as_current_user, mocker):
        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = None
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        response = client.get(f"/api/v1/jobs/{job.id}/audio")
        assert response.status_code == 404

    def test_streams_full_content_from_local_backend(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/hearing.wav"
        local_storage.save(b"fake-audio-bytes", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}/audio")
        get_settings.cache_clear()

        assert response.status_code == 200
        assert response.content == b"fake-audio-bytes"
        assert response.headers["accept-ranges"] == "bytes"
        assert response.headers["content-length"] == "16"

    def test_streams_partial_range_from_local_backend(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/hearing.wav"
        local_storage.save(b"0123456789", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}/audio", headers={"Range": "bytes=2-4"})
        get_settings.cache_clear()

        assert response.status_code == 206
        assert response.content == b"234"
        assert response.headers["content-range"] == "bytes 2-4/10"
        assert response.headers["content-length"] == "3"

    def test_returns_404_when_local_file_missing(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = "uploads/x/missing.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}/audio")
        get_settings.cache_clear()

        assert response.status_code == 404

    def test_supports_suffix_range_for_the_last_n_bytes(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/hearing.wav"
        local_storage.save(b"0123456789", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        # "bytes=-3" means "the last 3 bytes", not "bytes 0 to 3".
        response = client.get(f"/api/v1/jobs/{job.id}/audio", headers={"Range": "bytes=-3"})
        get_settings.cache_clear()

        assert response.status_code == 206
        assert response.content == b"789"
        assert response.headers["content-range"] == "bytes 7-9/10"

    def test_returns_416_for_a_malformed_range_header(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/hearing.wav"
        local_storage.save(b"0123456789", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        # Multi-range requests aren't supported; this must not be silently
        # misinterpreted as the first sub-range.
        response = client.get(f"/api/v1/jobs/{job.id}/audio", headers={"Range": "bytes=0-1,2-3"})
        get_settings.cache_clear()

        assert response.status_code == 416
        assert response.headers["content-range"] == "bytes */10"

    def test_returns_416_for_an_out_of_bounds_range(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/hearing.wav"
        local_storage.save(b"0123456789", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}/audio", headers={"Range": "bytes=20-30"})
        get_settings.cache_clear()

        assert response.status_code == 416
        assert response.headers["content-range"] == "bytes */10"

    def test_returns_200_with_empty_body_for_a_zero_byte_file(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/empty.wav"
        local_storage.save(b"", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}/audio")
        get_settings.cache_clear()

        assert response.status_code == 200
        assert response.content == b""
        assert response.headers["content-length"] == "0"

    def test_returns_416_for_a_range_request_against_a_zero_byte_file(
        self, client, as_current_user, mocker, tmp_path, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings
        from transcribe_api.stt import local_storage

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        blob_name = "uploads/x/empty.wav"
        local_storage.save(b"", blob_name)

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = blob_name
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}/audio", headers={"Range": "bytes=0-9"})
        get_settings.cache_clear()

        assert response.status_code == 416
        assert response.headers["content-range"] == "bytes */0"

    def test_streams_partial_range_from_azure_backend(self, client, as_current_user, mocker):
        async def achunks(chunks):
            for c in chunks:
                yield c

        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = "uploads/x/hearing.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        manager = mocker.AsyncMock()
        manager.get_blob_size = mocker.AsyncMock(return_value=100)
        manager.stream_blob_range = mocker.MagicMock(return_value=achunks([b"partial-", b"bytes"]))
        manager.close = mocker.AsyncMock()
        manager.__aenter__ = mocker.AsyncMock(return_value=manager)
        manager.__aexit__ = mocker.AsyncMock(return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager", return_value=manager)

        response = client.get(f"/api/v1/jobs/{job.id}/audio", headers={"Range": "bytes=10-30"})

        assert response.status_code == 206
        assert response.content == b"partial-bytes"
        assert response.headers["content-range"] == "bytes 10-30/100"
        manager.stream_blob_range.assert_called_once_with("uploads/x/hearing.wav", 10, 21)
        # One manager for the size lookup, one held open for the stream.
        assert manager.__aexit__.await_count == 2

    def test_returns_404_when_azure_blob_missing(self, client, as_current_user, mocker):
        job = _make_job()
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_blob_path = "uploads/x/missing.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        manager = mocker.AsyncMock()
        manager.get_blob_size = mocker.AsyncMock(return_value=None)
        manager.__aenter__ = mocker.AsyncMock(return_value=manager)
        manager.__aexit__ = mocker.AsyncMock(return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager", return_value=manager)

        response = client.get(f"/api/v1/jobs/{job.id}/audio")

        assert response.status_code == 404


async def _asgi_get_audio(
    app, job_id, *, range_header: str | None = None, disconnect_after_first_chunk=False, slow_client=False
) -> list[dict]:
    """Drive GET /jobs/{id}/audio through the ASGI app the way uvicorn does.

    TestClient can't model a client going away partway through a body, which
    is what a browser's audio player does with most of its range requests.
    ASGI spec 2.3 (what uvicorn's HTTP protocols report) is the path where
    Starlette watches receive() for http.disconnect and cancels the stream.
    Like uvicorn, send() is a silent no-op once the client has gone.
    """
    disconnected = asyncio.Event()
    request_delivered = False
    messages: list[dict] = []
    headers = [(b"host", b"testserver")]
    if range_header:
        headers.append((b"range", range_header.encode()))
    path = f"/api/v1/jobs/{job_id}/audio"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": headers,
        "client": ("testclient", 50000),
        "server": ("testserver", 80),
    }

    async def receive():
        nonlocal request_delivered
        if not request_delivered:
            request_delivered = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnected.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if disconnected.is_set():
            return
        messages.append(message)
        if disconnect_after_first_chunk and message["type"] == "http.response.body" and message.get("body"):
            disconnected.set()
            if slow_client:
                # The first chunk is still being written out when the client
                # goes, so the app is blocked handing over the next one.
                await asyncio.sleep(0.05)

    await app(scope, receive, send)
    return messages


@contextmanager
def _no_gc_asyncgen_cleanup():
    """Stop asyncio closing abandoned async generators when they're collected.

    Otherwise a stream left suspended by a disconnect may still get closed by
    the garbage collector, by luck of timing; cleanup must not depend on it.
    Must be entered inside the running test coroutine: the event loop installs
    its own hooks when it starts running, replacing any set before that (e.g.
    by a fixture). Yields the replacement finalizer so a test can check it's
    still the active one.
    """
    old_hooks = sys.get_asyncgen_hooks()
    abandoned = []
    finalizer = abandoned.append
    sys.set_asyncgen_hooks(firstiter=old_hooks.firstiter, finalizer=finalizer)
    try:
        yield finalizer
    finally:
        sys.set_asyncgen_hooks(*old_hooks)


class TestGetJobAudioClosesBlobClients:
    """GET /jobs/{id}/audio closes its blob clients and credential however the stream ends.

    In AAT the pod logged aiohttp "Unclosed client session" / "Unclosed
    connector" (to the storage account) after the browser's audio player
    made range requests that each returned 206.
    """

    @pytest.fixture
    def job(self, mocker):
        job = _make_job()
        job.audio_blob_path = "uploads/x/hearing.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        return job

    @pytest.mark.asyncio
    async def test_after_a_full_206_stream(self, client, as_current_user, job, fake_blob_storage):
        last = fake_blob_storage.size - 1
        messages = await _asgi_get_audio(client.app, job.id, range_header=f"bytes=0-{last}")

        assert messages[0]["status"] == 206
        assert b"".join(m.get("body", b"") for m in messages[1:]) == b"".join(fake_blob_storage.chunks)
        assert fake_blob_storage.service_clients
        assert fake_blob_storage.credentials
        assert fake_blob_storage.all_closed

    @pytest.mark.asyncio
    async def test_when_the_client_disconnects_mid_read(self, client, as_current_user, job, fake_blob_storage):
        fake_blob_storage.stall_after = 1

        with _no_gc_asyncgen_cleanup() as gc_finalizer:
            messages = await _asgi_get_audio(
                client.app, job.id, range_header="bytes=0-", disconnect_after_first_chunk=True
            )
            assert sys.get_asyncgen_hooks().finalizer is gc_finalizer

        assert messages[0]["status"] == 206
        assert fake_blob_storage.service_clients
        assert fake_blob_storage.credentials
        assert fake_blob_storage.all_closed

    @pytest.mark.asyncio
    async def test_when_the_client_disconnects_while_a_chunk_is_being_sent(
        self, client, as_current_user, job, fake_blob_storage
    ):
        with _no_gc_asyncgen_cleanup() as gc_finalizer:
            messages = await _asgi_get_audio(
                client.app, job.id, range_header="bytes=0-", disconnect_after_first_chunk=True, slow_client=True
            )
            assert sys.get_asyncgen_hooks().finalizer is gc_finalizer

        assert messages[0]["status"] == 206
        assert fake_blob_storage.service_clients
        assert fake_blob_storage.credentials
        assert fake_blob_storage.all_closed


class TestSubmitJob:
    def test_returns_201_on_success(self, client, as_current_user, mocker):
        job = _make_job()
        mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=job,
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "metadata": {"transcription_id": "t-1", "user_id": "u-1"},
            },
        )
        assert response.status_code == 201
        assert "job_id" in response.json()

    def test_returns_existing_job_on_idempotency_hit(self, client, as_current_user, mocker):
        existing = _make_job(status=JobStatus.SUCCEEDED)
        existing.jurisdiction_id = IAC_JURISDICTION_ID  # this request's (DIAAT-334)
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user",
            return_value=existing,
        )

        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "idempotency_key": "my-key",
                "metadata": {"transcription_id": "t-1", "user_id": "u-1"},
            },
        )
        assert response.status_code == 201
        assert response.json()["status"] == "succeeded"

    def test_requires_auth(self, client):
        response = client.post(
            "/api/v1/jobs",
            json={"audio_url": "https://storage.example.com/audio.wav"},
        )
        assert response.status_code in (401, 422)

    @pytest.mark.parametrize(
        "error",
        [
            # What AAT saw on 2026-10-27: Speech resolved to its public
            # endpoint, which has public access disabled.
            "batch_403",
            "speech_auth",
        ],
    )
    def test_speech_submission_failure_returns_503_with_json_error(
        self, client, as_current_user, mocker, caplog, error
    ):
        from transcribe_api.stt.batch_client import BatchSubmissionError
        from transcribe_api.stt.speech_auth import SpeechAuthError

        exc = (
            BatchSubmissionError("Batch job submission failed: HTTP 403 — Public access is disabled")
            if error == "batch_403"
            else SpeechAuthError("no federated token")
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            side_effect=exc,
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            json={"audio_url": "https://storage.example.com/audio.wav?sig=token"},
        )

        assert response.status_code == 503
        body = response.json()
        assert set(body) == {"detail", "request_id"}
        assert "transcription service" in body["detail"].lower()
        # Azure's error text (endpoints, resource names) stays server-side.
        assert "403" not in body["detail"]
        assert "federated" not in body["detail"]
        # The cause is logged once, in stt/submission.py; the route adds no traceback.
        assert not [r for r in caplog.records if r.exc_info]

    def test_accepts_blob_name_under_callers_own_prefix(self, client, as_current_user, mocker):
        job = _make_job()
        submit_mock = mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=job,
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )
        mocker.patch("transcribe_api.api.routes_recording.has_live_job_for_upload", return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.lock_upload_for_submission")

        # as_current_user's id is 00000000-0000-0000-0000-000000000002 (see _make_user).
        # As upload_audio names it: the upload's ID, then the file name.
        own_blob_name = "uploads/00000000-0000-0000-0000-000000000002/5b0f1c9e-3d2a-4f6b-8c7d-9e0a1b2c3d4e-audio.wav"
        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "blob_name": own_blob_name,
            },
        )
        assert response.status_code == 201
        assert submit_mock.call_args.kwargs["audio_blob_path"] == own_blob_name

    def test_rejects_blob_name_belonging_to_another_caller(self, client, as_current_user, mocker):
        # blob_name is later trusted by GET /jobs/{id}/audio to read straight
        # from storage — without this check a caller could read another
        # caller's audio by guessing/observing their blob path.
        mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=_make_job(),
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "blob_name": "uploads/11111111-1111-1111-1111-111111111111/audio.wav",
            },
        )
        assert response.status_code == 422

    def test_passes_audio_duration_seconds_through_to_submission(
        self, client, as_current_user, mocker
    ):
        job = _make_job()
        submit_mock = mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=job,
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "audio_duration_seconds": 9360.0,
            },
        )
        assert response.status_code == 201
        assert submit_mock.call_args.kwargs["audio_duration_seconds"] == 9360.0

    def test_audio_duration_seconds_is_optional(self, client, as_current_user, mocker):
        job = _make_job()
        submit_mock = mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=job,
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            json={"audio_url": "https://storage.example.com/audio.wav?sig=token"},
        )
        assert response.status_code == 201
        assert submit_mock.call_args.kwargs["audio_duration_seconds"] is None

    def test_rejects_negative_audio_duration_seconds(self, client, as_current_user, mocker):
        mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=_make_job(),
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "audio_duration_seconds": -1.0,
            },
        )
        assert response.status_code == 422

    def test_callback_url_not_accepted(self, client, as_current_user, mocker):
        # callback_url is removed from SubmitJobRequest so it is not part of the
        # OpenAPI schema. Sending it in the body is harmless (Pydantic drops unknown
        # fields) but the submission should succeed — the field is simply not wired up.
        mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=_make_job(),
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user",
            return_value=None,
        )
        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "callback_url": "https://example.com/webhook",
            },
        )
        assert response.status_code == 201

    @pytest.mark.parametrize("bad_value", ["NaN", "Infinity", "-Infinity"])
    def test_rejects_non_finite_audio_duration_seconds(
        self, client, as_current_user, mocker, bad_value
    ):
        # Python's json module accepts these tokens and Pydantic coerces them to
        # float, so they must be rejected explicitly — they can't be serialised
        # back in a JSON response.
        mocker.patch(
            "transcribe_api.api.routes_recording.submit_and_queue_batch_job",
            return_value=_make_job(),
        )
        mocker.patch(
            "transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=None
        )

        response = client.post(
            "/api/v1/jobs",
            # Sent as a raw JSON body so the non-finite literals reach Pydantic
            # exactly as a permissive client would send them.
            content=(
                '{"audio_url": "https://storage.example.com/audio.wav?sig=token", '
                f'"audio_duration_seconds": {bad_value}}}'
            ),
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 422


class TestGetJob:
    def test_returns_job(self, client, as_current_user, mocker):
        job = _make_job(user_id=as_current_user.db_user.id)
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 200

    def test_caller_name_absent_from_response(self, client, as_current_user, mocker):
        # caller_name was removed in DIAAT-20 when API-key auth was replaced by
        # JWT. The field no longer exists on JobResponse.
        job = _make_job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 200
        assert "caller_name" not in response.json()

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.get(f"/api/v1/jobs/{uuid.uuid4()}")
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job()
        job.user_id = uuid.uuid4()  # different user
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 404

    def test_legacy_job_returns_404_for_a_judge(self, client, as_current_user, mocker):
        # Pre-migration jobs (user_id=None) may contain sensitive hearing content: nobody
        # owns them, so nobody can read or write them (DIAAT-389; DIAAT-397 decides their fate).
        job = _make_job(user_id=None)
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 404

    def test_legacy_job_is_not_readable_by_a_system_administrator(self, client, as_admin_user, mocker):
        job = _make_job(user_id=None)
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 404

    def test_another_users_job_is_not_readable_by_a_system_administrator(self, client, as_admin_user, mocker):
        job = _make_job()
        job.user_id = uuid.uuid4()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 404

    def test_a_system_administrator_with_no_context_reaches_no_recording_route(self, client, as_sysadmin_only):
        for method, path in (("get", "/api/v1/jobs"), ("get", f"/api/v1/jobs/{uuid.uuid4()}"), ("delete", f"/api/v1/jobs/{uuid.uuid4()}")):
            response = getattr(client, method)(path)
            assert response.status_code == 403, path
            assert response.json()["detail"]["code"] == "context_required"

    def test_includes_accuracy_and_needs_review_for_succeeded_job(
        self, client, as_current_user, mocker
    ):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "hello there",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.5,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        body = response.json()

        assert body["accuracy"]["confidence_score"] == 50.0
        assert body["accuracy"]["has_corrections"] is False
        assert body["accuracy"]["word_error_rate"] is None
        assert len(body["needs_review"]) == 1
        assert body["needs_review"][0]["speaker"] == "0"

    def test_omits_accuracy_for_non_succeeded_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUBMITTED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        body = response.json()

        assert body["accuracy"] is None
        assert body["needs_review"] is None

    def test_includes_audio_duration_seconds_when_known(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.RUNNING)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_duration_seconds = 9360.0
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.json()["audio_duration_seconds"] == 9360.0

    def test_audio_duration_seconds_is_none_when_unknown(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.RUNNING)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        assert response.json()["audio_duration_seconds"] is None

    def test_round_trips_nbest_alternatives(self, client, as_current_user, mocker):
        # DIAAT-232: the full nBest array persisted per phrase (not just
        # Azure's top choice, already covered by text/confidence/words)
        # must survive storage and come back out through the API untouched.
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "Hello world.",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.56,
                "words": _words_payload("hello", "world"),
                "alternatives": [
                    {
                        "start_word_index": 0,
                        "end_word_index": 1,
                        "candidates": [
                            {"text": "Hello world.", "confidence": 0.56, "lexical": "hello world"},
                            {"text": "helloworld", "confidence": 0.18, "lexical": "helloworld"},
                            {
                                "text": "hello worlds",
                                "confidence": 0.5,
                                "lexical": "hello worlds",
                            },
                        ],
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        entry = response.json()["dialogue_entries"][0]

        assert entry["alternatives"] == [
            {
                "start_word_index": 0,
                "end_word_index": 1,
                "candidates": [
                    {"text": "Hello world.", "confidence": 0.56, "lexical": "hello world"},
                    {"text": "helloworld", "confidence": 0.18, "lexical": "helloworld"},
                    {"text": "hello worlds", "confidence": 0.5, "lexical": "hello worlds"},
                ],
            }
        ]

    def test_alternatives_is_none_when_not_present(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        entry = response.json()["dialogue_entries"][0]

        assert entry["alternatives"] is None

    # DIAAT-235: LOW_CONFIDENCE_THRESHOLD lets ops override the review
    # threshold per environment without a code change; previously declared
    # in Settings but never actually wired into the accuracy computation.
    def test_low_confidence_threshold_setting_overrides_the_default(
        self, client, as_current_user, mocker, monkeypatch
    ):
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("LOW_CONFIDENCE_THRESHOLD", "0.9")
        get_settings.cache_clear()
        try:
            job = _make_job(status=JobStatus.SUCCEEDED)
            job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
            job.dialogue_entries = [
                {
                    "speaker": "0",
                    "text": "hello there",
                    "start_time": 0.0,
                    "end_time": 1.0,
                    # Above the 0.65 code default but below the 0.9 override —
                    # only flagged once the setting is actually applied.
                    "confidence": 0.75,
                }
            ]
            mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

            response = client.get(f"/api/v1/jobs/{job.id}")
            body = response.json()

            assert body["accuracy"]["confidence_threshold"] == 90.0
            assert len(body["needs_review"]) == 1
        finally:
            get_settings.cache_clear()

    def test_includes_run_metadata_for_completed_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.audio_duration_seconds = 754.2
        job.transcription_duration_seconds = 41.8
        job.model_identifier = "https://eastus.example.com/models/base/xyz"
        job.model_display_name = "20240614 Base — en-GB"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        body = response.json()

        assert body["audio_duration_seconds"] == 754.2
        assert body["transcription_duration_seconds"] == 41.8
        assert body["model_identifier"] == "https://eastus.example.com/models/base/xyz"
        assert body["model_display_name"] == "20240614 Base — en-GB"

    def test_run_metadata_defaults_to_null_before_completion(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUBMITTED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.get(f"/api/v1/jobs/{job.id}")
        body = response.json()

        assert body["audio_duration_seconds"] is None
        assert body["transcription_duration_seconds"] is None
        assert body["model_identifier"] is None
        assert body["model_display_name"] is None


class TestUploadBaselineTranscript:
    def _patch_session(self, client, mocker):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        return mock_session

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.post(
            f"/api/v1/jobs/{uuid.uuid4()}/baseline",
            files={"file": ("baseline.txt", b"hello world", "text/plain")},
        )
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.user_id = uuid.uuid4()
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline.txt", b"hello world", "text/plain")},
        )
        assert response.status_code == 404

    def test_legacy_job_returns_404_for_a_judge(self, client, as_current_user, mocker):
        # Pre-migration jobs (user_id=None) have no owner: nobody can write them (DIAAT-389).
        job = _make_job(status=JobStatus.SUCCEEDED, user_id=None)
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline.txt", b"hello world", "text/plain")},
        )
        assert response.status_code == 404

    def test_legacy_job_is_not_writable_by_a_system_administrator(self, client, as_admin_user, mocker):
        # A SystemAdministrator no longer mutates legacy (user_id=None) jobs (DIAAT-389).
        from transcribe_api.runtime.db_recording import get_session

        self._patch_session(client, mocker)
        job = _make_job(status=JobStatus.SUCCEEDED, user_id=None)
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        try:
            response = client.post(
                f"/api/v1/jobs/{job.id}/baseline",
                files={"file": ("baseline.txt", b"hello world", "text/plain")},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 404

    def test_returns_422_when_job_not_succeeded(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUBMITTED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline.txt", b"hello world", "text/plain")},
        )
        assert response.status_code == 422

    def test_rejects_unsupported_extension(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline.pdf", b"hello world", "application/pdf")},
        )
        assert response.status_code == 422

    def test_rejects_missing_extension(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline", b"hello world", "text/plain")},
        )
        assert response.status_code == 422

    def test_rejects_empty_file(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline.txt", b"   ", "text/plain")},
        )
        assert response.status_code == 422

    def test_rejects_non_utf8_content(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(
            f"/api/v1/jobs/{job.id}/baseline",
            files={"file": ("baseline.txt", b"\xff\xfe\x00\x01", "text/plain")},
        )
        assert response.status_code == 422

    def test_stores_baseline_and_returns_wer(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(
                f"/api/v1/jobs/{job.id}/baseline",
                files={"file": ("baseline.txt", b"the slow brown fox", "text/plain")},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        body = response.json()
        assert body["accuracy"]["has_baseline"] is True
        assert body["accuracy"]["baseline_word_error_rate"] == 25.0
        assert job.baseline_transcript == "the slow brown fox"
        mock_session.commit.assert_called_once()

    def test_strips_utf8_bom_from_baseline(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        self._patch_session(client, mocker)

        # A Windows-exported .txt often starts with a UTF-8 BOM; it must be
        # stripped so it isn't glued onto the first word (which would make an
        # otherwise-identical baseline report a non-zero WER).
        try:
            response = client.post(
                f"/api/v1/jobs/{job.id}/baseline",
                files={
                    "file": (
                        "baseline.txt",
                        b"\xef\xbb\xbf" + b"the quick brown fox",  # UTF-8 BOM + text
                        "text/plain",
                    )
                },
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        assert job.baseline_transcript == "the quick brown fox"
        assert response.json()["accuracy"]["baseline_word_error_rate"] == 0.0

    def test_requires_auth(self, client):
        response = client.post(
            f"/api/v1/jobs/{uuid.uuid4()}/baseline",
            files={"file": ("baseline.txt", b"hello world", "text/plain")},
        )
        assert response.status_code in (401, 422)


class TestCorrectSegment:
    def _patch_session(self, client, mocker):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        return mock_session

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.patch(
            f"/api/v1/jobs/{uuid.uuid4()}/segments/0", json={"corrected_text": "fixed"}
        )
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.user_id = uuid.uuid4()
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}", json={"corrected_text": "fixed"}
        )
        assert response.status_code == 404

    def test_returns_422_when_job_not_succeeded(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUBMITTED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_MISSING_SEGMENT}", json={"corrected_text": "fixed"}
        )
        assert response.status_code == 422

    def test_returns_409_for_an_unknown_segment(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_MISSING_SEGMENT}", json={"corrected_text": "fixed"}
        )
        assert response.status_code == 409

    def test_stores_correction_and_returns_updated_job(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}",
                json={"corrected_text": "the slow brown fox"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        body = response.json()
        assert body["dialogue_entries"][0]["corrected_text"] == "the slow brown fox"
        assert body["dialogue_entries"][0]["text"] == "the quick brown fox"
        assert body["accuracy"]["has_corrections"] is True
        mock_session.commit.assert_called_once()

    def test_does_not_write_dataset_entry_when_flag_disabled(
        self, client, as_current_user, mocker, monkeypatch
    ):
        """DIAAT-231: default-off flag means no row in correction_dataset_entry."""
        from transcribe_api.domain.models_recording import CorrectionDatasetEntry
        from transcribe_api.runtime.db_recording import get_session
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("CORRECTIONS_DATASET_EXPORT_ENABLED", "false")
        get_settings.cache_clear()
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}",
                json={"corrected_text": "the slow brown fox"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        dataset_rows = [
            call.args[0]
            for call in mock_session.add.call_args_list
            if isinstance(call.args[0], CorrectionDatasetEntry)
        ]
        assert dataset_rows == []

    def test_writes_dataset_entry_when_flag_enabled(
        self, client, as_current_user, mocker, monkeypatch
    ):
        """DIAAT-231: enabling the flag stages a row capturing the correction."""
        from transcribe_api.domain.models_recording import CorrectionDatasetEntry
        from transcribe_api.runtime.db_recording import get_session
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("CORRECTIONS_DATASET_EXPORT_ENABLED", "true")
        get_settings.cache_clear()
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}",
                json={"corrected_text": "the slow brown fox"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        dataset_rows = [
            call.args[0]
            for call in mock_session.add.call_args_list
            if isinstance(call.args[0], CorrectionDatasetEntry)
        ]
        assert len(dataset_rows) == 1
        row = dataset_rows[0]
        assert row.job_id == job.id
        assert row.caller_id == job.caller_id
        assert row.segment_index == 0
        assert row.correction_kind == "segment"
        assert row.original_text == "the quick brown fox"
        assert row.corrected_text == "the slow brown fox"
        assert row.confidence == 0.9
        assert row.speaker == "0"
        # Staged in the same commit as the job update — atomic with it.
        mock_session.commit.assert_called_once()

    def test_rejects_empty_correction(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}", json={"corrected_text": ""})
        assert response.status_code == 422

    def test_rejects_whitespace_only_correction(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}", json={"corrected_text": "   "})
        assert response.status_code == 422


def _words_payload(*texts: str) -> list[dict]:
    return [
        {"text": t, "start_time": float(i), "end_time": float(i) + 1, "confidence": 0.9}
        for i, t in enumerate(texts)
    ]


class TestCorrectWordRange:
    def _patch_session(self, client, mocker):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        return mock_session

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.patch(
            f"/api/v1/jobs/{uuid.uuid4()}/segments/0/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "fixed"},
        )
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.user_id = uuid.uuid4()
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0,
                "end_time": 1,
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "fixed"},
        )
        assert response.status_code == 404

    def test_returns_422_when_job_not_succeeded(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUBMITTED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_MISSING_SEGMENT}/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "fixed"},
        )
        assert response.status_code == 422

    def test_returns_409_for_an_unknown_segment(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_MISSING_SEGMENT}/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "fixed"},
        )
        assert response.status_code == 409

    def test_returns_422_when_segment_has_no_words(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {"speaker": "0", "text": "the quick brown fox", "start_time": 0, "end_time": 1}
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "fixed"},
        )
        assert response.status_code == 422

    def test_returns_422_for_invalid_range(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0,
                "end_time": 1,
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
            json={"start_word_index": 2, "end_word_index": 1, "corrected_text": "fixed"},
        )
        assert response.status_code == 422

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
            json={"start_word_index": 0, "end_word_index": 10, "corrected_text": "fixed"},
        )
        assert response.status_code == 422

    def test_rejects_whitespace_only_correction(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0,
                "end_time": 1,
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "   "},
        )
        assert response.status_code == 422

    def test_returns_422_when_whole_segment_already_corrected(
        self, client, as_current_user, mocker
    ):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0,
                "end_time": 1,
                "corrected_text": "a different sentence entirely",
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
            json={"start_word_index": 0, "end_word_index": 0, "corrected_text": "fixed"},
        )
        assert response.status_code == 422

    def test_stores_word_range_correction_and_preserves_other_words(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
                json={"start_word_index": 1, "end_word_index": 1, "corrected_text": "slow"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        body = response.json()
        entry = body["dialogue_entries"][0]
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] == [
            {"start_word_index": 1, "end_word_index": 1, "text": "slow"}
        ]
        assert entry["words"] is not None  # untouched per-word data still present
        assert len(entry["correction_history"]) == 1
        assert entry["correction_history"][0]["kind"] == "word_range"
        assert entry["correction_history"][0]["previous_text"] == "the quick brown fox"
        assert entry["correction_history"][0]["new_text"] == "the slow brown fox"
        # The concise phrase-only diff — what a clerk actually wants to see
        # in a history list, as opposed to replaying the whole segment.
        assert entry["correction_history"][0]["previous_phrase"] == "quick"
        assert entry["correction_history"][0]["new_phrase"] == "slow"
        mock_session.commit.assert_called_once()

    def test_does_not_write_dataset_entry_when_flag_disabled(
        self, client, as_current_user, mocker, monkeypatch
    ):
        """DIAAT-231: default-off flag means no row in correction_dataset_entry."""
        from transcribe_api.domain.models_recording import CorrectionDatasetEntry
        from transcribe_api.runtime.db_recording import get_session
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("CORRECTIONS_DATASET_EXPORT_ENABLED", "false")
        get_settings.cache_clear()
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
                json={"start_word_index": 1, "end_word_index": 1, "corrected_text": "slow"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        dataset_rows = [
            call.args[0]
            for call in mock_session.add.call_args_list
            if isinstance(call.args[0], CorrectionDatasetEntry)
        ]
        assert dataset_rows == []

    def test_writes_dataset_entry_when_flag_enabled(
        self, client, as_current_user, mocker, monkeypatch
    ):
        """DIAAT-231: enabling the flag stages a row with the original lexical

        phrase (from entry.words, not any prior correction) paired with the
        clerk's corrected phrase and the per-word confidence for that range.
        """
        from transcribe_api.domain.models_recording import CorrectionDatasetEntry
        from transcribe_api.runtime.db_recording import get_session
        from transcribe_api.runtime.settings_recording import get_settings

        monkeypatch.setenv("CORRECTIONS_DATASET_EXPORT_ENABLED", "true")
        get_settings.cache_clear()
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.9,
                "words": _words_payload("the", "quick", "brown", "fox"),
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
                json={"start_word_index": 1, "end_word_index": 1, "corrected_text": "slow"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        dataset_rows = [
            call.args[0]
            for call in mock_session.add.call_args_list
            if isinstance(call.args[0], CorrectionDatasetEntry)
        ]
        assert len(dataset_rows) == 1
        row = dataset_rows[0]
        assert row.correction_kind == "word_range"
        assert row.original_text == "quick"
        assert row.corrected_text == "slow"
        assert row.start_word_index == 1
        assert row.end_word_index == 1
        assert row.confidence == 0.9

    def test_new_range_supersedes_overlapping_existing_correction(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                "word_corrections": [
                    {"start_word_index": 1, "end_word_index": 2, "text": "very slow"}
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
                json={"start_word_index": 2, "end_word_index": 2, "corrected_text": "grey"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["word_corrections"] == [
            {"start_word_index": 2, "end_word_index": 2, "text": "grey"}
        ]
        mock_session.commit.assert_called_once()

    def test_re_editing_the_same_range_logs_the_prior_correction_as_previous_phrase(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                "word_corrections": [{"start_word_index": 1, "end_word_index": 1, "text": "slow"}],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/words",
                json={"start_word_index": 1, "end_word_index": 1, "corrected_text": "sluggish"},
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        history = response.json()["dialogue_entries"][0]["correction_history"]
        # The previous phrase should reflect the existing correction
        # ("slow"), not the original word ("quick").
        assert history[0]["previous_phrase"] == "slow"
        assert history[0]["new_phrase"] == "sluggish"
        mock_session.commit.assert_called_once()


class TestAcceptSegment:
    def _patch_session(self, client, mocker):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        return mock_session

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.post(f"/api/v1/jobs/{uuid.uuid4()}/segments/0/accept")
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.user_id = uuid.uuid4()
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/accept")
        assert response.status_code == 404

    def test_returns_422_when_job_not_succeeded(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUBMITTED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_MISSING_SEGMENT}/accept")
        assert response.status_code == 422

    def test_returns_409_for_an_unknown_segment(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_MISSING_SEGMENT}/accept")
        assert response.status_code == 409

    def test_marks_segment_accepted_without_changing_text(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.4,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/accept")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        body = response.json()
        entry = body["dialogue_entries"][0]
        # Underlying text is never touched by an accept-all action.
        assert entry["text"] == "the quick brown fox"
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] is None
        assert entry["accepted"] is True

        # Recorded via the same correction_history mechanism as a real
        # correction, but with a distinguishing kind and no actual change.
        history = entry["correction_history"]
        assert history[0]["kind"] == "accept_all"
        assert history[0]["previous_text"] == "the quick brown fox"
        assert history[0]["new_text"] == "the quick brown fox"

        # An accept-all action is not a correction: it must not remove the
        # segment from needs_review by way of has_corrections()/WER.
        assert body["accuracy"]["has_corrections"] is False
        assert body["accuracy"]["word_error_rate"] is None

        # But it does clear the segment from the needs-review list.
        assert body["needs_review"] == []
        mock_session.commit.assert_called_once()

    def test_returns_422_when_already_accepted(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.4,
                "accepted": True,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/accept")
        assert response.status_code == 422

    def test_high_confidence_segment_not_in_needs_review_after_accept(
        self, client, as_current_user, mocker
    ):
        """Accepting a segment that was never low-confidence is harmless."""
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.99,
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/accept")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        assert response.json()["dialogue_entries"][0]["accepted"] is True


class TestRenameSpeaker:
    def _job(self):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.dialogue_entries = [
            {"speaker": "Speaker 1", "text": "first", "start_time": 0.0, "end_time": 1.0},
            {"speaker": "Speaker 2", "text": "second", "start_time": 1.0, "end_time": 2.0},
            {
                "speaker": "Speaker 1",
                "text": "third",
                "start_time": 2.0,
                "end_time": 3.0,
                "corrected_text": "third, corrected",
            },
        ]
        return job

    @contextmanager
    def _session(self, client):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            yield mock_session
        finally:
            client.app.dependency_overrides.pop(get_session, None)

    def _rename(self, client, job, index, body):
        return client.patch(f"/api/v1/jobs/{job.id}/segments/{_sid(job, index) if isinstance(index, int) else index}/speaker", json=body)

    def test_replace_one_renames_only_that_segment(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        with self._session(client) as mock_session:
            response = self._rename(client, job, 0, {"speaker": "Judge Smith"})

        assert response.status_code == 200
        speakers = [e["speaker"] for e in response.json()["dialogue_entries"]]
        assert speakers == ["Judge Smith", "Speaker 2", "Speaker 1"]
        mock_session.commit.assert_called_once()

    def test_replace_all_renames_every_segment_with_that_speaker(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        with self._session(client):
            response = self._rename(client, job, 2, {"speaker": "  Judge Smith ", "apply_to_all": True})

        assert response.status_code == 200
        entries = response.json()["dialogue_entries"]
        assert [e["speaker"] for e in entries] == ["Judge Smith", "Speaker 2", "Judge Smith"]
        assert entries[2]["corrected_text"] == "third, corrected"
        assert entries[2]["correction_history"] is None

    def test_unchanged_name_is_not_saved(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        with self._session(client) as mock_session:
            response = self._rename(client, job, 1, {"speaker": "Speaker 2"})

        assert response.status_code == 200
        mock_session.commit.assert_not_called()

    def test_length_limit_applies_to_trimmed_name(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        with self._session(client):
            response = self._rename(client, job, 0, {"speaker": f"  {'x' * 200}  "})

        assert response.status_code == 200
        assert response.json()["dialogue_entries"][0]["speaker"] == "x" * 200

    @pytest.mark.parametrize("speaker", ["", "   ", "x" * 201, 7])
    def test_rejects_invalid_name(self, client, as_current_user, mocker, speaker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = self._rename(client, job, 0, {"speaker": speaker})
        assert response.status_code == 422

    def test_returns_404_for_other_users_job(self, client, as_current_user, mocker):
        job = self._job()
        job.user_id = uuid.uuid4()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = self._rename(client, job, 0, {"speaker": "Judge Smith"})
        assert response.status_code == 404

    def test_returns_409_for_an_unknown_segment(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = self._rename(client, job, _MISSING_SEGMENT, {"speaker": "Judge Smith"})
        assert response.status_code == 409


class TestMergeSegmentWithNext:
    def _job(self):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.dialogue_entries = [
            {"speaker": "Speaker 1", "text": "Good", "start_time": 0.0, "end_time": 1.0, "confidence": 0.9},
            {"speaker": "Speaker 2", "text": "morning.", "start_time": 1.2, "end_time": 2.0, "confidence": 0.5},
            {"speaker": "Speaker 1", "text": "Please sit.", "start_time": 3.0, "end_time": 4.0, "confidence": 0.95},
        ]
        return job

    def _post(self, client, mocker, job, index):
        from transcribe_api.runtime.db_recording import get_session

        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            return client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job, index) if isinstance(index, int) else index}/merge-next"), mock_session
        finally:
            client.app.dependency_overrides.pop(get_session, None)

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.post(f"/api/v1/jobs/{uuid.uuid4()}/segments/0/merge-next")
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = self._job()
        job.user_id = uuid.uuid4()
        response, _ = self._post(client, mocker, job, 0)
        assert response.status_code == 404

    def test_returns_422_when_job_not_succeeded(self, client, as_current_user, mocker):
        job = self._job()
        job.status = JobStatus.SUBMITTED
        response, _ = self._post(client, mocker, job, 0)
        assert response.status_code == 422

    def test_returns_409_for_an_unknown_segment(self, client, as_current_user, mocker):
        response, _ = self._post(client, mocker, self._job(), _MISSING_SEGMENT)
        assert response.status_code == 409

    def test_returns_422_for_last_segment(self, client, as_current_user, mocker):
        response, session = self._post(client, mocker, self._job(), 2)
        assert response.status_code == 422
        session.commit.assert_not_called()

    def test_combines_segment_with_the_next_one(self, client, as_current_user, mocker):
        response, session = self._post(client, mocker, self._job(), 0)

        assert response.status_code == 200
        entries = response.json()["dialogue_entries"]
        assert len(entries) == 2
        assert entries[0]["speaker"] == "Speaker 1"
        assert entries[0]["text"] == "Good morning."
        assert entries[0]["start_time"] == 0.0
        assert entries[0]["end_time"] == 2.0
        assert entries[0]["confidence"] == 0.5
        assert entries[1]["text"] == "Please sit."
        session.commit.assert_called_once()

    def test_merged_low_confidence_segment_still_needs_review(self, client, as_current_user, mocker):
        response, _ = self._post(client, mocker, self._job(), 0)
        assert [item["start_time"] for item in response.json()["needs_review"]] == [0.0]

    def test_unreviewed_half_stays_in_review_until_the_merged_segment_is_corrected(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = self._job()
        job.dialogue_entries[0]["confidence"] = 0.95
        job.dialogue_entries[0]["corrected_text"] = "Good"
        response, _ = self._post(client, mocker, job, 0)
        assert response.json()["needs_review"] == [{"speaker": "Speaker 1", "start_time": 0.0, "confidence": 0.5, "job_id": str(job.id)}]

        client.app.dependency_overrides[get_session] = lambda: MagicMock()
        try:
            response = client.patch(
                f"/api/v1/jobs/{job.id}/segments/{_sid(job)}", json={"corrected_text": "Good morning."}
            )
        finally:
            client.app.dependency_overrides.pop(get_session, None)
        assert response.status_code == 200
        assert response.json()["needs_review"] == []

    def _merged_with_corrected_halves(self, client, mocker):
        job = self._job()
        job.dialogue_entries[0]["corrected_text"] = "Good"
        job.dialogue_entries[0]["correction_history"] = [
            {"timestamp": "2026-01-01T09:00:00+00:00", "kind": "segment", "previous_text": "Gud", "new_text": "Good"}
        ]
        job.dialogue_entries[1]["corrected_text"] = "morning!"
        response, _ = self._post(client, mocker, job, 0)
        assert response.json()["needs_review"] == []
        return job

    def test_history_rollback_on_accepted_merged_segment_puts_it_back_in_review(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = self._merged_with_corrected_halves(client, mocker)
        job.dialogue_entries[0]["accepted"] = True
        client.app.dependency_overrides[get_session] = lambda: MagicMock()
        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)
        assert response.json()["dialogue_entries"][0]["accepted"] is False
        assert response.json()["needs_review"] == [{"speaker": "Speaker 1", "start_time": 0.0, "confidence": 0.5, "job_id": str(job.id)}]

    def test_history_rollback_on_merged_word_corrections_keeps_display_text(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        def words(*texts):
            return [{"text": t, "start_time": 0.0, "end_time": 0.1, "confidence": 0.9} for t in texts]

        def word_fix(index, old, new, text, fixed):
            return {
                "word_corrections": [{"start_word_index": index, "end_word_index": index, "text": new}],
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T09:00:00+00:00",
                        "kind": "word_range",
                        "previous_text": text,
                        "new_text": fixed,
                        "start_word_index": index,
                        "end_word_index": index,
                        "previous_phrase": old,
                        "new_phrase": new,
                    }
                ],
            }

        job = self._job()
        job.dialogue_entries = [
            {
                "speaker": "Speaker 1", "text": "My favourite colour.", "start_time": 0.0, "end_time": 1.0,
                "words": words("my", "favorite", "color"),
                **word_fix(2, "color", "hue", "My favourite colour.", "my favorite hue"),
            },
            {
                "speaker": "Speaker 1", "text": "Is blue.", "start_time": 1.0, "end_time": 2.0,
                "words": words("is", "blue"),
                **word_fix(1, "blue", "green", "Is blue.", "is green"),
            },
        ]
        self._post(client, mocker, job, 0)

        client.app.dependency_overrides[get_session] = lambda: MagicMock()
        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)
        assert response.json()["dialogue_entries"][0]["corrected_text"] == "My favourite colour. is green"

    @pytest.mark.parametrize("path", ["rollback", "history/0/rollback"])
    def test_rollback_on_merged_segment_puts_it_back_in_review(self, client, as_current_user, mocker, path):
        from transcribe_api.runtime.db_recording import get_session

        job = self._merged_with_corrected_halves(client, mocker)
        client.app.dependency_overrides[get_session] = lambda: MagicMock()
        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/{path}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)
        assert response.status_code == 200
        assert response.json()["needs_review"] == [{"speaker": "Speaker 1", "start_time": 0.0, "confidence": 0.5, "job_id": str(job.id)}]

    @pytest.mark.parametrize("path", ["rollback", "history/0/rollback"])
    def test_rolled_back_merged_part_is_not_counted_as_corrected_when_merged_again(
        self, client, as_current_user, mocker, path
    ):
        from transcribe_api.domain.models_recording import DialogueEntry
        from transcribe_api.runtime.db_recording import get_session
        from transcribe_api.stt.accuracy import compute_accuracy

        job = self._job()
        job.dialogue_entries[0].update(text="hello world", corrected_text="Hello world")
        job.dialogue_entries[0]["correction_history"] = [
            {"timestamp": "2026-01-01T09:00:00+00:00", "kind": "segment", "previous_text": "hello world", "new_text": "Hello world"}
        ]
        job.dialogue_entries[1].update(text="this is fine")
        job.dialogue_entries[2].update(text="all rize", corrected_text="all rise")
        response, _ = self._post(client, mocker, job, 0)
        assert response.status_code == 200
        client.app.dependency_overrides[get_session] = lambda: MagicMock()
        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/{path}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)
        assert response.status_code == 200
        if path == "rollback":
            assert [p["corrected"] for p in job.dialogue_entries[0]["parts"]] == [False, False]

        response, _ = self._post(client, mocker, job, 0)
        assert response.status_code == 200
        entries = [DialogueEntry(**e) for e in job.dialogue_entries]
        never_corrected = [
            DialogueEntry(speaker="s", text=t, start_time=i, end_time=i + 1, confidence=0.9, corrected_text=c)
            for i, (t, c) in enumerate([("hello world", None), ("this is fine", None), ("all rize", "all rise")])
        ]
        summary, expected = compute_accuracy(entries), compute_accuracy(never_corrected)
        assert summary.corrected_percent == expected.corrected_percent
        assert summary.word_error_rate == expected.word_error_rate

    def test_a_segment_edit_after_word_edits_leaves_an_untouched_part_uncorrected(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.domain.models_recording import DialogueEntry
        from transcribe_api.runtime.db_recording import get_session

        def words(*texts):
            return [{"text": w, "start_time": 0.0, "end_time": 1.0, "confidence": 0.9} for w in texts]

        job = self._job()
        job.dialogue_entries[0].update(text="Hello world", words=words("hello", "world"))
        job.dialogue_entries[1].update(text="this iz", words=words("this", "iz"))
        response, _ = self._post(client, mocker, job, 0)
        assert response.status_code == 200
        client.app.dependency_overrides[get_session] = lambda: MagicMock()
        try:
            segment = f"/api/v1/jobs/{job.id}/segments/{_sid(job)}"
            body = {"start_word_index": 3, "end_word_index": 3, "corrected_text": "is"}
            assert client.patch(f"{segment}/words", json=body).status_code == 200
            assert client.patch(segment, json={"corrected_text": "hello world this IS"}).status_code == 200
        finally:
            client.app.dependency_overrides.pop(get_session, None)
        merged = DialogueEntry(**job.dialogue_entries[0])
        assert [p.corrected for p in merged.current_parts()] == [False, True]


class TestRollbackSegment:
    def _patch_session(self, client, mocker):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        return mock_session

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.post(f"/api/v1/jobs/{uuid.uuid4()}/segments/0/rollback")
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.user_id = uuid.uuid4()
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/rollback")
        assert response.status_code == 404

    def test_returns_422_for_uncorrected_segment(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {"speaker": "0", "text": "the quick brown fox", "start_time": 0, "end_time": 1}
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/rollback")
        assert response.status_code == 422

    def test_rolls_back_whole_segment_correction(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "corrected_text": "the slow brown fox",
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "segment",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] is None
        # A whole-section rollback is a hard reset — the log itself is
        # cleared too, rather than logging "yet another change".
        assert entry["correction_history"] is None
        mock_session.commit.assert_called_once()

    def test_rolls_back_word_range_correction(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                "word_corrections": [{"start_word_index": 1, "end_word_index": 1, "text": "slow"}],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] is None
        assert entry["correction_history"] is None
        mock_session.commit.assert_called_once()

    def test_rolls_back_an_accepted_segment(self, client, as_current_user, mocker):
        """A hard reset also un-accepts a segment, restoring it to needs_review."""
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "confidence": 0.4,
                "accepted": True,
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "accept_all",
                        "previous_text": "the quick brown fox",
                        "new_text": "the quick brown fox",
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        body = response.json()
        entry = body["dialogue_entries"][0]
        assert entry["accepted"] is False
        assert entry["correction_history"] is None
        assert body["needs_review"] == [{"speaker": "0", "start_time": 0.0, "confidence": 0.4, "job_id": str(job.id)}]
        mock_session.commit.assert_called_once()


class TestRollbackToHistoryEntry:
    def _patch_session(self, client, mocker):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        return mock_session

    def test_returns_404_for_unknown_job(self, client, as_current_user, mocker):
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=None)
        response = client.post(f"/api/v1/jobs/{uuid.uuid4()}/segments/0/history/0/rollback")
        assert response.status_code == 404

    def test_returns_404_for_other_callers_job(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.user_id = uuid.uuid4()
        job.dialogue_entries = [{"speaker": "0", "text": "hi", "start_time": 0, "end_time": 1}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        assert response.status_code == 404

    def test_returns_404_for_out_of_range_history_index(self, client, as_current_user, mocker):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0,
                "end_time": 1,
                "corrected_text": "the slow brown fox",
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "segment",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/5/rollback")
        assert response.status_code == 404

    def test_rolls_back_to_a_specific_history_entry(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "corrected_text": "the slowest brown fox",
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "segment",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                    },
                    {
                        "timestamp": "2026-01-01T00:01:00+00:00",
                        "kind": "segment",
                        "previous_text": "the slow brown fox",
                        "new_text": "the slowest brown fox",
                    },
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            # Roll back to the state immediately before the second edit —
            # i.e. restore its previous_text, "the slow brown fox".
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/1/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["corrected_text"] == "the slow brown fox"
        assert entry["word_corrections"] is None
        assert len(entry["correction_history"]) == 3
        assert entry["correction_history"][2]["kind"] == "rollback"
        assert entry["correction_history"][2]["previous_text"] == "the slowest brown fox"
        assert entry["correction_history"][2]["new_text"] == "the slow brown fox"
        mock_session.commit.assert_called_once()

    def test_rollback_to_original_clears_corrected_text(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "corrected_text": "the slow brown fox",
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "segment",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["corrected_text"] is None
        mock_session.commit.assert_called_once()

    def test_surgically_reverts_a_word_range_entry_to_the_original_word(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                "word_corrections": [{"start_word_index": 1, "end_word_index": 1, "text": "slow"}],
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "word_range",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                        "previous_phrase": "quick",
                        "new_phrase": "slow",
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        # Reverting to the original word removes the correction entirely
        # rather than keeping a no-op WordCorrection whose text just
        # duplicates the original word.
        assert entry["word_corrections"] is None
        assert entry["corrected_text"] is None
        # Other untouched words' rendering data must survive intact.
        assert entry["words"] is not None
        new_history = entry["correction_history"][1]
        assert new_history["kind"] == "rollback"
        assert new_history["start_word_index"] == 1
        assert new_history["end_word_index"] == 1
        assert new_history["previous_phrase"] == "slow"
        assert new_history["new_phrase"] == "quick"
        mock_session.commit.assert_called_once()

    def test_surgically_reverts_a_re_edited_range_to_the_prior_correction(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                "word_corrections": [
                    {"start_word_index": 1, "end_word_index": 1, "text": "sluggish"}
                ],
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "word_range",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                        "previous_phrase": "quick",
                        "new_phrase": "slow",
                    },
                    {
                        "timestamp": "2026-01-01T00:01:00+00:00",
                        "kind": "word_range",
                        "previous_text": "the slow brown fox",
                        "new_text": "the sluggish brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                        "previous_phrase": "slow",
                        "new_phrase": "sluggish",
                    },
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            # Roll back to before the SECOND edit — should restore "slow"
            # (the first correction), not the original word "quick".
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/1/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["word_corrections"] == [
            {"start_word_index": 1, "end_word_index": 1, "text": "slow"}
        ]
        new_history = entry["correction_history"][2]
        assert new_history["previous_phrase"] == "sluggish"
        assert new_history["new_phrase"] == "slow"
        mock_session.commit.assert_called_once()

    def test_falls_back_to_flat_rollback_when_range_was_since_overridden(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                # A whole-segment freeform edit has since overridden
                # everything — the original word_range correction no longer
                # has a clean word-position correspondence to revert to.
                "corrected_text": "a completely different sentence",
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "word_range",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                        "previous_phrase": "quick",
                        "new_phrase": "slow",
                    },
                    {
                        "timestamp": "2026-01-01T00:01:00+00:00",
                        "kind": "segment",
                        "previous_text": "the slow brown fox",
                        "new_text": "a completely different sentence",
                    },
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        # Falls back to the flat whole-segment snapshot rather than
        # attempting (and failing) a surgical per-word revert. Restoring
        # back to the original text clears corrected_text entirely, since
        # entry.text already reads "the quick brown fox".
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] is None
        mock_session.commit.assert_called_once()

    def test_surgically_reverts_an_undo_when_range_is_currently_untouched(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                # The word_range correction below was already rolled back
                # (word_corrections is empty/None), so index 1 currently
                # reads the plain original word "quick".
                "word_corrections": None,
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "word_range",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                        "previous_phrase": "quick",
                        "new_phrase": "slow",
                    },
                    {
                        "timestamp": "2026-01-01T00:01:00+00:00",
                        "kind": "rollback",
                        "previous_text": "the slow brown fox",
                        "new_text": "the quick brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                        "previous_phrase": "slow",
                        "new_phrase": "quick",
                    },
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            # "Undo the undo" — roll back to before the rollback entry
            # itself, which should restore the "slow" correction rather
            # than falling back to a whole-segment flat snapshot just
            # because no WordCorrection currently exists for this range.
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/1/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] == [
            {"start_word_index": 1, "end_word_index": 1, "text": "slow"}
        ]
        new_history = entry["correction_history"][2]
        assert new_history["kind"] == "rollback"
        assert new_history["previous_phrase"] == "quick"
        assert new_history["new_phrase"] == "slow"
        mock_session.commit.assert_called_once()

    def test_falls_back_to_flat_rollback_when_history_entry_has_no_previous_phrase(
        self, client, as_current_user, mocker
    ):
        from transcribe_api.runtime.db_recording import get_session

        # Legacy/malformed history entry: has word-range indices but no
        # previous_phrase (optional on CorrectionEntry). Attempting a
        # surgical revert here would try to create a WordCorrection with
        # text=None, which should never be allowed to reach that code path.
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.caller_id = uuid.UUID("00000000-0000-0000-0000-000000000001")
        job.dialogue_entries = [
            {
                "speaker": "0",
                "text": "the quick brown fox",
                "start_time": 0.0,
                "end_time": 1.0,
                "words": _words_payload("the", "quick", "brown", "fox"),
                "word_corrections": [{"start_word_index": 1, "end_word_index": 1, "text": "slow"}],
                "correction_history": [
                    {
                        "timestamp": "2026-01-01T00:00:00+00:00",
                        "kind": "word_range",
                        "previous_text": "the quick brown fox",
                        "new_text": "the slow brown fox",
                        "start_word_index": 1,
                        "end_word_index": 1,
                    }
                ],
            }
        ]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mock_session = self._patch_session(client, mocker)

        try:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/history/0/rollback")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 200
        entry = response.json()["dialogue_entries"][0]
        assert entry["corrected_text"] is None
        assert entry["word_corrections"] is None
        mock_session.commit.assert_called_once()


class TestListJobs:
    @pytest.fixture(autouse=True)
    def no_parts(self, mocker):
        mocker.patch("transcribe_api.api.routes_recording.part_counts", return_value={})

    def test_returns_jobs(self, client, as_current_user, mocker):
        jobs = [_make_job(JobStatus.SUCCEEDED), _make_job(JobStatus.PENDING)]
        mocker.patch(
            "transcribe_api.api.routes_recording.list_jobs_paginated",
            return_value=(jobs, 2),
        )

        response = client.get("/api/v1/jobs")
        assert response.status_code == 200
        body = response.json()
        assert body["total"] == 2
        assert len(body["jobs"]) == 2
        assert body["limit"] == 20
        assert body["offset"] == 0

    def test_filters_by_status(self, client, as_current_user, mocker):
        mock = mocker.patch(
            "transcribe_api.api.routes_recording.list_jobs_paginated",
            return_value=([_make_job(JobStatus.SUCCEEDED)], 1),
        )

        response = client.get("/api/v1/jobs?status=succeeded")
        assert response.status_code == 200
        from transcribe_api.domain.models_recording import JobStatus as JS

        mock.assert_called_once_with(
            mocker.ANY, as_current_user.id, JS.SUCCEEDED, 20, 0, jurisdiction_id=IAC_JURISDICTION_ID
        )

    def test_rejects_invalid_status(self, client, as_current_user):
        response = client.get("/api/v1/jobs?status=notastate")
        assert response.status_code == 400

    def test_pagination_params_forwarded(self, client, as_current_user, mocker):
        mock = mocker.patch(
            "transcribe_api.api.routes_recording.list_jobs_paginated",
            return_value=([], 0),
        )

        response = client.get("/api/v1/jobs?limit=5&offset=10")
        assert response.status_code == 200
        mock.assert_called_once_with(mocker.ANY, as_current_user.id, None, 5, 10, jurisdiction_id=IAC_JURISDICTION_ID)

    def test_returns_empty_list_when_no_jobs(self, client, as_current_user, mocker):
        mocker.patch(
            "transcribe_api.api.routes_recording.list_jobs_paginated",
            return_value=([], 0),
        )

        response = client.get("/api/v1/jobs")
        assert response.status_code == 200
        body = response.json()
        assert body["jobs"] == []
        assert body["total"] == 0

    def test_requires_auth(self, client):
        response = client.get("/api/v1/jobs")
        assert response.status_code in (401, 422)


class TestDeleteJob:
    def test_returns_204(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session

        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 204
        mock_session.delete.assert_called_once_with(job)
        mock_session.commit.assert_called_once()

    def test_legacy_job_returns_404_for_a_judge(self, client, as_current_user, mocker):
        # Pre-migration jobs (user_id=None) have no owner: nobody can delete them (DIAAT-389).
        job = _make_job(user_id=None)
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        response = client.delete(f"/api/v1/jobs/{job.id}")
        assert response.status_code == 404

    def test_legacy_job_is_not_deletable_by_a_system_administrator(self, client, as_admin_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job(user_id=None)
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session

        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 404
        mock_session.delete.assert_not_called()

    def test_deletes_local_audio_blob(self, client, as_current_user, mocker, tmp_path, monkeypatch):
        from transcribe_api.runtime.db_recording import get_session

        monkeypatch.setenv("AUDIO_STORAGE_BACKEND", "local")
        monkeypatch.setenv("LOCAL_AUDIO_STORAGE_DIR", str(tmp_path))
        get_settings.cache_clear()

        job = _make_job()
        job.audio_blob_path = "uploads/caller-1/file.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        delete_mock = mocker.patch("transcribe_api.api.routes_recording.local_storage.delete")

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)
            get_settings.cache_clear()

        assert response.status_code == 204
        delete_mock.assert_called_once_with("uploads/caller-1/file.wav")
        mock_session.delete.assert_called_once_with(job)
        mock_session.commit.assert_called_once()

    def test_deletes_azure_audio_blob(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job()
        job.audio_blob_path = "uploads/caller-1/file.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        manager = mocker.AsyncMock()
        manager.delete_blob = mocker.AsyncMock(return_value=True)
        manager.__aenter__ = mocker.AsyncMock(return_value=manager)
        manager.__aexit__ = mocker.AsyncMock(return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager", return_value=manager)

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 204
        manager.delete_blob.assert_awaited_once_with("uploads/caller-1/file.wav")
        mock_session.delete.assert_called_once_with(job)

    def test_missing_azure_blob_still_deletes_row(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job()
        job.audio_blob_path = "uploads/caller-1/file.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        manager = mocker.AsyncMock()
        manager.delete_blob = mocker.AsyncMock(return_value=False)  # not found
        manager.__aenter__ = mocker.AsyncMock(return_value=manager)
        manager.__aexit__ = mocker.AsyncMock(return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager", return_value=manager)

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 204
        mock_session.delete.assert_called_once_with(job)

    def test_genuine_blob_error_returns_502_and_keeps_row(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job()
        job.audio_blob_path = "uploads/caller-1/file.wav"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)

        manager = mocker.AsyncMock()
        manager.delete_blob = mocker.AsyncMock(side_effect=RuntimeError("storage down"))
        manager.__aenter__ = mocker.AsyncMock(return_value=manager)
        manager.__aexit__ = mocker.AsyncMock(return_value=False)
        mocker.patch("transcribe_api.api.routes_recording.AsyncAzureBlobManager", return_value=manager)

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 502
        mock_session.delete.assert_not_called()
        mock_session.commit.assert_not_called()

    def test_deletes_batch_job_best_effort(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job()
        job.batch_job_url = "https://region.api.cognitive.microsoft.com/.../transcriptions/abc"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        delete_batch_job_mock = mocker.patch(
            "transcribe_api.api.routes_recording.delete_batch_job", new=mocker.AsyncMock()
        )

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 204
        delete_batch_job_mock.assert_awaited_once_with(job.batch_job_url)
        mock_session.delete.assert_called_once_with(job)
        mock_session.commit.assert_called_once()

    def test_batch_job_deletion_failure_still_deletes_row(self, client, as_current_user, mocker):
        from transcribe_api.runtime.db_recording import get_session

        job = _make_job()
        job.batch_job_url = "https://region.api.cognitive.microsoft.com/.../transcriptions/abc"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        mocker.patch(
            "transcribe_api.api.routes_recording.delete_batch_job",
            new=mocker.AsyncMock(side_effect=RuntimeError("batch API down")),
        )

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            response = client.delete(f"/api/v1/jobs/{job.id}")
        finally:
            client.app.dependency_overrides.pop(get_session, None)

        assert response.status_code == 204
        mock_session.delete.assert_called_once_with(job)
        mock_session.commit.assert_called_once()


class TestSegmentIds:
    def _job(self):
        job = _make_job(status=JobStatus.SUCCEEDED)
        job.dialogue_entries = [
            {"speaker": "Speaker 1", "text": "Good", "start_time": 0.0, "end_time": 1.0, "confidence": 0.9},
            {"speaker": "Speaker 2", "text": "morning.", "start_time": 1.2, "end_time": 2.0, "confidence": 0.5},
            {"speaker": "Speaker 1", "text": "Please sit.", "start_time": 3.0, "end_time": 4.0, "confidence": 0.95},
        ]
        return job

    @contextmanager
    def _session(self, client):
        from transcribe_api.runtime.db_recording import get_session

        mock_session = MagicMock()
        client.app.dependency_overrides[get_session] = lambda: mock_session
        try:
            yield mock_session
        finally:
            client.app.dependency_overrides.pop(get_session, None)

    def _ids(self, client, job):
        return [e["id"] for e in client.get(f"/api/v1/jobs/{job.id}").json()["dialogue_entries"]]

    def test_entries_saved_without_ids_get_the_same_ids_on_every_read(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        first = self._ids(client, job)
        assert len(set(first)) == 3
        assert all(i.startswith("seg_") for i in first)
        assert self._ids(client, job) == first

    def test_a_write_saves_the_ids_it_was_read_with(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        with self._session(client):
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{ids[2]}/accept")
        assert response.status_code == 200
        assert [e["id"] for e in job.dialogue_entries] == ids
        assert self._ids(client, job) == ids

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("patch", "", {"corrected_text": "Good evening."}),
            ("post", "/accept", None),
            ("patch", "/speaker", {"speaker": "Judge"}),
            ("post", "/merge-next", None),
        ],
    )
    def test_every_segment_endpoint_takes_an_id(self, client, as_current_user, mocker, method, path, body):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        with self._session(client) as session:
            response = getattr(client, method)(f"/api/v1/jobs/{job.id}/segments/{ids[1]}{path}", json=body)
        assert response.status_code == 200
        session.commit.assert_called_once()
        entries = response.json()["dialogue_entries"]
        assert entries[0]["text"] == "Good"
        assert entries[1]["text"].startswith("morning.")

    def test_edits_keep_the_id_and_a_merge_replaces_both(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        with self._session(client):
            edited = client.patch(f"/api/v1/jobs/{job.id}/segments/{ids[0]}", json={"corrected_text": "Good,"})
            merged = client.post(f"/api/v1/jobs/{job.id}/segments/{ids[0]}/merge-next")
        assert [e["id"] for e in edited.json()["dialogue_entries"]] == ids
        after = [e["id"] for e in merged.json()["dialogue_entries"]]
        assert after[1] == ids[2]
        assert after[0] not in ids

    @pytest.mark.parametrize("path", ["", "/accept", "/rollback", "/speaker", "/merge-next", "/history/0/rollback"])
    def test_an_absorbed_segment_is_a_409_and_nothing_is_saved(self, client, as_current_user, mocker, path):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        with self._session(client):
            client.post(f"/api/v1/jobs/{job.id}/segments/{ids[0]}/merge-next")
        method = "patch" if path in ("", "/speaker") else "post"
        body = {"corrected_text": "x"} if path == "" else {"speaker": "Judge"} if path == "/speaker" else None
        with self._session(client) as session:
            response = getattr(client, method)(f"/api/v1/jobs/{job.id}/segments/{ids[1]}{path}", json=body)
        assert response.status_code == 409
        assert "combined" in response.json()["detail"]
        session.commit.assert_not_called()

    def test_a_segment_index_is_not_accepted(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        with self._session(client) as session:
            response = client.post(f"/api/v1/jobs/{job.id}/segments/2/accept")
        assert response.status_code == 409
        session.commit.assert_not_called()

    def test_combining_returns_the_same_job_score(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        before = client.get(f"/api/v1/jobs/{job.id}").json()["accuracy"]
        with self._session(client):
            after = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/merge-next").json()["accuracy"]
        assert after["confidence_score"] == before["confidence_score"]
        assert after["words_transcribed"] == before["words_transcribed"]

    def test_merge_checks_the_segment_the_caller_expects_next(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        with self._session(client) as session:
            wrong = client.post(
                f"/api/v1/jobs/{job.id}/segments/{ids[0]}/merge-next", json={"next_segment_id": ids[2]}
            )
            session.commit.assert_not_called()
            right = client.post(
                f"/api/v1/jobs/{job.id}/segments/{ids[0]}/merge-next", json={"next_segment_id": ids[1]}
            )
        assert wrong.status_code == 409
        assert "after this one has changed" in wrong.json()["detail"]
        assert right.status_code == 200
        assert len(right.json()["dialogue_entries"]) == 2

    def test_derived_ids_follow_the_segment_not_its_position(self, client, as_current_user, mocker):
        job = self._job()
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        job.dialogue_entries = [job.dialogue_entries[0], job.dialogue_entries[2]]
        assert self._ids(client, job) == [ids[0], ids[2]]

    def test_a_full_rollback_of_a_merged_segment_resets_its_parts(self, client, as_current_user, mocker):
        job = self._job()
        job.dialogue_entries[0]["corrected_text"] = "Good day"
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        with self._session(client):
            merged_id = client.post(f"/api/v1/jobs/{job.id}/segments/{_sid(job)}/merge-next").json()["dialogue_entries"][0]["id"]
            client.post(f"/api/v1/jobs/{job.id}/segments/{merged_id}/rollback")
        assert [p["current_text"] for p in job.dialogue_entries[0]["parts"]] == ["Good", "morning."]

    def test_identical_legacy_entries_get_distinct_ids(self, client, as_current_user, mocker):
        job = self._job()
        twin = {**job.dialogue_entries[1], "speaker": "Speaker 3"}
        job.dialogue_entries = [job.dialogue_entries[1], twin]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        ids = self._ids(client, job)
        assert len(set(ids)) == 2
        with self._session(client):
            response = client.post(f"/api/v1/jobs/{job.id}/segments/{ids[1]}/accept")
        assert [e["accepted"] for e in response.json()["dialogue_entries"]] == [False, True]

    def test_text_that_looks_like_an_occurrence_count_does_not_collide(self, client, as_current_user, mocker):
        job = self._job()
        base = job.dialogue_entries[1]
        job.dialogue_entries = [base, dict(base), {**base, "text": f"{base['text']}|1"}]
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
        assert len(set(self._ids(client, job))) == 3
