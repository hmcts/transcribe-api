"""DIAAT-458: recognising automated announcements in a transcript (stt/announcements.py).

Every transcript here is made up.
"""

from dataclasses import replace

import pytest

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
from transcribe_api.domain.models_recording import DialogueEntry
from transcribe_api.stt.accuracy import compute_accuracy
from transcribe_api.stt.announcements import (
    ANNOUNCEMENT,
    SPEECH,
    NoSuchPhraseError,
    as_announcement,
    as_speech,
    classify,
    heard,
    phrases,
    repeats,
)


class TestRepeats:
    @pytest.mark.parametrize(
        "text",
        [
            "Waiting for the conference host to join.",
            "waiting for the conference host to join",
            "WAITING FOR THE CONFERENCE HOST TO JOIN!",
            "Waiting, for the conference host to join...",
            "Waiting for the conference.",
            "Host to join.",
        ],
    )
    def test_a_known_wording_counts_once_whatever_its_case_and_punctuation(self, text):
        assert repeats(text) == 1

    def test_a_phrase_that_says_it_several_times_counts_each(self):
        assert repeats(f"{ANNOUNCEMENT_TEXT} {ANNOUNCEMENT_TEXT} {ANNOUNCEMENT_TEXT}") == 3

    @pytest.mark.parametrize(
        "text",
        [
            "",
            "Good morning.",
            "Waiting for the conference host",
            "We are waiting for the conference host to join.",
            "We are waiting for the conference.",
            "Waiting for the conference host to join. Can you hear me?",
            "Waiting for the conference toast to join.",
            "Can you hear me? Can you hear me? Can you hear me?",
        ],
    )
    def test_anything_else_is_not_an_announcement(self, text):
        assert repeats(text) == 0


