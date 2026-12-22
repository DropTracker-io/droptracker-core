"""{team_size} on drop posts (suggestion #292, Rinev)."""
import pytest

from utils.drop_team_size import drop_team_size

TWO = ["Joel", "Rinev"]


def size(category, name="Theatre of Blood", **kw):
    kw.setdefault("reports_nearby", True)
    return drop_team_size(category, name, **kw)


def test_not_group_content_has_no_size_however_crowded():
    assert size(None, "Abyssal demon", players=TWO) is None


def test_raids_use_the_games_party_size():
    # One raider's name was unreadable: the game's number wins.
    assert size("raid", players=TWO, raid_party_size=4, roster_source="authoritative") == "4"
    assert size("raid", raid_party_size=1, roster_source="solo") == "Solo"


def test_a_raid_with_no_evidence_is_never_called_solo():
    assert size("raid") is None


def test_a_raid_size_the_game_cannot_produce_is_capped():
    assert size("raid", raid_party_size=9) == "5"
    assert size("raid", "Chambers of Xeric", raid_party_size=24) == "24"


def test_a_scanned_raid_roster_is_marked_approximate():
    assert size("raid", players=TWO, raid_party_size=3, roster_source="proximity-fallback") == "~3"


@pytest.mark.parametrize("boss", ["Yama", "Royal Titans"])
def test_duo_bosses_ignore_the_pb_boards_folding(boss):
    assert size("duo_boss", boss) == "Solo"
    assert size("duo_boss", boss, players=["Joel"]) == "2"


def test_team_bosses_are_a_count_of_who_was_near():
    assert size("team_boss", "Nex", players=TWO) == "~3"
    assert size("team_boss", "General Graardor") == "Solo"


def test_silence_from_a_client_that_cannot_say_is_not_solo():
    assert size("team_boss", "Nex", reports_nearby=False) is None


def test_a_manual_drop_shows_the_split_it_states():
    assert size("team_boss", "Nex", players=TWO, split_size=5, reports_nearby=False) == "5"
    assert size("team_boss", "Nex", players=TWO, reports_nearby=False) == "3"


def test_field_reads_as_players_and_vanishes_without_a_size():
    from types import SimpleNamespace

    from utils.format import replace_placeholders

    def fields(value):
        # conftest stubs `interactions`, so a real Embed is a mock here.
        embed = SimpleNamespace(
            title="Drop", url=None, description=None, footer=None, author=None,
            thumbnail=None, image=None, images=None, color=None,
            fields=[SimpleNamespace(name="Team", value="{team_size}", inline=True)])
        return [f.value for f in replace_placeholders(embed, {"{team_size}": value}).fields]

    assert fields("~3") == ["~3 players"]
    assert fields("Solo") == ["Solo"]
    assert fields(None) == []


def test_the_layout_editor_offers_it_on_drops():
    from services.component_layout import TYPE_META

    assert "team_size" in TYPE_META["drop"]["tokens"]
