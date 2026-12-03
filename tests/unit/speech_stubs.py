"""The Speech stub (charts/transcribe-api/files/speech_stub.py) as the Azure Speech of the code under test: in the test
process for unit and functional tests, or serving HTTP on localhost for integration tests."""

import importlib.util
import io
import sys
import threading
import time
import wave
from functools import cache
from pathlib import Path
from types import ModuleType

import httpx
import uvicorn
from fastapi import FastAPI

STUB_PATH = Path(__file__).resolve().parents[2] / "charts" / "transcribe-api" / "files" / "speech_stub.py"
STUB_KEY = "speech-stub"
IN_PROCESS_ENDPOINT = "https://speech-stub.test"
SERVER_THREAD_NAME = "speech-stub"

_installed: FastAPI | None = None


@cache
def speech_stub_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("speech_stub", STUB_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def silent_wav(seconds: float = 1.0) -> bytes:
    """A recording for the stub, which never listens to it."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as recording:
        recording.setnchannels(1)
        recording.setsampwidth(2)
        recording.setframerate(16_000)
        recording.writeframes(b"\x00\x00" * int(seconds * 16_000))
    return buffer.getvalue()


def point_speech_at(monkeypatch, endpoint: str, key: str = STUB_KEY) -> None:
    """The Speech endpoint and key of both settings: an empty key means the Entra credential, as in AKS."""
    from transcribe_api.runtime import settings_dictation, settings_recording

    monkeypatch.setenv("AZURE_SPEECH_ENDPOINT", endpoint)
    monkeypatch.setenv("AZURE_SPEECH_KEY", key)
    settings_recording.get_settings.cache_clear()
    settings_dictation.get_settings.cache_clear()


def install_speech_stub(monkeypatch, **options) -> FastAPI:
    """The stub in the test process, at IN_PROCESS_ENDPOINT: every httpx.AsyncClient reaches it there, and only there."""
    app = speech_stub_module().create_app(**options)
    transport = httpx.ASGITransport(app=app)

    class AsyncClient(httpx.AsyncClient):
        def __init__(self, *args, **kwargs):
            mounts = {**(kwargs.pop("mounts", None) or {}), IN_PROCESS_ENDPOINT: transport}
            super().__init__(*args, mounts=mounts, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", AsyncClient)
    monkeypatch.setattr(sys.modules[__name__], "_installed", app)
    point_speech_at(monkeypatch, IN_PROCESS_ENDPOINT)
    return app


def installed_speech_stub() -> FastAPI:
    """The app install_speech_stub put in place for the running test."""
    assert _installed is not None, "no Speech stub is installed: use the speech_stub fixture or install_speech_stub"
    return _installed


def stub_job(job_url: str):
    """The installed stub's record of the job at job_url: what was submitted, and its state."""
    return installed_speech_stub().state.jobs[job_url.rsplit("/", 1)[1]]


class SpeechStubServer:
    """The stub serving HTTP on a free localhost port, from a thread of the test process."""

    def __init__(self, **options) -> None:
        config = uvicorn.Config(
            speech_stub_module().create_app(**options), host="127.0.0.1", port=0, log_level="warning", lifespan="off"
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name=SERVER_THREAD_NAME, daemon=True)

    def start(self, timeout_s: float = 10.0) -> str:
        """Its endpoint, once it is listening."""
        self._thread.start()
        deadline = time.monotonic() + timeout_s
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                raise RuntimeError("the Speech stub did not start")
            time.sleep(0.01)
        (listening,) = self._server.servers[0].sockets
        return f"http://127.0.0.1:{listening.getsockname()[1]}"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
