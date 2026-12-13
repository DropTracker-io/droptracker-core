"""Clan stats from our own snapshots (services/group_stats_store.py, t421,
ticket #589) and how services/group_stats picks its stats source.

The snapshot reads are swapped for fakes; what is pinned here is which
readings are compared and what comes out, including the ticket's case: a
member Wise Old Man had one snapshot of all month, whom our store had read
before the month opened and many times since.
"""
import importlib.util
import os
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(_ROOT, *rel))
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


fmt = _load("_wom_format_for_gs_store", ("services", "wom_format.py"))
score_cache = _load("_score_cache_for_gs_store", ("services", "score_cache.py"))
store = _load("_group_stats_store_under_test", ("services", "group_stats_store.py"))
recap = _load("_recap_for_gs_store", ("services", "recap.py"))
gs = _load("_group_stats_for_gs_store", ("services", "group_stats.py"))

DEC1 = datetime(2026, 12, 1)
NOW = datetime(2026, 12, 13, 22, 0)


@pytest.fixture(autouse=True)
def _real_modules(monkeypatch):
    import services

    monkeypatch.setitem(sys.modules, "services.wom_format", fmt)
    monkeypatch.setattr(services, "wom_format", fmt, raising=False)
    monkeypatch.setitem(sys.modules, "services.score_cache", score_cache)
    monkeypatch.setattr(services, "score_cache", score_cache, raising=False)
    monkeypatch.setitem(sys.modules, "services.recap", recap)


def _reading(at, skills=None, activities=None, account_type=None):
    return {"skills": dict(skills or {}), "activities": dict(activities or {}),
            "taken_at": at, "source": "plugin", "account_type": account_type}


class TestGainsBetween:
    def test_skills_overall_and_kill_counts(self):
        first = _reading(DEC1 - timedelta(hours=15), {"attack": 1_000_000, "magic": 2_000_000},
                         {"zulrah": 100, "clue_scrolls_all": 10})
        last = _reading(NOW, {"attack": 1_300_000, "magic": 2_000_000},
                        {"zulrah": 140, "clue_scrolls_all": 12})
        out = store.gains_between(first, last)
        assert out["attack"] == [300_000, 1_000_000, 1_300_000]
        assert "magic" not in out                    # nothing gained: absent, not 0
        assert out["overall"] == [300_000, 3_000_000, 3_300_000]
        assert out["zulrah"] == [40, 100, 140]
        assert out["clue_scrolls_all"] == [2, 10, 12]
        assert out["ehp"][0] > 0 and out["ehb"][0] > 0

    def test_runecraft_is_reported_under_woms_name(self):
        out = store.gains_between(_reading(DEC1, {"runecraft": 100_000}), _reading(NOW, {"runecraft": 150_000}))
        assert out["runecrafting"] == [50_000, 100_000, 150_000]

    def test_a_skill_the_first_reading_could_not_read_is_unknown(self):
        # A plugin row writes 0 for a skill it could not read; counting from
        # there would credit the player's whole skill to the month.
        out = store.gains_between(_reading(DEC1, {"attack": 0, "magic": 10}),
                                  _reading(NOW, {"attack": 5_000_000, "magic": 20}))
        assert "attack" not in out
        assert out["overall"] == [10, 10, 20]

    def test_a_boss_only_the_later_reading_knows_is_not_gained(self):
        out = store.gains_between(_reading(DEC1, {"attack": 10}), _reading(NOW, {"attack": 10}, {"vorkath": 900}))
        assert "vorkath" not in out and "ehb" not in out

    def test_both_ends_are_scored_as_the_same_account_type(self):
        first = _reading(DEC1, {"attack": 1_000_000}, account_type=None)
        last = _reading(NOW, {"attack": 1_000_000}, account_type="ironman")
        # Identical stats: no hours gained just because the type changed.
        assert "ehp" not in store.gains_between(first, last)


class _FakeSnapshots:
    def __init__(self, now=None, at=None, baselines=None, firsts=None):
        self.now, self.at = now or {}, at or {}
        self.baselines, self.firsts = baselines or {}, firsts or {}
        self.calls = []

    def readings_now(self, session, ids, now=None):
        self.calls.append(("now", sorted(ids)))
        return {p: r for p, r in self.now.items() if p in ids}

    def readings_at(self, session, ids, when):
        self.calls.append(("at", sorted(ids), when))
        return {p: r for p, r in self.at.items() if p in ids}

    def baseline_readings(self, session, ids, start, max_age):
        self.calls.append(("baseline", sorted(ids), start, max_age))
        return {p: r for p, r in self.baselines.items() if p in ids}

    def first_readings_in_window(self, session, ids, start, end):
        self.calls.append(("first", sorted(ids), start, end))
        return {p: r for p, r in self.firsts.items() if p in ids}


@pytest.fixture
def snapshots(monkeypatch):
    import utils

    def install(fake):
        monkeypatch.setitem(sys.modules, "utils.stat_snapshots", fake)
        monkeypatch.setattr(utils, "stat_snapshots", fake, raising=False)
        return fake
    return install


class TestPeriodGains:
    def test_the_ticket_589_case_counts_from_before_the_month(self, snapshots):
        # Our reading from 30 Nov is the baseline; WOM's first December
        # snapshot (5 Dec) would have hidden everything before it.
        fake = snapshots(_FakeSnapshots(
            now={7: _reading(NOW - timedelta(minutes=40), {"attack": 2_320_427})},
            baselines={7: _reading(datetime(2026, 11, 30, 9, 9), {"attack": 1_000_000})},
        ))
        out = store.period_gains(None, [7], DEC1, datetime(2027, 1, 1), now=NOW)
        assert out[7]["attack"] == [1_320_427, 1_000_000, 2_320_427]
        assert ("baseline", [7], DEC1, store.MAX_BASELINE_AGE) in fake.calls
        assert not any(call[0] == "first" for call in fake.calls)

    def test_no_recent_baseline_falls_back_to_the_first_reading_inside(self, snapshots):
        fake = snapshots(_FakeSnapshots(
            now={7: _reading(NOW, {"attack": 200})},
            firsts={7: _reading(datetime(2026, 12, 4), {"attack": 150})},
        ))
        out = store.period_gains(None, [7], DEC1, datetime(2027, 1, 1), now=NOW)
        assert out[7]["attack"] == [50, 150, 200]
        assert ("first", [7], DEC1, NOW) in fake.calls

    def test_a_player_last_read_before_the_window_is_absent(self, snapshots):
        fake = snapshots(_FakeSnapshots(now={7: _reading(datetime(2026, 11, 20), {"attack": 200})}))
        assert store.period_gains(None, [7], DEC1, datetime(2027, 1, 1), now=NOW) == {}
        assert [c[0] for c in fake.calls] == ["now"]

    def test_one_reading_is_no_gain(self, snapshots):
        only = _reading(datetime(2026, 12, 4), {"attack": 200})
        snapshots(_FakeSnapshots(now={7: only}, firsts={7: only}))
        assert store.period_gains(None, [7], DEC1, datetime(2027, 1, 1), now=NOW) == {}

    def test_a_closed_window_reads_its_end_not_today(self, snapshots):
        end = datetime(2026, 12, 1)
        fake = snapshots(_FakeSnapshots(
            at={7: _reading(datetime(2026, 11, 30, 23), {"attack": 300})},
            baselines={7: _reading(datetime(2026, 10, 31, 22), {"attack": 100})},
        ))
        out = store.period_gains(None, [7], datetime(2026, 11, 1), end, now=NOW)
        assert out[7]["attack"] == [200, 100, 300]
        assert ("at", [7], end) in fake.calls

    def test_nobody(self, snapshots):
        snapshots(_FakeSnapshots())
        assert store.period_gains(None, [], DEC1, datetime(2027, 1, 1), now=NOW) == {}


class TestCurrentTotals:
    def test_the_all_time_shape(self, snapshots):
        snapshots(_FakeSnapshots(now={7: _reading(
            NOW, {"woodcutting": 13_034_431, "hitpoints": 1_154},
            {"zulrah": 500, "clue_scrolls_all": 40}, account_type="ironman")}))
        out = store.current_totals(None, [7], now=NOW)[7]
        assert out["skills"]["woodcutting"] == [13_034_431, 99]
        assert out["skills"]["overall"][0] == 13_034_431 + 1_154
        assert out["bosses"] == {"zulrah": 500}
        assert out["activities"] == {"clue_scrolls_all": 40}
        assert out["ehb"] > 0 and out["ehp"] > 0
        # ...which is what the all-time fold reads.
        members, skills, bosses = gs.fold_hiscores({7: out})
        assert members[7]["kills"] == 500 and members[7]["clues"] == 40


class TestGatherStats:
    @pytest.fixture
    def sources(self, monkeypatch):
        import services

        calls = SimpleNamespace(ours=[], stored=[])
        ours_mod = SimpleNamespace(
            period_gains=lambda s, ids, start, end, now=None: calls.ours.append((start, end)) or
            {7: {"overall": [100, 1_000, 1_100]}},
            current_totals=lambda s, ids, now=None: {7: {"skills": {}}},
        )
        stored_mod = SimpleNamespace(
            stored_metrics=lambda s, ids, months: calls.stored.append(list(months)) or
            {7: {"overall": [50, 950, 1_000]}},
            harvested_periods=lambda s, ids, months: set(months[-1:]),
        )
        for name, module in (("group_stats_store", ours_mod), ("recap_ehb", stored_mod)):
            monkeypatch.setitem(sys.modules, f"services.{name}", module)
            monkeypatch.setattr(services, name, module, raising=False)
        return calls

    def test_this_month_comes_from_our_snapshots_without_wom(self, sources):
        window = gs.parse_period("2026-12", now=NOW)
        out = gs.gather_stats(None, window, [7], now=NOW)
        assert out.status == "live" and out.months_covered == ["2026-12"]
        assert out.gains == {7: {"overall": [100, 1_000, 1_100]}}
        assert sources.ours == [(DEC1, datetime(2027, 1, 1))] and sources.stored == []

    def test_months_before_the_store_use_stored_gains_only(self, sources):
        out = gs.gather_stats(None, gs.parse_period("2026-11", now=NOW), [7], now=NOW)
        assert out.status == "stored" and sources.ours == []
        assert sources.stored == [["2026-11"]]

    def test_a_year_joins_stored_months_to_our_stretch(self, sources):
        out = gs.gather_stats(None, gs.parse_period("2026", now=NOW), [7], now=NOW)
        # Gains add, the start stays the earliest, the end is the latest.
        assert out.gains[7]["overall"] == [150, 950, 1_100]
        assert sources.ours == [(DEC1, datetime(2027, 1, 1))]
        assert out.status == "partial"               # most stored months harvested nobody

    def test_all_time_is_current_totals(self, sources):
        out = gs.gather_stats(None, gs.parse_period("all", now=NOW), [7], now=NOW)
        assert out.status == "live" and out.hiscores == {7: {"skills": {}}}

    def test_nothing_known_is_missing_never_unlinked(self, sources, monkeypatch):
        monkeypatch.setattr(sys.modules["services.group_stats_store"], "period_gains",
                            lambda *a, **k: {})
        out = gs.gather_stats(None, gs.parse_period("2026-12", now=NOW), [7], now=NOW)
        assert out.status == "missing" and out.gains == {}
