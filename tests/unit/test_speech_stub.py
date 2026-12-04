"""The Speech stub (charts/transcribe-api/files/speech_stub.py) answering transcribe-api's own Speech clients in the test
process: the transcripts it gives. And that it runs on its own, as PR previews run it, and from a thread for one test."""

import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest

from tests.unit.speech_stubs import SERVER_THREAD_NAME, STUB_KEY, STUB_PATH, SpeechStubServer, silent_wav
from transcribe_api.stt.batch_client import get_batch_job_status, get_batch_results, get_model_details, submit_batch_job
from transcribe_api.stt.fast_client import transcribe_audio_with_azure

AUDIO_URL = "https://teststorage.blob.core.windows.net/test-container/uploads/u1/hearing.wav"
BASE_MODELS = "/speechtotext/v3.2/models/base?top=1"
KEY = {"Ocp-Apim-Subscription-Key": STUB_KEY}


async def _finished(job_url: str) -> dict:
    statuses = [await get_batch_job_status(job_url) for _ in range(2)]
    assert [status["status"] for status in statuses] == ["Running", "Succeeded"]
    return statuses[-1]


async def test_a_recording_is_transcribed_as_two_speakers_after_one_running_poll(speech_stub):
    job_url = await submit_batch_job(AUDIO_URL, "batch-hearing")
    await _finished(job_url)

    entries = await get_batch_results(job_url)

    assert [(entry.speaker, entry.text) for entry in entries] == [
        ("1", "Good morning, this is a test transcript from the Speech stub."),
        ("2", "No real audio was sent to Azure Speech for this job."),
    ]
    assert [word.text for word in entries[0].words if word.confidence < 0.7] == ["test"]
    assert entries[1].start_time == 6.0


async def test_each_part_of_a_long_recording_has_a_transcript_that_names_it(speech_stub):
    job_url = await submit_batch_job(AUDIO_URL, "batch-hearing-part-3")
    await _finished(job_url)

    entries = await get_batch_results(job_url)

    assert [entry.text for entry in entries] == ["Part 3 opens with speaker one.", "Part 3 answers with speaker two."]


async def test_the_model_of_a_finished_job_is_described(speech_stub):
    job_url = await submit_batch_job(AUDIO_URL, "batch-hearing")
    status = await _finished(job_url)

    model = await get_model_details(status["model"]["self"])

    assert model["displayName"] == "Speech stub base model"


async def test_a_test_can_see_what_was_submitted(speech_stub):
    await submit_batch_job(AUDIO_URL, "batch-hearing")

    (job,) = speech_stub.state.jobs.values()
    assert (job.display_name, job.content_urls) == ("batch-hearing", [AUDIO_URL])


async def test_a_dictation_upload_is_transcribed_as_two_speakers(speech_stub, tmp_path):
    audio = tmp_path / "dictation.wav"
    audio.write_bytes(silent_wav())

    entries = await transcribe_audio_with_azure(audio)

    assert [(entry.speaker, entry.text) for entry in entries] == [
        ("1", "Good morning, this dictation transcript comes from the Speech stub."),
        ("2", "No audio was sent to Azure Speech for this upload."),
    ]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _first_answer(url: str, stub: subprocess.Popen, timeout_s: float = 20.0) -> httpx.Response:
    deadline = time.monotonic() + timeout_s
    while True:
        try:
            return httpx.get(url, headers=KEY, timeout=5)
        except httpx.TransportError:
            if stub.poll() is not None:
                raise AssertionError(f"the stub exited: {stub.stderr.read().decode()}") from None
            if time.monotonic() > deadline:
                raise AssertionError("the stub did not answer") from None
            time.sleep(0.1)


@pytest.mark.speech_stub
def test_the_stub_runs_on_its_own_as_previews_run_it(tmp_path):
    """Isolated from this repository (-I, and run from elsewhere), as on the API image: it needs nothing from src/ or
    tests/."""
    port = _free_port()
    stub = subprocess.Popen(
        [sys.executable, "-I", str(STUB_PATH), "--port", str(port)],
        cwd=tmp_path,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        response = _first_answer(f"http://127.0.0.1:{port}{BASE_MODELS}", stub)
    finally:
        stub.terminate()
        stub.wait(timeout=10)

    assert response.status_code == 200
    assert len(response.json()["values"]) == 1


@pytest.mark.speech_stub
def test_the_stub_served_from_a_thread_is_gone_once_stopped():
    server = SpeechStubServer()
    url = f"{server.start()}{BASE_MODELS}"
    assert httpx.get(url, headers=KEY, timeout=5).status_code == 200

    server.stop()

    with pytest.raises(httpx.ConnectError):
        httpx.get(url, headers=KEY, timeout=5)


def test_no_stub_server_is_left_running_between_tests():
    """A server left running would share ``asyncio.sleep`` with the tests that replace it, and die when they do."""
    assert SERVER_THREAD_NAME not in {thread.name for thread in threading.enumerate()}
