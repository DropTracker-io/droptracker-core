"""Game-mode rank on player recap cards (suggestion #268).

An ironman's card ranks them among players of their own mode, narrowed the
same way as the public ``?account_type=`` board: hidden players drop out
before ranking, and players of other modes are not counted.
"""
import importlib.util
import os
import sys
import types

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, *rel))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


recap = _load("_recap_for_mode_rank", ("services", "recap.py"))


class _FakeRedis:
    def __init__(self, boards):
        self.boards = boards

    def zrevrange(self, key, start, end):
        return [str(pid).encode() for pid in self.boards.get(key, [])]


@pytest.fixture
def common(monkeypatch):
    cache = {}
    mod = types.ModuleType("web_api.common")
    mod.leaderboard_key = lambda partition: f"leaderboard:{partition}"
    mod.decode_member = lambda raw: int(raw.decode() if isinstance(raw, bytes) else raw)
    mod.cache_get = lambda key, ttl: cache.get(key)
    mod.cache_set = lambda key, value: cache.__setitem__(key, value)
    mod.hidden_player_ids = lambda: {4}
    mod.player_account_types = lambda: {
        1: "normal", 2: "hardcore_ironman", 3: "ironman",
        4: "hardcore_ironman", 5: "hardcore_ironman",
    }
    mod._redis = _FakeRedis({
        # best first: 1 normal, 4 hidden HC, 3 iron, 2 HC, 5 HC
        "leaderboard:202611": [1, 4, 3, 2, 5],
        "leaderboard:202610": [5, 2],
    })
    mod._rc = lambda: mod._redis
    monkeypatch.setitem(sys.modules, "web_api.common", mod)
    return mod


def test_ranks_within_exact_mode_skipping_hidden(common):
    # Player 2 is 4th globally, but the first visible hardcore.
    assert recap._player_mode_rank(2, 202611, "hardcore_ironman") == (1, 2)
    assert recap._player_mode_rank(5, 202611, "hardcore_ironman") == (2, 2)


def test_previous_month_and_absent(common):
    assert recap._player_mode_rank(2, 202610, "hardcore_ironman") == (2, 2)
    assert recap._player_mode_rank(3, 202610, "ironman") == (None, None)


def test_known_mode_lookup(common):
    assert recap._player_account_type(2) == "hardcore_ironman"
    assert recap._player_account_type(99) is None


def test_board_is_cached_per_partition_and_mode(common):
    recap._mode_board(202611, "hardcore_ironman")
    common._redis.boards["leaderboard:202611"] = []
    assert recap._mode_board(202611, "hardcore_ironman") == [2, 5]


def test_redis_down_means_no_mode_rank(common):
    common._rc = lambda: None
    assert recap._player_mode_rank(2, 202611, "hardcore_ironman") == (None, None)
