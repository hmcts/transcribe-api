"""What is switched on (DIAAT-388, DIAAT-392), under ``/api``.

``GET /api/flags`` tells the web app which system feature flags are on, so it can hide what is
off (the record and speech pages when dictation is off), and how long a recording may be (DIAAT-408).
Any signed-in user, with or without a context or a role: it says nothing about anyone. The flags
themselves are domain/feature_flags.py; the admin endpoints that set them are DIAAT-392.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel

from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth.dependencies_dictation import signed_in_endpoint
from transcribe_api.stt.recording_limits import current_limit_seconds

router = APIRouter(tags=["flags"])


class FlagsResponse(BaseModel):
    dictation_enabled: bool
    # DIAAT-408: the longest recording the upload accepts now (stt/recording_limits.py: 4 hours
    # unless both async_upload_preparation and long_recordings_enabled are on), for the upload page's hint.
    max_recording_seconds: int
    # DIAAT-428: whether a hearing can have recordings of several days.
    multi_day_hearings: bool
    transcript_announcements: bool
    feedback_reports: bool
    hearing_assistant: bool
    live_translation: bool = False
    # DIAAT-547: the one redesign switch (default off), as set. Every other redesign flag below is an EFFECTIVE value: the
    # nine page flags equal it, and each of the six sign-off flags is on only when its environment setting is and it is.
    redesign: bool = False
    # DIAAT-547 (D18): the redesign, per area (effective values; the web app reads them to choose the old or new screens).
    redesign_shell: bool
    redesign_front_door: bool
    # DIAAT-564: whether the web app shows the redesigned Manage area (default off).
    redesign_manage: bool
    # DIAAT-547 (D18): the redesigned Hearings list, Today, Add a recording and New hearing pages (default off).
    redesign_hearings: bool
    redesign_today: bool
    redesign_add_recording: bool
    redesign_new_hearing: bool
    # DIAAT-547: each defaults to False so an older caller or a test building the response keeps working.
    # hearing_records is the guarded value (D38): false in production until the retention rule is agreed.
    hearing_records: bool = False
    union_roles: bool = False
    hearing_draft_routes: bool = False
    transcript_export: bool = False
    # DIAAT-547 (D18, SD-23, D33): the hearing workspace and its Decision tab (default off). Raw values: the web app
    # applies decision_tab's need of hearing_workspace itself, as it does for the redesign flags.
    hearing_workspace: bool = False
    decision_tab: bool = False
    # DIAAT-563 (D18, D32): the redesigned Templates pages and template versioning (default off). Raw values: the web app
    # applies template_versioning's need of templates_redesign itself, as it does for the redesign flags.
    templates_redesign: bool = False
    template_versioning: bool = False


# A plain def: the flag lookup is a database read, so FastAPI runs it in the threadpool.
@router.get("/flags", response_model=FlagsResponse)
def get_flags(response: Response, _user=Depends(signed_in_endpoint)) -> FlagsResponse:
    """The system feature flags that affect what the web app shows."""
    response.headers["Cache-Control"] = "no-store"
    return FlagsResponse(
        dictation_enabled=feature_flags.is_dictation_enabled(),
        max_recording_seconds=current_limit_seconds(),
        multi_day_hearings=feature_flags.is_multi_day_hearings_enabled(),
        transcript_announcements=feature_flags.is_transcript_announcements_enabled(),
        feedback_reports=feature_flags.is_feedback_reports_enabled(),
        hearing_assistant=feature_flags.is_hearing_assistant_enabled(),
        live_translation=feature_flags.is_live_translation_enabled(),
        redesign=feature_flags.is_redesign_enabled(),
        redesign_shell=feature_flags.is_redesign_shell_enabled(),
        redesign_front_door=feature_flags.is_redesign_front_door_enabled(),
        redesign_manage=feature_flags.is_redesign_manage_enabled(),
        redesign_hearings=feature_flags.is_redesign_hearings_enabled(),
        redesign_today=feature_flags.is_redesign_today_enabled(),
        redesign_add_recording=feature_flags.is_redesign_add_recording_enabled(),
        redesign_new_hearing=feature_flags.is_redesign_new_hearing_enabled(),
        hearing_records=feature_flags.is_hearing_records_enabled(),
        union_roles=feature_flags.is_union_roles_enabled(),
        hearing_draft_routes=feature_flags.is_hearing_draft_routes_enabled(),
        transcript_export=feature_flags.is_transcript_export_enabled(),
        hearing_workspace=feature_flags.is_hearing_workspace_enabled(),
        decision_tab=feature_flags.is_decision_tab_enabled(),
        templates_redesign=feature_flags.is_templates_redesign_enabled(),
        template_versioning=feature_flags.is_template_versioning_enabled(),
    )
