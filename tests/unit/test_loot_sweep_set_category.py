"""Loot Sweep board: each set carries a content ``category`` for the public
board's tabs, worked out from its NPCs and labels by the loot tracker's
classifier (``web_api.routes.profiles``)."""
from __future__ import annotations

from web_api.routes import profiles


class TestNpcNamesCategory:
    def test_single_boss(self):
        assert profiles.npc_names_category(["Vardorvis", "Vardorvis"]) == "dt2"

    def test_raid_with_modes(self):
        names = ["Theatre of Blood", "Theatre of Blood: Hard Mode", "Theatre of Blood"]
        assert profiles.npc_names_category(names) == "raids"

    def test_barrows_is_group_content(self):
        assert profiles.npc_names_category(["Barrows", "Ahrim", "Barrows Brothers"]) == "group"

    def test_revenants_are_wilderness(self):
        names = ["Revenant cyclops", "Revenant dark beast", "Revenant Caves (pvm)"]
        assert profiles.npc_names_category(names) == "wilderness"

    def test_elder_chaos_druid_is_wilderness(self):
        assert profiles.npc_names_category(["Elder Chaos druid"]) == "wilderness"

    def test_uncatalogued_falls_back_to_other(self):
        assert profiles.npc_names_category(["Miscellaneous I", None, ""]) == "other"

    def test_majority_wins(self):
        # Virtus pieces come from the DT2 bosses; a stray label shouldn't flip it.
        names = ["Vardorvis", "Duke Sucellus", "The Whisperer", "Zulrah"]
        assert profiles.npc_names_category(names) == "dt2"
