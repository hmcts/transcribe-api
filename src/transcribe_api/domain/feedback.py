"""Problems, ideas and praise sent from inside BenchNotes (DIAAT-461).

Anyone signed in may send one, with or without a context. A report is one of three kinds: something's
wrong (a problem, which may say whether the sender can carry on with their work), an idea, or something
good. It holds the sender's description, whether they may be contacted about it and, unless they chose
not to send them, the page's details: technical details the browser gathered and the hearing the page is
about. A problem or an idea may come with a screen recording, instead of a description or as well as one.

The description is the only free text, and is never logged, put in telemetry or in an audit row's
detail: the logs reach a workspace shared across HMCTS (DIAAT-298). Nor is the recording, which can show
case details. Each technical detail is a choice from a list, a number in a range or matches a pattern. A
failed call's route keeps only the words of the API's own routes, every other part of it as ":id", so a
value typed into an address (a tag's name) is never kept. A page is checked only for its characters: the
web's pages take only ids and a jurisdiction code in their addresses, and a test there fails if a page is
added whose address could hold more.

An accepted report is kept in BenchNotes with its recording (domain/feedback_store.py). ``hand_on`` is what
else becomes of it.

A hearing is named by its ids only. It must be the sender's own, in the jurisdiction they act in, with
``recording.own`` there, as for reading it (api/routes_recording.py); anything else is the 404 of an
unknown hearing. The day's date and status are read from the hearing, never taken from the body.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Collection
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import IO, Annotated, Literal, Self
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from sqlmodel import Session, select

from transcribe_api.domain.auth.auth_models_dictation import AuthenticatedUser
from transcribe_api.domain.auth.authorisation import has_permission
from transcribe_api.domain.auth.context import context_of
from transcribe_api.domain.hearings import day_date, days_of, find_hearing
from transcribe_api.domain.jurisdictions import parse_settings
from transcribe_api.domain.models_dictation import Jurisdiction


class FeedbackKind(StrEnum):
    """Something's wrong, I have an idea, or Something's good."""

    PROBLEM = "problem"
    IDEA = "idea"
    PRAISE = "praise"


class Impact(StrEnum):
    """A problem's answer to "Can you carry on with your work?"."""

    STUCK = "stuck"
    SLOWED_DOWN = "slowed_down"
    MINOR = "minor"


IssueType = Literal["Bug", "Story", "Task"]
Priority = Literal["Highest", "High", "Low"]

# The Jira issue type and priority a report is to have, as the stories give them (DIAAT-461, story 3).
_ISSUE_TYPES: dict[FeedbackKind, IssueType] = {
    FeedbackKind.PROBLEM: "Bug",
    FeedbackKind.IDEA: "Story",
    FeedbackKind.PRAISE: "Task",
}
_PRIORITIES: dict[Impact, Priority] = {Impact.STUCK: "Highest", Impact.SLOWED_DOWN: "High", Impact.MINOR: "Low"}

DESCRIPTION_MAX_CHARACTERS = 1000
MAX_FAILED_CALLS = 5
MAX_RECORDING_SECONDS = 300
# The browser records at about 1 Mbit/s, so 5 minutes is about 40 MB.
MAX_RECORDING_BYTES = 64 * 1024 * 1024

# The web's normaliseRoute: lower case, an id as ":id", no query, at most 100 characters.
_ROUTE_PATTERN = r"^/[a-z0-9/_:.-]{0,99}$"
_REQUEST_ID_PATTERN = r"^[A-Za-z0-9-]{8,64}$"
_VERSION_PATTERN = r"^[A-Za-z0-9._-]{1,40}$"
_ALLOWED_CONTROLS = {"\n", "\r", "\t"}
# What shows nothing on its own: format characters, marks with nothing to mark (a variation selector, the
# grapheme joiner), the Hangul fillers, the blank braille cell, and the code points Unicode keeps unassigned
# as default-ignorable, which a browser draws as nothing. The web's hasReadableText counts the same.
_BLANK_CATEGORIES = {"Cf", "Mn", "Me"}
_BLANK_CHARACTERS = set("\u115f\u1160\u2065\u2800\u3164\uffa0")
_BLANK_RANGES = ((0xFFF0, 0xFFF8), (0xE0000, 0xE0FFF))

Route = Annotated[str, StringConstraints(pattern=_ROUTE_PATTERN)]


class FailedCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    route: Route
    # None when there was no answer at all (the network, or an edge that dropped the connection).
    status: int | None = Field(ge=100, le=599)
    request_id: Annotated[str, StringConstraints(pattern=_REQUEST_ID_PATTERN)] | None
    at: AwareDatetime


class Browser(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Literal["Chrome", "Edge", "Firefox", "Safari", "Other"]
    major: int | None = Field(default=None, ge=0, le=999)


class TechnicalDetails(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: Route
    opened_at: AwareDatetime
    web_version: Annotated[str, StringConstraints(pattern=_VERSION_PATTERN)] | None = None
    browser: Browser
    os: Literal["Windows", "macOS", "iOS", "Android", "Linux", "ChromeOS", "Other"]
    window_width: int = Field(ge=0, le=20_000)
    window_height: int = Field(ge=0, le=20_000)
    appearance: Literal["light", "dark"]
    online: bool
    failed_calls: list[FailedCall] = Field(default_factory=list, max_length=MAX_FAILED_CALLS)


class HearingReference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hearing_id: UUID
    day_id: UUID | None = None


class RecordingIn(BaseModel):
    """A screen recording as the sender's browser describes it. Its bytes follow the report."""

    model_config = ConfigDict(extra="forbid")

    mime_type: Literal["video/webm", "video/mp4"]
    # The browser stops at 5 minutes; the last of its data can arrive a moment after.
    duration_seconds: float = Field(gt=0, le=MAX_RECORDING_SECONDS + 5, allow_inf_nan=False)
    with_voice: bool


class FeedbackIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: FeedbackKind
    description: Annotated[str, StringConstraints(strip_whitespace=True, max_length=DESCRIPTION_MAX_CHARACTERS)] = ""
    impact: Impact | None = None
    may_contact: bool
    hearing: HearingReference | None = None
    technical: TechnicalDetails | None = None
    recording: RecordingIn | None = None

    @field_validator("description", mode="before")
    @classmethod
    def _storable(cls, value: object) -> object:
        # A NUL or a lone surrogate cannot be stored in PostgreSQL text or sent on as UTF-8, and no other
        # control character (C0, DEL or C1) belongs in a description. Checked as sent: stripping the
        # spaces would take a C1 next line off the ends unseen.
        if isinstance(value, str):
            if any(unicodedata.category(ch) == "Cc" and ch not in _ALLOWED_CONTROLS for ch in value):
                raise ValueError("The description has a character that cannot be kept")
            try:
                value.encode("utf-8")
            except UnicodeEncodeError:
                raise ValueError("The description has a character that cannot be kept") from None
        return value

    @field_validator("description")
    @classmethod
    def _readable(cls, value: str) -> str:
        # Spaces and invisible characters alone say nothing; with anything readable, the text is kept as sent.
        return "" if all(_shows_nothing(ch) for ch in value) else value

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if self.kind is FeedbackKind.PRAISE:
            if self.recording is not None:
                raise ValueError("Something good is described, not recorded")
            if not self.description:
                raise ValueError("Say what worked well")
        elif not self.description and self.recording is None:
            raise ValueError("Describe it, or send a recording")
        if self.impact is not None and self.kind is not FeedbackKind.PROBLEM:
            raise ValueError("Only a problem says whether the sender can carry on")
        if self.hearing is not None and self.technical is None:
            raise ValueError("A hearing is one of the page's details, sent only with them")
        return self


def _shows_nothing(ch: str) -> bool:
    return (
        ch.isspace()
        or ch in _BLANK_CHARACTERS
        or unicodedata.category(ch) in _BLANK_CATEGORIES
        or any(low <= ord(ch) <= high for low, high in _BLANK_RANGES)
    )


NotReadable = Literal["not_permitted", "not_available", "not_found", "not_owner", "other_jurisdiction", "day_not_found"]


class HearingNotReadableError(Exception):
    """The hearing or day named is not one the sender may read; ``reason`` says why, for the audit row."""

    def __init__(self, reason: NotReadable) -> None:
        super().__init__(reason)
        self.reason: NotReadable = reason


@dataclass(frozen=True)
class AttachedHearing:
    hearing_id: UUID
    day_id: UUID | None
    day_date: date | None
    day_status: str | None


@dataclass(frozen=True)
class FeedbackReport:
    """A report as accepted: what the sender sent, with what the API knows about them and the hearing.
    Without the page's details it names no context, hearing or technical detail."""

    id: UUID
    received_at: datetime
    sender_id: UUID
    may_contact: bool
    jurisdiction: str | None
    role: str | None
    kind: FeedbackKind
    impact: Impact | None
    description: str
    recording: RecordingIn | None
    hearing: AttachedHearing | None
    technical: TechnicalDetails | None
    api_version: str
    request_id: str | None

    @property
    def issue_type(self) -> IssueType:
        return _ISSUE_TYPES[self.kind]

    @property
    def priority(self) -> Priority | None:
        return None if self.impact is None else _PRIORITIES[self.impact]


@dataclass(frozen=True)
class HandedOn:
    """What became of a report: the ticket it became, and whether the team was alerted to it."""

    ticket: str | None = None
    team_alerted: bool = False


def attach_hearing(session: Session, sender: AuthenticatedUser, reference: HearingReference) -> AttachedHearing:
    """The hearing, and the day if one is named, as the sender may read them on the recording routes: in the
    jurisdiction they act in, while it is enabled and uses hearing recordings. HearingNotReadableError otherwise."""
    ctx = context_of(sender)
    if ctx is None or ctx.jurisdiction is None or not has_permission(sender, "recording.own"):
        raise HearingNotReadableError("not_permitted")
    acting_in = session.exec(
        select(Jurisdiction).where(Jurisdiction.code == ctx.jurisdiction, Jurisdiction.enabled)
    ).first()
    if acting_in is None or not parse_settings(acting_in.settings, acting_in.code).features.hearing_recordings:
        raise HearingNotReadableError("not_available")
    hearing = find_hearing(session, reference.hearing_id)
    if hearing is None:
        raise HearingNotReadableError("not_found")
    if hearing.user_id is None or hearing.user_id != sender.id:
        raise HearingNotReadableError("not_owner")
    if hearing.jurisdiction_id is None or hearing.jurisdiction_id != acting_in.id:
        raise HearingNotReadableError("other_jurisdiction")
    if reference.day_id is None:
        return AttachedHearing(hearing.id, None, None, None)
    day = next((each for each in days_of(session, hearing.id, transcripts=False) if each.id == reference.day_id), None)
    if day is None:
        raise HearingNotReadableError("day_not_found")
    return AttachedHearing(hearing.id, day.id, day_date(day), str(day.status))


def route_words_only(route: str, words: Collection[str]) -> str:
    """``route`` with each part that is not ":id" or one of ``words`` written as ":id"."""
    return "/".join(part if part in ("", ":id") or part in words else ":id" for part in route.split("/"))


def with_route_words_only(technical: TechnicalDetails | None, words: Collection[str]) -> TechnicalDetails | None:
    """``technical`` with each failed call's route reduced to ``words``, the words of the API's own routes."""
    if technical is None:
        return None
    calls = [call.model_copy(update={"route": route_words_only(call.route, words)}) for call in technical.failed_calls]
    return technical.model_copy(update={"failed_calls": calls})


def is_recording_of(mime_type: str, start: bytes) -> bool:
    """Whether a recording's first bytes are those of its type: WebM's EBML header, or an MP4's ftyp box."""
    if mime_type == "video/webm":
        return start[:4] == b"\x1a\x45\xdf\xa3"
    return start[4:8] == b"ftyp"


def hand_on(report: FeedbackReport, recording: IO[bytes] | None) -> HandedOn:
    """What else becomes of a report once it is kept: a Jira ticket, and an alert to the team when the
    sender is stuck. Neither is built yet, so neither is claimed."""
    return HandedOn()


def audit_detail(report: FeedbackReport) -> dict[str, object]:
    """What the audit row says about a report: controlled values only, never the description."""
    detail: dict[str, object] = {"kind": report.kind.value}
    if report.impact is not None:
        detail["impact"] = report.impact.value
    if report.recording is not None:
        detail["recording"] = True
        detail["duration_seconds"] = report.recording.duration_seconds
        detail["with_voice"] = report.recording.with_voice
    if report.hearing is not None:
        detail["hearing_id"] = str(report.hearing.hearing_id)
        if report.hearing.day_id is not None:
            detail["day_id"] = str(report.hearing.day_id)
    if report.technical is not None:
        detail["failed_calls"] = len(report.technical.failed_calls)
    return detail
