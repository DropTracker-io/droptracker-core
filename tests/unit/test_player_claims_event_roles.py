"""A claim / unclaim asks the bot to re-sync event team roles (event 196,
2026-12-02: players who registered after their team's last sync never got
their team role)."""
import sys
import types
from unittest.mock import MagicMock

import pytest


@pytest.fixture
def claims(monkeypatch):
    import db.player_claims as pc

    sess = MagicMock(name="session")
    monkeypatch.setattr(pc, "session", sess)
    calls = []
    fake = types.ModuleType("services.event_team_discord")

    def mark_player_teams_dirty(session, player_ids):
        calls.append(list(player_ids))
        return fake.flagged

    fake.flagged = 2
    fake.mark_player_teams_dirty = mark_player_teams_dirty
    monkeypatch.setitem(sys.modules, "services.event_team_discord", fake)
    return pc, sess, calls, fake


def test_flags_and_commits(claims):
    pc, sess, calls, _fake = claims
    pc._queue_event_team_roles(42)
    assert calls == [[42]]
    sess.commit.assert_called_once()


def test_nothing_flagged_no_commit(claims):
    pc, sess, calls, fake = claims
    fake.flagged = 0
    pc._queue_event_team_roles(42)
    sess.commit.assert_not_called()


def test_failure_never_raises(claims):
    pc, sess, _calls, fake = claims

    def boom(session, ids):
        raise RuntimeError("db down")

    fake.mark_player_teams_dirty = boom
    pc._queue_event_team_roles(42)  # best effort: the claim already committed
    sess.rollback.assert_called_once()


def test_every_claim_path_calls_it():
    import inspect

    import db.player_claims as pc

    src = inspect.getsource(pc.claim_player)
    assert src.count("_queue_event_team_roles(player.player_id)") == 2  # new + re-claim
    assert "_queue_event_team_roles(player.player_id)" in inspect.getsource(pc.unclaim_player)