class TestClassify:
    def test_a_run_of_announcements_is_one_marked_section(self):
        [section] = classify(stored(*waiting_room(40)))

        assert section["kind"] == ANNOUNCEMENT
        assert section["repeat_count"] == 40

    def test_a_message_split_between_two_phrases_is_an_announcement(self):
        [section] = classify(
            stored(
                azure_phrase("Waiting for the conference.", 5.0, VOICE),
                azure_phrase("Host to join.", 7.0, VOICE),
            )
        )

        assert section["kind"] == ANNOUNCEMENT
        assert [line.text for line in heard(section)] == ["Waiting for the conference.", "Host to join."]

    def test_speech_is_returned_as_it_was_given(self):
        entries = stored(
            azure_phrase("Good morning.", 0.0, JUDGE),
            azure_phrase("Can you hear me? Can you hear me?", 3.0, CLERK),
        )

        result = classify(entries)

        assert all(given is returned for given, returned in zip(entries, result, strict=True))
        assert all(section["kind"] is None for section in result)

    def test_speech_before_and_after_stays(self):
        entries = stored(
            azure_phrase("Is anyone there yet?", 0.0, CLERK),
            *waiting_room(3, start=5.0),
            azure_phrase("Good morning, this is the hearing.", 60.0, JUDGE),
        )

        kinds = [(section.get("kind"), section["text"]) for section in classify(entries)]

        assert kinds == [
            (None, "Is anyone there yet?"),
            (ANNOUNCEMENT, " ".join([ANNOUNCEMENT_TEXT] * 3)),
            (None, "Good morning, this is the hearing."),
        ]

    def test_a_section_that_mixes_them_is_divided_at_its_phrases(self):
        """The announcement voice and a person were given the same speaker number."""
        [mixed] = stored(
            announcement(5.0, speaker=CLERK),
            announcement(20.0, speaker=CLERK),
            azure_phrase("I think we are all here now.", 30.0, CLERK, confidence=0.6),
            announcement(40.0, speaker=CLERK),
        )

        first, speech, last = classify([mixed])

        assert (first["kind"], first["repeat_count"]) == (ANNOUNCEMENT, 2)
        assert (last["kind"], last["repeat_count"]) == (ANNOUNCEMENT, 1)
        assert speech.get("kind") is None
        assert speech["text"] == "I think we are all here now."
        assert speech["confidence"] == pytest.approx(0.6)
        assert speech["speaker"] == mixed["speaker"]
        assert [word["text"] for word in speech["words"]] == ["i", "think", "we", "are", "all", "here", "now"]
        assert (speech["alternatives"][0]["start_word_index"], speech["alternatives"][0]["end_word_index"]) == (0, 6)
        assert speech["start_time"] == pytest.approx(30.0)
        assert first["start_time"] == mixed["start_time"]
        assert last["end_time"] == mixed["end_time"]
        assert [section.get("id") for section in (first, speech, last)] == [None, None, None]

    def test_the_parts_of_a_divided_section_account_for_every_word(self):
        [mixed] = stored(
            azure_phrase("Hello?", 1.0, CLERK),
            announcement(5.0, speaker=CLERK),
            azure_phrase("Right, shall we start?", 12.0, CLERK),
        )

        parts = classify([mixed])

        assert [word for part in parts for word in part["words"]] == mixed["words"]
        assert " ".join(part["text"] for part in parts) == mixed["text"]

    def test_a_part_ends_with_its_latest_phrase_when_phrases_overlap(self):
        """The grouping lets a phrase start before the one it follows has ended."""
        [interrupted] = stored(
            azure_phrase("I think we are all here now and ready to begin.", 10.0, CLERK),
            azure_phrase("Yes.", 11.0, CLERK),
            announcement(20.0, speaker=CLERK),
        )
        [talked_over] = stored(
            azure_phrase("I think we are all here now and ready to begin.", 10.0, CLERK),
            announcement(11.0, speaker=CLERK),
        )

        speech, run = classify([interrupted])
        outlasting, within = classify([talked_over])

        assert speech["end_time"] == pytest.approx(14.4)
        assert speech["end_time"] == max(word["end_time"] for word in speech["words"])
        assert (run["start_time"], run["end_time"]) == (pytest.approx(20.0), interrupted["end_time"])
        # The section's end is the speech's here, so the announcement inside it keeps its own.
        assert outlasting["end_time"] == talked_over["end_time"] == pytest.approx(14.4)
        assert (within["start_time"], within["end_time"]) == (pytest.approx(11.0), pytest.approx(13.8))

    def test_when_two_parts_end_together_only_the_later_one_ends_where_the_section_does(self):
        """The announcement's words end with the speech's, and its phrase is wider than its words."""
        talked_over = {**announcement(11.6, speaker=CLERK), "durationInTicks": 4 * 10_000_000}
        [section] = stored(azure_phrase("I think we are all here now and ready to begin.", 10.0, CLERK), talked_over)

        speech, run = classify([section])

        assert speech["end_time"] == pytest.approx(14.4)
        assert run["end_time"] == section["end_time"] == pytest.approx(15.6)

    def test_an_announcement_joined_to_an_unfinished_sentence_comes_apart(self):
        """The grouping joins a short phrase to one that has not ended its sentence."""
        entries = stored(
            azure_phrase("So the appellant then went", 10.0, JUDGE),
            announcement(12.1, speaker=VOICE),
            azure_phrase("to the address on the form.", 16.0, JUDGE),
        )
        assert len(entries) == 1

        kinds = [section.get("kind") for section in classify(entries)]

        assert kinds == [None, ANNOUNCEMENT, None]

    def test_a_phrase_that_mixes_an_announcement_with_speech_stays_speech(self):
        entries = stored(azure_phrase(f"{ANNOUNCEMENT_TEXT} Yes, I can hear you.", 5.0, CLERK))

        assert classify(entries) == entries

    @pytest.mark.parametrize(
        "change",
        [
            {"corrected_text": "Waiting for the host."},
            {"accepted": True},
            {"merged": True},
            {"word_corrections": [{"start_word_index": 0, "end_word_index": 0, "text": "Awaiting"}]},
            {"kind": SPEECH},
        ],
    )
    def test_a_section_a_person_has_changed_or_marked_is_left_alone(self, change):
        [section] = stored(*waiting_room(3))
        touched = {**section, **change}

        assert classify([touched]) == [touched]

    def test_a_section_without_word_ranges_is_marked_only_if_it_is_nothing_else(self):
        [run] = stored(*waiting_room(2))
        [mixed] = stored(announcement(5.0, speaker=CLERK), azure_phrase("Hello?", 12.0, CLERK))
        without_ranges = [{**entry, "words": None, "alternatives": None} for entry in (run, mixed)]

        marked, left = classify(without_ranges)

        assert (marked["kind"], marked["repeat_count"]) == (ANNOUNCEMENT, 2)
        assert left is without_ranges[1]

    def test_models_are_classified_like_stored_sections(self):
        entries = [DialogueEntry(**entry) for entry in stored(azure_phrase("Hello?", 1.0, CLERK), *waiting_room(2))]

        speech, run = classify(entries)

        assert speech is entries[0]
        assert run["kind"] == ANNOUNCEMENT


