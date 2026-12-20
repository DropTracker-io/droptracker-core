"""Event-side names for items sharing an in-game name with a different item
(the Moon key's halves vs the crystal key's), and the Doom NPC notes."""
from utils.event_item_names import (
    canonical_event_name,
    event_item_name,
    icon_ids,
    ids_for_event_name,
    rename_envelope_item,
    split_search_candidates,
)
from web_api.routes.npc_source_aliases import doom_level, expand_source_names, npc_hint


class TestEventItemNames:
    def test_only_the_listed_ids_are_renamed(self):
        assert event_item_name(30105, "Tooth half of key") == "Tooth half of key (moon key)"
        assert event_item_name(30107, "Loop half of key") == "Loop half of key (moon key)"
        assert event_item_name(985, "Tooth half of key") == "Tooth half of key"
        assert event_item_name(None, "Tooth half of key") == "Tooth half of key"

    def test_envelope_rename_is_in_place_and_idempotent(self):
        env = {"kind": "drop", "data": {"item_id": 30105, "item_name": "Tooth half of key"}}
        rename_envelope_item(env)
        rename_envelope_item(env)
        assert env["data"]["item_name"] == "Tooth half of key (moon key)"
        crystal = {"kind": "drop", "data": {"item_id": 985, "item_name": "Tooth half of key"}}
        rename_envelope_item(crystal)
        assert crystal["data"]["item_name"] == "Tooth half of key"
        rename_envelope_item({"kind": "pb", "data": {"npc_name": "Zulrah"}})  # no item: no-op

    def test_names_resolve_any_case(self):
        assert canonical_event_name("tooth  half of key (MOON KEY)") == "Tooth half of key (moon key)"
        assert canonical_event_name("Tooth half of key") is None
        assert ids_for_event_name("loop half of key (moon key)") == [30107]
        assert icon_ids(["Tooth half of key (moon key)", "Zulrah"]) == {
            "tooth half of key (moon key)": 30105}

    def test_search_splits_the_shared_name(self):
        out = split_search_candidates(
            [("Tooth half of key", 985, [985, 14615, 30105])], "tooth half",
            {30105: "Tooth half of key"})
        # "tooth half" doesn't name the loop half, so only the tooth half splits out.
        assert out == [("Tooth half of key", 985, [985, 14615]),
                       ("Tooth half of key (moon key)", 30105, [30105])]

    def test_search_finds_the_moon_key_halves_by_their_event_name(self):
        out = split_search_candidates([], "moon key", {30105: "Tooth half of key"})
        assert sorted(n for n, _, _ in out) == ["Loop half of key (moon key)",
                                               "Tooth half of key (moon key)"]

    def test_a_shared_name_with_only_listed_ids_disappears(self):
        out = split_search_candidates([("Loop half of key", 30107, [30107])], "loop half")
        assert out == [("Loop half of key (moon key)", 30107, [30107])]


class TestDoomNames:
    def test_levels(self):
        assert doom_level("Doom of Mokhaiotl (Level: 3)") == 3
        assert doom_level("Doom of Mokhaiotl (Level:8+)") == 9
        assert doom_level("Doom of Mokhaiotl") is None
        assert doom_level("Zulrah") is None

    def test_levels_expand_to_the_boss(self):
        assert expand_source_names("Doom of Mokhaiotl (Level: 5)") == ["Doom of Mokhaiotl"]
        assert expand_source_names("Doom of Mokhaiotl") == ["Doom of Mokhaiotl"]
        assert expand_source_names("Zulrah") == ["Zulrah"]

    def test_hints(self):
        assert "level 8" in npc_hint("Doom of Mokhaiotl")
        assert "Personal bests only" in npc_hint("Doom of Mokhaiotl (Level: 8+)")
        assert npc_hint("Zulrah") is None
