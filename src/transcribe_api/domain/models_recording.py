from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    false,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel

from transcribe_api.stt.wer import split_by_alignment


class JobStatus(StrEnum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class BatchJobStatus(StrEnum):
    NOT_STARTED = "NotStarted"
    RUNNING = "Running"
    SUCCEEDED = "Succeeded"
    FAILED = "Failed"


class BaseTable(SQLModel):
    # The recording tables have always used timestamptz (User is not one of them).
    id: UUID = Field(default_factory=uuid4, primary_key=True)
    created_datetime: datetime = Field(default_factory=lambda: datetime.now(UTC), sa_type=DateTime(timezone=True))
    updated_datetime: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class WordInfo(SQLModel):
    text: str
    start_time: float
    end_time: float
    confidence: float


class NBestCandidate(SQLModel):
    """One Azure nBest candidate reading for a phrase.

    `text` is the candidate's display form (punctuated/capitalised);
    `lexical` is its raw recognised form. See DIAAT-232 spike
    (docs/spikes/DIAAT-232-nbest-alternatives.md) — Azure Speech Batch
    v3.2 never returns per-word alternatives, only whole alternate
    phrasings like this one.
    """

    text: str
    confidence: float | None = None
    lexical: str | None = None


class PhraseAlternatives(SQLModel):
    """The full nBest array Azure returned for one original recognised phrase.

    `candidates[0]` is Azure's own top choice — the same reading already
    surfaced as DialogueEntry.text/confidence/words — kept here too so the
    whole array round-trips untouched rather than being reconstructed from
    two different fields.

    start_word_index/end_word_index (inclusive, into the *merged* entry's
    `words` list) locate which words this phrase's alternatives apply to,
    the same convention WordCorrection uses. Both are None when no
    per-word alignment is available for this phrase (e.g. Azure returned
    no word-level detail, or a later speaker-grouping merge broke
    alignment) — the candidates still describe a whole alternative for
    *some* part of the segment even without a precise word range.
    """

    start_word_index: int | None = None
    end_word_index: int | None = None
    candidates: list[NBestCandidate]


class WordCorrection(SQLModel):
    """An active replacement for a contiguous run of the *original* words.

    Indices always refer to positions in DialogueEntry.words (never
    renumbered), so multiple non-overlapping corrections can coexist and
    still be rendered against the original per-word confidence/timing for
    everything outside the corrected ranges.
    """

    start_word_index: int
    end_word_index: int  # inclusive
    text: str


class CorrectionEntry(SQLModel):
    """One logged change to a segment's text — append-only audit trail.

    A "rollback" is just another entry (kind="rollback") rather than a
    destructive edit, so the full history always stays intact and visible.
    A clerk confirming a segment is correct as-is (without editing it) also
    logs an entry here (kind="accept_all") rather than inventing a separate
    mechanism — previous_text/new_text are identical for that kind, since no
    text actually changed; only DialogueEntry.accepted flips to True.
    """

    timestamp: str  # ISO 8601, set by the backend
    kind: str  # "segment" | "word_range" | "rollback" | "accept_all"
    previous_text: str  # effective *segment* text immediately before this change
    new_text: str  # effective *segment* text immediately after this change
    start_word_index: int | None = None  # set only for kind="word_range"
    end_word_index: int | None = None  # inclusive; set only for kind="word_range"
    # Just the phrase that actually changed — set only for kind="word_range",
    # so a UI can show "quick" -> "slow" instead of the whole (possibly very
    # long) segment text. previous_text/new_text stay whole-segment since
    # rollback_to_history_entry restores from them.
    previous_phrase: str | None = None
    new_phrase: str | None = None
    # DIAAT-395: who made the change (the internal user id) and acting as which role. None on
    # entries made before it was recorded. Never sent to the browser with the transcript.
    actor_id: str | None = None
    actor_role: str | None = None


def new_segment_id() -> str:
    return f"seg_{uuid4().hex}"


class EntryPart(SQLModel):
    """One of the original segments a merged entry was combined from.

    `text` is its ASR text, `current_text` its text when it was merged, and
    `confidence` its own confidence. The job's confidence score and WER are computed
    per part, so combining segments doesn't change them.

    `corrected` records whether the clerk edited this original segment (set when it is
    merged, and updated if the merged text is edited later), so scoring doesn't have to
    infer it from the wording: a change of capitalisation alone is still a correction.
    None on parts stored before it existed, which are then judged by their wording.

    `word_count` is how many of the merged entry's `words` are this segment's, so word-range
    corrections can be placed in the right part. None if unknown, when the words are matched
    to parts by aligning them with their text.
    """

    text: str
    current_text: str
    confidence: float | None = None
    corrected: bool | None = None
    word_count: int | None = None


class DialogueEntry(SQLModel):
    # Stable across edits, rollbacks and renames; a merge gives the result a new one.
    id: str | None = None
    speaker: str
    text: str
    start_time: float
    end_time: float
    # Azure's own per-phrase confidence (0-1), not a verified accuracy
    # measurement — there's no human reference transcript to compare
    # against until a clerk corrects a segment (see corrected_text).
    confidence: float | None = None
    # Whole-segment freeform override — set by editing the segment's text
    # directly rather than a specific low-confidence phrase. Takes full
    # precedence over word_corrections when set. `text` is never mutated,
    # so the original auto-generated wording stays available to compute a
    # real word error rate against it.
    corrected_text: str | None = None
    # Active, non-overlapping replacements for specific runs of the
    # original words — lets the frontend keep showing per-word confidence
    # and playback-sync highlighting for everything the clerk hasn't
    # touched, instead of falling back to plain text for the whole segment.
    word_corrections: list[WordCorrection] | None = None
    correction_history: list[CorrectionEntry] | None = None
    # Per-word timing/confidence for the original (never corrected) text —
    # lets the frontend highlight individual low-confidence words and sync
    # highlighting to live playback position. None if Azure didn't return
    # word-level detail for this phrase.
    words: list[WordInfo] | None = None
    # Azure's other nBest readings for the phrase(s) making up this entry —
    # e.g. for a hover/click UI to offer as alternatives to a low-confidence
    # word or segment (see DIAAT-233/DIAAT-234). Grouped per original phrase
    # since alternatives are only ever whole alternate phrasings, never
    # per-word swaps (see docs/spikes/DIAAT-232-nbest-alternatives.md).
    # None if Azure returned no nBest data at all for this entry.
    alternatives: list[PhraseAlternatives] | None = None
    # Set by the "accept all" action — a clerk confirming a low-confidence
    # segment is correct as transcribed, without editing its text. Deliberately
    # independent of has_corrections()/corrected_text: accepting must not make
    # this segment count towards the word-error-rate calculation in
    # audio/accuracy.py (nothing was actually corrected), but it must still
    # remove the segment from "needs review" (see compute_accuracy()).
    accepted: bool = False
    # Set on an entry combined from others (merge_dialogue_entries). Its own confidence
    # and corrections no longer say whether every part has been reviewed, so its review
    # state is unreviewed_confidence instead: the lowest confidence of a part not yet
    # corrected or accepted, None once all are. Cleared by a correction; reset to the
    # whole entry's confidence by a rollback, which can restore unreviewed text.
    merged: bool = False
    unreviewed_confidence: float | None = None
    # Set by merge_dialogue_entries; None for an entry that is one original segment.
    parts: list[EntryPart] | None = None
    # DIAAT-458 (stt/announcements.py): "announcement" for an automated announcement, "speech" once a
    # person has said that a section taken for one is speech. None: not marked, so the rule still
    # looks at it on every read, and a wording added later applies to transcripts already stored.
    kind: str | None = None
    repeat_count: int | None = None

    def has_corrections(self) -> bool:
        return self.corrected_text is not None or bool(self.word_corrections)

    def review_confidence(self) -> float | None:
        """The confidence that decides whether this entry still needs review; None once reviewed."""
        if self.accepted:
            return None
        if self.merged:
            return self.unreviewed_confidence
        return None if self.has_corrections() else self.confidence

    def current_parts(self) -> list[EntryPart]:
        """The original segments this entry is made of, each with its share of the current text.

        Once the text has been edited since the merge, each part's share is found by
        aligning the current text against the parts' text when merged, so that the
        merge boundaries stay put. A full rollback to the ASR text gives each part its own.
        """
        current = self.effective_text()
        if not self.parts:
            return [
                EntryPart(
                    text=self.text,
                    current_text=current,
                    confidence=self.confidence,
                    corrected=self.has_corrections(),
                    word_count=len(self.words) if self.words else None,
                )
            ]
        if not self.has_corrections():
            return [_with_corrected(p, False) for p in _shared_out(self.parts, current)]
        if self._shares_follow_words() and self.words and self.word_corrections:
            return _shared_out_by_word(self.parts, self.words, self.word_corrections)
        return _shared_out(self.parts, current)

    def _shares_follow_words(self) -> bool:
        return (
            bool(self.parts and self.words and self.word_corrections)
            and self.corrected_text is None
            and not all(p.corrected is None for p in self.parts or [])
        )

    def settle_parts(self) -> None:
        """Store each part's current share and correction state.

        Called before a change stops the text coming from word-range corrections: their
        shares come from `words`, whose casing can differ from the parts' stored text, so
        comparing the new text with that stored text would count unrelated casing changes.
        """
        if self._shares_follow_words():
            self.parts = self.current_parts()

    def effective_text(self) -> str:
        """Current text after any corrections — what a clerk would read today."""
        if self.corrected_text is not None:
            return self.corrected_text
        if self.word_corrections and self.words:
            parts: list[str] = []
            cursor = 0
            for wc in sorted(self.word_corrections, key=lambda w: w.start_word_index):
                parts.append(" ".join(w.text for w in self.words[cursor : wc.start_word_index]))
                parts.append(wc.text)
                cursor = wc.end_word_index + 1
            parts.append(" ".join(w.text for w in self.words[cursor:]))
            return " ".join(p for p in parts if p)
        return self.text


def _shared_out(parts: list[EntryPart], current: str) -> list[EntryPart]:
    if current == _join(*(p.current_text for p in parts)):
        return parts
    if current == _join(*(p.text for p in parts)):
        return [_with_share(p, p.text) for p in parts]
    shares = split_by_alignment([p.current_text for p in parts], current)
    return [_with_share(p, share) for p, share in zip(parts, shares, strict=True)]


def _shared_out_by_word(
    parts: list[EntryPart], words: list[WordInfo], word_corrections: list[WordCorrection]
) -> list[EntryPart]:
    """Each part's share of text rebuilt from word-range corrections, and whether one falls in it.

    Each word belongs to the part whose ASR text it aligns with, and a correction's text is
    split between the parts whose words it replaces by aligning it with those words. Going
    by the words rather than the text matters: the rebuilt text takes its casing from
    `words`, which can differ from a part's display text, a correction can leave the text
    as it was, and a part emptied by one edit still owns its words when it is edited again.

    Parts stored without a correction state keep none. Each run of them shares out the
    text its words give it as it always has (`_shared_out`), so their scores don't change.
    """
    tokens, touched = _word_tokens(parts, words, word_corrections)
    shared = [
        p.model_copy(update={"current_text": " ".join(t for t, owner in tokens if owner == i), "corrected": hit})
        for i, (p, hit) in enumerate(zip(parts, touched, strict=True))
    ]
    start = 0
    while start < len(parts):
        end = start
        while end < len(parts) and parts[end].corrected is None:
            end += 1
        if end > start:
            run = _join(*(p.current_text for p in shared[start:end]))
            shared[start:end] = _shared_out(parts[start:end], run)
        start = end + 1
    return shared


def _word_tokens(
    parts: list[EntryPart], words: list[WordInfo], word_corrections: list[WordCorrection]
) -> tuple[list[tuple[str, int]], list[bool]]:
    """The rebuilt text's tokens, each with the index of its part, and which parts a correction touches."""
    owners = _word_owners(parts, words)
    tokens: list[tuple[str, int]] = []
    touched = [False] * len(parts)

    def keep(start: int, end: int) -> None:
        tokens.extend((token, owners[i]) for i in range(start, end) for token in words[i].text.split())

    cursor = 0
    for wc in sorted(word_corrections, key=lambda w: w.start_word_index):
        keep(cursor, min(wc.start_word_index, len(words)))
        replaced = range(wc.start_word_index, min(wc.end_word_index + 1, len(words)))
        covered = list(dict.fromkeys(owners[i] for i in replaced)) or [owners[-1]]
        replaced_words = [" ".join(words[i].text for i in replaced if owners[i] == o) for o in covered]
        pieces = split_by_alignment(replaced_words, wc.text) if len(covered) > 1 else [wc.text]
        for owner, piece in zip(covered, pieces, strict=True):
            tokens.extend((token, owner) for token in piece.split())
            touched[owner] = True
        cursor = wc.end_word_index + 1
    keep(cursor, len(words))
    return tokens, touched


def _word_owners(parts: list[EntryPart], words: list[WordInfo]) -> list[int]:
    """The index of the part each word belongs to.

    From the parts' word counts when all are known, otherwise by aligning the words with
    the parts' ASR text.
    """
    counts = [p.word_count for p in parts]
    if None not in counts and sum(c or 0 for c in counts) == len(words):
        return [i for i, count in enumerate(counts) for _ in range(count or 0)]
    token_owners = _token_owners([p.text for p in parts], " ".join(w.text for w in words))
    owners: list[int] = []
    token = 0
    for w in words:
        owners.append(token_owners[min(token, len(token_owners) - 1)] if token_owners else 0)
        token += len(w.text.split())
    return owners


def _token_owners(references: list[str], text: str) -> list[int]:
    """The index of the reference each token of `text` aligns with."""
    pieces = split_by_alignment(references, text)
    return [i for i, piece in enumerate(pieces) for _ in piece.split()]


def _with_share(part: EntryPart, share: str) -> EntryPart:
    """`part` with a new share of the current text.

    Its correction state is kept while its share is unchanged. A changed share marks it
    corrected, unless it is back to the segment's own ASR wording (a rollback), so a
    later merge doesn't count it.
    """
    update: dict[str, object] = {"current_text": share}
    words = share.split()
    if part.corrected is not None and words != part.current_text.split():
        update["corrected"] = words != part.text.split()
    return part.model_copy(update=update)


def _with_corrected(part: EntryPart, corrected: bool) -> EntryPart:
    """`part` with its correction state set, unless it was stored without one."""
    if part.corrected is None or part.corrected == corrected:
        return part
    return part.model_copy(update={"corrected": corrected})


def _join(*parts: str) -> str:
    return " ".join(p.strip() for p in parts if p.strip())


def _shift(start: int | None, end: int | None, offset: int | None) -> tuple[int | None, int | None]:
    if offset is None or start is None or end is None:
        return None, None
    return start + offset, end + offset


def merge_dialogue_entries(first: DialogueEntry, second: DialogueEntry) -> DialogueEntry:
    """Combine two adjacent entries into one, keeping `first`'s speaker and start and `second`'s end.

    If the two overlap so that `first` ends later, that later end is kept, so the
    result still covers both.

    Word indices are positions in the combined `words` list, so word-range corrections
    survive only when both entries have words and rebuilding from them reproduces both
    halves' current text (an untouched half otherwise switches from its display text to
    the raw words); failing that, corrections are flattened into corrected_text. Each
    history snapshot gets the other entry's current text added and loses its word range,
    so rolling back to it restores that whole snapshot: undoing one edit without dropping
    the other half or rebuilding it from raw words. The lower confidence is kept,
    unreviewed_confidence carries the review state of each half (see DialogueEntry.merged),
    and the result is accepted only if both halves were.
    """
    words = [*first.words, *second.words] if first.words and second.words else None
    offset = len(first.words) if words and first.words else None
    first_text = first.effective_text()
    second_text = second.effective_text()
    has_word_corrections = bool(first.word_corrections or second.word_corrections)

    corrected_text = None
    word_corrections = None
    if (
        first.corrected_text is not None
        or second.corrected_text is not None
        or (has_word_corrections and offset is None)
    ):
        corrected_text = _join(first_text, second_text)
    elif has_word_corrections:
        word_corrections = [*(first.word_corrections or [])]
        for wc in second.word_corrections or []:
            start, end = _shift(wc.start_word_index, wc.end_word_index, offset)
            word_corrections.append(WordCorrection(start_word_index=start, end_word_index=end, text=wc.text))

    unlocated = {"start_word_index": None, "end_word_index": None}
    history = [
        h.model_copy(
            update={
                "previous_text": _join(h.previous_text, second_text),
                "new_text": _join(h.new_text, second_text),
                **unlocated,
            }
        )
        for h in first.correction_history or []
    ]
    history += [
        h.model_copy(
            update={
                "previous_text": _join(first_text, h.previous_text),
                "new_text": _join(first_text, h.new_text),
                **unlocated,
            }
        )
        for h in second.correction_history or []
    ]
    history.sort(key=lambda h: h.timestamp)

    alternatives = [
        group.model_copy(
            update={
                "start_word_index": group.start_word_index if offset is not None else None,
                "end_word_index": group.end_word_index if offset is not None else None,
            }
        )
        for group in first.alternatives or []
    ]
    for group in second.alternatives or []:
        start, end = _shift(group.start_word_index, group.end_word_index, offset)
        alternatives.append(group.model_copy(update={"start_word_index": start, "end_word_index": end}))

    confidences = [c for c in (first.confidence, second.confidence) if c is not None]
    unreviewed = [c for c in (first.review_confidence(), second.review_confidence()) if c is not None]

    merged = DialogueEntry(
        id=new_segment_id(),
        speaker=first.speaker,
        text=_join(first.text, second.text),
        start_time=first.start_time,
        end_time=max(first.end_time, second.end_time),
        confidence=min(confidences) if confidences else None,
        corrected_text=corrected_text,
        word_corrections=word_corrections,
        correction_history=history or None,
        words=words,
        alternatives=alternatives or None,
        accepted=first.accepted and second.accepted,
        merged=True,
        unreviewed_confidence=min(unreviewed) if unreviewed else None,
        parts=[*first.current_parts(), *second.current_parts()],
    )
    current_text = _join(first_text, second_text)
    if merged.word_corrections and merged.effective_text() != current_text:
        merged.corrected_text = current_text
        merged.word_corrections = None
    return merged


class CorrectionDatasetEntry(BaseTable, table=True):
    """A durable, queryable record of one clerk correction for future model training/eval.

    Distinct from DialogueEntry.correction_history (the per-job, in-place
    audit trail embedded in transcription_job.dialogue_entries): this table
    exists specifically so the accumulated corpus of (original ASR text,
    corrected text) pairs can later be exported wholesale — independent of
    any single job's lifecycle — to fine-tune or evaluate transcription
    models. One row per clerk correction (whole-segment or word-range);
    rollbacks are not recorded here since they don't produce a new training
    example.

    *** COMPLIANCE NOTE — READ BEFORE ENABLING IN ANY REAL ENVIRONMENT ***
    This table can capture real court-hearing transcript content (original
    and corrected wording from live hearings). Retention period and any
    anonymisation/redaction requirements for that content have NOT yet been
    defined, and legal/compliance sign-off has NOT happened (see DIAAT-231
    acceptance criteria #3). Writes to this table are gated behind
    `Settings.CORRECTIONS_DATASET_EXPORT_ENABLED`, which defaults to False
    for exactly this reason — do not set it to True in any environment that
    handles real hearing content until:
      1. a retention policy (how long rows are kept, and how/when they're
         purged) is agreed, and
      2. an anonymisation/redaction approach (if any is required) for real
         hearing content is agreed,
    both signed off by legal/compliance.
    """

    __tablename__ = "correction_dataset_entry"

    job_id: UUID = Field(foreign_key="transcription_job.id", index=True)
    # NULL for jobs submitted via JWT auth (no Caller row).
    caller_id: UUID | None = Field(default=None, foreign_key="caller.id", index=True)
    segment_index: int
    # "segment" | "word_range" — mirrors CorrectionEntry.kind, restricted to
    # the two actions that produce a genuine (original, corrected) pair.
    correction_kind: str
    start_word_index: int | None = Field(default=None)
    end_word_index: int | None = Field(default=None)
    speaker: str
    locale: str
    # The lexical (Speech Batch / ASR-generated) text this correction
    # replaced — always the original wording, never a previously-corrected
    # value — paired with corrected_text to form a (source, target) example.
    original_text: str
    corrected_text: str
    # Azure's phrase-level confidence (kind="segment") or the average
    # per-word confidence across the corrected range (kind="word_range");
    # None if Azure didn't return confidence for this phrase.
    confidence: float | None = Field(default=None)


# MERGE NOTE (architecture 3.3): both upstream services defined a `user` table,
# and it was the ONLY genuine table-name collision between them — the two
# `SpeechBatchJob` classes do not collide at the database level (recording used
# `transcription_job`, dictation `transcriptionjob`).
#
# The dictation model is a strict superset of the recording one: identical
# `email`, `azure_user_id` and `role`, plus `has_completed_onboarding` and the
# `transcriptions` relationship. So there is one `User`, defined in
# models_dictation, and re-exported here so recording-side imports keep working.
#
# Behaviour change to note: recording had `role: str | None = None`; the merged
# model has dictation's `role` column (indexed; nullable since 0009, and no longer read:
# what a user may do is their role assignments, DIAAT-382).
from transcribe_api.domain.models_dictation import User  # noqa: E402,F401  (re-export)


class Caller(BaseTable, table=True):
    __tablename__ = "caller"

    name: str = Field(index=True)
    hashed_key: str
    # SHA-256 of the raw API key, used as a fast indexed lookup before bcrypt verify.
    # Populated on key creation; NULL for legacy rows (fallback to linear scan).
    key_lookup_hash: str | None = Field(default=None, index=True)
    webhook_secret: str
    is_active: bool = Field(default=True)
    azure_app_id: str | None = Field(default=None)


class Hearing(BaseTable, table=True):
    """DIAAT-428 (0019): a hearing, what a Judge sees as one recording. Its days are the jobs whose
    ``hearing_id`` names it (domain/hearings.py). ``metadata`` keeps what the days share: case_reference
    and tribunal.

    DIAAT-554 (0028) adds what the redesigned pages need, all nullable or defaulted (nothing reads them
    until later units do): ``reference_key`` (the shown case reference, normalised: match suggestions),
    ``hearing_date``, the template the hearing started with (``template_id`` and ``template_revision``, no
    foreign key: DIAAT-339 history snapshots keep a deleted template usable), ``durable``, ``create_key``
    (idempotent creation) and ``last_activity_at`` (the sort key of the summary list). ``workspace_revision`` (0035)
    is the revision its next ``HearingWorkspace`` starts at: 0, or one more than the last one that was cleared."""

    __tablename__ = "hearing"
    __table_args__ = (
        Index("ix_hearing_reference_key", "user_id", "jurisdiction_id", "reference_key"),
        Index("ix_hearing_user_create_key", "user_id", "create_key", unique=True),
        Index("ix_hearing_last_activity", "user_id", "jurisdiction_id", "last_activity_at"),
    )

    user_id: UUID | None = Field(default=None, foreign_key="user.id", index=True)
    jurisdiction_id: UUID | None = Field(default=None, foreign_key="jurisdiction.id", index=True)
    metadata_: dict = Field(default_factory=dict, sa_column=Column("metadata", JSONB))
    reference_key: str | None = Field(default=None, sa_column=Column(String(200), nullable=True))
    hearing_date: date | None = Field(default=None, sa_type=Date)
    template_id: UUID | None = Field(default=None, sa_column=Column(Uuid, nullable=True))
    template_revision: str | None = Field(default=None, sa_column=Column(String(32), nullable=True))
    durable: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    create_key: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    last_activity_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    workspace_revision: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))


