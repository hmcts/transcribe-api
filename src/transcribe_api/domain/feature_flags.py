"""System feature flags (DIAAT-388, DIAAT-392): the layer that says whether a switch is on.

A settable flag is a row of ``system_feature_flag`` (name, value) that a SystemAdministrator sets; a flag
with no row has its default, which comes from configuration. The settable flags are the eight others below and
``redesign``; the 15 flags of the BenchNotes redesign (DIAAT-547) are not settable and follow ``redesign`` (see its
entry at the end). The flags:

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
    DIAAT-531. Whether a Judge can ask about one of their hearings, typed or by voice, whatever
    ``dictation_enabled`` says. Switch it on together with ``feedback_reports``: "Report a problem" under an
    answer isn't shown while that is off. Default: ``HEARING_ASSISTANT`` (false).

``live_translation``
    DIAAT-573. Whether a Judge can start a live translation of a hearing (``POST /api/translation/sessions``,
    api/routes_translation.py) and whether the translation service (transcribe_api/translation) accepts its
    WebSocket. Both refuse while it is off, and the service ends a session in progress within
    ``SESSION_FLAG_RECHECK_SECONDS`` of it going off. Default: ``LIVE_TRANSLATION`` (false).

``redesign``
    DIAAT-547. The one redesign switch, and the only settable redesign flag: the rollout and the rollback in
    one step. On: everyone gets the redesigned app. Off: everyone gets the app as it was before, and nothing
    saved is deleted. Default: ``REDESIGN`` (false). The 15 flags below it are *derived* in ``flag_value`` and cannot
    be set: they have no row (a stored row of one is ignored and ``PUT /api/admin/feature-flags/<name>`` refuses
    the name as unknown) and are not in the admin list; ``GET /api/flags`` still sends each as an effective value.

    * The nine page flags, ``REDESIGN_PAGES`` (``redesign_shell``, ``redesign_front_door``, ``redesign_hearings``,
      ``redesign_today``, ``redesign_add_recording``, ``redesign_new_hearing``, ``redesign_manage``,
      ``hearing_workspace``, ``templates_redesign``): value = ``redesign``, nothing else. They have no setting.
    * The six sign-off flags, ``SIGN_OFF_FLAGS``: value = the flag's setting (in that environment's configuration,
      after the sign-off recorded for it) AND ``redesign``. ``redesign`` off therefore means the pre-redesign app in
      full; on means the nine pages plus whatever has been approved in that environment. They are set per
      environment, not by an administrator in the app:

      - ``hearing_records`` (``HEARING_RECORDS``; D30, D38: information governance, the DPO and a judicial lead agree the
        retention rule). Keeps a judge's notes, answers and (later) decision with the hearing instead of for 24 hours;
        guards the create and edit routes, the link of a dictation, the workspace save and a submission's ``hearing_id``.
        **In production it does nothing until the retention rule is agreed**: ``is_hearing_records_enabled()`` is the
        value AND (a known non-production ``ENVIRONMENT`` (``NON_PRODUCTION_ENVIRONMENTS``) OR
        ``HEARING_RETENTION_AGREED``). Any other environment name, or none, counts as production.
      - ``union_roles`` (``UNION_ROLES``; D1, DIAAT-555: security confirms ``docs/authz-union-roles.md`` and the web units
        that retire the role chooser have shipped). The permissions of a person who holds several roles in a
        jurisdiction are the union of all of them. Read by authorisation, sessions, token_auth and the audit.
      - ``hearing_draft_routes`` (``HEARING_DRAFT_ROUTES``; D34, a permission change). Whether the live-draft and
        submission routes are open to a Judge (``hearing.own``) when dictation is off
        (``authorisation.enforce_permission``).
      - ``transcript_export`` (``TRANSCRIPT_EXPORT``; D8, information governance). ``GET /api/v1/hearings/{id}/transcript-export``
        answers 404 ``transcript_export_off`` while it is off, and writes one ``transcript.export`` audit row per export.
      - ``decision_tab`` (``DECISION_TAB``; D33, the DIAAT-538 contract). The workspace's Decision tab and Issued step; its
        routes answer 404 ``decision_tab_off`` while it is off.
      - ``template_versioning`` (``TEMPLATE_VERSIONING``; D32, provisional rules). Changing a Live template makes a new
        version in draft that judges do not see until it has been tested and signed off.

    With ``redesign`` on, ``templates_redesign`` is on, and that also changes the template rules
    (``is_templates_redesign_enabled`` in ``routes_dictation_privileged.py``): draft saves are kept whatever their
    problems, and only a Draft can be deleted. Dependencies between the derived flags (``decision_tab`` needs
    ``hearing_workspace``, ``template_versioning`` needs ``templates_redesign``, ``redesign_new_hearing`` needs
    ``hearing_workspace`` and ``hearing_records``) hold by construction for the first two (all derive from ``redesign``);
    the web app applies the third where it shows the New hearing page.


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
from transcribe_api.domain.auth.app_token import effective_environment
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
REDESIGN = "redesign"
REDESIGN_SHELL = "redesign_shell"
REDESIGN_FRONT_DOOR = "redesign_front_door"
REDESIGN_MANAGE = "redesign_manage"
REDESIGN_HEARINGS = "redesign_hearings"
REDESIGN_TODAY = "redesign_today"
REDESIGN_ADD_RECORDING = "redesign_add_recording"
REDESIGN_NEW_HEARING = "redesign_new_hearing"
HEARING_WORKSPACE = "hearing_workspace"
TEMPLATES_REDESIGN = "templates_redesign"
HEARING_RECORDS = "hearing_records"
UNION_ROLES = "union_roles"
HEARING_DRAFT_ROUTES = "hearing_draft_routes"
TRANSCRIPT_EXPORT = "transcript_export"
DECISION_TAB = "decision_tab"
HEARING_ASSISTANT = "hearing_assistant"
LIVE_TRANSLATION = "live_translation"
TEMPLATE_VERSIONING = "template_versioning"

# DIAAT-547: the nine page flags. Each reads exactly ``redesign``: no row, no setting, nothing else.
REDESIGN_PAGES: tuple[str, ...] = (
    REDESIGN_SHELL,
    REDESIGN_FRONT_DOOR,
    REDESIGN_HEARINGS,
    REDESIGN_TODAY,
    REDESIGN_ADD_RECORDING,
    REDESIGN_NEW_HEARING,
    REDESIGN_MANAGE,
    HEARING_WORKSPACE,
    TEMPLATES_REDESIGN,
)

# DIAAT-547: the six flags that each need a sign-off first. Each reads its setting AND ``redesign``; no row.
# The value is the name of the setting the flag follows.
SIGN_OFF_SETTINGS: dict[str, str] = {
    HEARING_RECORDS: "HEARING_RECORDS",
    UNION_ROLES: "UNION_ROLES",
    HEARING_DRAFT_ROUTES: "HEARING_DRAFT_ROUTES",
    TRANSCRIPT_EXPORT: "TRANSCRIPT_EXPORT",
    DECISION_TAB: "DECISION_TAB",
    TEMPLATE_VERSIONING: "TEMPLATE_VERSIONING",
}
SIGN_OFF_FLAGS: tuple[str, ...] = tuple(SIGN_OFF_SETTINGS)

# D38: the only environments in which ``hearing_records`` works without ``HEARING_RETENTION_AGREED``. An
# allow-list, not a deny-list: perftest, ithc and demo can hold real or production-like data, the chart
# passes ``global.environment`` straight into ENVIRONMENT, and a name nobody thought of, or none at all
# (``unset``), must count as production.
NON_PRODUCTION_ENVIRONMENTS: frozenset[str] = frozenset({"local", "dev", "test", "preview", "aat"})

# The settable flags (rows of ``system_feature_flag``), with the setting each default comes from, in the order the
# admin list shows them. Only these can be set; every other name is "no such flag" to the admin endpoints.
FLAG_DEFAULTS: dict[str, str] = {
    DICTATION_ENABLED: "DICTATION_ENABLED",
    ASYNC_UPLOAD_PREPARATION: "ASYNC_UPLOAD_PREPARATION",
    LONG_RECORDINGS_ENABLED: "LONG_RECORDINGS_ENABLED",
    MULTI_DAY_HEARINGS: "MULTI_DAY_HEARINGS",
    TRANSCRIPT_ANNOUNCEMENTS: "TRANSCRIPT_ANNOUNCEMENTS",
    FEEDBACK_REPORTS: "FEEDBACK_REPORTS",
    HEARING_ASSISTANT: "HEARING_ASSISTANT",
    LIVE_TRANSLATION: "LIVE_TRANSLATION",
    REDESIGN: "REDESIGN",
}
# What each settable flag does, for the admin list.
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
    LIVE_TRANSLATION: "Live translation of hearings (AI interpreter): spoken words shown as text in English and the other language.",
    REDESIGN: (
        "The redesign of BenchNotes. On: everyone gets the redesigned screens. "
        "Off: everyone gets the app as it was before the redesign, and nothing saved is deleted. "
        "Anything that still needs a sign-off is set separately for each environment."
    ),
}
# The flags a settable flag needs on as well before it does anything (stt/recording_limits.py), so the admin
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
    """The flag's setting: the default of a settable flag, or the value a sign-off flag follows (``redesign`` aside)."""
    setting = FLAG_DEFAULTS.get(name) or SIGN_OFF_SETTINGS[name]
    return bool(getattr(get_settings(), setting))