class TestPhrases:
    def test_one_for_each_recognised_phrase_with_its_time(self):
        [section] = stored(*waiting_room(3, every=15.0, start=5.0))

        found = phrases(section)

        assert [phrase.start_time for phrase in found] == pytest.approx([5.0, 20.0, 35.0])
        assert [phrase.text for phrase in found] == [ANNOUNCEMENT_TEXT] * 3
        assert all(phrase.known for phrase in found)

    def test_none_when_the_groups_do_not_account_for_every_word(self):
        [section] = stored(*waiting_room(2))
        short = {**section, "alternatives": section["alternatives"][:1]}

        assert phrases(short) is None

    def test_heard_starts_and_ends_where_the_section_does_when_a_phrase_is_wider_than_its_words(self):
        ticks = 10_000_000
        wide = waiting_room(3, every=15.0, start=5.0)
        wide[0]["offsetInTicks"] = int(4.5 * ticks)
        wide[0]["durationInTicks"] = int(3.5 * ticks)
        wide[2]["durationInTicks"] = int(4.0 * ticks)
        [section] = classify(stored(*wide))

        lines = heard(section)

        assert (section["start_time"], section["end_time"]) == (pytest.approx(4.5), pytest.approx(39.0))
        assert [line.start_time for line in lines] == pytest.approx([4.5, 20.0, 35.0])
        assert [line.end_time for line in lines] == pytest.approx([7.8, 22.8, 39.0])
        assert [line.start_time for line in phrases(section)] == pytest.approx([5.0, 20.0, 35.0])


