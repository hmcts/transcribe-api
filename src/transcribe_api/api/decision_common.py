"""What every decision route shares (DIAAT-547, DIAAT-562, D33, D34, D38, D40). No route is mounted here.

A judge's decision is a stored, editable document (``decision-5`` onward) and a stateless preview and Word file
(``decision-3`` and ``decision-4``). Each route of the area is built from these pieces, so they all answer alike:

* ``require_decision_tab()``: the flag ``decision_tab`` (D33). Off, the route does not exist: 404
  ``decision_tab_off`` with the same body whether or not the hearing in the path exists, so the flag's state is
  all a caller can learn from it. For the stateless ``/preview`` and ``/document``, which store nothing.
* ``require_decision_store()``: the same, and the retention guard of D38 (``is_hearing_records_enabled()``: the
  ``hearing_records`` flag, which in production does nothing until ``HEARING_RETENTION_AGREED``). **Every route that
  reads or writes a stored decision declares this one**, so nothing is stored in production before the retention
  rule exists even if ``decision_tab`` is switched on by mistake. The answer is the same 404.
* ``read_body(request, Model)``: the body of a route that carries a judge's text. It is read as
  ``application/octet-stream`` (or ``application/json``), never required to be ``application/json``: Front Door's WAF
  blocks JSON bodies whose text looks like code (DIAAT-322), and a dictated sentence can. It is the helper every
  such route shares (``api/request_body.py``) with this area's size limit and ``too_large`` code. A body that does not
  fit the model is a 422 without the text that was sent (no judicial text is echoed or logged, DIAAT-298).
* ``DecisionRefusal``: the ``{code, message, problems?}`` body of every refusal of the area.

Who may call: the permission is ``hearing.own`` (Judge only, not tied to the dictation switch, D34), declared by each
route as ``require_permission("hearing.own")``. This area adds no permission (DA-4). The gate order a route uses is:

1. the permission (``hearing.own``): authentication and role first, as the hearing-record routes do;
2. ``require_decision_tab()`` or ``require_decision_store()``: before the hearing is looked up and before the body is
   read, so a request with the flag off reads and writes nothing;
3. the body (``read_body``), then the hearing and the rest.

Audit: a decision's rows (``decision.export``, ``.ready``, ``.issue``, ``.reopen``, ``.restore``, constants in
``domain/audit.py``) use object type ``"hearing"`` and the hearing's id, and hold ids, states and counts only.
"""

from __future__ import annotations

from typing import Any

from fastapi import Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

from transcribe_api.api.request_body import read_json_body
from transcribe_api.domain import feature_flags, hearings
from transcribe_api.domain.auth.authorisation import enforce_permission
from transcribe_api.domain.auth.dependencies_dictation import require_permission

DOCUMENTS_EXPORT = "documents.export"
DECISION_TAB_OFF = "decision_tab_off"
DECISION_TAB_OFF_MESSAGE = "Not available."
TOO_LARGE = "too_large"

# The most a decision body can be: the same 8 MB as a workspace save (``hearings.MAX_WORKSPACE_BYTES``, backend-16),
# so a judge can send back everything the hearing holds.
MAX_DECISION_BYTES = hearings.MAX_WORKSPACE_BYTES

# What the 415 names: "Send the decision as application/octet-stream."
BODY_NAME = "decision"


class DecisionRefusal(HTTPException):
    """A refusal of the decision area: ``{"detail": {"code", "message", "problems"?}}`` like the existing routes.

    ``problems`` (a list of the things that are wrong, each controlled values such as a tag and a kind) is left out
    of the body when there are none. It never holds a judge's text. ``extra`` adds keys to the detail: the ``gaps`` of a
    ``decision_not_ready`` and the current ``document`` of a ``decision_changed`` (``decision-5``); the document is the
    judge's own, to the judge who asked for it, as the document route answers it."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        problems: list[Any] | None = None,
        extra: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        detail: dict[str, Any] = {"code": code, "message": message}
        if problems is not None:
            detail["problems"] = problems
        if extra:
            detail.update(extra)
        super().__init__(status_code=status_code, detail=detail, headers=headers)


def _tab_off() -> DecisionRefusal:
    return DecisionRefusal(404, DECISION_TAB_OFF, DECISION_TAB_OFF_MESSAGE)


async def require_decision_tab() -> None:
    """404 ``decision_tab_off`` unless the flag ``decision_tab`` is on (it is on only while ``redesign`` is on, as
    ``hearing_workspace`` is). The flag is a database read on a miss, so it is read in the threadpool."""
    if not await run_in_threadpool(feature_flags.is_decision_tab_enabled):
        raise _tab_off()


async def require_decision_store() -> None:
    """The same 404 unless ``decision_tab`` is on **and** ``is_hearing_records_enabled()`` is (D38: the retention guard,
    false in production until ``HEARING_RETENTION_AGREED``). For every route that reads or writes a stored decision."""
    if not await run_in_threadpool(feature_flags.is_decision_tab_enabled):
        raise _tab_off()
    if not await run_in_threadpool(feature_flags.is_hearing_records_enabled):
        raise _tab_off()


async def require_document_export(request: Request, user: Any = Depends(require_permission("hearing.own"))) -> Any:
    """The caller holds ``hearing.own`` (the route's one declared permission: ``tests/unit/test_permission_matrix.py``
    needs exactly one declaration per route) **and** ``documents.export``, the live export permission (D40). For the
    routes that give a decision's Word file. Refused as ``require_permission`` refuses (403 ``permission_denied``,
    audited as ``ACCESS_DENIED`` with the permission asked for), so a Judge's role must hold both.

    ``require_permission(*names)`` means any one of its names, so two names in one call would not require both; two
    ``Depends(require_permission(...))`` on a route would be two declarations, which the matrix refuses. This one is
    not a declaration: it adds a check and returns the caller."""
    await enforce_permission(request, user, (DOCUMENTS_EXPORT,))
    return user


async def read_body[Model: BaseModel](
    request: Request, model: type[Model], *, max_bytes: int = MAX_DECISION_BYTES
) -> Model:
    """The request's body as ``model``: ``application/octet-stream`` or ``application/json``.

    415 for another ``Content-Type`` (``Send the decision as application/octet-stream.``), 413 ``too_large`` for a body
    over ``max_bytes`` (refused from ``Content-Length`` before it is read when that is declared), 422 for a body that
    does not fit ``model`` (the usual FastAPI body, ``loc`` starting ``body``, **without the input**)."""
    return await read_json_body(request, model, what=BODY_NAME, max_bytes=max_bytes, too_large_code=TOO_LARGE)
