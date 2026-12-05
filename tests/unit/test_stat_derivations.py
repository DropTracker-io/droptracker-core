"""Gains, records, achievements and roster changes worked out from the stat
history (services/stat_derivations.py): the pure half."""
import importlib.util
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


fmt = _load("wom_format_for_derivations", "services/wom_format.py")
derive = _load("stat_derivations_under_test", "services/stat_derivations.py")
NOW = datetime(2026, 12, 6, 12, 0)


@pytest.fixture(autouse=True)
def _real_format_module(monkeypatch):
    """``services`` is a stub package in unit tests; the derivations import
    the format module from it by name."""
    monkeypatch.setitem(sys.modules, "services.wom_format", fmt)


class TestAchievementNames:
    def test_woms_own_wording(self):
        name = derive.achievement_name
        assert name("{threshold} Attack", 13_034_431) == "99 Attack"
        assert name("{threshold} Attack", 50_000_000) == "50m Attack"
        assert name("{threshold} Overall Exp.", 4_600_000_000) == "4.6b Overall Exp."
        assert name("{threshold} Zulrah kills", 500) == "500 Zulrah kills"
        assert name("{threshold} Zulrah kills", 1000) == "1k Zulrah kills"
        assert name("{threshold} Zulrah kills", 10_000) == "10k Zulrah kills"
        assert name("{threshold} Collections Logged", 1100) == "1.1k Collections Logged"
        assert name("{threshold} Barrows Chests", 15_000) == "15k Barrows Chests"
        assert name("Base {level} Stats", 0, 70) == "Base 70 Stats"
        assert name("Base {level} Stats", 0, 99) == "Maxed Overall"


class TestDefinitions:
    TEMPLATES = [
        {"name": "Base {level} Stats", "metric": "overall", "measure": "levels", "kind": "base", "levels": [60, 99]},
        {"name": "{threshold} Attack", "metric": "attack", "thresholds": [13_034_431, 50_000_000]},
        {"name": "{threshold} Zulrah kills", "metric": "zulrah", "thresholds": [500]},
        {"name": "{threshold} Gone Boss kills", "metric": "gone_boss", "thresholds": [500]},
    ]

    def _build(self):
        kinds = {"overall": "skill", "attack": "skill", "zulrah": "boss"}
        return derive.build_definitions(self.TEMPLATES, kinds.get, 24, lambda level: level * 1000)

    def test_one_per_threshold_with_the_metrics_own_measure(self):
        got = {d["name"]: d for d in self._build()}
        assert set(got) == {"Base 60 Stats", "Maxed Overall", "99 Attack", "50m Attack", "500 Zulrah kills"}
        assert got["99 Attack"]["measure"] == "experience" and got["500 Zulrah kills"]["measure"] == "kills"
        assert got["Base 60 Stats"] == {"name": "Base 60 Stats", "metric": "overall", "measure": "levels",
                                        "threshold": 60_000 * 24, "base_cap": 60_000}

    def test_a_metric_we_do_not_know_is_left_out(self):
        assert all(d["metric"] != "gone_boss" for d in self._build())

    def test_base_stats_count_every_skill_up_to_the_level(self):
        base = {d["name"]: d for d in self._build()}["Base 60 Stats"]
        assert derive.achievement_value(base, {}, {"attack": 999_999, "magic": 30_000}) == 60_000 + 30_000
        attack = {d["name"]: d for d in self._build()}["99 Attack"]
        assert derive.achievement_value(attack, {"attack": 5}, {}) == 5
        assert derive.achievement_value(attack, {}, {}) == -1


class TestGains:
    def test_only_what_moved(self):
        assert derive.gains({"attack": 100, "zulrah": 5, "ehp": 1.5}, {"attack": 150, "zulrah": 5, "ehp": 1.75}) \
            == {"attack": 50, "ehp": 0.25}

    def test_nothing_from_an_unknown_start_or_a_figure_that_fell(self):
        assert derive.gains({"zulrah": -1, "attack": 200}, {"zulrah": 500, "attack": 150, "vorkath": 9}) == {}


