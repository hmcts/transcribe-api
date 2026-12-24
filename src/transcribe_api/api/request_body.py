"""A JSON body that a judge's or an administrator's free text can travel in (DIAAT-547, R2).

Front Door's WAF reads a JSON body and blocks free text that looks like code ("select the reason from", "--",
``<u>``, ``{{Tag}}``): a dictated sentence can look like SQL. It lets ``application/octet-stream`` through, so the
web sends these bodies as that and the API reads the same JSON from it. The previous web release sent
``application/json``, which is still accepted.

One helper reads the body for every route of this kind (the template save, the hearing records, and the routes
that follow), so each answers the same way: 415 for another ``Content-Type``, 422 for a body that is not valid
(the usual FastAPI body, ``loc`` starting ``body``, **without the input**: raw bytes that are not UTF-8 cannot
be put in a response, and a judge's text must not be echoed into an error), and optionally 413 for a body over
a limit.

A route uses it as a dependency made by ``json_body(Model)`` and tells FastAPI what the body is with
``openapi_extra=body_openapi(Model)`` (FastAPI cannot see a body read from the request by hand).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

UPLOAD_CONTENT_TYPE = "application/octet-stream"
JSON_CONTENT_TYPE = "application/json"
JSON_BODY_CONTENT_TYPES = (UPLOAD_CONTENT_TYPE, JSON_CONTENT_TYPE)


BODY_TOO_LARGE = "body_too_large"


def _too_large(what: str, code: str) -> HTTPException:
    return HTTPException(status_code=413, detail={"code": code, "message": f"The {what} is too large."})


async def read_json_body[Model: BaseModel](
    request: Request,
    model: type[Model],
    *,
    what: str = "body",
    max_bytes: int | None = None,
    too_large_code: str = BODY_TOO_LARGE,
) -> Model:
    """The request's body as ``model``: JSON, sent as ``application/octet-stream`` or ``application/json``.

    415 for another ``Content-Type`` (``what`` names the body in the message), 422 as for any invalid body (no
    input echoed), and with ``max_bytes`` 413 for a body over it, refused from ``Content-Length`` before the
    body is read when that is declared, else as soon as what has arrived is over it (never held whole). The 413's ``code`` is ``too_large_code`` (``body_too_large`` unless a route
    names its own)."""
    content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type not in JSON_BODY_CONTENT_TYPES:
        raise HTTPException(status_code=415, detail=f"Send the {what} as {UPLOAD_CONTENT_TYPE}.")
    if max_bytes is not None:
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > max_bytes:
            raise _too_large(what, too_large_code)
        data = bytearray()
        async for chunk in request.stream():
            data.extend(chunk)
            if len(data) > max_bytes:
                raise _too_large(what, too_large_code)
        content = bytes(data)
    else:
        content = await request.body()
    try:
        return model.model_validate_json(content)
    except ValidationError as exc:
        # Without the input: raw bytes that are not UTF-8 cannot be put in the response.
        raise RequestValidationError(
            [{**e, "loc": ("body", *e["loc"])} for e in exc.errors(include_url=False, include_input=False)]
        ) from None


def json_body[Model: BaseModel](
    model: type[Model], *, what: str = "body", max_bytes: int | None = None, too_large_code: str = BODY_TOO_LARGE
) -> Callable[[Request], Awaitable[Model]]:
    """A FastAPI dependency that reads the body with ``read_json_body``."""

    async def read(request: Request) -> Model:
        return await read_json_body(request, model, what=what, max_bytes=max_bytes, too_large_code=too_large_code)

    return read


def inlined_schema(model: type[BaseModel]) -> dict[str, Any]:
    """``model``'s JSON schema with its nested models written out in place, for an
    operation's own request body (its ``$defs`` would not resolve there)."""
    schema = model.model_json_schema()
    defs = schema.pop("$defs", {})

    def inline(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                return inline(defs[node["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(value) for key, value in node.items()}
        if isinstance(node, list):
            return [inline(value) for value in node]
        return node

    return inline(schema)


def body_openapi(model: type[BaseModel], *, required: bool = True) -> dict[str, Any]:
    """The ``openapi_extra`` that documents a body read by ``json_body``: the model's schema, as each of the
    two content types."""
    return {
        "requestBody": {
            "required": required,
            "content": {content_type: {"schema": inlined_schema(model)} for content_type in JSON_BODY_CONTENT_TYPES},
        }
    }
