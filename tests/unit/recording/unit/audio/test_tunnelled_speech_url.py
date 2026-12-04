"""A developer's Azurite reached through a tunnel (AZURE_STORAGE_PUBLIC_BLOB_ENDPOINT): the URL Azure Speech is handed
is on the tunnel and reads the audio by its SAS alone, whatever host name the tunnel gives Azurite."""

from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

from transcribe_api.runtime import settings_dictation, settings_recording
from transcribe_api.runtime.blob_recording import AsyncAzureBlobManager

BLOB = "uploads/u1/hearing.wav"


def _blob_endpoint(connection_string: str) -> str:
    fields = dict(part.split("=", 1) for part in connection_string.split(";") if part)
    return fields["BlobEndpoint"]


def _under_another_host_name(endpoint: str) -> str:
    """The same Azurite under another name for the same machine, as a tunnel's own host name is."""
    parts = urlsplit(endpoint)
    other = "127.0.0.1" if parts.hostname == "localhost" else "localhost"
    return urlunsplit(parts._replace(netloc=f"{other}:{parts.port}"))


@pytest.fixture
def tunnel(azurite_blob_storage, azurite_connection_string, monkeypatch):
    endpoint = _under_another_host_name(_blob_endpoint(azurite_connection_string))
    monkeypatch.setenv("AZURE_STORAGE_PUBLIC_BLOB_ENDPOINT", endpoint)
    settings_recording.get_settings.cache_clear()
    settings_dictation.get_settings.cache_clear()
    azurite_blob_storage.put(BLOB, b"the recording")
    return endpoint


def test_speech_reads_the_audio_through_the_tunnel_by_its_sas_alone(tunnel, azurite_blob_storage):
    url = AsyncAzureBlobManager().build_blob_url(BLOB)

    assert url.startswith(f"{tunnel}/{azurite_blob_storage.container}/{BLOB}?")
    response = httpx.get(url)
    assert response.status_code == 200 and response.content == b"the recording"


def test_without_its_sas_the_url_is_refused(tunnel):
    url = AsyncAzureBlobManager().build_blob_url(BLOB)

    assert httpx.get(url.split("?", 1)[0]).status_code in (403, 404)


def test_without_a_public_endpoint_the_url_is_the_plain_one_speech_reads_by_its_identity(azurite_blob_storage):
    manager = AsyncAzureBlobManager()

    assert manager.build_blob_url(BLOB) == f"{manager.account_url}/{azurite_blob_storage.container}/{BLOB}"
