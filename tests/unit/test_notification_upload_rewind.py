"""One in-memory screenshot sent to several channels must reach all of them (bug #265).

interactions reads an upload with a bare ``.read()``. An event message fanned
out to the event channel AND a team channel reused one ``interactions.File``
over a BytesIO, so the team channel got a 0-byte image ("Image failed to
load"). ``NotificationService._send`` now rewinds uploads before every send.

Loaded from the file path because conftest stubs the ``services`` package.
"""

import importlib.util
import io
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

for _name in ("services.contribution_notifications", "services.event_notifications"):
    if _name not in sys.modules:
        sys.modules[_name] = MagicMock()

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "_notification_upload_rewind_under_test",
    os.path.join(_REPO, "services", "notification_service.py"))
ns = importlib.util.module_from_spec(_spec)
sys.modules["_notification_upload_rewind_under_test"] = ns
_spec.loader.exec_module(ns)


class File:
    """Stand-in for ``interactions.File`` (conftest stubs ``interactions``):
    ``.file`` is the wrapped stream or path, like the real one."""

    def __init__(self, file, file_name=None):
        self.file = file
        self.file_name = file_name


def _open_file(f):
    """interactions.models.discord.file.open_file: a stream is returned as-is
    (never rewound), a path is reopened."""
    stream = getattr(f, "file", f)
    return stream if isinstance(stream, io.IOBase) else open(stream, "rb")


class ReadingChannel:
    """Reads the upload the way interactions' HTTP client does."""

    def __init__(self, cid):
        self.id = cid
        self.uploaded = []

    async def send(self, *args, files=None, **kwargs):
        items = files if isinstance(files, (list, tuple)) else [files]
        self.uploaded.append([_open_file(f).read()
                              for f in items if f is not None])
        return SimpleNamespace(id=1, created_at=None)


def _service():
    return ns.NotificationService(MagicMock(), MagicMock())


@pytest.mark.asyncio
async def test_every_destination_gets_the_whole_image():
    png = b"\x89PNG" + b"x" * 1000
    attachment = File(io.BytesIO(png), file_name="proof.png")
    service = _service()
    general, team = ReadingChannel(1), ReadingChannel(2)
    await service._send(general, components=[], files=attachment)
    await service._send(team, components=[], files=attachment)
    assert general.uploaded == [[png]]
    assert team.uploaded == [[png]]


@pytest.mark.asyncio
async def test_lists_and_bare_streams_are_rewound_too():
    stream = io.BytesIO(b"abc")
    stream.read()
    file_list = [File(io.BytesIO(b"def"), file_name="a.png")]
    file_list[0].file.read()
    ns.NotificationService._rewind_uploads(stream, file_list)
    assert stream.read() == b"abc"
    assert file_list[0].file.read() == b"def"


def test_paths_and_closed_streams_are_left_alone():
    closed = io.BytesIO(b"x")
    closed.close()
    ns.NotificationService._rewind_uploads(
        File("/nonexistent.png"), closed, None, "a/path.png")