class HearingWorkspace(SQLModel, table=True):
    """DIAAT-554 (0032, D30): a hearing's own copy of what ``LiveTranscriptDraft`` keeps for a user for 24 hours: the
    dictated ``transcript`` (``{<section tag>: [{speaker, text, timestamp, ...}]}``) and ``form_data`` (``notes``,
    ``template`` with the judge's answers, ``keptAnswers``), both stored as the web gives them. It never expires.
    One row per hearing; it goes with the hearing (``ON DELETE CASCADE``, declared once, here).

    ``revision`` is 0 at the first save (after a clear, ``Hearing.workspace_revision``) and one more at each save (optimistic concurrency, when a client sends the
    one it read). ``notes_words``, ``notes_sections`` and ``has_content`` are counts written by every save
    (``domain/hearings.workspace_counts``), so the hearing list can show them for a page of hearings without
    reading bodies that can be megabytes: counts and a boolean only, never text."""

    __tablename__ = "hearing_workspace"

    hearing_id: UUID = Field(sa_column=Column(Uuid, ForeignKey("hearing.id", ondelete="CASCADE"), primary_key=True))
    transcript: dict = Field(sa_column=Column(JSONB, nullable=False))
    form_data: dict = Field(sa_column=Column(JSONB, nullable=False))
    revision: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    notes_words: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    notes_sections: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    has_content: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    created_datetime: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    updated_datetime: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    # The user who made the last save (no foreign key: a workspace never blocks the removal of a user's row).
    updated_by: UUID = Field(sa_column=Column(Uuid, nullable=False))


