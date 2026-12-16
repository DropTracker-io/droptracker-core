"""Year-end Wrapped: the pure half of services/wrapped.py.

Covers the parts that decide what a player is told: habits from the daily
series, the luck maths (variant rule, pets, crowd calibration), the persona and
which slides make the story. The SQL half needs a live DB.

Loaded from the file path like test_recap.py, so the conftest ``services`` stub
does not shadow the real module.
"""

import importlib.util
import os
import sys
from datetime import date

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_spec = importlib.util.spec_from_file_location(
    "_wrapped_under_test", os.path.join(_ROOT, "services", "wrapped.py")
)
wrapped = importlib.util.module_from_spec(_spec)
sys.modules["_wrapped_under_test"] = wrapped
_spec.loader.exec_module(wrapped)


class TestBounds:
    def test_full_year(self):
        assert wrapped.year_bounds(2026) == ("2026-01-01 00:00:00", "2027-01-01 00:00:00")
        assert wrapped.hour_bounds(2026) == ("2026-01-01-00", "2026-12-31-23")

    def test_through_cuts_the_year_inclusively(self):
        assert wrapped.year_bounds(2026, date(2026, 12, 20))[1] == "2026-12-21 00:00:00"
        assert wrapped.hour_bounds(2026, date(2026, 12, 20))[1] == "2026-12-20-23"

    def test_through_past_year_end_is_ignored(self):
        assert wrapped.year_bounds(2026, date(2027, 2, 1))[1] == "2027-01-01 00:00:00"


class TestDailyStats:
    def test_empty(self):
        assert wrapped.daily_stats([]) is None

    def test_streak_best_day_and_bounds(self):
        rows = [
            ("2026-01-01", 10, 1), ("2026-01-02", 5, 1), ("2026-01-03", 7, 2),
            ("2026-01-10", 500, 3), ("2026-01-11", 1, 1),
        ]
        out = wrapped.daily_stats(rows)
        assert out["days_active"] == 5
        assert out["longest_streak"] == {"days": 3, "start": "2026-01-01", "end": "2026-01-03"}
        assert out["best_day"] == {"date": "2026-01-10", "loot": 500, "drops": 3}
        assert out["first_day"] == "2026-01-01"
        assert out["last_day"] == "2026-01-11"

    def test_unordered_and_duplicate_days_merge(self):
        rows = [("2026-03-02", 1, 1), ("2026-03-01", 2, 1), ("2026-03-02", 4, 1)]
        out = wrapped.daily_stats(rows)
        assert out["days_active"] == 2
        assert out["best_day"]["loot"] == 5
        assert out["longest_streak"]["days"] == 2

    def test_weekend_share(self):
        # 2026-01-03 is a Saturday, 2026-01-05 a Monday.
        out = wrapped.daily_stats([("2026-01-03", 1, 1), ("2026-01-05", 1, 1)])
        assert out["weekend_share"] == 0.5


class TestPoisson:
    def test_zero_drops(self):
        assert wrapped.poisson_cdf(0, 2.0) == pytest.approx(0.1353, abs=1e-4)

    def test_cumulative(self):
        assert wrapped.poisson_cdf(1, 2.0) == pytest.approx(0.4060, abs=1e-4)

    def test_degenerate(self):
        assert wrapped.poisson_cdf(0, 0) == 1.0
        assert wrapped.poisson_cdf(-1, 3) == 0.0

    def test_one_in(self):
        assert wrapped.one_in(0.01) == 100
        assert wrapped.one_in(0.6) is None
        assert wrapped.one_in(0) is None


NOTABLE = {100, 200, 300}
NAMES_I = {100: "Fang", 200: "Pet", 300: "Mask"}
NAMES_N = {1: "Boss", 2: "Other"}


def _lines(kills, rates, observed):
    return wrapped.luck_lines(kills, rates, observed, NOTABLE, NAMES_I, NAMES_N)


class TestLuckLines:
    def test_variant_rows_take_the_rarest(self):
        # Normal 1/2160 and awakened 1/720 listed under one id: the normal
        # line applies, not their sum.
        lines = _lines({1: 2160}, [(1, 300, "1", 1 / 2160), (1, 300, "1", 1 / 720)], {})
        assert len(lines) == 1
        assert lines[0]["expected"] == pytest.approx(1.0, abs=1e-3)

    def test_different_quantities_add(self):
        lines = _lines({1: 100}, [(1, 100, "1", 0.01), (1, 100, "2", 0.01)], {})
        assert lines[0]["expected"] == pytest.approx(2.0)

    def test_filters(self):
        rates = [
            (1, 999, "1", 0.001),   # not a collection log item
            (1, 100, "1", 0.5),     # too common to be luck
            (2, 100, "1", 0.01),    # too few kills at NPC 2
        ]
        assert _lines({1: 100, 2: 5}, rates, {}) == []

    def test_received_comes_from_observed(self):
        lines = _lines({1: 100}, [(1, 100, "1", 0.01)], {(1, 100): 3})
        assert lines[0]["received"] == 3
        assert lines[0]["rate"] == 100


