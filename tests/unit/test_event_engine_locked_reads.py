"""A progress/score lock must return what is in the database, not the copy the
session loaded earlier.

Event 281 (2026-12-28): two teammates' kills from one group boss were applied
in parallel. Each had already read the tile at 499 (record_match's pre-check);
the second then waited for the row lock, but SQLAlchemy handed back its own
unrefreshed 499. Both completed "500 Nightmare kills" and the team was paid
twice. Runs on real SQLite because the fakes elsewhere have no identity map.
"""

import importlib.util
import os
import re
import sys
from types import SimpleNamespace

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import declarative_base, sessionmaker

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ENGINE_PATH = os.path.join(_ROOT, "services", "event_engine.py")
_spec = importlib.util.spec_from_file_location("_event_engine_locks_ut", _ENGINE_PATH)
engine = importlib.util.module_from_spec(_spec)
sys.modules["_event_engine_locks_ut"] = engine
_spec.loader.exec_module(engine)

Base = declarative_base()


class EventProgress(Base):
    __tablename__ = "progress"
    id = sa.Column(sa.Integer, primary_key=True)
    event_id = sa.Column(sa.Integer)
    task_id = sa.Column(sa.Integer)
    team_id = sa.Column(sa.Integer)
    progress = sa.Column(sa.Float)
    completed = sa.Column(sa.Boolean)
    completed_at = sa.Column(sa.DateTime)


class EventTeam(Base):
    __tablename__ = "teams"
    id = sa.Column(sa.Integer, primary_key=True)
    score = sa.Column(sa.Float)


EVENT = {"id": 281, "kind": "bingo", "has_bingo": False}
TASK = {"id": 6505, "type": "kc_target", "label": "500 Nightmare kills",
        "target_value": 500, "points": 50, "config": {}}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    # AUTOCOMMIT: the other lane's committed write is visible at once, as it
    # is to the worker at READ COMMITTED once the lock is released.
    bind = sa.create_engine(f"sqlite:///{tmp_path}/t.db", isolation_level="AUTOCOMMIT")
    Base.metadata.create_all(bind)
    monkeypatch.setitem(sys.modules, "db.models", SimpleNamespace(
        EventProgress=EventProgress, EventTeam=EventTeam))
    monkeypatch.setitem(sys.modules, "services.event_notifications", SimpleNamespace(
        effective_message_config=lambda _c: {}))
    monkeypatch.setattr(engine, "effective_threshold", lambda *_a: 500)
    monkeypatch.setattr(engine, "_task_contributors", lambda *_a: [])
    monkeypatch.setattr(engine, "_leader_snapshot", lambda *_a: None)
    for name in ("_award_contribution_points", "_publish", "_announce_lead_change",
                 "_maybe_enqueue_progress", "mark_task_done"):
        monkeypatch.setattr(engine, name, lambda *_a, **_k: None)
    sent = []
    monkeypatch.setattr(engine, "_enqueue_notification",
                        lambda _s, kind, *_a: sent.append(kind))
    make = sessionmaker(bind=bind)
    s = make()
    s.add_all([EventProgress(id=1, event_id=281, task_id=6505, team_id=2932,
                             progress=499, completed=False),
               EventTeam(id=2932, score=3000)])
    s.commit()
    s.close()
    yield SimpleNamespace(make=make, sent=sent)
    bind.dispose()


def _kill(player_id):
    return SimpleNamespace(id=player_id, team_id=2932, player_id=player_id, quantity=1,
                           source_type="drop", proof_url=None, matched_target=None,
                           note=None)


def test_two_kills_in_the_same_second_complete_the_tile_once(db):
    slow = db.make()
    # record_match's unlocked pre-check, and a score read before the lock.
    seen = (slow.query(EventProgress).first(), slow.query(EventTeam).first())
    assert seen[0].progress == 499

    fast = db.make()
    result = engine.apply_ledger_row(fast, None, EVENT, TASK, _kill(3844))
    fast.commit()
    assert result["kind"] == "completion"

    result = engine.apply_ledger_row(slow, None, EVENT, TASK, _kill(738))
    slow.commit()
    assert result["kind"] == "progress"

    check = db.make()
    assert check.get(EventTeam, 2932).score == 3050
    row = check.get(EventProgress, 1)
    assert (row.progress, row.completed) == (501, True)
    assert db.sent == ["event_completion"]


@pytest.mark.parametrize("name", ["event_engine.py", "event_partial_points.py"])
def test_every_progress_and_score_lock_refreshes(name):
    with open(os.path.join(_ROOT, "services", name)) as f:
        source = f.read()
    locks = 0
    for m in re.finditer(r"\.with_for_update\(", source):
        start = source.rfind(".query(", 0, m.start())
        if re.match(r"\.query\((EventProgress|EventTeam)\)", source[start:]):
            locks += 1
            line = source.count("\n", 0, m.start()) + 1
            assert ".populate_existing()" in source[start:m.start()], f"{name}:{line}"
    assert locks


@pytest.mark.parametrize("path,least", [
    ("services/conquest_engine.py", 11), ("services/boardgame_engine.py", 4),
    ("services/boardgame_shop.py", 14), ("services/event_review.py", 3),
    ("services/event_point_awards.py", 1), ("services/manual_hold_review.py", 1),
    ("web_api/routes/event_admin.py", 3), ("web_api/routes/event_prizes.py", 3),
    ("web_api/event_leadership.py", 2),
])
def test_every_row_lock_in_the_other_event_types_refreshes(path, least):
    """Same rule for every whole-row lock. Locks that select single columns
    (``query(Event.id)``) always return fresh values and need nothing."""
    with open(os.path.join(_ROOT, path)) as f:
        source = f.read()
    refreshed = 0
    for m in re.finditer(r"\.with_for_update\(", source):
        if source[:m.start()].endswith(".populate_existing()"):
            refreshed += 1
            continue
        start = source.rfind(".query(", 0, m.start())
        line = source.count("\n", 0, m.start()) + 1
        assert re.match(r"\.query\(\w+\.\w+\)", source[start:]) and \
            m.start() - start < 420, f"{path}:{line} locks a row without populate_existing()"
    assert refreshed >= least
