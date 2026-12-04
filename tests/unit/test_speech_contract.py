"""The Azure Speech calls transcribe-api makes, as scenarios run on the Speech stub serving HTTP and, opt-in, on real
Azure Speech, so that the stub answers as Speech does (DIAAT-365).

Real Speech needs TEST_AZURE_SPEECH_ENDPOINT (the resource's custom-subdomain endpoint), TEST_AZURE_SPEECH_AUDIO_URL (a
recording of speech that Speech can fetch, such as a SAS URL) and TEST_AZURE_SPEECH_KEY, or no key for an Entra token
from `az login`. A job there takes minutes.
"""

import asyncio
import os
import time
from dataclasses import dataclass
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import pytest

from tests.unit.speech_stubs import point_speech_at, silent_wav
from transcribe_api.runtime.settings_recording import get_settings
from transcribe_api.stt.batch_client import (
    check_speech_available,
    delete_batch_job,
    get_batch_job_status,
    get_batch_results,
    submit_batch_job,
)
from transcribe_api.stt.fast_client import transcribe_audio_with_azure
from transcribe_api.stt.speech_auth import speech_auth_headers

FINISHED = ("Succeeded", "Failed")


@dataclass(frozen=True)
class Speech:
    endpoint: str
    audio_url: str
    audio: bytes
    audio_name: str
    seconds_between_polls: float
    seconds_to_finish: float


def _stub(request) -> Speech:
    endpoint = request.getfixturevalue("speech_stub_server")
    audio_url = "https://teststorage.blob.core.windows.net/test-container/uploads/u1/hearing.wav"
    return Speech(endpoint, audio_url, silent_wav(), "hearing.wav", 0.0, 10.0)


def _azure(monkeypatch) -> Speech:
    endpoint = os.environ.get("TEST_AZURE_SPEECH_ENDPOINT", "").rstrip("/")
    audio_url = os.environ.get("TEST_AZURE_SPEECH_AUDIO_URL", "")
    if not (endpoint and audio_url):
        pytest.skip("needs real Azure Speech: TEST_AZURE_SPEECH_ENDPOINT and TEST_AZURE_SPEECH_AUDIO_URL")
    point_speech_at(monkeypatch, endpoint, os.environ.get("TEST_AZURE_SPEECH_KEY", ""))
    audio = httpx.get(audio_url, timeout=120).raise_for_status().content
    name = PurePosixPath(urlsplit(audio_url).path).name or "recording.wav"
    return Speech(endpoint, audio_url, audio, name, 15.0, 1800.0)


@pytest.fixture(
    params=[
        pytest.param("stub", marks=pytest.mark.speech_stub),
        pytest.param("azure", marks=pytest.mark.azure_speech),
    ]
)
def speech(request, monkeypatch) -> Speech:
    return _stub(request) if request.param == "stub" else _azure(monkeypatch)


async def _finished(job_url: str, speech: Speech) -> dict:
    deadline = time.monotonic() + speech.seconds_to_finish
    while (status := await get_batch_job_status(job_url))["status"] not in FINISHED:
        assert time.monotonic() < deadline, f"the job is still {status['status']}"
        await asyncio.sleep(speech.seconds_between_polls)
    return status


async def _authorised_get(url: str) -> httpx.Response:
    headers = await speech_auth_headers(get_settings().AZURE_SPEECH_KEY)
    async with httpx.AsyncClient(timeout=30) as client:
        return await client.get(url, headers=headers)


async def test_a_recording_is_transcribed_and_its_job_deleted(speech):
    job_url = await submit_batch_job(speech.audio_url, f"contract-{uuid4()}")
    try:
        assert "/speechtotext/v3.2/transcriptions/" in job_url

        assert (await _finished(job_url, speech))["status"] == "Succeeded"
        entries = await get_batch_results(job_url)
        assert entries and all(entry.text for entry in entries)
    finally:
        await delete_batch_job(job_url)

    assert (await _authorised_get(job_url)).status_code == 404


@pytest.mark.speech_stub
async def test_a_run_that_fails_still_deletes_its_job(request, monkeypatch):
    speech = _stub(request)
    submit = submit_batch_job
    submitted: list[str] = []

    async def submit_and_note(audio_url: str, name: str) -> str:
        submitted.append(await submit(audio_url, name))
        return submitted[-1]

    async def unreadable_results(job_url: str) -> list:
        raise RuntimeError("the results could not be read")

    monkeypatch.setattr(f"{__name__}.submit_batch_job", submit_and_note)
    monkeypatch.setattr(f"{__name__}.get_batch_results", unreadable_results)

    with pytest.raises(RuntimeError):
        await test_a_recording_is_transcribed_and_its_job_deleted(speech)

    assert (await _authorised_get(submitted[0])).status_code == 404


async def test_an_upload_is_transcribed_at_once(speech, tmp_path):
    audio = tmp_path / speech.audio_name
    audio.write_bytes(speech.audio)

    entries = await transcribe_audio_with_azure(audio)

    assert entries and all(entry.text for entry in entries)


async def test_the_health_check_reaches_speech(speech):
    await check_speech_available(timeout_s=30)


async def test_an_unknown_transcription_is_not_found(speech):
    response = await _authorised_get(f"{speech.endpoint}/speechtotext/v3.2/transcriptions/{uuid4()}")

    assert response.status_code == 404


async def test_a_request_with_no_key_or_token_is_refused(speech):
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(f"{speech.endpoint}/speechtotext/v3.2/models/base", params={"top": 1})

    assert response.status_code == 401
