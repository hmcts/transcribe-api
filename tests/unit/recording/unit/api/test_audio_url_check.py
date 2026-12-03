"""The SSRF check on a job's audio_url (routes_recording._reject_private_url), outside local and test."""

import socket
from types import SimpleNamespace

import pytest

from transcribe_api.api import routes_recording

OWN_STORAGE = "https://preview-azurite.blob.core.windows.net/audio/uploads/u/a.wav"


@pytest.fixture
def preview(monkeypatch):
    settings = SimpleNamespace(ENVIRONMENT="preview", AZURE_STORAGE_ACCOUNT_NAME="preview-azurite")
    monkeypatch.setattr(routes_recording, "get_settings", lambda: settings)
    return settings


def _resolves_to(monkeypatch, address: str | None) -> None:
    def getaddrinfo(host, port):
        if address is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, 0))]

    monkeypatch.setattr(routes_recording.socket, "getaddrinfo", getaddrinfo)


def test_accepts_the_services_own_storage_account_though_its_name_resolves_nowhere(preview, monkeypatch):
    _resolves_to(monkeypatch, None)

    routes_recording._reject_private_url(OWN_STORAGE, "audio_url")


@pytest.mark.parametrize(
    "url",
    [
        "https://elsewhere.blob.core.windows.net/audio/a.wav",
        "https://preview-azurite.blob.core.windows.net.attacker.example/a.wav",
        "http://preview-azurite.blob.core.windows.net/audio/a.wav",
        "https://preview-azurite.blob.core.windows.net:8443/audio/a.wav",
    ],
)
def test_still_refuses_any_other_host_that_resolves_nowhere(preview, monkeypatch, url):
    _resolves_to(monkeypatch, None)

    with pytest.raises(ValueError, match="could not be resolved"):
        routes_recording._reject_private_url(url, "audio_url")


def test_without_a_storage_account_nothing_is_exempt(preview, monkeypatch):
    preview.AZURE_STORAGE_ACCOUNT_NAME = ""
    _resolves_to(monkeypatch, None)

    with pytest.raises(ValueError, match="could not be resolved"):
        routes_recording._reject_private_url("https://.blob.core.windows.net/a.wav", "audio_url")


def test_still_refuses_a_host_on_a_private_address(preview, monkeypatch):
    _resolves_to(monkeypatch, "10.0.0.5")

    with pytest.raises(ValueError, match="private/internal address"):
        routes_recording._reject_private_url("https://storage.example.com/a.wav", "audio_url")


def test_accepts_a_host_on_a_public_address(preview, monkeypatch):
    _resolves_to(monkeypatch, "20.60.0.1")

    routes_recording._reject_private_url("https://storage.example.com/a.wav", "audio_url")
