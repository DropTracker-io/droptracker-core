"""Conquest and board-game locks must see what another worker lane committed.

The bingo bug of event 281 (see test_event_engine_locked_reads) also applied
here: the session had already loaded the row, and the lock returned that old
copy. Real SQLite file, two sessions; AUTOCOMMIT so a write is visible at once,
as it is at READ COMMITTED once a lock is released.
"""

import importlib.util
import os
import random
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from tests.unit import test_conquest_engine as ce
from tests.unit.test_conquest_engine import env  # noqa: F401 (stubs db.models)

M = ce.M
_spec = importlib.util.spec_from_file_location(
    "_boardgame_locks_ut", os.path.join(ce._ROOT, "services", "boardgame_engine.py"))
boardgame = importlib.util.module_from_spec(_spec)
sys.modules["_boardgame_locks_ut"] = boardgame
_spec.loader.exec_module(boardgame)


@pytest.fixture
def make(env, tmp_path):  # noqa: F811
    bind = create_engine(f"sqlite:///{tmp_path}/t.db", isolation_level="AUTOCOMMIT")
    ce.BASE.metadata.create_all(bind)
    yield sessionmaker(bind=bind)
    bind.dispose()


def _apply(s, ev_id, task_id, team_id, qty, cid):
    completion = SimpleNamespace(id=cid, team_id=team_id, player_id=cid, quantity=qty,
                                 matched_target=None)
    return ce.engine_mod.apply_conquest(
        s, None,
        {"id": ev_id, "name": "War", "group_id": None, "kind": "conquest",
         "window_start": ce.T0, "window_end": ce.T0 + timedelta(days=7)},
        {"id": task_id, "label": "10 Zulrah kills", "target_value": 10},
        completion, player_name="Zed", rng=random.Random(1),
        now=ce.T0 + timedelta(hours=1))


def test_two_kills_in_the_same_second_send_one_troop(make):
    s = make()
    ev = ce._event(s)
    red, = ce._teams(s, ev, "Red")
    _r, _tiles, (task,) = ce._map(s, ev)
    s.add(M.EventProgress(event_id=ev.id, task_id=task.id, team_id=red.id,
                          progress=9, completed=False))
    s.commit()
    ev_id, task_id, red_id = ev.id, task.id, red.id
    s.close()

    slow = make()
    seen = slow.query(M.EventProgress).one()  # record_match's unlocked pre-check
    assert seen.progress == 9
    fast = make()
    assert _apply(fast, ev_id, task_id, red_id, 1, 1)["troops"] == 1
    fast.commit()
    assert _apply(slow, ev_id, task_id, red_id, 1, 2)["troops"] == 0
    slow.commit()

    check = make()
    assert check.query(M.EventProgress).one().progress == 11
    assert check.query(M.ConquestTroops).one().earned == 1


def test_coins_awarded_by_another_worker_are_kept(make):
    s = make()
    ev = ce._event(s)
    red, = ce._teams(s, ev, "Red")
    red.coins = 100
    s.commit()
    ev_id = ev.id
    s.close()

    slow, fast = make(), make()
    team = slow.query(M.EventTeam).one()
    assert team.coins == 100
    assert boardgame.award_coins(fast, ev_id, fast.query(M.EventTeam).one(), 50, "task_reward") == 150
    fast.commit()
    assert boardgame.award_coins(slow, ev_id, team, -30, "purchase") == 120
    slow.commit()
    assert make().query(M.EventTeam).one().coins == 120
