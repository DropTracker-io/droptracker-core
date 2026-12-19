"""Suggestion #239: post a PB only when it places in the clan's top N."""
from datetime import datetime

import pytest

import utils.pb_rank as pb_rank


class _Session:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *_args, **_kwargs):
        rows = self.rows

        class _Result:
            def fetchall(self):
                return rows

        return _Result()


def _row(player_id, ms, day=1):
    return ("Solo", player_id, ms, datetime(2026, 11, day), True)


BOARD = [_row(1, 60_000), _row(2, 61_200), _row(3, 62_400), _row(4, 63_000), _row(5, 59_400)]


def test_rank_among_a_subset():
    session = _Session(BOARD)
    assert pb_rank.pb_board_rank(session, 1, "Solo", 3) == (4, 5)
    assert pb_rank.pb_board_rank(session, 1, "Solo", 3, among={1, 2, 3}) == (3, 3)
    assert pb_rank.pb_board_rank(session, 1, "Solo", 3, among={1, 2}) is None


@pytest.fixture
def members(monkeypatch):
    import db.point_standings as standings

    holder = {"ids": set()}
    monkeypatch.setattr(standings, "member_player_ids", lambda _s, _g: set(holder["ids"]))
    return holder


def test_clan_rank_among_members(members):
    members["ids"] = {1, 2, 3}  # player 5 (fastest overall) is not in the clan
    assert pb_rank.clan_rank(_Session(BOARD), 9, 1, "Solo", 3) == 3
    assert pb_rank.clan_rank(_Session(BOARD), 9, 1, "Solo", 2) == 2


def test_the_player_counts_even_when_not_linked_to_the_group(members):
    members["ids"] = {1}
    assert pb_rank.clan_rank(_Session(BOARD), 9, 1, "Solo", 2) == 2


class _HiddenAwareSession:
    """Applies the query's hidden rule: hidden players drop out unless they
    are the ``subject`` the caller asked to rank (suggestion #285)."""

    def __init__(self, rows, hidden):
        self.rows, self.hidden = rows, set(hidden)

    def execute(self, _sql, params):
        rows = [r for r in self.rows if r[1] not in self.hidden or r[1] == params["subject"]]

        class _Result:
            def fetchall(self):
                return rows

        return _Result()


def test_hidden_player_is_off_public_ranks():
    session = _HiddenAwareSession(BOARD, hidden={4})
    assert pb_rank.pb_board_rank(session, 1, "Solo", 4) is None


def test_hidden_player_is_ranked_for_the_post_filter():
    session = _HiddenAwareSession(BOARD, hidden={4})
    assert pb_rank.pb_board_rank(session, 1, "Solo", 4, include_player=True) == (5, 5)
    # Other hidden players stay off the board the subject is ranked on.
    session = _HiddenAwareSession(BOARD, hidden={4, 5})
    assert pb_rank.pb_board_rank(session, 1, "Solo", 4, include_player=True) == (4, 4)


def test_slow_hidden_member_is_not_in_the_clan_top(members):
    # The #285 case: a hidden member's 63s is 4th of four, not "unknown".
    members["ids"] = {1, 2, 3, 4}
    session = _HiddenAwareSession(BOARD, hidden={4})
    assert pb_rank.clan_rank(session, 9, 1, "Solo", 4) == 4
