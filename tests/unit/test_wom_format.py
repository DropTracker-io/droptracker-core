"""Our readings in Wise Old Man's response shapes (services/wom_format.py).

The live check against WOM's own answers is ``scripts/wom_api_parity.py``;
these pin the shape and the conventions that check found.
"""
import importlib.util
from datetime import datetime
from pathlib import Path

from utils import efficiency

# ``services`` is a stub package under the unit-test bootstrap, so the module
# is loaded from its file (it imports nothing with side effects).
_spec = importlib.util.spec_from_file_location(
    "wom_format_under_test", Path(__file__).resolve().parents[2] / "services" / "wom_format.py")
fmt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fmt)

NOW = datetime(2026, 12, 5, 12, 0, 0, 250000)


def _reading(**over):
    base = {
        "skills": {"attack": 13_034_431, "hitpoints": 13_034_431, "runecraft": 1_000_000, "magic": 0},
        "activities": {"zulrah": 500, "clue_scrolls_all": 40, "bounty_hunter_legacy_hunter": 3},
        "ranks": {"attack": 1234, "zulrah": 99, "runecraft": 77, "overall": 5000},
        "taken_at": NOW, "account_type": "ironman",
    }
    base.update(over)
    return base


def _snapshot(reading):
    return fmt.snapshot(42, reading, fmt.scored(reading, efficiency))


class TestSnapshot:
    def test_it_has_every_metric_wom_has_and_no_others(self):
        data = _snapshot(_reading())["data"]
        assert list(data["skills"]) == list(fmt.SKILLS)
        assert set(data["bosses"]) == set(efficiency.tables()["bosses"])
        assert list(data["activities"]) == list(fmt.ACTIVITIES)
        assert set(data["computed"]) == {"ehp", "ehb"}

    def test_our_skill_name_becomes_woms(self):
        item = _snapshot(_reading())["data"]["skills"]["runecrafting"]
        assert item == {"metric": "runecrafting", "ehp": item["ehp"], "rank": 77,
                        "level": efficiency._level(1_000_000), "experience": 1_000_000}

    def test_overall_is_the_sum_and_the_total_level(self):
        overall = _snapshot(_reading())["data"]["skills"]["overall"]
        assert overall["experience"] == 13_034_431 * 2 + 1_000_000
        assert overall["rank"] == 5000 and overall["level"] > 99 * 2

    def test_a_boss_carries_kills_rank_and_its_share_of_ehb(self):
        zulrah = _snapshot(_reading())["data"]["bosses"]["zulrah"]
        assert (zulrah["kills"], zulrah["rank"]) == (500, 99) and zulrah["ehb"] > 0

    def test_nothing_recorded_is_zero_when_the_hiscores_were_read(self):
        """The hiscores report a number for every entry now, so absent means
        none; WOM shows 0 (2026-12-05)."""
        data = _snapshot(_reading())["data"]
        assert data["bosses"]["vorkath"] == {"metric": "vorkath", "ehb": 0, "rank": -1, "kills": 0}
        assert data["activities"]["pvp_arena"]["score"] == 0
        assert data["skills"]["mining"]["experience"] == 0 and data["skills"]["mining"]["level"] == 1

    def test_nothing_recorded_is_unknown_for_a_plugin_only_reading(self):
        data = _snapshot(_reading(ranks={}))["data"]
        assert data["bosses"]["vorkath"]["kills"] == -1
        assert data["activities"]["pvp_arena"]["score"] == -1
        assert data["skills"]["attack"]["rank"] == -1

    def test_the_efficiency_ranks_are_woms_own_and_so_unknown(self):
        computed = _snapshot(_reading())["data"]["computed"]
        assert computed["ehp"]["rank"] == -1 and computed["ehb"]["rank"] == -1
        assert computed["ehb"]["value"] > 0

    def test_dates_are_in_woms_format(self):
        assert _snapshot(_reading())["createdAt"] == "2026-12-05T12:00:00.250Z"
        assert fmt.iso(None) is None


class TestPlayer:
    ROW = {"wom_id": 42, "player_name": "Iron Zim", "account_type": None, "date_added": datetime(2024, 1, 2)}

    def test_it_uses_woms_id_and_both_spellings_of_the_name(self):
        reading = _reading()
        player = fmt.player(self.ROW, reading, fmt.scored(reading, efficiency))
        assert (player["id"], player["username"], player["displayName"]) == (42, "iron zim", "Iron Zim")
        assert player["type"] == "ironman" and player["country"] is None and player["patron"] is False
        assert player["exp"] == 13_034_431 * 2 + 1_000_000 and player["ttm"] > 0 and player["tt200m"] > player["ttm"]

    def test_account_types_map_to_woms(self):
        assert [fmt.player_type(t) for t in ("normal", "hardcore_ironman", "ultimate_ironman", "group_ironman", None)] \
            == ["regular", "hardcore", "ultimate", "regular", "unknown"]

    def test_a_player_never_read_still_answers(self):
        details = fmt.player_details(self.ROW, None, None)
        assert details["latestSnapshot"] is None and details["exp"] == 0 and details["id"] == 42


