"""Quest points and grandmaster quests on the `quests` section.

Quest points have two sources (ticket #574): the highest value a
quest-completion notification recorded, and the synced quest list summed at
the wiki's per-quest values. The higher wins, a tie keeps the notification,
the total is the game's current one from the quest file, and a player with
neither source reads null rather than zero.
"""
from __future__ import annotations

import importlib.util
import sys
from datetime import datetime
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]


def _load(name, relative):
    spec = importlib.util.spec_from_file_location(name, _ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sect = _load("_real_sections", "data_api/sections.py")


class _Session:
    """Answers each execute() with the next canned result set, in order:
    quest states, best quest points, the game's synced count, grandmaster
    completions."""

    def __init__(self, *results):
        self.results = list(results)

    def execute(self, _statement):
        return list(self.results.pop(0))


def _run(states=(), best=(), gm=(), ids=(1,), game=()):
    return sect._load_quests(_Session(states, best, game, gm), list(ids), {})


@pytest.fixture
def no_quest_values(monkeypatch):
    """A quest file without point values: only notifications count."""
    from utils import quests
    monkeypatch.setattr(quests, "quest_points_from_states", lambda states: None)
    monkeypatch.setattr(quests, "total_quest_points", lambda: None)


@pytest.mark.usefixtures("no_quest_values")
class TestNotificationPoints:
    def test_quest_points_and_cape(self):
        out = _run(states=[(1, "0:2,1:2,3:2")], best=[(1, 343, 343, datetime(2026, 9, 1))])
        assert out[1]["quest_points"] == 343
        assert out[1]["total_quest_points"] == 343
        assert out[1]["quest_cape"] is True
        assert out[1]["quest_points_source"] == "notification"
        assert out[1]["finished"] == 3

    def test_short_of_the_total_is_not_a_cape(self):
        out = _run(best=[(1, 342, 343, datetime(2026, 9, 1))])
        assert out[1]["quest_cape"] is False

    def test_a_tie_on_quest_points_takes_the_newest_row(self):
        # The query orders newest first within a player; the first row wins.
        out = _run(best=[(1, 341, 343, datetime(2026, 9, 5)),
                         (1, 341, 341, datetime(2026, 8, 1))])
        assert out[1]["total_quest_points"] == 343
        assert out[1]["quest_points_at"].startswith("2026-09-05")
        assert out[1]["quest_cape"] is False

    def test_no_source_is_null_not_zero(self):
        # "Unknown" and "none" must stay distinguishable: a milestone reader
        # that saw 0 would conclude the player has no quest points at all.
        out = _run(states=[(1, "0:2")])
        assert out[1]["quest_points"] is None
        assert out[1]["quest_points_source"] is None
        assert out[1]["quest_cape"] is False

    def test_a_player_with_points_but_no_sync_still_appears(self):
        out = _run(best=[(7, 120, 343, datetime(2026, 9, 1))], ids=(7,))
        assert out[7]["quest_points"] == 120
        assert out[7]["finished"] == 0

    def test_grandmaster_quests_are_listed_sorted(self):
        out = _run(best=[(1, 300, 343, datetime(2026, 9, 1))],
                   gm=[(1, "Song of the Elves"), (1, "Dragon Slayer II")])
        assert out[1]["grandmaster_quests"] == ["Dragon Slayer II", "Song of the Elves"]


class TestTheGamesOwnCount:
    """Plugin builds that send varp 101 (web174a): the game's number wins."""

    def test_the_game_count_is_used(self):
        at = datetime(2026, 12, 8, 18, 0)
        out = _run(states=[(1, "0:2,30:2")], game=[(1, 312, at)])
        assert (out[1]["quest_points"], out[1]["quest_points_source"]) == (312, "game")
        assert out[1]["quest_points_at"].startswith("2026-12-08")

    def test_a_tie_prefers_the_game(self):
        out = _run(best=[(1, 2, 300, datetime(2026, 9, 1))], states=[(1, "0:2,30:2")],
                   game=[(1, 2, datetime(2026, 12, 1))])
        assert out[1]["quest_points_source"] == "game"

    def test_a_later_higher_notification_still_wins(self):
        # Completed a quest after the last sync: the notification is newer.
        out = _run(best=[(1, 320, 357, datetime(2026, 12, 9))],
                   game=[(1, 318, datetime(2026, 12, 8))])
        assert (out[1]["quest_points"], out[1]["quest_points_source"]) == (320, "notification")

    def test_a_cape_from_the_game_count(self):
        from utils.quests import total_quest_points
        out = _run(game=[(1, total_quest_points(), datetime(2026, 12, 8))])
        assert out[1]["quest_cape"] is True


class TestSummedFromTheQuestList:
    """Ticket #574: a synced player with no quest notification used to read
    null. The real quest file's values are used here."""

    def test_a_synced_player_without_a_notification_gets_the_sum(self):
        # 0 Animal Magnetism (1 QP), 30 Doric's Quest (1 QP), 32 DS2 not started.
        at = datetime(2026, 12, 2, 3, 16)
        out = _run(states=[(1, "0:2,30:2,32:0", at)])
        assert out[1]["quest_points"] == 2
        assert out[1]["quest_points_source"] == "quest_list"
        assert out[1]["quest_points_at"].startswith("2026-12-02")
        assert out[1]["total_quest_points"] >= 357

    def test_the_higher_source_wins(self):
        out = _run(states=[(1, "0:2,30:2")], best=[(1, 150, 300, datetime(2026, 9, 1))])
        assert (out[1]["quest_points"], out[1]["quest_points_source"]) == (150, "notification")
        out = _run(states=[(1, "0:2,30:2")], best=[(1, 1, 300, datetime(2026, 9, 1))])
        assert (out[1]["quest_points"], out[1]["quest_points_source"]) == (2, "quest_list")

    def test_a_tie_keeps_the_notification(self):
        out = _run(states=[(1, "0:2,30:2")], best=[(1, 2, 300, datetime(2026, 9, 1))])
        assert out[1]["quest_points_source"] == "notification"

    def test_an_old_notification_total_does_not_award_a_cape(self):
        # 343/343 was a cape in 2025; the game's total has grown since.
        out = _run(best=[(1, 343, 343, datetime(2025, 6, 1))])
        assert out[1]["total_quest_points"] > 343
        assert out[1]["quest_cape"] is False

    def test_nothing_finished_is_still_null(self):
        out = _run(states=[(1, "0:1,30:0")])
        assert out[1]["quest_points"] is None


def test_the_grandmaster_list_is_the_wikis():
    assert set(sect.GRANDMASTER_QUESTS) == {
        "While Guthix Sleeps", "Monkey Madness II", "Dragon Slayer II",
        "Song of the Elves", "Desert Treasure II - The Fallen Empire",
        "The Blood Moon Rises"}


class TestQuestList:
    """Suggestion #258: every quest by name, not only how many."""

    def test_each_quest_is_named_with_its_state(self):
        out = _run(states=[(1, "0:2,30:1,32:0")])
        assert out[1]["list"] == [
            {"id": 0, "name": "Animal Magnetism", "state": "finished", "kind": "quest"},
            {"id": 30, "name": "Doric's Quest", "state": "in_progress", "kind": "quest"},
            {"id": 32, "name": "Dragon Slayer II", "state": "not_started", "kind": "quest"},
        ]

    def test_the_counts_are_counts_of_the_list(self):
        out = _run(states=[(1, "0:2,30:1,32:0,1:2")])
        assert (out[1]["finished"], out[1]["in_progress"], out[1]["not_started"]) == (2, 1, 1)

    def test_a_retired_id_is_in_neither_the_list_nor_the_counts(self):
        # Id 21 was renumbered; its old row would count that quest twice.
        out = _run(states=[(1, "0:2,21:2")])
        assert [q["id"] for q in out[1]["list"]] == [0]
        assert out[1]["finished"] == 1

    def test_a_quest_newer_than_the_name_file_is_kept_unnamed_and_last(self):
        out = _run(states=[(1, "99999:2,0:0")])
        assert out[1]["list"][-1] == {"id": 99999, "name": None, "state": "finished",
                                       "kind": "quest"}
        assert out[1]["finished"] == 1

    def test_the_order_is_the_games_ignoring_a_leading_article(self):
        # "The Ascent of Arceuus" (3) sits between "Another Slice" (1) and
        # "Bear Your Soul" (5), as in the in-game list.
        out = _run(states=[(1, "5:2,3:2,1:2")])
        assert [q["id"] for q in out[1]["list"]] == [1, 3, 5]

    def test_a_player_who_never_synced_has_an_empty_list(self):
        out = _run(best=[(7, 120, 343, datetime(2026, 9, 1))], ids=(7,))
        assert out[7]["list"] == []

    def test_players_do_not_share_a_list(self):
        out = _run(states=[(1, "0:2"), (2, "0:0")], ids=(1, 2))
        assert out[1]["list"][0]["state"] == "finished"
        assert out[2]["list"][0]["state"] == "not_started"


class TestMiniquestsCountedApart:
    """Suggestion #272: miniquests are not in the quest count, and the Recipe
    for Disaster parts are in no count (RFD itself is the quest)."""

    def test_a_miniquest_is_listed_but_counted_on_its_own(self):
        # 4 Alfred Grimhand's Barcrawl, 5 Bear Your Soul: miniquests.
        out = _run(states=[(1, "0:2,4:2,5:0")])
        kinds = {q["id"]: q["kind"] for q in out[1]["list"]}
        assert kinds == {0: "quest", 4: "miniquest", 5: "miniquest"}
        assert (out[1]["finished"], out[1]["not_started"]) == (1, 0)
        assert out[1]["miniquests"] == {"finished": 1, "in_progress": 0, "not_started": 1}

    def test_rfd_parts_are_listed_and_counted_nowhere(self):
        out = _run(states=[(1, "117:1,2307:2")])
        assert [q["kind"] for q in out[1]["list"]] == ["quest", "subquest"]
        assert (out[1]["finished"], out[1]["in_progress"]) == (0, 1)
        assert out[1]["miniquests"]["finished"] == 0

    def test_a_player_who_never_synced_has_zero_miniquests(self):
        out = _run(best=[(7, 120, 343, datetime(2026, 9, 1))], ids=(7,))
        assert out[7]["miniquests"] == {"finished": 0, "in_progress": 0, "not_started": 0}


def test_the_kind_lists_name_real_quests_and_do_not_overlap():
    import json
    from utils import quests

    with open(quests._PATH, encoding="utf-8") as fh:
        loaded = json.load(fh)
    names = quests.quest_names()
    mini, sub = set(loaded["miniquests"]), set(loaded["subquests"])
    assert mini <= set(names) and sub <= set(names)
    assert not mini & sub
    assert all(names[i].startswith("Recipe for Disaster - ") for i in sub)
    assert len(sub) == 10
    assert quests.quest_kind(89) == "miniquest"  # Mage Arena I
    assert quests.quest_kind(117) == "quest"     # Recipe for Disaster


def test_the_name_file_is_complete_enough_to_trust():
    from utils import quests

    names = quests.quest_names()
    assert len(names) >= 220
    assert names[81] == "A Kingdom Divided"
    assert "Dream Mentor" in names.values()
    assert not (quests.retired_quest_ids() & set(names))


class TestDiaries:
    """Ticket #574: the bare {area: {tier: count}} map was unreadable."""

    class _Diaries:
        def __init__(self, rows, synced=()):
            self.results = [rows, synced]

        def execute(self, _statement):
            return list(self.results.pop(0))

    def _run(self, rows, synced=()):
        return sect._load_diaries(self._Diaries(rows, synced), [1], {})

    def test_named_totalled_and_complete(self):
        at = datetime(2026, 9, 2, 1, 11)
        rows = [(1, 0, 0, 10, at), (1, 0, 1, 19, at), (1, 0, 2, 10, at), (1, 0, 3, 2, at)]
        out = self._run(rows, synced=[(1, datetime(2026, 12, 2))])[1]
        assert out["areas"]["0"] == {"0": 10, "1": 19, "2": 10, "3": 2}
        karamja = out["list"][0]
        assert (karamja["area_id"], karamja["name"]) == (0, "Karamja")
        assert karamja["tiers"][1] == {"tier": 1, "name": "Medium", "completed": 19,
                                       "total": 19, "complete": True}
        assert karamja["tiers"][3]["complete"] is False
        assert karamja["complete"] is False
        assert out["updated_at"].startswith("2026-09-02")
        assert out["synced_at"].startswith("2026-12-02")

    def test_every_known_area_appears_for_a_synced_player(self):
        out = self._run([(1, 11, 0, 12, None)])[1]
        assert [a["area_id"] for a in out["list"]] == list(range(12))
        assert out["list"][1]["name"] == "Ardougne"
        assert out["list"][1]["tiers"][0]["completed"] == 0
        assert out["list"][11]["tiers"][0]["complete"] is True
        assert (out["tiers_complete"], out["tiers_total"]) == (1, 48)

    def test_an_area_the_file_does_not_know_is_kept_unnamed(self):
        out = self._run([(1, 12, 0, 3, None)])[1]
        unknown = out["list"][-1]
        assert (unknown["area_id"], unknown["name"], unknown["complete"]) == (12, None, None)
        assert unknown["tiers"][0]["total"] is None

    def test_a_player_without_rows_is_absent(self):
        assert self._run([]) == {}
