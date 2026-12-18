"""System feature flags (DIAAT-388, DIAAT-392): the layer that says whether a switch is on.

A flag is a row of ``system_feature_flag`` (name, value) that a SystemAdministrator sets; a flag
with no row has its default, which comes from configuration. The flags:

``dictation_enabled``
    Whether the dictation routes work (DIAAT-388). The default is the ``DICTATION_ENABLED``
    setting (true; the chart turns it off in prod). The ``dictation.use`` permission check
    (domain/auth/authorisation.py) refuses every dictation route with 403 ``dictation_disabled``
    when it is off, and audits the refusal. Hearing-recording routes do not look at it.

``async_upload_preparation``
    DIAAT-408. Whether POST /api/v1/uploads stores the original file and answers at once, the
    worker transcoding it and submitting the job afterwards (stt/preparation_service.py), instead
    of transcoding inside the request. Default: ``ASYNC_UPLOAD_PREPARATION`` (false).

``long_recordings_enabled``
    DIAAT-408. Whether recordings over 240 minutes (up to ``MAX_AUDIO_DURATION_SECONDS``) are
    accepted. It takes effect only while ``async_upload_preparation`` is on as well
    (stt/recording_limits.py; ``FLAG_REQUIRES``, so the admin list says so). Default: ``LONG_RECORDINGS_ENABLED`` (false).

``multi_day_hearings``
    DIAAT-428. Whether POST /api/v1/jobs adds a recording to an existing hearing (``hearing_id``),
    DELETE /api/v1/jobs/{id} deletes one day of a hearing that has others, and PATCH
    /api/v1/jobs/{id}/hearing-date changes a day's date. Default: ``MULTI_DAY_HEARINGS`` (false).

``transcript_announcements``
    DIAAT-458. Whether automated announcements in a hearing recording's transcript (the message a
    conferencing platform repeats while people wait) are recognised when the transcript is read
    (stt/announcements.py): such a section is marked and left out of the accuracy figures, and
    PATCH /api/v1/jobs/{id}/segments/{segment}/kind marks a section either way. Off, a transcript
    is returned as it always was, whatever marks it holds, except where it was edited while the
    flag was on: a section divided round an announcement stays divided (no words are lost), and
    an announcement keeps the speaker name it had if that speaker was renamed throughout.
    Default: ``TRANSCRIPT_ANNOUNCEMENTS`` (false).

``feedback_reports``
    DIAAT-461. Whether POST /api/feedback accepts a report of a problem or feedback from a signed-in
    user, and the web app shows its links to the form. A report accepted is kept with its recording for
    ``FEEDBACK_RETENTION_DAYS`` (30 by default), and a SystemAdministrator reads it in Admin, Feedback
    (``feedback.read``) whether the flag is on or off. It is sent nowhere else yet. Default:
    ``FEEDBACK_REPORTS`` (false).

``hearing_assistant``
    DIAAT-531. Whether a Judge can ask about one of their hearings (POST
    /api/v1/hearings/{id}/ask), typed or by voice: GET /api/v1/ask/speech-token (DIAAT-536) gives them
    dictation's speech token, whatever ``dictation_enabled`` says. An answer comes from that hearing's
    transcript only, cites the passages it comes from, and is not kept. Switch it on together with
    ``feedback_reports``: the web app's "Report a problem" under an answer (DIAAT-537) sends through POST
    /api/feedback, and isn't shown while that is off. Default: ``HEARING_ASSISTANT`` (false).

A flag is read with a short in-process cache (``CACHE_TTL_SECONDS``, 5 s): the permission check
reads ``dictation_enabled`` on every dictation request, and that is one database read per five
seconds per process instead of one per request. A change made through this process
(``set_flag``, the admin PUT) clears the cache at once, so it takes effect immediately for the
process that took it; another replica sees it within the TTL. If the database cannot be read
the last value this process knew applies (an administrator's off-switch must not come back on
because a read failed), the default only if it never knew one; that answer is not cached, and
the next request reads again.

The admin endpoints that change a flag are DIAAT-392 (api/routes_admin_flags.py).
``GET /api/flags`` (api/routes_flags.py) tells the web app what is on.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlmodel import Session, select

from transcribe_api.domain.audit import stage_audit
from transcribe_api.domain.models_dictation import SystemFeatureFlag, User
from transcribe_api.runtime.db_connection import get_engine
from transcribe_api.runtime.settings_dictation import get_settings

logger = logging.getLogger(__name__)

DICTATION_ENABLED = "dictation_enabled"
ASYNC_UPLOAD_PREPARATION = "async_upload_preparation"
LONG_RECORDINGS_ENABLED = "long_recordings_enabled"
MULTI_DAY_HEARINGS = "multi_day_hearings"
TRANSCRIPT_ANNOUNCEMENTS = "transcript_announcements"
FEEDBACK_REPORTS = "feedback_reports"
HEARING_ASSISTANT = "hearing_assistant"

# Every flag, with the setting its default comes from.
FLAG_DEFAULTS: dict[str, str] = {
    DICTATION_ENABLED: "DICTATION_ENABLED",
    ASYNC_UPLOAD_PREPARATION: "ASYNC_UPLOAD_PREPARATION",
    LONG_RECORDINGS_ENABLED: "LONG_RECORDINGS_ENABLED",
    MULTI_DAY_HEARINGS: "MULTI_DAY_HEARINGS",
    TRANSCRIPT_ANNOUNCEMENTS: "TRANSCRIPT_ANNOUNCEMENTS",
    FEEDBACK_REPORTS: "FEEDBACK_REPORTS",
    HEARING_ASSISTANT: "HEARING_ASSISTANT",
}
# What each flag does, for the admin list.
FLAG_DESCRIPTIONS: dict[str, str] = {
    DICTATION_ENABLED: "Whether dictation (recording and documents from dictation) is switched on for every user.",
    ASYNC_UPLOAD_PREPARATION: (
        "Prepare recording uploads in the background: the upload is accepted at once, then converted and sent "
        "for transcription by the worker. Required for recordings longer than 4 hours."
    ),
    LONG_RECORDINGS_ENABLED: (
        "Accept recordings longer than 4 hours, up to the configured maximum. "
        "Has no effect unless async_upload_preparation is also on."
    ),
    MULTI_DAY_HEARINGS: (
        "Whether a Judge can add recordings of further days to a hearing, delete one day of a hearing "
        "and change a day's date."
    ),
    TRANSCRIPT_ANNOUNCEMENTS: (
        "Recognise automated announcements in a hearing transcript (the message repeated while people wait "
        "for the hearing to start), so they can be shown as one line and left out of the accuracy figures."
    ),
    FEEDBACK_REPORTS: (
        "Whether signed-in users can report a problem or send feedback from inside BenchNotes. "
        "Each report is kept with its recording for 30 days unless set otherwise, and System administrators "
        "can read it in Admin, Feedback, whether this is on or off. Reports are not sent anywhere else yet."
    ),
    HEARING_ASSISTANT: (
        "Judges can ask questions about one of their hearings, typed or by voice. Answers come only from that "
        "hearing's transcript and cite the passages they come from. Switch feedback_reports on with it, so Judges "
        "can report a problem with an answer."
    ),
}
# The flags a flag needs on as well before it does anything (stt/recording_limits.py), so the admin
# list can show an "on" that has no effect.
FLAG_REQUIRES: dict[str, tuple[str, ...]] = {
    LONG_RECORDINGS_ENABLED: (ASYNC_UPLOAD_PREPARATION,),
}

CACHE_TTL_SECONDS = 5.0

# name -> (value, expires at, on the monotonic clock). Only values read from the database or
# defaulted because there is no row: never the fallback of an unreadable database.
_cache: dict[str, tuple[bool, float]] = {}
_cache_lock = threading.Lock()
# name -> the last value read from the database, or stored here, however long ago: what applies when the
# database cannot be read. Survives ``invalidate_cache`` (that forces a new read, it does not forget).
_last_known: dict[str, bool] = {}
# Bumped by every invalidation. A read that started before one must not be cached after it: it may
# hold the value from before the change (it read, the change committed and cleared the cache, then
# this read stored what it had), which would keep the old value for the rest of the TTL.
_cache_generation = 0


def invalidate_cache() -> None:
    """Forget what was read, so the next read goes to the database (a flag was changed here), and
    discard any read still in flight (``flag_value`` checks the generation before caching)."""
    global _cache_generation
    with _cache_lock:
        _cache_generation += 1
        _cache.clear()


class UnknownFlagError(KeyError):
    """No such flag."""


def _stored_value(name: str) -> tuple[bool | None, bool]:
    """(the flag's row value or None if there is none, whether the database could be read)."""
    try:
        with Session(get_engine()) as session:
            row = session.exec(select(SystemFeatureFlag).where(SystemFeatureFlag.name == name)).first()
    except Exception as exc:
        logger.warning("Could not read feature flag %s (%s): using its default", name, type(exc).__name__)
        return None, False
    return (None if row is None else bool(row.value)), True


def default_value(name: str) -> bool:
    """The flag's default, from configuration."""
    return bool(getattr(get_settings(), FLAG_DEFAULTS[name]))


def flag_value(name: str) -> bool:
    """Whether the flag is on: its row if it has one, else its default; cached for
    ``CACHE_TTL_SECONDS``. Synchronous (a database read on a miss): call it from a threadpool on
    the event loop."""
    if name not in FLAG_DEFAULTS:
        msg = f"unknown feature flag: {name}"
        raise UnknownFlagError(msg)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(name)
        if hit is not None and hit[1] > now:
            return hit[0]
        generation = _cache_generation
    stored, readable = _stored_value(name)
    if not readable:
        # Unreadable is not the same as no row: keep the last value known (a stored 'off' stays off),
        # and only fall back to the default for a flag never read. Not cached: the next request reads again.
        with _cache_lock:
            return _last_known.get(name, default_value(name))
    value = default_value(name) if stored is None else stored
    with _cache_lock:
        _last_known[name] = value
        # Not cached if a change cleared the cache while this was reading: the next request reads again.
        if generation == _cache_generation:
            _cache[name] = (value, now + CACHE_TTL_SECONDS)
    return value


def is_dictation_enabled() -> bool:
    """Whether the dictation routes are on (DIAAT-388)."""
    return flag_value(DICTATION_ENABLED)


def is_async_upload_preparation_enabled() -> bool:
    """Whether uploads are prepared in the background (DIAAT-408)."""
    return flag_value(ASYNC_UPLOAD_PREPARATION)


def is_long_recordings_enabled() -> bool:
    """Whether recordings over 240 minutes are accepted (DIAAT-408); see stt/recording_limits.py."""
    return flag_value(LONG_RECORDINGS_ENABLED)


def is_multi_day_hearings_enabled() -> bool:
    """Whether a hearing can have days added, deleted one at a time and redated (DIAAT-428)."""
    return flag_value(MULTI_DAY_HEARINGS)


def is_transcript_announcements_enabled() -> bool:
    """Whether automated announcements in a transcript are recognised (DIAAT-458)."""
    return flag_value(TRANSCRIPT_ANNOUNCEMENTS)


def is_feedback_reports_enabled() -> bool:
    """Whether reports of a problem or feedback are accepted (DIAAT-461)."""
    return flag_value(FEEDBACK_REPORTS)


def is_hearing_assistant_enabled() -> bool:
    """Whether a Judge can ask about a hearing (DIAAT-531)."""
    return flag_value(HEARING_ASSISTANT)


@dataclass(frozen=True)
class FlagState:
    """A flag as the admin list shows it."""

    name: str
    value: bool
    description: str
    updated_at: datetime | None
    # The email of the user who last set it; None while it has its default.
    updated_by: str | None
    # The flags it needs on as well (FLAG_REQUIRES).
    requires: tuple[str, ...] = ()
    # On, and so is every flag it requires.
    in_effect: bool = False


def in_effect(name: str, values: dict[str, bool]) -> bool:
    """Whether the flag does anything, given every flag's value: it is on and so is every flag it requires."""
    return values[name] and all(values[required] for required in FLAG_REQUIRES.get(name, ()))


def list_flags(session: Session) -> list[FlagState]:
    """Every flag with its effective value (the row, else the default), who last set it, the flags it
    requires and whether it is in effect. Read from the database, not the cache: what an administrator looks at is what is stored."""
    rows = {row.name: row for row in session.exec(select(SystemFeatureFlag)).all()}
    emails = {
        user.id: user.email
        for user in session.exec(
            select(User).where(User.id.in_([row.updated_by for row in rows.values() if row.updated_by]))  # type: ignore[attr-defined]
        ).all()
    }
    values = {name: default_value(name) if name not in rows else bool(rows[name].value) for name in FLAG_DEFAULTS}
    states = []
    for name in FLAG_DEFAULTS:
        row = rows.get(name)
        states.append(
            FlagState(
                name=name,
                value=values[name],
                description=FLAG_DESCRIPTIONS[name],
                updated_at=None if row is None else row.updated_at,
                updated_by=None if row is None or row.updated_by is None else emails.get(row.updated_by),
                requires=FLAG_REQUIRES.get(name, ()),
                in_effect=in_effect(name, values),
            )
        )
    return states


def current_value(session: Session, name: str) -> bool:
    """The flag's effective value, read from the database (not the cache), for the audit's 'from'."""
    if name not in FLAG_DEFAULTS:
        raise UnknownFlagError(name)
    row = session.exec(select(SystemFeatureFlag).where(SystemFeatureFlag.name == name)).first()
    return default_value(name) if row is None else bool(row.value)


def set_flag(
    session: Session,
    name: str,
    value: bool,
    *,
    updated_by: UUID | None,
    acted_as: list[str] | None = None,
) -> bool:
    """Store the flag's value and clear the cache. Returns the value it had. Commits.

    One atomic upsert (``INSERT .. ON CONFLICT DO UPDATE``), so two first-ever writes of a flag at
    the same moment both succeed (the later one wins) instead of one failing on the primary key.
    With ``updated_by`` the change is audited (``feature_flag.changed``: the flag, from, to and the
    roles ``acted_as``) in the same transaction: if the audit row cannot be written, the flag is not
    changed.

    Changes to one flag are serialised (a transaction-scoped advisory lock on PostgreSQL, taken
    before the old value is read and held until the commit), so two concurrent changes cannot both
    read the same old value: the audit's ``from`` is always the value the change replaced, also when
    there is no row yet to lock."""
    if name not in FLAG_DEFAULTS:
        raise UnknownFlagError(name)
    _lock_flag(session, name)
    before = current_value(session, name)
    now = datetime.now(UTC)
    insert = _insert_for(session)
    statement = insert(SystemFeatureFlag).values(name=name, value=value, updated_at=now, updated_by=updated_by)
    session.execute(
        statement.on_conflict_do_update(
            index_elements=[SystemFeatureFlag.name],
            set_={"value": value, "updated_at": now, "updated_by": updated_by},
        )
    )
    if updated_by is not None:
        stage_audit(
            session,
            "feature_flag.changed",
            actor_id=updated_by,
            outcome="success",
            object_type="feature_flag",
            detail={"flag": name, "from": before, "to": value, "acted_as": acted_as or []},
        )
    session.commit()
    with _cache_lock:
        _last_known[name] = value
    invalidate_cache()
    return before


def _lock_flag(session: Session, name: str) -> None:
    """Take the flag's change lock until the transaction ends (PostgreSQL; SQLite, used by the unit
    tests, has a single writer anyway)."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": f"system_feature_flag:{name}"})


def _insert_for(session: Session):
    """The dialect's ``INSERT`` (PostgreSQL in service; SQLite in the unit tests), which both
    offer ``ON CONFLICT DO UPDATE``."""
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert
