"""The audio container's feedback recordings (DIAAT-461), in memory, in place of the Azure Blob Storage that
domain/feedback_store.py reaches."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

import pytest

from transcribe_api.domain import feedback_store


@dataclass
class StoredBlob:
    data: bytes
    content_type: str
    last_modified: datetime


@dataclass
class FakeRecordings:
    blobs: dict[str, StoredBlob] = field(default_factory=dict)
    refuse_writes: bool = False
    fail_after_writing: bool = False
    refuse_deletes: bool = False

    def add(self, name: str, data: bytes, *, content_type: str = "video/webm", last_modified: datetime) -> None:
        self.blobs[name] = StoredBlob(data, content_type, last_modified)

    def manager(self, *_args, **_kwargs) -> _FakeBlobManager:
        return _FakeBlobManager(self)


class _FakeBlobManager:
    def __init__(self, recordings: FakeRecordings):
        self._recordings = recordings

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def create_blob_from_chunks(self, chunks, length, blob_name, content_type, container_name=None):
        data = b"".join([chunk async for chunk in chunks])
        assert len(data) == length
        if self._recordings.refuse_writes or blob_name in self._recordings.blobs:
            return False
        self._recordings.add(blob_name, data, content_type=content_type, last_modified=datetime.now(UTC))
        return not self._recordings.fail_after_writing

    async def delete_blob(self, blob_name, container_name=None, delete_snapshots="include"):
        if self._recordings.refuse_deletes:
            raise OSError("The storage refused the delete")
        return self._recordings.blobs.pop(blob_name, None) is not None

    async def list_blobs_in_prefix(self, prefix, container_name=None, include_metadata=True):
        return [
            {"name": name, "last_modified": blob.last_modified, "size": len(blob.data), "metadata": {}}
            for name, blob in self._recordings.blobs.items()
            if name.startswith(prefix)
        ]

    async def get_blob_size(self, blob_name, container_name=None):
        blob = self._recordings.blobs.get(blob_name)
        return None if blob is None else len(blob.data)

    async def stream_blob_range(self, blob_name, start, length, container_name=None):
        data = self._recordings.blobs[blob_name].data[start : start + length]
        for at in range(0, len(data), 4):
            yield data[at : at + 4]


def fake_recordings(monkeypatch: pytest.MonkeyPatch) -> FakeRecordings:
    recordings = FakeRecordings()
    monkeypatch.setattr(feedback_store, "AsyncAzureBlobManager", recordings.manager)
    return recordings