class HearingDecision(BaseTable, table=True):
    """DIAAT-562, DIAAT-539 (0033, D33, D38): a hearing's stored decision. One row per hearing (``hearing_id`` is unique);
    it goes with the hearing (``ON DELETE CASCADE``, declared once, here, with its versions). Nothing writes it unless
    both flags ``decision_tab`` and ``hearing_records`` are on (the D38 retention guard holds it off in production).

    ``template_id`` and ``template_revision`` are the pin the decision was started with (DIAAT-339, D32); ``status`` is
    the **stored** status (``draft``, ``ready``, ``issued``): what the judge sees is the effective state
    (``domain/decisions.effective_state``), ``ready`` only while ``content_hash`` still equals ``ready_hash``.
    ``version`` is the number of the newest ``HearingDecisionVersion``. ``revision`` (0034) is the token a write names
    (optimistic concurrency, sent and returned as the document's ``version``): it goes up by one on every write, including
    a save that is batched into the newest version (DA-12), which leaves ``version`` as it is; so a tab that read before
    any write is refused (DIAAT-562). ``gap_count`` is the number of gaps at the last write (the list shows it without building the
    document). ``edits`` (``{tag: {paragraphs, edited_at, base_hash}}``) and ``quotes`` are written by the edit and
    quote units. ``ready_workspace_revision`` (0036, DIAAT-542) is the hearing's workspace revision the last ready mark
    checked (``-1``: the hearing had no workspace then; ``None``: marked before 0036); the hearing list reads a ``ready``
    as drafting when the workspace has moved on from it (``domain/decisions._listed_state``). ``ready_workspace_mark``
    (0037) is the decision ``revision`` the mark that recorded it left: any later write (a mark by a pod that does not
    record the workspace revision among them) moves ``revision`` on, and the list then reads the mark by the times. No user or jurisdiction
    foreign key (as ``hearing_workspace``): the row never blocks removing a user."""

    __tablename__ = "hearing_decision"

    hearing_id: UUID = Field(
        sa_column=Column(Uuid, ForeignKey("hearing.id", ondelete="CASCADE"), nullable=False, unique=True)
    )
    user_id: UUID = Field(sa_column=Column(Uuid, nullable=False))
    jurisdiction_id: UUID = Field(sa_column=Column(Uuid, nullable=False))
    template_id: UUID = Field(sa_column=Column(Uuid, nullable=False))
    template_revision: str = Field(sa_column=Column(String(32), nullable=False))
    status: str = Field(default="draft", sa_column=Column(String(16), nullable=False))
    version: int = Field(default=1, sa_column=Column(Integer, nullable=False))
    revision: int = Field(default=1, sa_column=Column(Integer, nullable=False, server_default="1"))
    ready_hash: str | None = Field(default=None, sa_column=Column(String(64), nullable=True))
    gap_count: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    edits: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    quotes: list = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    issued_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    ready_workspace_revision: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    ready_workspace_mark: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))


