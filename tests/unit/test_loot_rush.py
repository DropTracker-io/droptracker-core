"""Load by path because tests/conftest.py stubs services."""
import importlib.util
import sys
from dataclasses import replace
from itertools import permutations
from pathlib import Path

import pytest

_path = Path(__file__).resolve().parents[2] / "services" / "loot_rush.py"
_spec = importlib.util.spec_from_file_location("_loot_rush_under_test", _path)
lr = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = lr
_spec.loader.exec_module(lr)

RULES = lr.Rules(7, 100, 200, "total_gp", "full_value", "individual", None)
ROSTER = {1: lr.Entrant(100, 10), 2: lr.Entrant(100, 10), 3: lr.Entrant(100, 20)}
M = 1_000_000
BOW = lr.Drop(7, 41, 100, 11, 1, 1000*M, ((1, 250*M), (2, 250*M), (3, 250*M), (4, 250*M)))
SOLO = lr.Drop(7, 42, 199, 12, 3, 300*M, ())
OTHER = lr.Drop(7, 43, 150, None, 3, 400*M, ())


def scores(result):
    return {row.competitor_id: row.gp for row in result.standings}


@pytest.mark.parametrize("sources,solo_sum,solo_max", [
    (frozenset({11}), 0, 0), (frozenset({11, 12}), 300, 300), (None, 700, 400),
])
@pytest.mark.parametrize("mode", ["team", "individual"])
@pytest.mark.parametrize("credit", ["full_value", "recorded_shares"])
@pytest.mark.parametrize("ranking", ["total_gp", "largest_drop"])
def test_modes(sources, solo_sum, solo_max, mode, credit, ranking):
    rules = replace(RULES, npc_ids=sources, competitors=mode, credit=credit, ranking=ranking)
    result = lr.score(rules, ROSTER, [BOW, SOLO, OTHER])
    split = credit == "recorded_shares"
    share = 250 if split else 0
    blue = solo_sum + share if ranking == "total_gp" else max(solo_max, share)
    if mode == "team":
        expected = {10: 500 if split else 1000, 20: blue}
    else:
        expected = {1: 250 if split else 1000, 2: share, 3: blue}
    assert scores(result) == {k: v*M for k, v in expected.items()}
    assert not result.pending_ids


def test_stack_replay_and_distinct_drops():
    stack = replace(SOLO, total_gp=120_000)
    second = replace(stack, drop_id=44, total_gp=90_000)
    assert scores(lr.score(RULES, ROSTER, [stack, second, stack]))[3] == 210_000
    assert scores(lr.score(RULES, ROSTER, [stack, replace(stack, drop_id=45)]))[3] == 240_000


def test_window_group_and_join_cutoff():
    roster = {3: lr.Entrant(150)}
    drops = [replace(SOLO, drop_id=i, received_at=t)
             for i, t in enumerate([99, 100, 149, 150, 199, 200])]
    drops.append(replace(SOLO, group_id=8, drop_id=3, revision=4, excluded=True))
    assert scores(lr.score(RULES, roster, drops)) == {3: 600*M}


def test_nonentrant_looter_and_late_joiner():
    rules = replace(RULES, credit="recorded_shares")
    roster = {2: lr.Entrant(101), 3: lr.Entrant(100)}
    assert scores(lr.score(rules, roster, [BOW])) == {2: 0, 3: 250*M}


def test_pending_is_not_solo():
    unresolved = replace(BOW, shares=None)
    rules = replace(RULES, credit="recorded_shares")
    result = lr.score(rules, ROSTER, [unresolved, unresolved])
    assert result.pending_ids == (41,)
    assert all(row.rank is None for row in result.standings)
    assert scores(lr.score(RULES, ROSTER, [unresolved]))[1] == 1000*M
    fixed = replace(BOW, revision=1, shares=((1, 300*M), (3, 300*M)))
    result = lr.score(rules, ROSTER, [fixed, unresolved])
    assert not result.pending_ids
    assert scores(result) == {1: 300*M, 2: 0, 3: 300*M}


def test_hide_restore_and_reprice_jackpot():
    rules = replace(RULES, ranking="largest_drop")
    hidden = replace(OTHER, revision=1, excluded=True)
    restored = replace(OTHER, revision=2, total_gp=350*M)
    for order in permutations([SOLO, OTHER, hidden]):
        assert scores(lr.score(rules, ROSTER, order))[3] == 300*M
        assert scores(lr.score(rules, ROSTER, [restored, *order]))[3] == 350*M


def test_conflicting_latest_revision_only():
    bad = replace(SOLO, total_gp=1)
    with pytest.raises(ValueError, match="conflicting"):
        lr.score(RULES, ROSTER, [SOLO, bad])
    for order in permutations([bad, SOLO, replace(SOLO, revision=1)]):
        assert scores(lr.score(RULES, ROSTER, order))[3] == 300*M


def test_exact_gp_ties_and_zero():
    drops = [replace(SOLO, drop_id=i, recipient_id=i, total_gp=value)
             for i, value in enumerate([3_000_000_001, 3_000_000_001, 3_000_000_000], 1)]
    result = lr.score(RULES, ROSTER, reversed(drops))
    assert [(r.competitor_id, r.rank) for r in result.standings] == [(1, 1), (2, 1), (3, 3)]
    assert all(r.rank is None for r in lr.score(RULES, ROSTER, [replace(SOLO, total_gp=0)]).standings)


@pytest.mark.parametrize("shares", [((1, 1), (1, 1)), ((2, 1),), ((1, -1),),
                                     ((1, 2), (4, 1000*M)), ((1, 1.5),)])
def test_invalid_shares(shares):
    with pytest.raises(ValueError):
        lr.score(replace(RULES, credit="recorded_shares"), ROSTER, [replace(BOW, shares=shares)])


@pytest.mark.parametrize("gp", [-1, True, 0.5])
def test_invalid_total(gp):
    with pytest.raises(ValueError):
        lr.score(RULES, ROSTER, [replace(BOW, total_gp=gp)])


@pytest.mark.parametrize("change", [dict(end=100), dict(npc_ids=frozenset()), dict(ranking="kc"),
                                    dict(competitors="clan"), dict(credit="guess")])
def test_invalid_rules(change):
    with pytest.raises(ValueError):
        replace(RULES, **change)


def test_missing_team():
    with pytest.raises(ValueError):
        lr.score(replace(RULES, competitors="team"), {1: lr.Entrant(100)}, [])
