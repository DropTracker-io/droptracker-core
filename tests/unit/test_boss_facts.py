"""Boss facts behind the BOTW form (suggestion #312)."""
import pytest

from utils import boss_facts as bf
from web_api.routes import npc_source_aliases as aliases


@pytest.mark.parametrize("text,expected", [
    ("Kill Vorkath in less than 1 minute and 15 seconds.", (75_000, None)),
    ("Kill Vorkath in less than 54 seconds.", (54_000, None)),
    ("Kill the Alchemical Hydra in less than 1 minute 45 seconds.", (105_000, None)),
    ("Kill Duke Sucellus in less than 1:00 minutes without a slayer task.", (60_000, None)),
    ("Kill Zulrah in less than 54 seconds, without a slayer task.", (54_000, None)),
    ("Complete the Colosseum with a total time of 28:00 or less.", (1_680_000, None)),
    ("Complete a Chambers of Xeric (Trio) in less than 16 minutes and 30 seconds.", (990_000, "Trio")),
    ("Complete the Theatre of Blood: Hard Mode (4-scale) with an overall time of less than 21 minutes.",
     (1_260_000, "4-scale")),
    ("Kill the Hueycoatl in 2:30 with five or fewer players.", (150_000, "five or fewer")),
    ("Kill Phosani's Nightmare within 7 minutes and 30 seconds", (450_000, None)),
    ("Defeat Yama in an average time of under 3:38 over your last four kills.", (218_000, None)),
])
def test_a_time_for_one_kill(text, expected):
    assert bf.kill_time(text) == expected


@pytest.mark.parametrize("text", [
    "Kill Araxxor 4 times in 10:00.",
    "Kill the Vanguards within 10 seconds of the first one dying.",
    "Kill all 3 of Bryophyta's growthlings within 3 seconds of the first one dying.",
    "Kill 6 Giant Rats within Scurrius' lair in 3 seconds.",
    "Kill two Tormented Demons within 2 seconds.",
    "Kill all of Hesporis flowers within 5 seconds.",
    "Defeat the Doom of Mokhaiotl levels 1-8 in less than 10:00.",
    "Complete TzHaar-Ket-Rak's first challenge in less than 45 seconds.",
    "Kill the Whisperer whilst spending less than 6 seconds in the pre-enrage shadow realm.",
    "Kill the Shellbane Gryphon 10 times within 12:30 minutes of entering the cave.",
    "Kill Zulrah 50 times.", "", None,
])
def test_other_tasks_are_not_times(text):
    assert bf.kill_time(text) is None


def test_times_reach_the_boss_under_our_name_slowest_first():
    rec = [{"monster": "Corrupted Hunllef", "tier": t, "description": d} for t, d in (
        ("Grandmaster", "Complete a Corrupted Gauntlet in less than 6 minutes and 5 seconds."),
        ("Master", "Complete a Corrupted Gauntlet in less than 7 minutes and 5 seconds."))]
    rec.append({"monster": "Zulrah", "tier": "Elite", "description": "Kill Zulrah in less than 54 seconds."})
    assert bf.kill_times(rec, ["The Corrupted Gauntlet"]) == [
        {"npc": "The Corrupted Gauntlet", "tier": "Master", "team": None, "ms": 425_000},
        {"npc": "The Corrupted Gauntlet", "tier": "Grandmaster", "team": None, "ms": 365_000}]
    cm = [{"monster": "Chambers of Xeric: CM", "tier": "Master",
           "description": "Complete a Chambers of Xeric: Challenge Mode (Solo) in less than 45 minutes."}]
    assert bf.kill_times(cm, ["Chambers of Xeric Challenge Mode"])[0]["team"] == "Solo"
    assert bf.kill_times(cm, ["Chambers of Xeric"]) == []


def test_solo_only_needs_every_boss_to_be_solo():
    assert bf.solo_only(["Zulrah", "Vorkath"]) and bf.solo_only(["Leviathan"])
    assert not bf.solo_only(["Zulrah", "Nex"]) and not bf.solo_only([])


@pytest.mark.parametrize("name", ["Amoxliatl", "Brutus", "Maggot King", "Mad Angel", "The Mad Angel",
                                  "Shellbane Gryphon", "Moons of Peril", "Blood Moon"])
def test_solo_bosses_under_the_names_a_race_uses(name):
    assert bf.solo_only(aliases.expand_source_names(name))


def test_rarer_drops_pay_more_but_not_in_proportion():
    points = [bf.suggested_points(1 / d) for d in (50, 512, 1024, 5000, 10 ** 7)]
    assert points == [5, 25, 30, 75, 250]
    assert bf.suggested_points(None) == 25


class TestMoonsOfPeril:
    @pytest.mark.parametrize("name", ["Moons of Peril", "blood moon", "Blue Moon", "Eclipse Moon"])
    def test_every_name_records_as_the_chest(self, name):
        assert aliases.expand_source_names(name) == ["Lunar Chest"]

    @pytest.mark.parametrize("query", ["moons", "peril", "blood m", "eclipse", "lunar"])
    def test_search_offers_one_entry(self, query):
        assert [e["name"] for e in aliases.alias_search_entries(query)] == ["Moons of Peril"]

    def test_single_moons_leave_the_picker(self):
        assert aliases.records_nothing("Blood Moon")
        assert not aliases.records_nothing("Lunar Chest")

    def test_wintertodt_is_unchanged(self):
        assert aliases.expand_source_names("Wintertodt") == [
            "Reward cart (Wintertodt)", "Supply crate (Wintertodt)"]
        assert aliases.alias_search_entries("reward cart") == []
