"""DIAAT-458: automated announcements in the transcript a route returns, and marking a section
either way (PATCH /api/v1/jobs/{job_id}/segments/{segment}/kind). Every transcript is made up."""

import uuid
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from tests.unit.jurisdiction_fixtures import IAC_JURISDICTION_ID
from tests.unit.recording.unit.audio.announcement_helpers import (
    ANNOUNCEMENT_TEXT,
    CLERK,
    JUDGE,
    VOICE,
    announcement,
    azure_phrase,
    stored,
    waiting_room,
)
from transcribe_api.api.app import create_app
from transcribe_api.api.routes_recording import _announcements_on
from transcribe_api.domain.auth.app_token import Context
from transcribe_api.domain.auth.auth_models_recording import AuthenticatedUser
from transcribe_api.domain.auth.dependencies_recording import get_current_user
from transcribe_api.domain.models_recording import JobStatus, SpeechBatchJob, User
from transcribe_api.runtime.db_recording import get_session

_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


def _hearing() -> list[dict]:
    """Three announcements, then a hearing of two sections."""
    return stored(
        *waiting_room(3),
        azure_phrase("Good morning, this is the hearing.", 60.0, JUDGE, confidence=0.9),
        azure_phrase("Thank you.", 65.0, CLERK, confidence=0.5),
    )


def _job(entries: list[dict]) -> SpeechBatchJob:
    job = SpeechBatchJob(
        id=uuid.uuid4(),
        caller_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        user_id=_USER_ID,
        audio_url="https://storage.example.com/audio.wav?sig=token",
        locale="en-GB",
        status=JobStatus.SUCCEEDED,
        metadata_={},
        dialogue_entries=entries,
    )
    job.created_datetime = datetime(2026, 1, 1, tzinfo=UTC)
    return job


@pytest.fixture
def client():
    app = create_app()
    user = User(
        id=_USER_ID,
        azure_user_id="test-azure-user",
        email="test@example.com",
        role="Judge",
        created_datetime=datetime(2026, 1, 1, tzinfo=UTC),
    )
    app.dependency_overrides[get_current_user] = lambda: AuthenticatedUser(db_user=user, ctx=Context("IAC", "Judge"))
    app.dependency_overrides[get_session] = lambda: MagicMock()
    app.dependency_overrides[_announcements_on] = lambda: True
    return TestClient(app)


@pytest.fixture
def switched_off(client):
    client.app.dependency_overrides[_announcements_on] = lambda: False


def _serve(mocker, job: SpeechBatchJob) -> SpeechBatchJob:
    mocker.patch("transcribe_api.api.routes_recording.get_job_by_id", return_value=job)
    return job


def _entries(client, job: SpeechBatchJob) -> list[dict]:
    response = client.get(f"/api/v1/jobs/{job.id}")
    assert response.status_code == 200
    return response.json()["dialogue_entries"]


def _mark(client, job: SpeechBatchJob, segment: str, **body):
    return client.patch(f"/api/v1/jobs/{job.id}/segments/{segment}/kind", json=body)