class HearingDecisionVersion(SQLModel, table=True):
    """DIAAT-562, DIAAT-543 (0033): one saved version of a stored decision. ``number`` counts from 1 within the decision
    (unique with ``decision_id``); ``kind`` says what made it; ``summary`` is the plain-words lines the history shows (no
    judge text); ``locked`` is true for an issued version, whose row no code path updates; ``snapshot`` is everything
    needed to show and download that version without the hearing's live data (the block texts, the edits, the quotes,
    the template pin ``{id, revision, sha256}``, the answers and per-box word counts); ``content_hash`` is the decision's
    effective-state hash at that moment. It goes with its decision (``ON DELETE CASCADE``)."""

    __tablename__ = "hearing_decision_version"
    __table_args__ = (UniqueConstraint("decision_id", "number", name="uq_hearing_decision_version_number"),)

    id: UUID = Field(default_factory=uuid4, primary_key=True)
    decision_id: UUID = Field(
        sa_column=Column(Uuid, ForeignKey("hearing_decision.id", ondelete="CASCADE"), nullable=False)
    )
    number: int = Field(sa_column=Column(Integer, nullable=False))
    created_datetime: datetime = Field(
        default_factory=lambda: datetime.now(UTC), sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    user_id: UUID = Field(sa_column=Column(Uuid, nullable=False))
    kind: str = Field(sa_column=Column(String(24), nullable=False))
    summary: list = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    locked: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    snapshot: dict = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    content_hash: str = Field(sa_column=Column(String(64), nullable=False))


@event.listens_for(HearingDecisionVersion, "before_update")
def _a_locked_version_is_never_updated(_mapper, _connection, target: HearingDecisionVersion) -> None:
    """An issued version is locked for good (DIAAT-542 AC 4.3.2, DIAAT-562): no code path may change it. This refuses an
    update through the ORM whether the row was locked when it was read or is being unlocked now."""
    was_locked = target.locked or True in inspect(target).attrs.locked.history.deleted
    if was_locked:
        raise ValueError("An issued version of a decision is locked and cannot be changed.")


class RateLimitCount(SQLModel, table=True):
    """DIAAT-531 (0025): see domain/rate_limits.py."""

    __tablename__ = "rate_limit_count"

    user_id: UUID = Field(foreign_key="user.id", primary_key=True)
    name: str = Field(primary_key=True, max_length=32)
    used: int
    resets_at: datetime = Field(sa_type=DateTime(timezone=True))


class SpeechBatchJob(BaseTable, table=True):
    __tablename__ = "transcription_job"
    __table_args__ = (
        UniqueConstraint(
            "caller_id", "idempotency_key", name="uq_transcription_job_caller_idempotency"
        ),
        # The two indexes below were only in recording migrations 012 and 007;
        # declared here so the model and the migration baseline match.
        # Idempotency for JWT-authenticated submissions (no Caller row).
        Index(
            "ix_transcription_job_user_idempotency",
            "user_id",
            "idempotency_key",
            unique=True,
            postgresql_where=text("user_id IS NOT NULL AND idempotency_key IS NOT NULL"),
        ),
        Index("ix_transcription_job_dialogue_entries_gin", "dialogue_entries", postgresql_using="gin"),
        Index("ix_transcription_job_hearing_order", "hearing_id", "hearing_date", "created_datetime"),
    )

    # NULL for JWT-authenticated submissions (no Caller row exists).
    # Populated for API-key callers and pre-migration jobs.
    caller_id: UUID | None = Field(default=None, foreign_key="caller.id", index=True)
    # Nullable FK to the User table — populated for JWT-authenticated submissions.
    # NULL on rows created before auth migration (API-key-only callers).
    user_id: UUID | None = Field(default=None, foreign_key="user.id", index=True)
    # DIAAT-322 (0004): the jurisdiction the recording was uploaded in. Every job from
    # before is the IAC's; NULL only for a job no jurisdiction can reach.
    jurisdiction_id: UUID | None = Field(default=None, foreign_key="jurisdiction.id", index=True)
    status: JobStatus = Field(default=JobStatus.PENDING)
    # DIAAT-428 (0019): the hearing this job is a day of, and the day. Nullable until a later migration:
    # a job written by the previous release during the rollout has neither (domain/hearings.py).
    hearing_id: UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid,
            ForeignKey("hearing.id", ondelete="RESTRICT", name="fk_transcription_job_hearing_id_hearing"),
            nullable=True,
        ),
    )
    hearing_date: date | None = Field(default=None, sa_type=Date)

    # Submission fields
    audio_url: str
    locale: str = Field(default="en-GB")
    enable_diarization: bool = Field(default=True)
    callback_url: str | None = Field(default=None)
    idempotency_key: str | None = Field(default=None)
    metadata_: dict = Field(default_factory=dict, sa_column=Column("metadata", JSONB))

    # Results
    dialogue_entries: list = Field(default_factory=list, sa_column=Column(JSONB))
    error_message: str | None = Field(default=None)

    # A clerk-supplied reference transcript (e.g. a court reporter's
    # transcript), uploaded independently of the auto-generated dialogue
    # entries — lets a real word error rate be computed against the whole
    # transcription, not just the segments a clerk has corrected in this
    # app (see audio/accuracy.py). NULL until one is uploaded.
    # Explicit TEXT (not the default inferred VARCHAR) since a full hearing
    # transcript can be very large, and to match the baseline_transcript
    # migration exactly so Alembic autogenerate doesn't report a spurious
    # type diff.
    baseline_transcript: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # Azure batch tracking
    batch_job_id: str | None = Field(default=None)
    batch_job_status: BatchJobStatus | None = Field(default=None)
    batch_job_url: str | None = Field(default=None)
    audio_duration_seconds: float | None = Field(default=None)
    audio_blob_path: str | None = Field(default=None)

    # DIAAT-408 (0017): with asynchronous upload preparation, the blob the original upload waits in
    # (incoming/{user_id}/{upload_id}{ext}) until the worker converts it and submits the job. Set
    # on a PENDING job with no Azure job yet; NULL for every other job. preparation_attempts counts
    # the worker's attempts at it (stt/preparation_service.py).
    source_blob_path: str | None = Field(default=None)
    preparation_attempts: int = Field(default=0, sa_column_kwargs={"server_default": "0"})

    # Run metadata (DIAAT-227) — populated once the job reaches a terminal
    # state so the dashboard can surface "how long did this take and which
    # model produced it" without opening the transcript.
    transcription_duration_seconds: float | None = Field(default=None)
    model_identifier: str | None = Field(default=None)
    # Human-readable model name (DIAAT-243) resolved server-side by
    # dereferencing the Azure `model.self` URL held in model_identifier via
    # the Speech API (using the backend's existing Speech credentials). NULL
    # for historical jobs, jobs whose model_identifier is a non-URL fallback,
    # or when resolution failed — the dashboard falls back to
    # model_identifier in those cases. Never contains the subscription key.
    model_display_name: str | None = Field(default=None)

    # Cleanup
    needs_cleanup: bool = Field(default=False)
    cleanup_failure_reason: str | None = Field(default=None)

    # W3C traceparent of the request that created the job (DIAAT-276, 0003). The
    # poller, minutes or hours later and possibly in another replica, links its spans
    # to it, so the job's whole lifecycle is one linked trace. Not secret: trace and
    # span IDs only.
    trace_parent: str | None = Field(default=None, max_length=64)

    # DIAAT-281 (0003): when Azure Speech entered the Running state. Separates queue
    # wait (created -> here) from processing (here -> finished). NULL until then, and
    # for jobs that went from NotStarted to finished between two polls.
    processing_started_datetime: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # Set once, atomically, by the replica that reports the job as stuck, so job.stuck
    # is emitted once per job rather than on every poll of every replica.
    stuck_reported_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))
    # DIAAT-435 (0020): when the job went to Azure Speech (SUBMITTED): a single file's Azure job was
    # created, or the last part of a recording in parts was. NULL until then, and for jobs from before.
    submitted_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))

    # DIAAT-286 (0003): the configuration that produced the transcript, written with
    # the results. Configuration only, never content. NULL until the job succeeds.
    # none_as_null: SQL NULL, not a JSON null, when there is none.
    provenance: dict | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))

    # DIAAT-549b (0029): the cached count of passages still to check, repaired on read by domain/review_counts.py
    # so a list never loads a transcript. NULL until first asked for; a cached count is used only while its basis
    # (this row's updated_datetime), threshold and announcements flag still match. SQL NULL, not a JSON null.
    review_counts: dict | None = Field(default=None, sa_column=Column(JSONB(none_as_null=True), nullable=True))

    # Webhook delivery guard — set atomically by the replica that wins the dispatch race.
    # NULL means no webhook has been dispatched yet for this job.
    webhook_dispatched_at: datetime | None = Field(default=None, sa_type=DateTime(timezone=True))


