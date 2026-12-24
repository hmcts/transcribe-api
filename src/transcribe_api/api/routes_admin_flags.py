"""The system feature flags, for a SystemAdministrator (DIAAT-392), under ``/api/admin``.

``GET /api/admin/feature-flags`` lists them and ``PUT /api/admin/feature-flags/{name}`` sets one;
both need ``feature_flags.manage`` (acting as SystemAdministrator). The list is the settable flags
only: the seven others and ``redesign`` (``feature_flags.FLAG_DEFAULTS``). The 15 other redesign flags follow
``redesign`` and cannot be set: the PUT refuses their names as it refuses any unknown flag. A change is audited as ``feature_flag.changed`` with the flag, the
value it had, the value it has now and the roles the caller acted as; the process that took the
change clears its flag cache, so ``GET /api/flags`` and the dictation off-switch see it at once
(other replicas within ``feature_flags.CACHE_TTL_SECONDS``). Plain defs: the work is synchronous,
so FastAPI runs them in the threadpool.
"""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field, StrictBool
from sqlmodel import Session

from transcribe_api.domain import feature_flags
from transcribe_api.domain.auth import context as auth_context
from transcribe_api.domain.auth.context import error
from transcribe_api.domain.auth.dependencies_dictation import require_permission
from transcribe_api.domain.models_dictation import User
from transcribe_api.runtime import db_connection

router = APIRouter(prefix="/admin", tags=["admin"])


class FeatureFlagOut(BaseModel):
    name: str
    value: bool
    description: str
    updated_at: datetime | None
    # The email of whoever last set it (a SystemAdministrator reads this); null while it has its default.
    updated_by: str | None
    requires: list[str] = Field(description="The flags that must also be on for this one to have any effect.")
    in_effect: bool = Field(description="Whether the flag has an effect: it is on and so is every flag it requires.")


class FeatureFlagsResponse(BaseModel):
    flags: list[FeatureFlagOut]


class FeatureFlagWrite(BaseModel):
    # Strict: "true", 1 and null are refused (422), not coerced.
    value: StrictBool


def _flags(session: Session) -> FeatureFlagsResponse:
    return FeatureFlagsResponse(
        flags=[
            FeatureFlagOut(
                name=state.name,
                value=state.value,
                description=state.description,
                updated_at=state.updated_at,
                updated_by=state.updated_by,
                requires=list(state.requires),
                in_effect=state.in_effect,
            )
            for state in feature_flags.list_flags(session)
        ]
    )


@router.get("/feature-flags", response_model=FeatureFlagsResponse)
def list_feature_flags(
    response: Response,
    _user: User = Depends(require_permission("feature_flags.manage")),
) -> FeatureFlagsResponse:
    """Every system feature flag with its effective value (its stored value, else its
    configured default), its description, when and by whom it was last set, the flags it
    ``requires`` and whether it is ``in_effect`` (on, and so is every flag it requires)."""
    response.headers["Cache-Control"] = "no-store"
    with Session(db_connection.get_engine()) as session:
        return _flags(session)


@router.put("/feature-flags/{name}", response_model=FeatureFlagsResponse)
def set_feature_flag(
    name: str,
    body: FeatureFlagWrite,
    response: Response,
    user: User = Depends(require_permission("feature_flags.manage")),
) -> FeatureFlagsResponse:
    """Set a flag (``{"value": true|false}``) and get the flags back, as the GET lists them.
    404 ``flag_not_found`` for a name that is not a flag. Audited with from, to and the roles
    the caller acted as."""
    response.headers["Cache-Control"] = "no-store"
    if name not in feature_flags.FLAG_DEFAULTS:
        raise error(404, "flag_not_found", "There is no such feature flag.")
    with Session(db_connection.get_engine()) as session:
        acted_as = list(auth_context.acting_roles(user))
        # Audited in the same transaction as the change (fail-closed: domain/feature_flags.set_flag).
        feature_flags.set_flag(session, name, body.value, updated_by=user.id, acted_as=acted_as)
        return _flags(session)