class TestReadingATranscript:
    def test_a_run_of_announcements_comes_as_one_marked_section_without_its_words(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))

        run, judge, clerk = _entries(client, job)

        assert (run["kind"], run["repeat_count"]) == ("announcement", 3)
        assert run["words"] is None
        assert run["alternatives"] is None
        assert run["repeats"] == [
            {"text": ANNOUNCEMENT_TEXT, "start_time": pytest.approx(start), "end_time": pytest.approx(start + 2.8), "known": True}
            for start in (5.0, 20.0, 35.0)
        ]
        assert [(entry["kind"], entry["repeats"]) for entry in (judge, clerk)] == [(None, None), (None, None)]
        assert judge["words"] and clerk["alternatives"]

    def test_the_figures_leave_the_announcements_out(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))

        body = client.get(f"/api/v1/jobs/{job.id}").json()

        assert body["accuracy"]["words_transcribed"] == 8
        assert [item["speaker"] for item in body["needs_review"]] == ["Speaker 2"]

    def test_a_read_writes_nothing(self, client, mocker):
        entries = _hearing()
        job = _serve(mocker, _job(entries))

        _entries(client, job)

        assert job.dialogue_entries is entries
        assert all(entry["kind"] is None for entry in entries)

    def test_a_divided_section_keeps_the_same_ids_from_one_read_to_the_next(self, client, mocker):
        mixed = stored(
            announcement(5.0, speaker=CLERK),
            azure_phrase("I think we are all here now.", 12.0, CLERK),
            announcement(20.0, speaker=CLERK),
        )
        job = _serve(mocker, _job(mixed))

        first_read = _entries(client, job)
        second_read = _entries(client, job)

        assert [entry["kind"] for entry in first_read] == ["announcement", None, "announcement"]
        assert [entry["id"] for entry in first_read] == [entry["id"] for entry in second_read]
        assert len({entry["id"] for entry in first_read}) == 3

    def test_switched_off_the_transcript_is_as_it_always_was(self, client, mocker, switched_off):
        job = _serve(mocker, _job(_hearing()))

        run, _judge, _clerk = _entries(client, job)

        assert (run["kind"], run["repeat_count"], run["repeats"]) == (None, None, None)
        assert len(run["words"]) == 21
        assert client.get(f"/api/v1/jobs/{job.id}").json()["accuracy"]["words_transcribed"] == 29

    def test_switched_off_a_stored_mark_changes_nothing(self, client, mocker, switched_off):
        [run] = stored(*waiting_room(3))
        job = _serve(mocker, _job([{**run, "kind": "announcement", "repeat_count": 3}]))

        [entry] = _entries(client, job)

        assert (entry["kind"], entry["repeat_count"], entry["repeats"]) == (None, None, None)
        assert len(entry["words"]) == 21

    def test_switched_off_after_an_edit_made_while_on_a_divided_section_stays_divided(self, client, mocker):
        [mixed] = stored(
            announcement(5.0, speaker=CLERK),
            azure_phrase("I think we are all here now.", 12.0, CLERK),
        )
        job = _serve(mocker, _job([mixed]))
        run, speech = _entries(client, job)
        renamed = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{speech['id']}/speaker",
            json={"speaker": "Mr Example", "apply_to_all": True},
        )
        assert renamed.status_code == 200
        client.app.dependency_overrides[_announcements_on] = lambda: False

        once_marked, spoken = _entries(client, job)

        assert (once_marked["kind"], once_marked["text"]) == (None, ANNOUNCEMENT_TEXT)
        assert (once_marked["speaker"], spoken["speaker"]) == (run["speaker"], "Mr Example")
        assert once_marked["words"] + spoken["words"] == mixed["words"]


class TestASubmissionReplayed:
    def _replay(self, client, mocker):
        mixed = stored(
            announcement(5.0, speaker=CLERK),
            azure_phrase("I think we are all here now.", 12.0, CLERK),
        )
        job = _serve(mocker, _job(mixed))
        job.jurisdiction_id = IAC_JURISDICTION_ID
        mocker.patch("transcribe_api.api.routes_recording.get_job_by_idempotency_key_for_user", return_value=job)
        response = client.post(
            "/api/v1/jobs",
            json={
                "audio_url": "https://storage.example.com/audio.wav?sig=token",
                "idempotency_key": "made-up-key",
                "metadata": {"transcription_id": "t-1", "user_id": "u-1"},
            },
        )
        assert response.status_code == 201
        return job, response.json()["dialogue_entries"]

    def test_the_finished_transcript_comes_back_as_a_read_gives_it(self, client, mocker):
        job, replayed = self._replay(client, mocker)

        assert [section["kind"] for section in replayed] == ["announcement", None]
        assert [section["id"] for section in replayed] == [section["id"] for section in _entries(client, job)]

    def test_switched_off_it_comes_back_as_it_always_did(self, client, mocker, switched_off):
        _, replayed = self._replay(client, mocker)

        assert [section["kind"] for section in replayed] == [None]