class TranscriptionJobPart(BaseTable, table=True):
    """DIAAT-408 (0018): one part of a recording longer than 240 minutes, transcribed as its own Azure
    job (stt/preparation_service.py). ``offset_seconds`` is where the part starts in the whole
    recording, measured from the cut files: what is added to the times of its transcript. Strings,
    not enums, for status and cut kind: the values are ``JobStatus`` and the splitter's CUT_* names."""

    __tablename__ = "transcription_job_part"
    __table_args__ = (UniqueConstraint("job_id", "part_index", name="uq_transcription_job_part_index"),)

    job_id: UUID = Field(
        sa_column=Column(Uuid, ForeignKey("transcription_job.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    part_index: int  # 1-based
    part_count: int
    offset_seconds: float
    duration_seconds: float
    cut_kind: str  # start (the first part), silence or forced
    # Where the part's audio is stored (uploads/{user_id}/...): None once it has been deleted.
    blob_path: str | None = Field(default=None)
    status: str = Field(default=JobStatus.PENDING.value)
    # Submissions to Azure Speech started for this part (a retry is another attempt).
    attempts: int = Field(default=0)
    batch_job_id: str | None = Field(default=None)
    batch_job_url: str | None = Field(default=None)
    batch_job_status: str | None = Field(default=None)
    error_message: str | None = Field(default=None)