class TestGains:
    def test_gained_is_end_minus_start_for_every_part(self):
        first = _reading()
        last = _reading(skills={**first["skills"], "runecraft": 1_250_000},
                        activities={**first["activities"], "zulrah": 520}, taken_at=datetime(2026, 12, 6))
        gains = fmt.gains(NOW, datetime(2026, 12, 6), first, last, efficiency)
        assert gains["data"]["skills"]["runecrafting"]["experience"] == {
            "gained": 250_000, "start": 1_000_000, "end": 1_250_000}
        assert gains["data"]["skills"]["overall"]["experience"]["gained"] == 250_000
        assert gains["data"]["bosses"]["zulrah"]["kills"]["gained"] == 20
        assert gains["data"]["computed"]["ehb"]["value"]["gained"] > 0
        assert gains["startsAt"] == "2026-12-05T12:00:00.250Z" and gains["endsAt"] == "2026-12-06T00:00:00.000Z"

    def test_one_reading_means_no_gains(self):
        gains = fmt.gains(NOW, NOW, _reading(), _reading(), efficiency)
        assert gains["data"]["skills"]["attack"]["experience"]["gained"] == 0

    def test_no_reading_at_all_still_has_the_shape(self):
        gains = fmt.gains(NOW, NOW, None, None, efficiency)
        assert gains["startsAt"] is None and set(gains["data"]) == {"skills", "bosses", "activities", "computed"}
        assert gains["data"]["skills"]["attack"]["experience"] == {"gained": 0, "start": 0, "end": 0}


class TestGroupItems:
    def test_a_metric_is_one_of_four_kinds(self):
        bosses = efficiency.tables()["bosses"]
        assert [fmt.metric_kind(m, bosses) for m in ("overall", "zulrah", "pvp_arena", "ehb", "nonsense")] \
            == ["skill", "boss", "activity", "computed", None]

    def test_a_hiscores_item_has_the_fields_of_its_kind(self):
        data = _snapshot(_reading())["data"]
        assert fmt.metric_value(data, "attack", "skill") == {
            "type": "skill", "rank": 1234, "level": 99, "experience": 13_034_431}
        assert fmt.metric_value(data, "zulrah", "boss") == {"type": "boss", "rank": 99, "kills": 500}
        assert fmt.metric_value(data, "clue_scrolls_all", "activity")["score"] == 40

    def test_bulk_gains_never_count_from_an_unknown_start(self):
        first = _snapshot(_reading(ranks={}, activities={}))["data"]        # plugin-only: zulrah unknown
        last = _snapshot(_reading())["data"]
        row = {m["metric"]: m for m in fmt.bulk_gained_metrics(first, last, efficiency.tables()["bosses"])}
        assert row["zulrah"] == {"metric": "zulrah", "gained": 0, "start": -1, "end": 500}
        assert fmt.gained_between(480, 500) == 20 and fmt.gained_between(500, 480) == 0


class TestTimeToMax:
    def test_a_maxed_account_has_none_left(self):
        algo = efficiency.algorithm("main")
        maxed = {skill: efficiency.SKILL_EXP_AT_99 for skill in algo.real_skills}
        assert algo.calculate_ttm(maxed) == 0 and algo.calculate_tt200m_all(maxed) > 0

    def test_a_fresh_account_has_everything_left(self):
        algo = efficiency.algorithm("main")
        assert algo.calculate_ttm({}) > 0 and algo.calculate_tt200m_all({}) > algo.calculate_ttm({})


class TestRawValue:
    """A figure straight from a reading must be the one its snapshot shows."""

    def test_it_agrees_with_the_snapshot_for_every_kind(self):
        bosses = efficiency.tables()["bosses"]
        for reading in (_reading(), _reading(ranks={}), _reading(skills={}, activities={})):
            data = _snapshot(reading)["data"]
            for metric in ("overall", "attack", "runecrafting", "mining", "zulrah", "vorkath",
                           "clue_scrolls_all", "pvp_arena"):
                kind = fmt.metric_kind(metric, bosses)
                assert fmt.raw_value(reading, metric, kind) == fmt.flat_value(data, metric, kind), metric

    def test_a_computed_metric_has_none(self):
        assert fmt.raw_value(_reading(), "ehp", "computed") is None


class TestScoreCache:
    def test_the_same_stats_are_scored_once(self):
        first = fmt.scored(_reading(), efficiency)
        assert fmt.scored(_reading(taken_at=datetime(2030, 1, 1)), efficiency) is first

    def test_different_stats_or_account_type_are_not_shared(self):
        base = fmt.scored(_reading(), efficiency)
        assert fmt.scored(_reading(account_type="normal"), efficiency) is not base
        assert fmt.scored(_reading(activities={"zulrah": 501}), efficiency) is not base