class TestRecords:
    def test_only_a_gain_that_beats_the_record_held(self):
        got = derive.new_records({"day": {"attack": 500, "zulrah": 3}, "week": {"attack": 900}},
                                 {("day", "attack"): 500, ("day", "zulrah"): 2})
        assert sorted(got) == [("day", "zulrah", 3), ("week", "attack", 900)]


class TestAchievements:
    DEFS = [{"name": "99 Attack", "metric": "attack", "measure": "experience", "threshold": 13_034_431},
            {"name": "500 Zulrah kills", "metric": "zulrah", "measure": "kills", "threshold": 500},
            {"name": "Base 60 Stats", "metric": "overall", "measure": "levels", "threshold": 200, "base_cap": 100}]

    def _earn(self, values, skills, previous, held=()):
        return {a["name"]: a for a in derive.new_achievements(values, skills, NOW, previous, held, self.DEFS)}

    def test_held_on_the_first_look_has_no_known_date(self):
        got = self._earn({"attack": 14_000_000, "zulrah": 20}, {"attack": 14_000_000}, None)
        assert set(got) == {"99 Attack"}
        assert got["99 Attack"]["achieved_at"] is None and got["99 Attack"]["accuracy"] == -1

    def test_crossed_between_two_looks_is_dated_with_the_gap_as_accuracy(self):
        previous = {"at": NOW - timedelta(hours=2), "values": {"attack": 13_000_000, "zulrah": 499}, "skills": {}}
        got = self._earn({"attack": 13_100_000, "zulrah": 500}, {}, previous)
        assert got["99 Attack"]["achieved_at"] == NOW and got["99 Attack"]["accuracy"] == 2 * 3600 * 1000
        assert got["500 Zulrah kills"]["achieved_at"] == NOW

    def test_a_metric_unknown_last_time_has_no_known_date(self):
        """WOM's rule: a boss that was unranked before did not just reach 500."""
        previous = {"at": NOW - timedelta(hours=2), "values": {"attack": 1}, "skills": {}}
        got = self._earn({"attack": 1, "zulrah": 700}, {}, previous)
        assert got["500 Zulrah kills"]["achieved_at"] is None

    def test_already_held_or_not_reached_is_not_returned(self):
        previous = {"at": NOW - timedelta(hours=2), "values": {"attack": 13_000_000}, "skills": {}}
        assert self._earn({"attack": 14_000_000, "zulrah": 3}, {}, previous, held=["99 Attack"]) == {}

    def test_base_stats_are_dated_from_the_skills(self):
        previous = {"at": NOW - timedelta(minutes=30), "values": {}, "skills": {"attack": 100, "magic": 50}}
        got = self._earn({}, {"attack": 100, "magic": 100}, previous)
        assert got["Base 60 Stats"]["achieved_at"] == NOW


class TestRoster:
    def test_the_first_look_announces_nobody(self):
        assert derive.roster_changes(None, {"1": "member", "2": None}) == []

    def test_joined_left_and_changed_role(self):
        got = derive.roster_changes({"1": "member", "2": "captain", "3": None},
                                    {"1": "general", "3": None, "4": "recruit"})
        assert sorted(got) == [("1", "changed_role", "general"), ("2", "left", "captain"), ("4", "joined", "recruit")]

    def test_losing_a_role_to_nothing_is_not_a_change(self):
        assert derive.roster_changes({"1": "member"}, {"1": None}) == []


class TestRenames:
    def test_spelling_only_changes_are_not_renames(self):
        from db.models.name_changes import is_rename

        assert not is_rename("Beast_Owned", "Beast Owned") and not is_rename("iron zim", "Iron Zim")
        assert is_rename("Old Name", "New Name") and not is_rename(None, "x") and not is_rename("x", "")