def flag_value(name: str) -> bool:
    """Whether the flag is on, the one place that computes it (DIAAT-547).

    * One of ``REDESIGN_PAGES``: ``redesign``, nothing else.
    * One of ``SIGN_OFF_FLAGS``: its setting AND ``redesign``. Any stored row of it is ignored.
    * Any other (a settable flag): its row if it has one, else its default; cached for ``CACHE_TTL_SECONDS``.

    Synchronous (a database read on a miss): call it from a threadpool on the event loop. An unknown name raises
    ``UnknownFlagError``."""
    if name in REDESIGN_PAGES:
        return _settable_value(REDESIGN)
    if name in SIGN_OFF_SETTINGS:
        return default_value(name) and _settable_value(REDESIGN)
    return _settable_value(name)


def _settable_value(name: str) -> bool:
    """A settable flag's value: its row if it has one, else its default; cached for ``CACHE_TTL_SECONDS``."""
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
        # and only fall back to the default (the setting) for a flag never read. Not cached: the next request reads again.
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


def is_redesign_enabled() -> bool:
    """Whether the redesign switch is on (DIAAT-547): the nine page flags follow it, and so does each sign-off flag."""
    return flag_value(REDESIGN)


def is_redesign_shell_enabled() -> bool:
    """Whether the web app shows the redesigned frame (DIAAT-547)."""
    return flag_value(REDESIGN_SHELL)