class TestScoreLuck:
    def test_theoretical_percentile_without_calibration(self):
        lines = _lines({1: 400}, [(1, 100, "1", 0.01)], {(1, 100): 4})
        rep = wrapped.score_luck(lines)
        assert rep["expected"] == pytest.approx(4.0)
        assert rep["ratio"] == 1.0
        assert rep["basis"] == "rates"
        assert rep["percentile"] == pytest.approx(50.0, abs=0.1)

    def test_dry_and_spooned_lines(self):
        lines = _lines(
            {1: 500},
            [(1, 100, "1", 0.01), (1, 200, "1", 0.0005)],
            {(1, 200): 1},
        )
        rep = wrapped.score_luck(lines)
        assert rep["driest"]["item_name"] == "Fang"
        assert rep["driest"]["received"] == 0
        assert rep["driest"]["one_in"] == pytest.approx(148, abs=2)  # e^5
        assert rep["spooned"]["item_name"] == "Pet"

    def test_small_expectation_has_no_rating(self):
        lines = _lines({1: 30}, [(1, 100, "1", 0.01)], {})
        rep = wrapped.score_luck(lines)
        assert "percentile" not in rep
        assert "driest" not in rep  # expecting 0.3, getting 0 is no story

    def test_empty(self):
        assert wrapped.score_luck([]) is None


class TestCalibration:
    def _population(self, n=300):
        players = []
        for i in range(n):
            players.append([
                # A real line: received tracks expected across the crowd.
                {"npc_id": 1, "item_id": 100, "npc_name": "Boss", "item_name": "Fang",
                 "kills": 300, "rate": 100, "expected": 3.0, "received": i % 7},
                # An untracked line: never received by anyone.
                {"npc_id": 2, "item_id": 300, "npc_name": "Other", "item_name": "Mask",
                 "kills": 100, "rate": 50, "expected": 2.0, "received": 0},
            ])
        return players

    def test_untracked_lines_are_excluded(self):
        cal = wrapped.build_calibration(self._population())
        assert cal["excluded"] == ["2:300"]
        assert "1:100" not in cal["excluded"]

    def test_population_percentile(self):
        pop = self._population()
        cal = wrapped.build_calibration(pop)
        assert len(cal["z_quantiles"]) == 101
        best = wrapped.score_luck(pop[6], cal)    # received 6 of 3
        worst = wrapped.score_luck(pop[0], cal)   # received 0 of 3
        assert best["basis"] == "players"
        assert best["percentile"] > 80
        assert worst["percentile"] < 20
        # The untracked line no longer counts against anyone.
        assert worst["expected"] == pytest.approx(3.0)

    def test_small_population_has_no_quantiles(self):
        cal = wrapped.build_calibration(self._population(10))
        assert "z_quantiles" not in cal
        rep = wrapped.score_luck(self._population(10)[0], cal)
        assert rep["basis"] == "rates"


class TestPersonaAndSlides:
    def _facts(self, **over):
        facts = {
            "loot": {"total": 100, "by_month": [{"period": "2026-01", "loot": 1}],
                     "biggest_drop": {"item_name": "Fang"}, "top_npcs": [],
                     "unique_bosses": 3, "raid_share": 0},
            "habits": {"days_active": 40, "weekend_share": 0.2, "night_share": 0.05,
                       "longest_streak": {"days": 4}},
            "luck": {},
            "milestones": {},
            "clan": {"groups": []},
            "character": {},
        }
        for key, value in over.items():
            facts[key] = value
        return facts

    def test_default_persona(self):
        assert wrapped.pick_persona(self._facts())["key"] == "adventurer"

    def test_strongest_fit_wins(self):
        facts = self._facts(milestones={"pets": [{}, {}, {}, {}, {}, {}], "slayer": {"tasks": 61}})
        persona = wrapped.pick_persona(facts)
        assert persona["key"] == "pet_magnet"
        assert persona["also"][0]["key"] == "slayer"

    def test_mandatory_slides_and_order(self):
        kinds = [s["kind"] for s in wrapped.build_slides(self._facts())]
        assert kinds[0] == "intro" and kinds[-1] == "summary"
        assert "persona" in kinds and "biggest_drop" in kinds
        # Empty facts never offer a slide.
        assert "pets" not in kinds and "luck" not in kinds and "monthly" not in kinds

    def test_slide_cap_keeps_narrative_order(self):
        ms = {"pets": [{}], "pbs": {"count": 2}, "clog_slots": 5, "slayer": {"tasks": 1},
              "pvp": {"kills": 1}, "delve": {"deepest": 3}, "deaths": {"count": 1},
              "events": {"count": 1}, "badges": {"total": 1}}
        facts = self._facts(
            milestones=ms,
            luck={"percentile": 50, "driest": {"probability": 0.01}, "spooned": {"probability": 0.02}},
            clan={"groups": [{"id": 1, "name": "C"}]},
            character={"current": "abc"},
        )
        facts["loot"]["by_month"] = [{"loot": 1}] * 12
        facts["loot"]["top_npcs"] = [{"npc_id": 1}]
        slides = wrapped.build_slides(facts)
        assert len(slides) == wrapped.MAX_SLIDES
        order = [k for k, _ in wrapped.SLIDE_ORDER]
        positions = [order.index(s["kind"]) for s in slides]
        assert positions == sorted(positions)


class TestShiftHours:
    def test_utc_when_unknown(self):
        hist = list(range(24))
        assert wrapped.shift_hours(hist, None, 2026) == (hist, "UTC")

    def test_rotates_into_local_clock(self):
        hist = [0] * 24
        hist[2] = 9  # 02:00 UTC
        shifted, tz = wrapped.shift_hours(hist, "America/Chicago", 2026)  # UTC-5 in July
        assert tz == "America/Chicago"
        assert shifted[21] == 9

    def test_bad_zone_falls_back(self):
        assert wrapped.shift_hours([1] * 24, "Not/AZone", 2026)[1] == "UTC"