class TestEditingAnAnnouncement:
    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("patch", "", {"corrected_text": "Something else"}),
            ("patch", "/words", {"start_word_index": 0, "end_word_index": 0, "corrected_text": "Awaiting"}),
            ("post", "/accept", None),
            ("post", "/rollback", None),
            ("post", "/merge-next", {}),
            ("patch", "/speaker", {"speaker": "Announcer"}),
        ],
    )
    def test_is_refused_until_it_is_marked_as_speech(self, client, mocker, method, path, body):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]

        response = getattr(client, method)(f"/api/v1/jobs/{job.id}/segments/{run['id']}{path}", json=body)

        assert response.status_code == 422
        assert "automated announcement" in response.json()["detail"]

    def test_a_section_is_not_combined_with_an_announcement_after_it(self, client, mocker):
        entries = stored(azure_phrase("Is anyone there yet?", 0.0, CLERK), *waiting_room(2))
        job = _serve(mocker, _job(entries))
        speech = _entries(client, job)[0]

        response = client.post(f"/api/v1/jobs/{job.id}/segments/{speech['id']}/merge-next", json={})

        assert response.status_code == 422
        assert "automated announcement" in response.json()["detail"]

    def test_renaming_a_speaker_everywhere_leaves_announcements_as_they_were(self, client, mocker):
        audited = mocker.patch("transcribe_api.api.routes_recording.audited")
        mixed = stored(
            announcement(5.0, speaker=CLERK),
            azure_phrase("I think we are all here now.", 12.0, CLERK),
            announcement(20.0, speaker=CLERK),
            azure_phrase("Good morning.", 60.0, JUDGE),
            azure_phrase("Thank you.", 65.0, CLERK),
        )
        job = _serve(mocker, _job(mixed))
        first, speech, second, judge, thanks = _entries(client, job)
        label = speech["speaker"]
        assert [entry["speaker"] for entry in (first, second, thanks)] == [label] * 3
        audited.reset_mock()

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{speech['id']}/speaker",
            json={"speaker": "Mr Example", "apply_to_all": True},
        )

        assert response.status_code == 200
        assert [(entry["kind"], entry["speaker"]) for entry in response.json()["dialogue_entries"]] == [
            ("announcement", label),
            (None, "Mr Example"),
            ("announcement", label),
            (None, judge["speaker"]),
            (None, "Mr Example"),
        ]
        detail = audited.return_value.__enter__.return_value.detail.update.call_args.args[0]
        assert detail["segments_changed"] == 2

    def test_switched_off_renaming_a_speaker_everywhere_covers_a_section_once_marked(self, client, mocker, switched_off):
        [run] = stored(*waiting_room(2))
        [speech] = stored(azure_phrase("Hello, can anyone hear me?", 40.0, VOICE))
        job = _serve(mocker, _job([{**run, "kind": "announcement", "repeat_count": 2}, speech]))
        marked, heard_after = _entries(client, job)
        assert marked["speaker"] == heard_after["speaker"]

        response = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{heard_after['id']}/speaker",
            json={"speaker": "Mr Example", "apply_to_all": True},
        )

        assert response.status_code == 200
        assert [entry["speaker"] for entry in response.json()["dialogue_entries"]] == ["Mr Example"] * 2
        # A name is not a change to its words: the mark stays for when it is switched on again.
        assert job.dialogue_entries[0]["kind"] == "announcement"

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("patch", "", {"corrected_text": "Something a person corrected."}),
            ("patch", "/words", {"start_word_index": 0, "end_word_index": 0, "corrected_text": "Awaiting"}),
            ("post", "/accept", None),
        ],
    )
    def test_switched_off_a_change_to_a_marked_section_takes_its_mark_away(self, client, mocker, method, path, body):
        [run] = stored(*waiting_room(3))
        [later] = stored(*waiting_room(2, start=100.0))
        job = _serve(
            mocker,
            _job(
                [
                    {**run, "kind": "announcement", "repeat_count": 3},
                    {**later, "kind": "announcement", "repeat_count": 2},
                    *stored(azure_phrase("Good morning.", 200.0, JUDGE)),
                ]
            ),
        )
        client.app.dependency_overrides[_announcements_on] = lambda: False
        shown_as_speech = _entries(client, job)[0]

        response = getattr(client, method)(f"/api/v1/jobs/{job.id}/segments/{shown_as_speech['id']}{path}", json=body)

        assert response.status_code == 200
        client.app.dependency_overrides[_announcements_on] = lambda: True
        changed, untouched, _judge = _entries(client, job)
        assert (changed["kind"], changed["repeat_count"], changed["repeats"]) == (None, None, None)
        assert len(changed["words"]) == 21
        assert (untouched["kind"], untouched["repeat_count"]) == ("announcement", 2)