def is_redesign_front_door_enabled() -> bool:
    """Whether the web app shows the redesigned first sign-in page and header jurisdiction control (DIAAT-547)."""
    return flag_value(REDESIGN_FRONT_DOOR)


def is_redesign_manage_enabled() -> bool:
    """Whether the web app shows the redesigned Manage area (DIAAT-564)."""
    return flag_value(REDESIGN_MANAGE)


def is_redesign_hearings_enabled() -> bool:
    """Whether the web app shows the redesigned Hearings list (DIAAT-547)."""
    return flag_value(REDESIGN_HEARINGS)


def is_redesign_today_enabled() -> bool:
    """Whether the web app shows the redesigned Today page (DIAAT-547)."""
    return flag_value(REDESIGN_TODAY)


def is_redesign_add_recording_enabled() -> bool:
    """Whether the web app shows the redesigned Add a recording page (DIAAT-547)."""
    return flag_value(REDESIGN_ADD_RECORDING)


def is_redesign_new_hearing_enabled() -> bool:
    """Whether the web app shows the redesigned New hearing page (DIAAT-547)."""
    return flag_value(REDESIGN_NEW_HEARING)


def is_hearing_records_enabled() -> bool:
    """Whether hearings keep a judge's notes and answers durably (D30), subject to the retention guard (D38).

    The flag (the ``HEARING_RECORDS`` setting AND ``redesign``) AND the environment is a known non-production one OR the
    deployment has said the retention rule exists (``HEARING_RETENTION_AGREED``). Fail-safe: any other
    environment name, and an environment that was never set, count as production. This is the value
    ``GET /api/flags`` reports; the admin list shows the stored value and cannot see the guard."""
    if not flag_value(HEARING_RECORDS):
        return False
    settings = get_settings()
    return effective_environment(settings) in NON_PRODUCTION_ENVIRONMENTS or bool(settings.HEARING_RETENTION_AGREED)


def is_union_roles_enabled() -> bool:
    """Whether permissions are the union of the roles held in the active jurisdiction (D1)."""
    return flag_value(UNION_ROLES)


def is_hearing_draft_routes_enabled() -> bool:
    """Whether the draft and submission routes are open to a Judge with dictation off (D34)."""
    return flag_value(HEARING_DRAFT_ROUTES)


def is_transcript_export_enabled() -> bool:
    """Whether a hearing's transcript can be exported (D8)."""
    return flag_value(TRANSCRIPT_EXPORT)


def is_hearing_workspace_enabled() -> bool:
    """Whether the web app shows the hearing workspace instead of the old hearing and record pages (D18, SD-23)."""
    return flag_value(HEARING_WORKSPACE)


def is_decision_tab_enabled() -> bool:
    """Whether the web app shows the workspace's Decision tab (D33); it also needs ``hearing_workspace``."""
    return flag_value(DECISION_TAB)


def is_hearing_assistant_enabled() -> bool:
    """Whether a Judge can ask about one of their hearings (DIAAT-531). A flag of its own: it does not follow ``redesign``."""
    return flag_value(HEARING_ASSISTANT)


def is_live_translation_enabled() -> bool:
    """Whether a Judge can use live translation (DIAAT-573)."""
    return flag_value(LIVE_TRANSLATION)


def is_templates_redesign_enabled() -> bool:
    """Whether the redesigned Templates pages and rules apply (D18, DIAAT-563). Off: the live editor and API rules."""
    return flag_value(TEMPLATES_REDESIGN)


def is_template_versioning_enabled() -> bool:
    """Whether changing a Live template makes a new version in draft (D32); it also needs ``templates_redesign``.

    The raw flag, as ``is_decision_tab_enabled`` is: a caller that acts on it checks ``templates_redesign`` too."""
    return flag_value(TEMPLATE_VERSIONING)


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
    """Every settable flag (``FLAG_DEFAULTS``: the six older flags and ``redesign``) with its value (the row, else the
    default), who last set it, the flags it requires and whether it is in effect. The derived redesign flags are not
    listed. Read from the database, not the cache: what an administrator looks at is what is stored."""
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
    """The settable flag's value, read from the database (not the cache), for the audit's 'from'."""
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
