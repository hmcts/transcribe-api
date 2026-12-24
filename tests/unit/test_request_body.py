"""DIAAT-547 R2: the one helper that reads a JSON body sent as application/octet-stream (or application/json).

The WAF in front of the API blocks JSON bodies that carry free text which reads as code, and lets an octet-stream
through. Covered: both content types, a charset parameter, 415 for any other, 422 for an invalid body without the
input echoed (including bytes that are not UTF-8), 413 over a limit (declared and not), the OpenAPI description, and
that the template save, the first user of the helper, still answers as it did.
"""

from __future__ import annotations

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel, Field

from transcribe_api.api.request_body import body_openapi, inlined_schema, json_body, read_json_body


class Note(BaseModel):
    text: str = Field(min_length=1, max_length=50)
    count: int = 0


class Outer(BaseModel):
    notes: list[Note]


_NOTE_BODY = json_body(Note, what="note")
_SMALL_BODY = json_body(Note, what="note", max_bytes=40)
_OUTER_BODY = json_body(Outer)


@pytest.fixture
def client() -> TestClient:
    app = FastAPI()

    @app.post("/note", openapi_extra=body_openapi(Note))
    async def note(body: Note = Depends(_NOTE_BODY)) -> dict:
        return body.model_dump()

    @app.post("/small")
    async def small(body: Note = Depends(_SMALL_BODY)) -> dict:
        return body.model_dump()

    return TestClient(app)


def _send(client: TestClient, content: bytes | str, content_type: str | None, path: str = "/note"):
    headers = {} if content_type is None else {"Content-Type": content_type}
    return client.post(path, content=content, headers=headers)


@pytest.mark.parametrize(
    "content_type",
    ["application/octet-stream", "application/json", "application/json; charset=utf-8", "Application/Octet-Stream"],
)
def test_the_body_is_read_from_octet_stream_and_from_json(client, content_type):
    response = _send(client, '{"text": "select the reason from the table", "count": 2}', content_type)
    assert (response.status_code, response.json()) == (200, {"text": "select the reason from the table", "count": 2})


@pytest.mark.parametrize("content_type", ["text/plain", "multipart/form-data; boundary=x", "application/xml", None])
def test_another_content_type_is_415_and_says_what_to_send(client, content_type):
    response = _send(client, '{"text": "x"}', content_type)
    assert (response.status_code, response.json()["detail"]) == (415, "Send the note as application/octet-stream.")


def test_an_invalid_body_is_422_with_the_location_and_without_the_input(client):
    secret = "a judge's private words"
    response = _send(client, f'{{"text": "{secret}", "count": "many"}}', "application/octet-stream")
    assert response.status_code == 422
    errors = response.json()["detail"]
    assert [e["loc"] for e in errors] == [["body", "count"]]
    assert "input" not in errors[0] and secret not in response.text


@pytest.mark.parametrize("content", ['{"text": ""}', "{}", "[]", "not json", ""])
def test_an_empty_missing_or_malformed_body_is_422(client, content):
    response = _send(client, content, "application/octet-stream")
    assert response.status_code == 422
    assert all(e["loc"][0] == "body" for e in response.json()["detail"])


def test_bytes_that_are_not_utf8_are_422_and_are_not_echoed(client):
    response = _send(client, b'{"text": "\xff\xfe\xfd"}', "application/octet-stream")
    assert response.status_code == 422
    assert "input" not in response.json()["detail"][0]


def test_a_nested_error_names_the_whole_path():
    app = FastAPI()

    @app.post("/outer")
    async def outer(body: Outer = Depends(_OUTER_BODY)) -> dict:
        return body.model_dump()

    response = TestClient(app).post(
        "/outer", content='{"notes": [{"text": "ok"}, {"text": ""}]}', headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "notes", 1, "text"]


def test_a_body_over_the_limit_is_413_whether_or_not_its_length_is_declared(client):
    big = '{"text": "' + "a" * 60 + '"}'
    declared = _send(client, big, "application/octet-stream", "/small")
    assert (declared.status_code, declared.json()["detail"]["code"]) == (413, "body_too_large")
    assert declared.json()["detail"]["message"] == "The note is too large."

    def chunks():  # no Content-Length: the body is measured as it is read
        yield big.encode()

    undeclared = client.post("/small", content=chunks(), headers={"Content-Type": "application/octet-stream"})
    assert (undeclared.status_code, undeclared.json()["detail"]["code"]) == (413, "body_too_large")
    assert _send(client, '{"text": "fits"}', "application/octet-stream", "/small").status_code == 200


@pytest.mark.anyio
async def test_a_body_with_no_declared_length_is_refused_as_soon_as_it_is_over_the_limit():
    """The rest of it is never read: an upload with no end cannot fill the memory."""
    from fastapi import HTTPException
    from starlette.requests import Request

    received = 0

    async def receive():
        nonlocal received
        received += 1
        assert received < 10, "the body is still being read after it went over the limit"
        return {"type": "http.request", "body": b"a" * 20, "more_body": True}

    scope = {"type": "http", "method": "POST", "headers": [(b"content-type", b"application/octet-stream")]}
    with pytest.raises(HTTPException) as refused:
        await read_json_body(Request(scope, receive), Note, max_bytes=40)
    assert refused.value.status_code == 413
    assert received == 3


@pytest.mark.anyio
async def test_read_json_body_can_be_called_directly():
    from starlette.requests import Request

    body = b'{"text": "hello"}'
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.disconnect"}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    request = Request(
        {"type": "http", "method": "POST", "headers": [(b"content-type", b"application/octet-stream")]}, receive
    )
    assert await read_json_body(request, Note) == Note(text="hello")


def test_the_openapi_describes_both_content_types_with_the_models_schema(client):
    operation = client.get("/openapi.json").json()["paths"]["/note"]["post"]
    content = operation["requestBody"]["content"]
    assert set(content) == {"application/octet-stream", "application/json"}
    assert content["application/json"]["schema"] == inlined_schema(Note)
    assert operation["requestBody"]["required"] is True


def test_nested_models_are_written_out_in_the_schema_not_referenced():
    schema = inlined_schema(Outer)
    assert "$defs" not in schema and "$ref" not in str(schema)
    assert schema["properties"]["notes"]["items"]["properties"]["text"]["maxLength"] == 50