class TestMarkingByHand:
    def test_one_time_it_was_heard_becomes_speech_between_the_rest(self):
        [run] = classify(stored(*waiting_room(5)))
        run = {**run, "id": "seg_original"}

        before, speech, after = as_speech(run, 2)

        assert (before["kind"], before["repeat_count"], before["id"]) == (ANNOUNCEMENT, 2, "seg_original")
        assert (after["kind"], after["repeat_count"]) == (ANNOUNCEMENT, 2)
        assert speech["kind"] == SPEECH
        assert speech["text"] == ANNOUNCEMENT_TEXT
        assert "repeat_count" not in speech
        assert len({before["id"], speech["id"], after["id"]}) == 3
        assert classify([before, speech, after]) == [before, speech, after]

    @pytest.mark.parametrize(("index", "kinds"), [(0, [SPEECH, ANNOUNCEMENT]), (2, [ANNOUNCEMENT, SPEECH])])
    def test_the_first_or_last_time_leaves_one_announcement_section(self, index, kinds):
        [run] = classify(stored(*waiting_room(3)))
        run = {**run, "id": "seg_original"}

        sections = as_speech(run, index)

        assert [section["kind"] for section in sections] == kinds
        assert sections[0]["id"] == "seg_original"

    def test_the_whole_section_becomes_speech_and_keeps_its_id(self):
        [run] = classify(stored(*waiting_room(3)))
        run = {**run, "id": "seg_original"}

        [speech] = as_speech(run)

        assert (speech["kind"], speech["id"], speech["text"]) == (SPEECH, "seg_original", run["text"])
        assert speech["repeat_count"] is None

    def test_of_two_times_heard_that_end_together_the_later_ends_where_the_section_does(self):
        times = waiting_room(3)
        times[2] = {**announcement(20.0), "durationInTicks": 4 * 10_000_000}
        [run] = classify(stored(*times))

        _before, speech, after = as_speech(run, 1)

        assert [line.end_time for line in heard(run)] == pytest.approx([7.8, 22.8, 24.0])
        assert speech["end_time"] == pytest.approx(22.8)
        assert after["end_time"] == run["end_time"] == pytest.approx(24.0)

    def test_there_is_no_such_phrase(self):
        [run] = classify(stored(*waiting_room(3)))

        with pytest.raises(NoSuchPhraseError):
            as_speech(run, 3)

    def test_a_passage_the_rule_does_not_recognise_is_marked_and_shown_as_a_whole(self):
        [garbled] = stored(
            azure_phrase("Waiting for the conference toast to join.", 5.0, VOICE),
            azure_phrase("Waiting for the conference toast to join.", 20.0, VOICE),
        )

        marked = as_announcement(garbled)
        [line] = heard(marked)

        assert (marked["kind"], marked["repeat_count"]) == (ANNOUNCEMENT, 1)
        assert (line.text, line.known) == (garbled["text"], False)
        assert (line.start_time, line.end_time) == (garbled["start_time"], garbled["end_time"])

    def test_taking_a_mark_back_leaves_an_ordinary_section_as_it_was(self):
        [section] = stored(
            azure_phrase("Good morning.", 60.0, JUDGE),
            azure_phrase("Can everyone hear me clearly?", 62.0, JUDGE),
        )
        section = {**section, "id": "seg_original"}

        [back] = as_speech(as_announcement(section), 0)

        assert back == section
        assert classify([back]) == [section]

    def test_marking_as_speech_and_back_gives_the_announcement_again(self):
        [run] = classify(stored(*waiting_room(4)))
        _before, speech, _after = as_speech({**run, "id": "seg_original"}, 1)

        again = as_announcement(speech)

        assert (again["kind"], again["repeat_count"]) == (ANNOUNCEMENT, 1)
        assert [line.known for line in heard(again)] == [True]

    def test_an_edited_section_marked_by_hand_is_one_line_of_its_current_text(self):
        [section] = stored(azure_phrase("Wading for the conference host.", 5.0, VOICE), announcement(20.0))
        edited = {**section, "corrected_text": "Waiting for the conference host to join, twice."}

        marked = as_announcement(edited)
        [line] = heard(marked)

        assert marked["repeat_count"] == 1
        assert (line.text, line.start_time, line.end_time) == (
            "Waiting for the conference host to join, twice.",
            section["start_time"],
            section["end_time"],
        )

    def test_a_section_with_a_word_corrected_reads_as_corrected_when_marked_by_hand(self):
        [section] = stored(
            azure_phrase("Waiting for the conference toast to join.", 5.0, VOICE),
            azure_phrase("Waiting for the conference toast to join.", 20.0, VOICE),
        )
        misheard = [position for position, word in enumerate(section["words"]) if word["text"] == "toast"]
        corrected = {
            **section,
            "word_corrections": [
                {"start_word_index": position, "end_word_index": position, "text": "host"} for position in misheard
            ],
        }

        marked = as_announcement(corrected)
        [line] = heard(marked)

        assert line.text == "waiting for the conference host to join waiting for the conference host to join"
        assert line.text == DialogueEntry(**corrected).effective_text()
        assert marked["repeat_count"] == 2
        assert [as_model.text for as_model in heard(DialogueEntry(**marked))] == [line.text]


class TestAccuracy:
    def test_announcements_count_towards_none_of_the_figures(self):
        hearing = [
            azure_phrase("Good morning, this is the hearing.", 700.0, JUDGE, confidence=0.9),
            azure_phrase("Thank you.", 705.0, CLERK, confidence=0.5),
        ]
        speech_only = stored(*hearing)
        with_announcements = stored(*waiting_room(40), *hearing)

        def figures(entries):
            summary = compute_accuracy(
                [DialogueEntry(**entry) for entry in classify(entries)],
                baseline_transcript="Good morning, this is the hearing. Thank you.",
            )
            # Not the speakers' labels: the announcement voice takes a speaker number.
            return replace(summary, needs_review=[(item.start_time, item.confidence) for item in summary.needs_review])

        assert figures(with_announcements) == figures(speech_only)
        assert figures(with_announcements).words_transcribed == 8
        assert figures(with_announcements).needs_review == [(705.0, 0.5)]

    def test_a_low_confidence_announcement_is_not_listed_for_review(self):
        entries = stored(*[announcement(5.0 + 15 * n, confidence=0.3) for n in range(4)])

        summary = compute_accuracy([DialogueEntry(**entry) for entry in classify(entries)])

        assert summary.needs_review == []
        assert summary.words_transcribed == 0
