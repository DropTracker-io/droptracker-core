"""Saving a live bingo board keeps the tiles teams already completed (bug #296).

The save recreates every cell, and only free cells were completed again, so
each finished tile lost its mark on the site and in Discord while its progress
stayed completed. Runs the engine's real queries on SQLite.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

import db.models as m
import web_api.routes.event_admin as eva
from tests.unit.test_event_bingo_board_save import _S, _board_body, _event, _task_row, _wire

_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "services", "event_engine.py")
_spec = importlib.util.spec_from_file_location("_event_engine_live_save_ut", _PATH)
engine = importlib.util.module_from_spec(_spec)
sys.modules["_event_engine_live_save_ut"] = engine
_spec.loader.exec_module(engine)


@pytest.fixture
def s(monkeypatch):
    monkeypatch.setattr(engine, "_publish", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_enqueue_notification", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_announce_lead_change", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_leader_snapshot", lambda *a, **k: None)
    sql = sa.create_engine("sqlite://")
    m.EventTeam.metadata.create_all(sql, tables=[x.__table__ for x in (
        m.EventTeam, m.EventBingoCell, m.EventBingoCompletion,
        m.EventCompletion, m.EventProgress)])
    session = sessionmaker(bind=sql)()
    session.add_all([m.EventTeam(id=1, event_id=9, name="A", score=0),
                     m.EventTeam(id=2, event_id=9, name="B", score=0)])
    session.flush()
    yield session
    session.close()


EV = {"id": 9, "has_bingo": True, "board_size": 3,
      "bonus_line_points": 5, "bonus_blackout_points": 0}


def _cells(s, *task_ids):
    """A 3x3 board; missing entries are filled with tasks nobody finished."""
    tasks = list(task_ids) + list(range(900, 909 - len(task_ids)))
    rows = [m.EventBingoCell(event_id=9, idx=i, label=str(t), task_id=t)
            for i, t in enumerate(tasks)]
    s.add_all(rows)
    s.flush()
    return rows


def _progress(s, task_id, team_id, completed=True, event_id=9):
    s.add(m.EventProgress(event_id=event_id, task_id=task_id, team_id=team_id,
                          progress=1, completed=completed))
    s.flush()


def _marks(s):
    return {(b.cell_id, b.team_id, b.player_id)
            for b in s.query(m.EventBingoCompletion).all()}


class TestRestoreCompletedCells:
    def test_marks_follow_completed_progress(self, s):
        cells = _cells(s, 10, 11, 12)
        _progress(s, 10, 1)
        _progress(s, 11, 2)
        _progress(s, 12, 1, completed=False)
        _progress(s, 77, 1)  # finished, but no longer on the board
        engine.restore_completed_cells(s, EV, {(10, 1): 500})
        assert _marks(s) == {(cells[0].id, 1, 500), (cells[1].id, 2, None)}

    def test_idempotent(self, s):
        _cells(s, 10)
        _progress(s, 10, 1)
        assert len(engine.restore_completed_cells(s, EV)) == 1
        assert engine.restore_completed_cells(s, EV) == []

    def test_a_paid_line_survives_the_replace(self, s):
        _cells(s, 10, 11, 12)
        for task_id in (10, 11, 12):
            _progress(s, task_id, 1)
        team = s.get(m.EventTeam, 1)
        team.score = 5
        s.add(m.EventCompletion(event_id=9, task_id=10, team_id=1, status="auto",
                                quantity=5, source_type="bonus", note="line:r0"))
        s.flush()
        engine.restore_completed_cells(s, EV)
        assert engine.reconcile_bingo_bonuses(s, EV) == {}
        assert team.score == 5


class TestBoardSaveOrder:
    def _run(self, monkeypatch, event, *batches):
        calls = []
        fake = SimpleNamespace(
            restore_completed_cells=lambda s, ev, players: calls.append(("restore", players)),
            grant_free_cells=lambda s, ev: calls.append(("free", None)),
            reconcile_bingo_bonuses=lambda s, ev: calls.append(("bonuses", None)))
        monkeypatch.setattr(eva, "_engine", lambda: fake)
        monkeypatch.setattr(eva, "EVENT_BOARD_SIZES", (3, 4, 5, 6, 7))
        session = _S([event], *batches)
        _wire(monkeypatch, session, _board_body({"idx": 0, "task_id": 41}), [])
        return session, calls

    async def test_live_save_restores_before_bonuses(self, monkeypatch):
        import web_api

        old = SimpleNamespace(id=201, task_id=41)
        mark = SimpleNamespace(cell_id=201, team_id=3, player_id=500)
        ev = _event(status="active", allow_live_edits=True,
                    starts_at=datetime.now() - timedelta(days=1))
        # event, tasks, old cells, old tasks, old marks, two bulk deletes.
        session, calls = self._run(
            monkeypatch, ev, [_task_row()], [old], [_task_row()], [mark], [], [])
        r = await web_api.create_app().test_client().put("/api/v1/events/1/bingo")
        assert r.status_code == 200
        assert calls == [("restore", {(41, 3): 500}), ("free", None), ("bonuses", None)]

    async def test_draft_save_restores_nothing(self, monkeypatch):
        import web_api

        session, calls = self._run(monkeypatch, _event(), [_task_row()], [])
        r = await web_api.create_app().test_client().put("/api/v1/events/1/bingo")
        assert r.status_code == 200
        assert calls == []
