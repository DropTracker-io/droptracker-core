"""web188a (suggestion #284): the board save garbage-collects the tasks the
designer created for library pins once they leave the board. A task the
managers parked in the holding area must survive that sweep.

Drives ``event_board._write_board`` with the scripted session from the event
route tests: every query the GC would issue for a dropped pin is a scripted
batch, so a kept task shows up as fewer queries and no delete."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import web_api.routes.event_board as eb

from tests.unit.test_event_auth_modes import _Q, _S


class _Rec(_S):
    """_S that also records bulk deletes, batch by batch."""

    def __init__(self, *batches):
        super().__init__(*batches)
        self.deleted = []

    def query(self, *a, **k):
        q = super().query(*a, **k)
        rec = self

        class _DQ(_Q):
            def delete(self, *a, **k):
                rec.deleted.append(list(self._r))
                return len(self._r)

        return _DQ(q._r)


def _pin(set_aside):
    return SimpleNamespace(id=5, config=json.dumps({eb._BOARD_PIN_KEY: True}),
                           set_aside=set_aside)


class _Model(SimpleNamespace):
    """Model stand-in: constructible, and its columns work in filters."""

    event_id = id = task_id = None


@pytest.fixture(autouse=True)
def _models(monkeypatch):
    monkeypatch.setattr(eb, "AuditLog", _Model)
    monkeypatch.setattr(eb, "EventBoardTile", _Model)


def _session(task):
    old_tile = SimpleNamespace(task_id=5)
    return _Rec(
        [(5,)],                         # the event's task ids
        [old_tile],                     # the old board
        [task],                         # that tile's task
        ["tiles"],                      # wipe the old tiles
        [],                             # GC: no completions on the pin
        ["progress"],                   # GC: drop its progress
        ["task"],                       # GC: drop the task
        [SimpleNamespace()],            # the board config row
    )


def test_a_dropped_designer_pin_is_still_collected():
    s = _session(_pin(set_aside=False))
    eb._write_board(s, SimpleNamespace(id=1, group_id=2), 7, [], {})
    assert ["task"] in s.deleted


def test_a_set_aside_designer_pin_survives_the_board_save():
    s = _session(_pin(set_aside=True))
    # Skip the three GC batches: the sweep must not touch the parked task.
    del s._batches[4:7]
    eb._write_board(s, SimpleNamespace(id=1, group_id=2), 7, [], {})
    assert s.deleted == [["tiles"]]
    assert not s._batches
