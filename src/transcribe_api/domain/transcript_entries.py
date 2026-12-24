"""A stored job's transcript as dialogue entries, exactly as the Transcript page reads it.

Moved unchanged out of ``api/routes_recording.py`` so that a domain module (the passages-to-check count in
``domain/review_counts.py``) and the other routers can read a job's entries the same way the page does,
without importing a router: announcements applied or hidden, and an entry saved before segment ids existed
given the id derived from its content. The router imports these under their old private names.
"""

import json
from collections import Counter
from uuid import uuid5

from transcribe_api.domain.models_recording import DialogueEntry, JobStatus, SpeechBatchJob
from transcribe_api.stt.announcements import classify


def entry_field(entry, field: str, default=None):
    return entry.get(field, default) if isinstance(entry, dict) else getattr(entry, field, default)


def to_dialogue_entry(raw) -> DialogueEntry:
    return DialogueEntry(
        id=entry_field(raw, "id"),
        speaker=entry_field(raw, "speaker", ""),
        text=entry_field(raw, "text", ""),
        start_time=entry_field(raw, "start_time", 0.0),
        end_time=entry_field(raw, "end_time", 0.0),
        confidence=entry_field(raw, "confidence"),
        corrected_text=entry_field(raw, "corrected_text"),
        word_corrections=entry_field(raw, "word_corrections"),
        correction_history=entry_field(raw, "correction_history"),
        words=entry_field(raw, "words"),
        alternatives=entry_field(raw, "alternatives"),
        accepted=entry_field(raw, "accepted", False),
        merged=entry_field(raw, "merged", False),
        unreviewed_confidence=entry_field(raw, "unreviewed_confidence"),
        parts=entry_field(raw, "parts"),
        kind=entry_field(raw, "kind"),
        repeat_count=entry_field(raw, "repeat_count"),
    )


def content_key(raw) -> tuple:
    # What never changes for a segment (a merge makes a new one), so a segment rewritten
    # without its id, e.g. by an older pod mid-deploy, can't take another's.
    return tuple(entry_field(raw, f, "") for f in ("start_time", "end_time", "text"))


def entries_with_ids(job: SpeechBatchJob, *, announcements: bool) -> list:
    """job.dialogue_entries, giving any entry saved without an id one derived from its content.

    The derived id stays the same on every read until the next write saves it with
    the entry, so jobs from before segment ids need no migration.

    With ``announcements`` (DIAAT-458), automated announcements are marked first and a section that
    mixes them with speech is divided (stt/announcements.py). The parts of a divided section have no
    id yet, so they get a derived one in the same way, and the next write saves the division.
    """
    entries = []
    seen: Counter[tuple] = Counter()
    for raw in classify(job.dialogue_entries) if announcements else job.dialogue_entries:
        key = content_key(raw)
        repeat = seen[key]
        seen[key] += 1
        if not entry_field(raw, "id"):
            derived = uuid5(job.id, json.dumps([*key, repeat]))
            raw = {**(raw if isinstance(raw, dict) else raw.model_dump()), "id": f"seg_{derived.hex}"}
        entries.append(raw)
    return entries


def to_dialogue_entries(job: SpeechBatchJob, *, announcements: bool) -> list[DialogueEntry] | None:
    if job.status != JobStatus.SUCCEEDED or not job.dialogue_entries:
        return None
    entries = [to_dialogue_entry(e) for e in entries_with_ids(job, announcements=announcements)]
    if announcements:
        return entries
    # Switched off: a mark stored while it was on changes nothing.
    return [e.model_copy(update={"kind": None, "repeat_count": None}) if e.kind else e for e in entries]