class TestMarkingASection:
    def test_one_time_it_was_heard_becomes_a_speech_section(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]

        response = _mark(client, job, run["id"], kind="speech", phrase_index=1)

        assert response.status_code == 200
        before, speech, after, _judge, _clerk = response.json()["dialogue_entries"]
        assert [(e["kind"], e["repeat_count"]) for e in (before, speech, after)] == [
            ("announcement", 1),
            ("speech", None),
            ("announcement", 1),
        ]
        assert before["id"] == run["id"]
        assert speech["text"] == ANNOUNCEMENT_TEXT
        assert [word["text"] for word in speech["words"]] == ["waiting", "for", "the", "conference", "host", "to", "join"]
        assert speech["start_time"] == pytest.approx(20.0)
        assert [entry["kind"] for entry in job.dialogue_entries[:3]] == ["announcement", "speech", "announcement"]

    def test_it_counts_towards_the_figures_again(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]

        body = _mark(client, job, run["id"], kind="speech", phrase_index=1).json()

        assert body["accuracy"]["words_transcribed"] == 8 + 7

    def test_a_speech_section_can_be_marked_as_an_announcement_again(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]
        speech = _mark(client, job, run["id"], kind="speech", phrase_index=1).json()["dialogue_entries"][1]

        response = _mark(client, job, speech["id"], kind="announcement")

        assert response.status_code == 200
        kinds = [(e["kind"], e["repeat_count"]) for e in response.json()["dialogue_entries"][:3]]
        assert kinds == [("announcement", 1)] * 3
        assert response.json()["accuracy"]["words_transcribed"] == 8

    def test_the_whole_section_becomes_speech_without_a_phrase(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]

        response = _mark(client, job, run["id"], kind="speech")

        whole = response.json()["dialogue_entries"][0]
        assert (whole["kind"], whole["id"], len(whole["words"])) == ("speech", run["id"], 21)
        assert len(response.json()["dialogue_entries"]) == 3

    def test_a_section_the_rule_missed_is_marked_and_quotes_its_own_words(self, client, mocker):
        entries = stored(
            azure_phrase("Waiting for the conference toast to join.", 5.0, VOICE),
            azure_phrase("Good morning, this is the hearing.", 60.0, JUDGE),
        )
        job = _serve(mocker, _job(entries))
        garbled = _entries(client, job)[0]
        assert garbled["kind"] is None

        marked = _mark(client, job, garbled["id"], kind="announcement").json()["dialogue_entries"][0]

        assert (marked["kind"], marked["repeat_count"], marked["id"]) == ("announcement", 1, garbled["id"])
        assert [(line["text"], line["known"]) for line in marked["repeats"]] == [
            ("Waiting for the conference toast to join.", False)
        ]

    def test_a_word_corrected_before_the_section_is_marked_shows_as_corrected(self, client, mocker):
        entries = stored(
            azure_phrase("Waiting for the conference toast to join.", 5.0, VOICE),
            azure_phrase("Good morning, this is the hearing.", 60.0, JUDGE),
        )
        job = _serve(mocker, _job(entries))
        garbled = _entries(client, job)[0]
        misheard = [word["text"] for word in garbled["words"]].index("toast")
        corrected = client.patch(
            f"/api/v1/jobs/{job.id}/segments/{garbled['id']}/words",
            json={"start_word_index": misheard, "end_word_index": misheard, "corrected_text": "host"},
        )
        assert corrected.status_code == 200

        marked = _mark(client, job, garbled["id"], kind="announcement").json()["dialogue_entries"][0]

        assert (marked["kind"], marked["repeat_count"]) == ("announcement", 1)
        assert [(line["text"], line["known"]) for line in marked["repeats"]] == [
            ("waiting for the conference host to join", True)
        ]

    def test_taking_that_mark_back_leaves_the_section_as_it_was(self, client, mocker):
        entries = stored(
            azure_phrase("Good morning.", 60.0, JUDGE),
            azure_phrase("Can everyone hear me clearly?", 62.0, JUDGE),
            azure_phrase("Yes, judge.", 66.0, CLERK),
        )
        job = _serve(mocker, _job(entries))
        before = _entries(client, job)
        marked = _mark(client, job, before[0]["id"], kind="announcement").json()["dialogue_entries"][0]
        assert (marked["kind"], marked["repeat_count"], len(marked["repeats"])) == ("announcement", 1, 1)

        response = _mark(client, job, marked["id"], kind="speech")

        assert response.status_code == 200
        assert response.json()["dialogue_entries"] == before

    def test_it_is_audited_as_an_edit_without_any_text(self, client, mocker):
        audited = mocker.patch("transcribe_api.api.routes_recording.audited")
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]
        audited.reset_mock()

        sections = _mark(client, job, run["id"], kind="speech", phrase_index=1).json()["dialogue_entries"][:3]

        assert audited.call_args.args[0] == "transcript.edit"
        detail = audited.return_value.__enter__.return_value.detail.update.call_args.args[0]
        assert detail == {
            "kind": "mark_speech",
            "segment": run["id"],
            "phrase_index": 1,
            "segments": [section["id"] for section in sections],
        }

    @pytest.mark.parametrize(
        ("target", "body", "reason"),
        [
            ("run", {"kind": "announcement"}, "already marked as an announcement"),
            ("speech", {"kind": "speech"}, "not an automated announcement"),
            ("speech", {"kind": "announcement", "phrase_index": 0}, "phrase_index applies only"),
            ("run", {"kind": "speech", "phrase_index": 3}, "No such phrase"),
        ],
    )
    def test_a_mark_that_makes_no_sense_is_refused(self, client, mocker, target, body, reason):
        job = _serve(mocker, _job(_hearing()))
        run, judge, _clerk = _entries(client, job)

        response = _mark(client, job, (run if target == "run" else judge)["id"], **body)

        assert response.status_code == 422
        assert reason in response.json()["detail"]

    def test_any_other_error_in_dividing_a_section_is_not_passed_on_as_a_refusal(self, client, mocker):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]
        mocker.patch(
            "transcribe_api.api.routes_recording.as_speech", side_effect=ValueError(f"invalid: {ANNOUNCEMENT_TEXT}")
        )

        with pytest.raises(ValueError, match="invalid"):
            _mark(client, job, run["id"], kind="speech", phrase_index=1)

    @pytest.mark.parametrize("body", [{}, {"kind": "noise"}, {"kind": "speech", "phrase_index": -1}])
    def test_a_malformed_request_is_refused(self, client, mocker, body):
        job = _serve(mocker, _job(_hearing()))
        run = _entries(client, job)[0]

        assert _mark(client, job, run["id"], **body).status_code == 422

    def test_switched_off_it_is_refused(self, client, mocker, switched_off):
        job = _serve(mocker, _job(_hearing()))
        segment = _entries(client, job)[0]

        response = _mark(client, job, segment["id"], kind="announcement")

        assert response.status_code == 403

    @pytest.mark.parametrize("on", [True, False], ids=["switched_on", "switched_off"])
    def test_another_users_recording_is_not_found_and_the_attempt_is_recorded(self, client, mocker, on):
        job = _job(_hearing())
        run = _entries(client, _serve(mocker, job))[0]
        job.user_id = uuid.uuid4()
        client.app.dependency_overrides[_announcements_on] = lambda: on
        write_audit = mocker.patch("transcribe_api.api.routes_recording.write_audit")

        assert _mark(client, job, run["id"], kind="speech").status_code == 404
        [record] = [call.args[0] for call in write_audit.call_args_list]
        assert (record.outcome, record.object_id, record.detail) == ("denied", job.id, {"reason": "not_owner"})
